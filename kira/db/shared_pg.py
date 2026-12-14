from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

import asyncpg


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _compute_total_xp(level: int, current_xp: int) -> int:
    total = max(0, int(current_xp))
    for lvl in range(max(0, int(level))):
        total += 5 * (lvl * lvl) + 50 * lvl + 100
    return total


class SharedPostgres:
    """Conexão PostgreSQL opt-in compartilhada com a Kurumi para perfil, XP e badges."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        if self._pool is not None:
            return
        self._pool = await asyncpg.create_pool(
            dsn=self.dsn,
            min_size=1,
            max_size=5,
            command_timeout=15.0,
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

    async def sync_from_local_sqlite(self, local_db: Any) -> tuple[int, int, int]:
        """Importa de forma idempotente perfis, XP e badges do bot.db local para o PostgreSQL.

        - Nunca modifica ou apaga o bot.db local.
        - Nunca sobrescreve XP maior nem personalizações já preenchidas no PostgreSQL.
        """
        sqlite_conn = getattr(local_db, "conn", None)
        if sqlite_conn is None:
            return 0, 0, 0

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

        if not profiles and not xp_rows and not badges:
            return 0, 0, 0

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

        return len(profiles), len(xp_rows), len(badges)
