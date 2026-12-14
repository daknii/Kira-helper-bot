from __future__ import annotations

from collections import OrderedDict
import json
from time import monotonic as _monotonic
from datetime import datetime, timezone
from pathlib import Path
import aiosqlite


DEFAULT_GUILD_CONFIG_CACHE_TTL = 300.0
DEFAULT_GUILD_CONFIG_CACHE_MAXSIZE = 500


GUILD_CONFIG_COLUMNS: tuple[tuple[str, str], ...] = (
    ("guild_id", "INTEGER PRIMARY KEY"),
    ("canal_logs", "INTEGER"),
    ("categoria_tickets", "INTEGER"),
    ("staff_role_ids", "TEXT DEFAULT '[]'"),
    ("canal_entrada", "INTEGER"),
    ("canal_saida", "INTEGER"),
    ("canal_punicoes", "INTEGER"),
    ("canal_armadilha", "INTEGER"),
    ("cargo_recrutados", "INTEGER"),
    ("cargo_aprendiz", "INTEGER"),
    ("cargo_samurai", "INTEGER"),
    ("rank_role_ids", "TEXT DEFAULT '{}'"),
    ("canal_levelup", "INTEGER"),
    ("automod_anti_invite", "INTEGER DEFAULT 0"),
    ("automod_anti_flood", "INTEGER DEFAULT 0"),
    ("warn_escalation_enabled", "INTEGER DEFAULT 0"),
)

LEGACY_GUILD_CONFIG_COLUMNS: frozenset[str] = frozenset(
    {
        "log_channel_id",
        "ticket_category_id",
        "staff_role_id",
        "cargo_staff",
        "welcome_channel_id",
        "leave_channel_id",
        "punishments_channel_id",
        "canal_analise_divisao",
    }
)

_LEGACY_CHANNEL_MAP: dict[str, str] = {
    "canal_logs": "log_channel_id",
    "categoria_tickets": "ticket_category_id",
    "canal_entrada": "welcome_channel_id",
    "canal_saida": "leave_channel_id",
    "canal_punicoes": "punishments_channel_id",
}

_TEXT_DEFAULT_COLUMNS: dict[str, str] = {
    "rank_role_ids": "'{}'",
}

_INT_DEFAULT_COLUMNS: frozenset[str] = frozenset(
    {
        "automod_anti_invite",
        "automod_anti_flood",
        "warn_escalation_enabled",
    }
)


def _guild_config_create_sql(table_name: str, *, if_not_exists: bool = False) -> str:
    cols_sql = ",\n                ".join(
        f"{name} {definition}" for name, definition in GUILD_CONFIG_COLUMNS
    )
    clause = "IF NOT EXISTS " if if_not_exists else ""
    return f"CREATE TABLE {clause}{table_name} (\n                {cols_sql}\n            )"


