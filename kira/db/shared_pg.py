from __future__ import annotations

from collections import OrderedDict
import json
from time import monotonic as _monotonic
import uuid
from datetime import datetime, timezone
from typing import Any

import asyncpg

from kira.db.db import (
    DEFAULT_GUILD_CONFIG_CACHE_MAXSIZE,
    DEFAULT_GUILD_CONFIG_CACHE_TTL,
    Database,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _compute_total_xp(level: int, current_xp: int) -> int:
    total = max(0, int(current_xp))
    for lvl in range(max(0, int(level))):
        total += 5 * (lvl * lvl) + 50 * lvl + 100
    return total


class SharedPostgres:
    """Conexão PostgreSQL compartilhada com a Kurumi para todas as tabelas da Kira."""

    dialect = "postgres"
    parse_staff_roles = staticmethod(Database.parse_staff_roles)
    parse_rank_roles = staticmethod(Database.parse_rank_roles)

    def __init__(
        self,
        dsn: str,
        *,
        guild_config_cache_ttl: float = DEFAULT_GUILD_CONFIG_CACHE_TTL,
        guild_config_cache_maxsize: int = DEFAULT_GUILD_CONFIG_CACHE_MAXSIZE,
    ) -> None:
        self.dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._guild_config_cache_ttl = max(0.0, float(guild_config_cache_ttl))
        self._guild_config_cache_maxsize = max(0, int(guild_config_cache_maxsize))
        self._guild_config_cache: OrderedDict[int, tuple[float, dict[str, Any] | None]] = (
            OrderedDict()
        )
        self._guild_config_versions: dict[int, int] = {}
        self._guild_config_global_version: int = 0

    def invalidate_guild_config_cache(self, guild_id: int | None = None) -> None:
        """Invalida o cache de guild_config para um servidor ou para todos."""
        if guild_id is None:
            self._guild_config_global_version += 1
            self._guild_config_versions.clear()
            self._guild_config_cache.clear()
            return

        gid = int(guild_id)
        self._guild_config_versions[gid] = self._guild_config_versions.get(gid, 0) + 1
        self._guild_config_cache.pop(gid, None)

    async def connect(self) -> None:
        if self._pool is not None:
            return
        self._pool = await asyncpg.create_pool(
            dsn=self.dsn,
            min_size=0,
            max_size=5,
            command_timeout=15.0,
            max_inactive_connection_lifetime=240.0,
            statement_cache_size=0,
        )
        await self.ensure_kira_schema()

    async def ensure_kira_schema(self) -> None:
        """Cria as tabelas exclusivas da Kira (guild_config e warns) no PostgreSQL se não existirem."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_config (
                    guild_id BIGINT PRIMARY KEY,
                    canal_logs BIGINT,
                    categoria_tickets BIGINT,
                    staff_role_ids TEXT NOT NULL DEFAULT '[]',
                    canal_entrada BIGINT,
                    canal_saida BIGINT,
                    canal_punicoes BIGINT,
                    canal_armadilha BIGINT,
                    cargo_recrutados BIGINT,
                    cargo_aprendiz BIGINT,
                    cargo_samurai BIGINT,
                    rank_role_ids TEXT NOT NULL DEFAULT '{}',
                    canal_levelup BIGINT,
                    automod_anti_invite INTEGER NOT NULL DEFAULT 0,
                    automod_anti_flood INTEGER NOT NULL DEFAULT 0,
                    warn_escalation_enabled INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS warns (
                    id BIGSERIAL PRIMARY KEY,
                    guild_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    moderator_id BIGINT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_warns_guild_user
                    ON warns (guild_id, user_id, id)
                """
            )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("SharedPostgres pool não inicializado.")
        return self._pool

    @staticmethod
    async def _ensure_user(conn: asyncpg.Connection, user_id: int) -> None:
        uid = int(user_id)
        await conn.execute(
            "INSERT INTO users (user_id) VALUES ($1) ON CONFLICT DO NOTHING",
            uid,
        )
        await conn.execute(
            "INSERT INTO user_progression (user_id) VALUES ($1) ON CONFLICT DO NOTHING",
            uid,
        )

    async def get_user_xp(self, _guild_id: int, user_id: int) -> dict[str, Any] | None:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT user_id, xp, level, messages_count AS messages, updated_at
            FROM user_progression
            WHERE user_id = $1
            """,
            int(user_id),
        )
        return dict(row) if row is not None else None

    async def upsert_user_xp(
        self,
        _guild_id: int,
        user_id: int,
        *,
        xp: int,
        level: int,
        messages_delta: int = 0,
        xp_delta: int = 0,
        reached_levels: list[int] | None = None,
    ) -> dict[str, Any]:
        pool = self._require_pool()
        uid = int(user_id)
        now_iso = _utc_now_iso()

        async with pool.acquire() as conn, conn.transaction():
            await self._ensure_user(conn, uid)
            await conn.execute(
                """
                UPDATE user_progression
                SET xp = $1,
                    level = $2,
                    total_xp = GREATEST(0, total_xp + $3),
                    messages_count = messages_count + $4,
                    updated_at = $5
                WHERE user_id = $6
                """,
                int(xp),
                int(level),
                int(xp_delta),
                max(0, int(messages_delta)),
                now_iso,
                uid,
            )

            if reached_levels:
                for reached in reached_levels:
                    payload = json.dumps(
                        {"user_id": uid, "level": int(reached), "source": "kira_admin"},
                        separators=(",", ":"),
                        sort_keys=True,
                    )
                    await conn.execute(
                        """
                        INSERT INTO domain_events_outbox (
                            event_id, event_type, idempotency_key, payload_json,
                            status, attempts, max_attempts, next_retry_at, created_at
                        )
                        VALUES ($1, $2, $3, $4, 'pending', 0, 5, $5, $5)
                        ON CONFLICT DO NOTHING
                        """,
                        uuid.uuid4().hex,
                        "progression.level_up",
                        f"level_up:{uid}:{int(reached)}",
                        payload,
                        now_iso,
                    )

            row = await conn.fetchrow(
                """
                SELECT user_id, xp, level, messages_count AS messages, updated_at
                FROM user_progression
                WHERE user_id = $1
                """,
                uid,
            )
            assert row is not None
            return dict(row)

    async def reset_user_xp(self, _guild_id: int, user_id: int) -> bool:
        pool = self._require_pool()
        uid = int(user_id)
        now_iso = _utc_now_iso()
        status = await pool.execute(
            """
            UPDATE user_progression
            SET xp = 0, level = 0, total_xp = 0, updated_at = $1
            WHERE user_id = $2 AND (xp > 0 OR level > 0 OR total_xp > 0)
            """,
            now_iso,
            uid,
        )
        return status.endswith("1")

    async def get_user_rank(self, _guild_id: int, user_id: int) -> int | None:
        pool = self._require_pool()
        row = await self.get_user_xp(_guild_id, user_id)
        if row is None or (int(row["level"]) == 0 and int(row["xp"]) == 0):
            return None
        rank = await pool.fetchval(
            """
            SELECT COUNT(*) + 1
            FROM user_progression
            WHERE level > $1 OR (level = $1 AND xp > $2)
            """,
            int(row["level"]),
            int(row["xp"]),
        )
        return int(rank) if rank is not None else 1

    async def get_xp_leaderboard(self, _guild_id: int, limit: int = 10) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT user_id, xp, level, messages_count AS messages
            FROM user_progression
            WHERE level > 0 OR xp > 0 OR total_xp > 0
            ORDER BY level DESC, xp DESC, updated_at ASC
            LIMIT $1
            """,
            max(1, int(limit)),
        )
        return [dict(r) for r in rows]

    async def get_user_profile(self, _guild_id: int, user_id: int) -> dict[str, Any] | None:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT user_id, bio, accent_color, banner_url, updated_at
            FROM users
            WHERE user_id = $1
            """,
            int(user_id),
        )
        return dict(row) if row is not None else None

    async def upsert_user_profile(
        self,
        _guild_id: int,
        user_id: int,
        *,
        bio: str,
        accent_color: str,
        banner_url: str,
    ) -> dict[str, Any]:
        pool = self._require_pool()
        uid = int(user_id)
        now_iso = _utc_now_iso()
        async with pool.acquire() as conn, conn.transaction():
            await self._ensure_user(conn, uid)
            await conn.execute(
                """
                UPDATE users
                SET bio = $1, accent_color = $2, banner_url = $3, updated_at = $4
                WHERE user_id = $5
                """,
                bio,
                accent_color,
                banner_url,
                now_iso,
                uid,
            )
            row = await conn.fetchrow(
                """
                SELECT user_id, bio, accent_color, banner_url, updated_at
                FROM users
                WHERE user_id = $1
                """,
                uid,
            )
            assert row is not None
            return dict(row)

    async def get_user_badges(self, _guild_id: int, user_id: int) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT id, user_id, name, granted_by, created_at
            FROM user_badges
            WHERE user_id = $1
            ORDER BY id ASC
            """,
            int(user_id),
        )
        return [dict(r) for r in rows]

    async def get_user_achievements(
        self, _guild_id: int, user_id: int
    ) -> list[dict[str, Any]]:
        """Retorna as conquistas automáticas da Kurumi desbloqueadas pelo usuário."""
        pool = self._require_pool()
        try:
            rows = await pool.fetch(
                """
                SELECT achievement_id, unlocked_at
                FROM user_achievements
                WHERE user_id = $1
                ORDER BY unlocked_at ASC, achievement_id ASC
                """,
                int(user_id),
            )
        except asyncpg.UndefinedTableError:
            return []
        return [dict(r) for r in rows]

    async def add_user_badge(
        self,
        _guild_id: int,
        user_id: int,
        name: str,
        granted_by: int,
    ) -> tuple[bool, int]:
        pool = self._require_pool()
        uid = int(user_id)
        normalized = " ".join(name.strip().lower().split())
        async with pool.acquire() as conn, conn.transaction():
            await self._ensure_user(conn, uid)
            status = await conn.execute(
                """
                INSERT INTO user_badges (user_id, name, granted_by)
                VALUES ($1, $2, $3)
                ON CONFLICT DO NOTHING
                """,
                uid,
                normalized,
                int(granted_by),
            )
            created = status.endswith("1")
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM user_badges WHERE user_id = $1",
                uid,
            )
            return created, int(total or 0)

    async def remove_user_badge(self, _guild_id: int, user_id: int, name: str) -> bool:
        pool = self._require_pool()
        uid = int(user_id)
        normalized = " ".join(name.strip().lower().split())
        status = await pool.execute(
            "DELETE FROM user_badges WHERE user_id = $1 AND name = $2",
            uid,
            normalized,
        )
        return status.endswith("1")

    # ------------------------------------------------------------------
    # guild_config (PostgreSQL)
    # ------------------------------------------------------------------

    async def get_guild_config(self, guild_id: int) -> dict[str, Any] | None:
        """Retorna a configuração salva do servidor, se existir (com cache LRU+TTL)."""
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

        pool = self._require_pool()
        raw_row = await pool.fetchrow(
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
            WHERE guild_id = $1
            """,
            gid,
        )
        row = dict(raw_row) if raw_row is not None else None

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
    ) -> dict[str, Any]:
        """Salva ou atualiza parcialmente a configuração do servidor."""
        gid = int(guild_id)
        serialized_staff: str | None = None
        if staff_role_ids is not None:
            unique_ids = list(dict.fromkeys(int(r) for r in staff_role_ids))
            serialized_staff = json.dumps(unique_ids)

        pool = self._require_pool()
        await pool.execute(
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
            VALUES ($1, $2, $3, COALESCE($4, '[]'), $5, $6, $7, $8, $9)
            ON CONFLICT (guild_id) DO UPDATE SET
                canal_logs = COALESCE(EXCLUDED.canal_logs, guild_config.canal_logs),
                categoria_tickets = COALESCE(EXCLUDED.categoria_tickets, guild_config.categoria_tickets),
                staff_role_ids = CASE
                    WHEN $4 IS NOT NULL THEN $4
                    ELSE COALESCE(guild_config.staff_role_ids, '[]')
                END,
                canal_entrada = COALESCE(EXCLUDED.canal_entrada, guild_config.canal_entrada),
                canal_saida = COALESCE(EXCLUDED.canal_saida, guild_config.canal_saida),
                canal_punicoes = COALESCE(EXCLUDED.canal_punicoes, guild_config.canal_punicoes),
                canal_armadilha = COALESCE(EXCLUDED.canal_armadilha, guild_config.canal_armadilha),
                canal_levelup = COALESCE(EXCLUDED.canal_levelup, guild_config.canal_levelup)
            """,
            gid,
            canal_logs,
            categoria_tickets,
            serialized_staff,
            canal_entrada,
            canal_saida,
            canal_punicoes,
            canal_armadilha,
            canal_levelup,
        )
        self.invalidate_guild_config_cache(gid)
        row = await self.get_guild_config(gid)
        assert row is not None
        return row

    async def clear_trap_channel(self, guild_id: int) -> None:
        """Remove o canal armadilha configurado para o servidor."""
        gid = int(guild_id)
        pool = self._require_pool()
        await pool.execute(
            "UPDATE guild_config SET canal_armadilha = NULL WHERE guild_id = $1",
            gid,
        )
        self.invalidate_guild_config_cache(gid)

    async def set_division_roles(
        self,
        guild_id: int,
        *,
        cargo_recrutados: int,
        cargo_aprendiz: int,
        cargo_samurai: int | None = None,
    ) -> dict[str, Any]:
        """Salva os cargos usados no painel de testes de divisão."""
        gid = int(guild_id)
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                cargo_recrutados,
                cargo_aprendiz,
                cargo_samurai
            )
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (guild_id) DO UPDATE SET
                cargo_recrutados = EXCLUDED.cargo_recrutados,
                cargo_aprendiz = EXCLUDED.cargo_aprendiz,
                cargo_samurai = EXCLUDED.cargo_samurai
            """,
            gid,
            int(cargo_recrutados),
            int(cargo_aprendiz),
            int(cargo_samurai) if cargo_samurai is not None else None,
        )
        self.invalidate_guild_config_cache(gid)
        row = await self.get_guild_config(gid)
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
        gid = int(guild_id)
        current = await self.get_rank_roles(gid)
        for key, role_id in updates.items():
            current[key.strip().lower()] = int(role_id)

        serialized = json.dumps(current)
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO guild_config (guild_id, rank_role_ids)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET
                rank_role_ids = EXCLUDED.rank_role_ids
            """,
            gid,
            serialized,
        )
        self.invalidate_guild_config_cache(gid)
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

    async def remove_staff_role(
        self, guild_id: int, role_id: int
    ) -> tuple[bool, list[int]]:
        """Remove um cargo da lista de staff e retorna (removido, lista_atualizada)."""
        roles = await self.get_staff_roles(guild_id)
        if role_id not in roles:
            return False, roles
        roles.remove(role_id)
        await self.upsert_guild_config(guild_id, staff_role_ids=roles)
        return True, roles

    async def update_automod_config(
        self,
        guild_id: int,
        *,
        anti_invite: bool | None = None,
        anti_flood: bool | None = None,
        warn_escalation: bool | None = None,
    ) -> dict[str, Any]:
        """Atualiza as flags de auto-moderação e escalonamento de warns."""
        gid = int(guild_id)
        ai_val = int(anti_invite) if anti_invite is not None else None
        af_val = int(anti_flood) if anti_flood is not None else None
        we_val = int(warn_escalation) if warn_escalation is not None else None

        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                automod_anti_invite,
                automod_anti_flood,
                warn_escalation_enabled
            )
            VALUES ($1, COALESCE($2, 0), COALESCE($3, 0), COALESCE($4, 0))
            ON CONFLICT (guild_id) DO UPDATE SET
                automod_anti_invite = COALESCE($2, guild_config.automod_anti_invite),
                automod_anti_flood = COALESCE($3, guild_config.automod_anti_flood),
                warn_escalation_enabled = COALESCE($4, guild_config.warn_escalation_enabled)
            """,
            gid,
            ai_val,
            af_val,
            we_val,
        )
        self.invalidate_guild_config_cache(gid)
        row = await self.get_guild_config(gid)
        assert row is not None
        return row

    # ------------------------------------------------------------------
    # warns (PostgreSQL)
    # ------------------------------------------------------------------

    async def add_warn(
        self,
        guild_id: int,
        user_id: int,
        moderator_id: int,
        reason: str,
    ) -> tuple[int, int]:
        """Registra uma advertência e retorna (warn_id, total_warns)."""
        gid = int(guild_id)
        uid = int(user_id)
        mid = int(moderator_id)
        now_iso = _utc_now_iso()
        pool = self._require_pool()

        async with pool.acquire() as conn, conn.transaction():
            inserted = await conn.fetchrow(
                """
                INSERT INTO warns (guild_id, user_id, moderator_id, reason, created_at)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                gid,
                uid,
                mid,
                reason,
                now_iso,
            )
            count_row = await conn.fetchrow(
                "SELECT COUNT(*) AS cnt FROM warns WHERE guild_id = $1 AND user_id = $2",
                gid,
                uid,
            )

        assert inserted is not None
        warn_id = int(inserted["id"])
        total = int(count_row["cnt"]) if count_row is not None else 1
        return warn_id, total

    async def get_warns(self, guild_id: int, user_id: int) -> list[dict[str, Any]]:
        """Retorna todas as advertências de um usuário no servidor."""
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT id, guild_id, user_id, moderator_id, reason, created_at
            FROM warns
            WHERE guild_id = $1 AND user_id = $2
            ORDER BY id DESC
            """,
            int(guild_id),
            int(user_id),
        )
        return [dict(r) for r in rows]

    async def delete_warn(self, guild_id: int, warn_id: int) -> dict[str, Any] | None:
        """Remove uma advertência específica pelo ID e retorna o registro removido."""
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            DELETE FROM warns
            WHERE guild_id = $1 AND id = $2
            RETURNING id, guild_id, user_id, moderator_id, reason, created_at
            """,
            int(guild_id),
            int(warn_id),
        )
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # Migração inicial idempotente (SQLite -> PostgreSQL)
    # ------------------------------------------------------------------

    async def sync_from_local_sqlite(
        self, local_db: Any
    ) -> tuple[int, int, int, int, int]:
        """Importa de forma idempotente todas as tabelas do bot.db local para o PostgreSQL.

        - Nunca modifica ou apaga o bot.db local.
        - Nunca sobrescreve XP maior, personalizações nem guild_config já existentes no PostgreSQL.
        - Retorna (perfis, xp, badges, guild_configs, warns).
        """
        sqlite_conn = getattr(local_db, "conn", None)
        if sqlite_conn is None:
            return 0, 0, 0, 0, 0

        async with sqlite_conn.execute(
            "SELECT user_id, bio, accent_color, banner_url FROM user_profiles"
        ) as cur:
            profiles = list(await cur.fetchall())

        async with sqlite_conn.execute(
            "SELECT user_id, xp, level, messages FROM user_xp"
        ) as cur:
            xp_rows = list(await cur.fetchall())

        async with sqlite_conn.execute(
            "SELECT user_id, name, granted_by FROM user_badges"
        ) as cur:
            badges = list(await cur.fetchall())

        async with sqlite_conn.execute(
            """
            SELECT
                guild_id, canal_logs, categoria_tickets, staff_role_ids,
                canal_entrada, canal_saida, canal_punicoes, canal_armadilha,
                cargo_recrutados, cargo_aprendiz, cargo_samurai, rank_role_ids,
                canal_levelup, automod_anti_invite, automod_anti_flood,
                warn_escalation_enabled
            FROM guild_config
            """
        ) as cur:
            guild_configs = list(await cur.fetchall())

        async with sqlite_conn.execute(
            "SELECT id, guild_id, user_id, moderator_id, reason, created_at FROM warns ORDER BY id ASC"
        ) as cur:
            warns = list(await cur.fetchall())

        if (
            not profiles
            and not xp_rows
            and not badges
            and not guild_configs
            and not warns
        ):
            return 0, 0, 0, 0, 0

        pool = self._require_pool()
        now_iso = _utc_now_iso()

        async with pool.acquire() as conn, conn.transaction():
            for row in profiles:
                uid = int(row["user_id"])
                bio = str(row["bio"] or "")
                color = str(row["accent_color"] or "")
                banner = str(row["banner_url"] or "")
                await conn.execute(
                    """
                    INSERT INTO users (user_id, bio, accent_color, banner_url, updated_at)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (user_id) DO UPDATE SET
                        bio = CASE WHEN users.bio = '' THEN excluded.bio ELSE users.bio END,
                        accent_color = CASE WHEN users.accent_color = '' THEN excluded.accent_color ELSE users.accent_color END,
                        banner_url = CASE WHEN users.banner_url = '' THEN excluded.banner_url ELSE users.banner_url END,
                        updated_at = $5
                    """,
                    uid,
                    bio,
                    color,
                    banner,
                    now_iso,
                )

            for row in xp_rows:
                uid = int(row["user_id"])
                xp = max(0, int(row["xp"] or 0))
                level = max(0, int(row["level"] or 0))
                messages = max(0, int(row["messages"] or 0))
                total_xp = _compute_total_xp(level, xp)
                await self._ensure_user(conn, uid)
                await conn.execute(
                    """
                    UPDATE user_progression
                    SET level = CASE WHEN $2 > level THEN $2 ELSE level END,
                        xp = CASE
                            WHEN $2 > level THEN $1
                            WHEN $2 = level AND $1 > xp THEN $1
                            ELSE xp
                        END,
                        total_xp = GREATEST(total_xp, $3),
                        messages_count = GREATEST(messages_count, $4),
                        updated_at = $5
                    WHERE user_id = $6
                    """,
                    xp,
                    level,
                    total_xp,
                    messages,
                    now_iso,
                    uid,
                )

            for row in badges:
                uid = int(row["user_id"])
                name = " ".join(str(row["name"] or "").strip().lower().split())
                if not name:
                    continue
                granted_by = int(row["granted_by"] or 0)
                await self._ensure_user(conn, uid)
                await conn.execute(
                    """
                    INSERT INTO user_badges (user_id, name, granted_by)
                    VALUES ($1, $2, $3)
                    ON CONFLICT DO NOTHING
                    """,
                    uid,
                    name,
                    granted_by,
                )

            for row in guild_configs:
                await conn.execute(
                    """
                    INSERT INTO guild_config (
                        guild_id, canal_logs, categoria_tickets, staff_role_ids,
                        canal_entrada, canal_saida, canal_punicoes, canal_armadilha,
                        cargo_recrutados, cargo_aprendiz, cargo_samurai, rank_role_ids,
                        canal_levelup, automod_anti_invite, automod_anti_flood,
                        warn_escalation_enabled
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)
                    ON CONFLICT (guild_id) DO NOTHING
                    """,
                    int(row["guild_id"]),
                    int(row["canal_logs"]) if row["canal_logs"] is not None else None,
                    int(row["categoria_tickets"]) if row["categoria_tickets"] is not None else None,
                    str(row["staff_role_ids"] or "[]"),
                    int(row["canal_entrada"]) if row["canal_entrada"] is not None else None,
                    int(row["canal_saida"]) if row["canal_saida"] is not None else None,
                    int(row["canal_punicoes"]) if row["canal_punicoes"] is not None else None,
                    int(row["canal_armadilha"]) if row["canal_armadilha"] is not None else None,
                    int(row["cargo_recrutados"]) if row["cargo_recrutados"] is not None else None,
                    int(row["cargo_aprendiz"]) if row["cargo_aprendiz"] is not None else None,
                    int(row["cargo_samurai"]) if row["cargo_samurai"] is not None else None,
                    str(row["rank_role_ids"] or "{}"),
                    int(row["canal_levelup"]) if row["canal_levelup"] is not None else None,
                    int(row["automod_anti_invite"] or 0),
                    int(row["automod_anti_flood"] or 0),
                    int(row["warn_escalation_enabled"] or 0),
                )

            for row in warns:
                await conn.execute(
                    """
                    INSERT INTO warns (id, guild_id, user_id, moderator_id, reason, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    int(row["id"]),
                    int(row["guild_id"]),
                    int(row["user_id"]),
                    int(row["moderator_id"]),
                    str(row["reason"] or ""),
                    str(row["created_at"] or now_iso),
                )

            if warns:
                await conn.execute(
                    """
                    SELECT setval(
                        pg_get_serial_sequence('warns', 'id'),
                        COALESCE((SELECT MAX(id) FROM warns), 1),
                        true
                    )
                    """
                )

        if guild_configs:
            self.invalidate_guild_config_cache()

        return len(profiles), len(xp_rows), len(badges), len(guild_configs), len(warns)