class Database:
    """Gerenciador assíncrono do banco de dados SQLite usando aiosqlite."""

    def __init__(
        self,
        db_path: str | Path = "bot.db",
        *,
        guild_config_cache_ttl: float = DEFAULT_GUILD_CONFIG_CACHE_TTL,
        guild_config_cache_maxsize: int = DEFAULT_GUILD_CONFIG_CACHE_MAXSIZE,
    ) -> None:
        self.db_path = Path(db_path)
        self.conn: aiosqlite.Connection | None = None
        self._guild_config_cache_ttl = max(0.0, float(guild_config_cache_ttl))
        self._guild_config_cache_maxsize = max(0, int(guild_config_cache_maxsize))
        self._guild_config_cache: OrderedDict[int, tuple[float, aiosqlite.Row | None]] = (
            OrderedDict()
        )
        self._guild_config_versions: dict[int, int] = {}
        self._guild_config_global_version: int = 0

    def invalidate_guild_config_cache(self, guild_id: int | None = None) -> None:
        """Invalida o cache de guild_config para um servidor ou para todos, incrementando a geração."""
        if guild_id is None:
            self._guild_config_global_version += 1
            self._guild_config_versions.clear()
            self._guild_config_cache.clear()
            return

        gid = int(guild_id)
        self._guild_config_versions[gid] = self._guild_config_versions.get(gid, 0) + 1
        self._guild_config_cache.pop(gid, None)

    @staticmethod
    def parse_staff_roles(raw: str | None) -> list[int]:
        """Converte a coluna JSON staff_role_ids em uma lista de IDs inteiros."""
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(data, list):
            return []
        result: list[int] = []
        for item in data:
            try:
                role_id = int(item)
            except (TypeError, ValueError):
                continue
            if role_id not in result:
                result.append(role_id)
        return result

    @staticmethod
    def parse_rank_roles(raw: str | None) -> dict[str, int]:
        """Converte a coluna JSON rank_role_ids em um dicionário {chave_patente: role_id}."""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        result: dict[str, int] = {}
        for key, value in data.items():
            if not isinstance(key, str):
                continue
            try:
                role_id = int(value)
            except (TypeError, ValueError):
                continue
            result[key.strip().lower()] = role_id
        return result

    def _next_pre_migration_backup_path(self) -> Path:
        """Gera um caminho único para backup pré-migração sem sobrescrever arquivos existentes."""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        stem = self.db_path.stem
        suffix = self.db_path.suffix or ".db"
        parent = self.db_path.parent
        candidate = parent / f"{stem}.pre-migration-{timestamp}{suffix}"
        counter = 1
        while candidate.exists():
            candidate = parent / f"{stem}.pre-migration-{timestamp}-{counter}{suffix}"
            counter += 1
        return candidate

    async def _collect_db_snapshot_stats(
        self, conn: aiosqlite.Connection
    ) -> tuple[set[str], list[str], dict[str, int]]:
        """Coleta tabelas existentes, colunas de guild_config e contagem de linhas por tabela."""
        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ) as cursor:
            tables = {str(row[0]) for row in await cursor.fetchall()}

        guild_config_cols: list[str] = []
        if "guild_config" in tables:
            async with conn.execute("PRAGMA table_info(guild_config)") as cursor:
                guild_config_cols = [str(row[1]) for row in await cursor.fetchall()]

        row_counts: dict[str, int] = {}
        for table in sorted(tables):
            escaped = table.replace('"', '""')
            async with conn.execute(f'SELECT COUNT(*) FROM "{escaped}"') as cursor:
                count_row = await cursor.fetchone()
                row_counts[table] = int(count_row[0]) if count_row else 0

        return tables, guild_config_cols, row_counts

    async def create_verified_backup(
        self,
        dest_path: str | Path,
        *,
        verify_exact_counts: bool = False,
    ) -> Path:
        """Cria e valida um snapshot consistente do banco usando a SQLite Online Backup API."""
        if self.conn is None:
            raise RuntimeError("Conexão com o banco de dados não inicializada.")

        target_path = Path(dest_path)
        if target_path.exists():
            raise FileExistsError(f"Arquivo de backup já existe: {target_path.name}")

        await self.conn.commit()
        orig_tables, orig_gc_cols, orig_counts = await self._collect_db_snapshot_stats(
            self.conn
        )

        created_file = False
        backup_conn: aiosqlite.Connection | None = None
        try:
            backup_conn = await aiosqlite.connect(target_path)
            created_file = True
            await self.conn.backup(backup_conn)

            async with backup_conn.execute("PRAGMA integrity_check") as cursor:
                integrity_rows = await cursor.fetchall()
            if len(integrity_rows) != 1 or str(integrity_rows[0][0]).lower() != "ok":
                raise RuntimeError("Backup falhou no PRAGMA integrity_check.")

            bk_tables, bk_gc_cols, bk_counts = await self._collect_db_snapshot_stats(
                backup_conn
            )
            if not orig_tables.issubset(bk_tables):
                raise RuntimeError("Backup não contém todas as tabelas esperadas.")
            if bk_gc_cols != orig_gc_cols:
                raise RuntimeError("Backup não preserva o schema esperado de guild_config.")
            for table in orig_tables:
                if bk_counts.get(table, -1) < 0:
                    raise RuntimeError(f"Backup falhou ao ler a tabela '{table}'.")
                if verify_exact_counts and bk_counts.get(table) != orig_counts.get(table):
                    raise RuntimeError(
                        f"Backup diverge na contagem da tabela '{table}'."
                    )

            await backup_conn.close()
            backup_conn = None
            return target_path
        except Exception:
            if backup_conn is not None:
                await backup_conn.close()
            if created_file and target_path.exists():
                try:
                    target_path.unlink()
                except OSError:
                    pass
            raise

    async def _create_and_verify_pre_migration_backup(self) -> Path | None:
        """Cria e valida um backup online SQLite antes de uma migração destrutiva."""
        assert self.conn is not None
        if str(self.db_path) == ":memory:" or not self.db_path.exists():
            return None

        backup_path = self._next_pre_migration_backup_path()
        return await self.create_verified_backup(
            backup_path, verify_exact_counts=True
        )

    @staticmethod
    def _build_staff_roles_migration_expr(existing_columns: set[str]) -> str:
        """Monta expressão SQL preservando staff_role_ids preenchido ou convertendo cargo único."""
        legacy_staff_cols = [
            col for col in ("cargo_staff", "staff_role_id") if col in existing_columns
        ]
        if len(legacy_staff_cols) == 2:
            legacy_val = "COALESCE(cargo_staff, staff_role_id)"
        elif len(legacy_staff_cols) == 1:
            legacy_val = legacy_staff_cols[0]
        else:
            legacy_val = None

        if legacy_val is not None:
            legacy_json = (
                f"CASE WHEN {legacy_val} IS NOT NULL "
                f"THEN '[' || {legacy_val} || ']' ELSE '[]' END"
            )
        else:
            legacy_json = "'[]'"

        if "staff_role_ids" in existing_columns:
            return (
                "CASE WHEN staff_role_ids IS NOT NULL "
                "AND TRIM(staff_role_ids) NOT IN ('', '[]') "
                f"THEN staff_role_ids ELSE {legacy_json} END"
            )
        return legacy_json

    @classmethod
    def _build_guild_config_migration_select(
        cls, existing_columns: set[str]
    ) -> tuple[list[str], list[str]]:
        """Retorna (insert_cols, select_exprs) mapeando todos os 16 campos de guild_config."""
        insert_cols: list[str] = []
        select_exprs: list[str] = []

        for col_name, _ in GUILD_CONFIG_COLUMNS:
            insert_cols.append(col_name)
            if col_name == "guild_id":
                select_exprs.append("guild_id")
            elif col_name in _LEGACY_CHANNEL_MAP:
                old_col = _LEGACY_CHANNEL_MAP[col_name]
                has_new = col_name in existing_columns
                has_old = old_col in existing_columns
                if has_new and has_old:
                    select_exprs.append(f"COALESCE({col_name}, {old_col})")
                elif has_new:
                    select_exprs.append(col_name)
                elif has_old:
                    select_exprs.append(old_col)
                else:
                    select_exprs.append("NULL")
            elif col_name == "staff_role_ids":
                select_exprs.append(cls._build_staff_roles_migration_expr(existing_columns))
            elif col_name in _TEXT_DEFAULT_COLUMNS:
                default_literal = _TEXT_DEFAULT_COLUMNS[col_name]
                if col_name in existing_columns:
                    select_exprs.append(f"COALESCE({col_name}, {default_literal})")
                else:
                    select_exprs.append(default_literal)
            elif col_name in _INT_DEFAULT_COLUMNS:
                if col_name in existing_columns:
                    select_exprs.append(f"COALESCE({col_name}, 0)")
                else:
                    select_exprs.append("0")
            else:
                select_exprs.append(col_name if col_name in existing_columns else "NULL")

        return insert_cols, select_exprs

    async def _rebuild_guild_config_table(self, existing_columns: set[str]) -> None:
        """Reconstrói guild_config de forma atômica em transação explícita."""
        assert self.conn is not None
        insert_cols, select_exprs = self._build_guild_config_migration_select(
            existing_columns
        )
        create_new_sql = _guild_config_create_sql("guild_config_new")
        insert_sql = (
            f"INSERT INTO guild_config_new ({', '.join(insert_cols)}) "
            f"SELECT {', '.join(select_exprs)} FROM guild_config"
        )

        await self.conn.commit()
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            await self.conn.execute("DROP TABLE IF EXISTS guild_config_new")
            await self.conn.execute(create_new_sql)
            await self.conn.execute(insert_sql)
            await self.conn.execute("DROP TABLE guild_config")
            await self.conn.execute("ALTER TABLE guild_config_new RENAME TO guild_config")
            await self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                await self.conn.rollback()
            raise

    async def init_db(self) -> None:
        """Abre a conexão com o SQLite e cria/migra as tabelas necessárias."""
        self.conn = await aiosqlite.connect(self.db_path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA busy_timeout = 5000")

        guild_config_ddl = _guild_config_create_sql("guild_config", if_not_exists=True)
        await self.conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS warns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                user_id INTEGER,
                moderator_id INTEGER,
                reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            {guild_config_ddl};

            CREATE TABLE IF NOT EXISTS user_xp (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                xp INTEGER NOT NULL DEFAULT 0,
                level INTEGER NOT NULL DEFAULT 0,
                messages INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS user_profiles (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                bio TEXT DEFAULT '',
                accent_color TEXT DEFAULT '',
                banner_url TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS user_badges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                granted_by INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, user_id, name)
            );
            """
        )

        # Migração segura de esquemas antigos (cargo_staff único, colunas em inglês ou obsoletas)
        async with self.conn.execute("PRAGMA table_info(guild_config)") as cursor:
            existing_columns = {str(row["name"]) for row in await cursor.fetchall()}

        if existing_columns & LEGACY_GUILD_CONFIG_COLUMNS:
            await self._create_and_verify_pre_migration_backup()
            await self._rebuild_guild_config_table(existing_columns)
            async with self.conn.execute("PRAGMA table_info(guild_config)") as cursor:
                existing_columns = {str(row["name"]) for row in await cursor.fetchall()}

        for col_name, col_def in GUILD_CONFIG_COLUMNS:
            if col_name == "guild_id":
                continue
            if col_name not in existing_columns:
                await self.conn.execute(
                    f"ALTER TABLE guild_config ADD COLUMN {col_name} {col_def}"
                )

        await self.conn.commit()
        self.invalidate_guild_config_cache()

    async def get_guild_config(self, guild_id: int) -> aiosqlite.Row | None:
        """Retorna a configuração salva do servidor, se existir (com cache LRU+TTL)."""
        assert self.conn is not None
        gid = int(guild_id)
        cache_enabled = (
            self._guild_config_cache_ttl > 0 and self._guild_config_cache_maxsize > 0
        )

        if cache_enabled:
            cached = self._guild_config_cache.get(gid)
            if cached is not None:
                expires_at, cached_row = cached
                if _monotonic() < expires_at:
                    self._guild_config_cache.move_to_end(gid)
                    return cached_row
                self._guild_config_cache.pop(gid, None)

        start_global_ver = self._guild_config_global_version
        start_guild_ver = self._guild_config_versions.get(gid, 0)

        async with self.conn.execute(
            """
            SELECT
                guild_id,
                canal_logs,
                categoria_tickets,
                staff_role_ids,
                canal_entrada,
                canal_saida,
                canal_punicoes,
                canal_armadilha,
                cargo_recrutados,
                cargo_aprendiz,
                cargo_samurai,
                rank_role_ids,
                canal_levelup,
                automod_anti_invite,
                automod_anti_flood,
                warn_escalation_enabled
            FROM guild_config
            WHERE guild_id = ?
            """,
            (gid,),
        ) as cursor:
            row = await cursor.fetchone()

        if (
            cache_enabled
            and self._guild_config_global_version == start_global_ver
            and self._guild_config_versions.get(gid, 0) == start_guild_ver
        ):
            self._guild_config_cache[gid] = (
                _monotonic() + self._guild_config_cache_ttl,
                row,
            )
            self._guild_config_cache.move_to_end(gid)
            while len(self._guild_config_cache) > self._guild_config_cache_maxsize:
                self._guild_config_cache.popitem(last=False)

        return row

    async def upsert_guild_config(
        self,
        guild_id: int,
        *,
        canal_logs: int | None = None,
        categoria_tickets: int | None = None,
        staff_role_ids: list[int] | None = None,
        canal_entrada: int | None = None,
        canal_saida: int | None = None,
        canal_punicoes: int | None = None,
        canal_armadilha: int | None = None,
        canal_levelup: int | None = None,
    ) -> aiosqlite.Row:
        """Salva ou atualiza parcialmente a configuração do servidor."""
        assert self.conn is not None

        serialized_staff: str | None = None
        if staff_role_ids is not None:
            unique_ids = list(dict.fromkeys(int(r) for r in staff_role_ids))
            serialized_staff = json.dumps(unique_ids)

        await self.conn.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                canal_logs,
                categoria_tickets,
                staff_role_ids,
                canal_entrada,
                canal_saida,
                canal_punicoes,
                canal_armadilha,
                canal_levelup
            )
            VALUES (?, ?, ?, COALESCE(?, '[]'), ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                canal_logs = COALESCE(excluded.canal_logs, guild_config.canal_logs),
                categoria_tickets = COALESCE(excluded.categoria_tickets, guild_config.categoria_tickets),
                staff_role_ids = CASE
                    WHEN ? IS NOT NULL THEN ?
                    ELSE COALESCE(guild_config.staff_role_ids, '[]')
                END,
                canal_entrada = COALESCE(excluded.canal_entrada, guild_config.canal_entrada),
                canal_saida = COALESCE(excluded.canal_saida, guild_config.canal_saida),
                canal_punicoes = COALESCE(excluded.canal_punicoes, guild_config.canal_punicoes),
                canal_armadilha = COALESCE(excluded.canal_armadilha, guild_config.canal_armadilha),
                canal_levelup = COALESCE(excluded.canal_levelup, guild_config.canal_levelup)
            """,
            (
                guild_id,
                canal_logs,
                categoria_tickets,
                serialized_staff,
                canal_entrada,
                canal_saida,
                canal_punicoes,
                canal_armadilha,
                canal_levelup,
                serialized_staff,
                serialized_staff,
            ),
        )
        await self.conn.commit()
        self.invalidate_guild_config_cache(guild_id)
        row = await self.get_guild_config(guild_id)
        assert row is not None
        return row

    async def clear_trap_channel(self, guild_id: int) -> None:
        """Remove o canal armadilha configurado para o servidor."""
        assert self.conn is not None
        await self.conn.execute(
            """
            UPDATE guild_config
            SET canal_armadilha = NULL
            WHERE guild_id = ?
            """,
            (guild_id,),
        )
        await self.conn.commit()
        self.invalidate_guild_config_cache(guild_id)

    async def set_division_roles(
        self,
        guild_id: int,
        *,
        cargo_recrutados: int,
        cargo_aprendiz: int,
        cargo_samurai: int | None = None,
    ) -> aiosqlite.Row:
        """Salva os cargos usados no painel de testes de divisão."""
        assert self.conn is not None
        await self.conn.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                cargo_recrutados,
                cargo_aprendiz,
                cargo_samurai
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                cargo_recrutados = excluded.cargo_recrutados,
                cargo_aprendiz = excluded.cargo_aprendiz,
                cargo_samurai = excluded.cargo_samurai
            """,
            (guild_id, cargo_recrutados, cargo_aprendiz, cargo_samurai),
        )
        await self.conn.commit()
        self.invalidate_guild_config_cache(guild_id)
        row = await self.get_guild_config(guild_id)
        assert row is not None
        return row

    async def get_rank_roles(self, guild_id: int) -> dict[str, int]:
        """Retorna o mapa {chave_patente: role_id} configurado para o servidor."""
        config = await self.get_guild_config(guild_id)
        if not config:
            return {}
        return self.parse_rank_roles(config["rank_role_ids"])

    async def upsert_rank_roles(
        self,
        guild_id: int,
        updates: dict[str, int],
    ) -> dict[str, int]:
        """Atualiza parcialmente o mapa de cargos de patentes do servidor."""
        assert self.conn is not None
        current = await self.get_rank_roles(guild_id)
        for key, role_id in updates.items():
            current[key.strip().lower()] = int(role_id)

        serialized = json.dumps(current)
        await self.conn.execute(
            """
            INSERT INTO guild_config (guild_id, rank_role_ids)
            VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                rank_role_ids = excluded.rank_role_ids
            """,
            (guild_id, serialized),
        )
        await self.conn.commit()
        self.invalidate_guild_config_cache(guild_id)
        return current

    async def get_staff_roles(self, guild_id: int) -> list[int]:
        """Retorna a lista de IDs de cargos de staff configurados para o servidor."""
        config = await self.get_guild_config(guild_id)
        if not config:
            return []
        return self.parse_staff_roles(config["staff_role_ids"])

    async def add_staff_role(self, guild_id: int, role_id: int) -> list[int]:
        """Adiciona um cargo à lista de staff do servidor e retorna a lista atualizada."""
        roles = await self.get_staff_roles(guild_id)
        if role_id not in roles:
            roles.append(role_id)
        await self.upsert_guild_config(guild_id, staff_role_ids=roles)
        return roles

    async def remove_staff_role(self, guild_id: int, role_id: int) -> tuple[bool, list[int]]:
        """Remove um cargo da lista de staff e retorna (removido, lista_atualizada)."""
        roles = await self.get_staff_roles(guild_id)
        if role_id not in roles:
            return False, roles
        roles.remove(role_id)
        await self.upsert_guild_config(guild_id, staff_role_ids=roles)
        return True, roles

    async def add_warn(
        self,
        guild_id: int,
        user_id: int,
        moderator_id: int,
        reason: str,
    ) -> tuple[int, int]:
        """Registra uma advertência e retorna (warn_id, total_warns)."""
        assert self.conn is not None
        cursor = await self.conn.execute(
            """
            INSERT INTO warns (guild_id, user_id, moderator_id, reason)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, user_id, moderator_id, reason),
        )
        warn_id = cursor.lastrowid
        await self.conn.commit()

        async with self.conn.execute(
            "SELECT COUNT(*) FROM warns WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ) as count_cursor:
            row = await count_cursor.fetchone()
            total = int(row[0]) if row else 1

        assert warn_id is not None
        return int(warn_id), total

    async def get_warns(self, guild_id: int, user_id: int) -> list[aiosqlite.Row]:
        """Retorna todas as advertências de um usuário no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, moderator_id, reason, created_at
            FROM warns
            WHERE guild_id = ? AND user_id = ?
            ORDER BY id DESC
            """,
            (guild_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()
            return list(rows)

    async def delete_warn(self, guild_id: int, warn_id: int) -> aiosqlite.Row | None:
        """Remove uma advertência específica pelo ID e retorna o registro removido."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, moderator_id, reason, created_at
            FROM warns
            WHERE guild_id = ? AND id = ?
            """,
            (guild_id, warn_id),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            return None

        await self.conn.execute(
            "DELETE FROM warns WHERE guild_id = ? AND id = ?",
            (guild_id, warn_id),
        )
        await self.conn.commit()
        return row

    async def get_user_profile(
        self, guild_id: int, user_id: int
    ) -> aiosqlite.Row | None:
        """Retorna as personalizações de perfil de um membro no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, bio, accent_color, banner_url, updated_at
            FROM user_profiles
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ) as cursor:
            return await cursor.fetchone()

    async def upsert_user_profile(
        self,
        guild_id: int,
        user_id: int,
        *,
        bio: str,
        accent_color: str,
        banner_url: str,
    ) -> aiosqlite.Row:
        """Cria ou atualiza o perfil personalizado de um membro."""
        assert self.conn is not None
        await self.conn.execute(
            """
            INSERT INTO user_profiles (
                guild_id, user_id, bio, accent_color, banner_url, updated_at
            )
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                bio = excluded.bio,
                accent_color = excluded.accent_color,
                banner_url = excluded.banner_url,
                updated_at = CURRENT_TIMESTAMP
            """,
            (guild_id, user_id, bio, accent_color, banner_url),
        )
        await self.conn.commit()
        row = await self.get_user_profile(guild_id, user_id)
        assert row is not None
        return row

    async def get_user_badges(
        self, guild_id: int, user_id: int
    ) -> list[aiosqlite.Row]:
        """Retorna todas as badges/conquistas de um membro no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, name, granted_by, created_at
            FROM user_badges
            WHERE guild_id = ? AND user_id = ?
            ORDER BY id ASC
            """,
            (guild_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()
            return list(rows)

    async def get_user_achievements(
        self, guild_id: int, user_id: int
    ) -> list[dict[str, Any]]:
        """No SQLite local, conquistas da Kurumi não existem; retorna lista vazia."""
        _ = (guild_id, user_id)
        return []

    async def add_user_badge(
        self,
        guild_id: int,
        user_id: int,
        name: str,
        granted_by: int,
    ) -> tuple[bool, int]:
        """Adiciona uma badge ao membro e retorna (criada, total_badges)."""
        assert self.conn is not None
        normalized = " ".join(name.strip().lower().split())
        cursor = await self.conn.execute(
            """
            INSERT OR IGNORE INTO user_badges (guild_id, user_id, name, granted_by)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, user_id, normalized, granted_by),
        )
        created = cursor.rowcount > 0
        await self.conn.commit()

        async with self.conn.execute(
            "SELECT COUNT(*) FROM user_badges WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ) as count_cursor:
            row = await count_cursor.fetchone()
            total = int(row[0]) if row else 0

        return created, total

    async def remove_user_badge(
        self, guild_id: int, user_id: int, name: str
    ) -> bool:
        """Remove uma badge específica de um membro pelo nome (case-insensitive)."""
        assert self.conn is not None
        normalized = " ".join(name.strip().lower().split())
        cursor = await self.conn.execute(
            """
            DELETE FROM user_badges
            WHERE guild_id = ? AND user_id = ? AND name = ?
            """,
            (guild_id, user_id, normalized),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def update_automod_config(
        self,
        guild_id: int,
        *,
        anti_invite: bool | None = None,
        anti_flood: bool | None = None,
        warn_escalation: bool | None = None,
    ) -> aiosqlite.Row:
        """Atualiza as flags de auto-moderação e escalonamento de warns."""
        assert self.conn is not None
        ai_val = int(anti_invite) if anti_invite is not None else None
        af_val = int(anti_flood) if anti_flood is not None else None
        we_val = int(warn_escalation) if warn_escalation is not None else None

        await self.conn.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                automod_anti_invite,
                automod_anti_flood,
                warn_escalation_enabled
            )
            VALUES (?, COALESCE(?, 0), COALESCE(?, 0), COALESCE(?, 0))
            ON CONFLICT(guild_id) DO UPDATE SET
                automod_anti_invite = COALESCE(?, guild_config.automod_anti_invite),
                automod_anti_flood = COALESCE(?, guild_config.automod_anti_flood),
                warn_escalation_enabled = COALESCE(?, guild_config.warn_escalation_enabled)
            """,
            (guild_id, ai_val, af_val, we_val, ai_val, af_val, we_val),
        )
        await self.conn.commit()
        self.invalidate_guild_config_cache(guild_id)
        row = await self.get_guild_config(guild_id)
        assert row is not None
        return row

    async def get_user_xp(self, guild_id: int, user_id: int) -> aiosqlite.Row | None:
        """Retorna os dados de XP/nível de um membro no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, xp, level, messages, updated_at
            FROM user_xp
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ) as cursor:
            return await cursor.fetchone()

    async def upsert_user_xp(
        self,
        guild_id: int,
        user_id: int,
        *,
        xp: int,
        level: int,
        messages_delta: int = 0,
    ) -> aiosqlite.Row:
        """Cria ou atualiza o registro de XP/nível de um membro."""
        assert self.conn is not None
        await self.conn.execute(
            """
            INSERT INTO user_xp (guild_id, user_id, xp, level, messages, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                xp = excluded.xp,
                level = excluded.level,
                messages = user_xp.messages + ?,
                updated_at = CURRENT_TIMESTAMP
            """,
            (guild_id, user_id, xp, level, max(0, messages_delta), max(0, messages_delta)),
        )
        await self.conn.commit()
        row = await self.get_user_xp(guild_id, user_id)
        assert row is not None
        return row

    async def reset_user_xp(self, guild_id: int, user_id: int) -> bool:
        """Remove o registro de XP de um membro no servidor."""
        assert self.conn is not None
        cursor = await self.conn.execute(
            "DELETE FROM user_xp WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_user_rank(self, guild_id: int, user_id: int) -> int | None:
        """Retorna a posição (1-based) do membro no ranking de XP do servidor."""
        assert self.conn is not None
        row = await self.get_user_xp(guild_id, user_id)
        if row is None:
            return None
        async with self.conn.execute(
            """
            SELECT COUNT(*) + 1
            FROM user_xp
            WHERE guild_id = ?
              AND (level > ? OR (level = ? AND xp > ?))
            """,
            (guild_id, row["level"], row["level"], row["xp"]),
        ) as cursor:
            rank_row = await cursor.fetchone()
            return int(rank_row[0]) if rank_row else 1

    async def get_xp_leaderboard(
        self, guild_id: int, limit: int = 10
    ) -> list[aiosqlite.Row]:
        """Retorna o top N membros ordenados por nível e XP no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT user_id, xp, level, messages
            FROM user_xp
            WHERE guild_id = ?
            ORDER BY level DESC, xp DESC, updated_at ASC
            LIMIT ?
            """,
            (guild_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            return list(rows)

    async def close(self) -> None:
        """Fecha a conexão com o banco de dados."""
        self.invalidate_guild_config_cache()
        if self.conn is not None:
            await self.conn.close()
            self.conn = None
