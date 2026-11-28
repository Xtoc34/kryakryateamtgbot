from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg


_pool: asyncpg.Pool | None = None


async def connect(database_url: str) -> None:
    global _pool
    parts = urlsplit(database_url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "channel_binding"]
    normalized_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    _pool = await asyncpg.create_pool(
        dsn=normalized_url,
        min_size=1,
        max_size=5,
        command_timeout=30,
        timeout=30,
        statement_cache_size=0,
    )


async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def _get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Database pool is not initialized")
    return _pool


async def init_db() -> None:
    pool = _get_pool()
    async with pool.acquire() as connection:
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                full_name TEXT NOT NULL DEFAULT '',
                language TEXT CHECK (language IS NULL OR language IN ('uk', 'en')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            ALTER TABLE users ALTER COLUMN language DROP NOT NULL;
            ALTER TABLE users ALTER COLUMN language DROP DEFAULT;

            CREATE TABLE IF NOT EXISTS tickets (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                forum_chat_id BIGINT NOT NULL,
                forum_thread_id BIGINT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                closed_at TIMESTAMPTZ,
                closed_by BIGINT
            );

            CREATE UNIQUE INDEX IF NOT EXISTS uq_tickets_one_open_per_user
                ON tickets(user_id) WHERE status = 'open';

            CREATE TABLE IF NOT EXISTS ticket_messages (
                id BIGSERIAL PRIMARY KEY,
                ticket_id BIGINT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
                direction TEXT NOT NULL CHECK (direction IN ('user', 'manager')),
                forum_chat_id BIGINT NOT NULL,
                group_message_id BIGINT NOT NULL,
                source_chat_id BIGINT,
                source_message_id BIGINT,
                copied_to_user_message_id BIGINT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (forum_chat_id, group_message_id)
            );

            CREATE INDEX IF NOT EXISTS ix_ticket_messages_ticket_id
                ON ticket_messages(ticket_id);

            CREATE TABLE IF NOT EXISTS ratings (
                ticket_id BIGINT PRIMARY KEY REFERENCES tickets(id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                score SMALLINT NOT NULL CHECK (score BETWEEN 1 AND 5),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE INDEX IF NOT EXISTS ix_tickets_user_created
                ON tickets(user_id, created_at DESC);
            """
        )


async def upsert_user(user_id: int, username: str | None, full_name: str, language: str | None = None) -> None:
    if language not in (None, "uk", "en"):
        raise ValueError("Unsupported language")
    await _get_pool().execute(
        """
        INSERT INTO users (user_id, username, full_name, language)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (user_id) DO UPDATE SET
            username = EXCLUDED.username,
            full_name = EXCLUDED.full_name,
            language = CASE WHEN $4 IS NULL THEN users.language ELSE EXCLUDED.language END,
            updated_at = NOW()
        """,
        user_id,
        username,
        full_name,
        language,
    )


async def set_user_lang(user_id: int, username: str | None, full_name: str, language: str) -> None:
    if language not in ("uk", "en"):
        raise ValueError("Unsupported language")
    await upsert_user(user_id, username, full_name, language)


async def get_user_lang(user_id: int) -> str | None:
    value = await _get_pool().fetchval("SELECT language FROM users WHERE user_id = $1", user_id)
    return str(value) if value else None


async def get_active_ticket(user_id: int) -> dict[str, Any] | None:
    row = await _get_pool().fetchrow(
        "SELECT * FROM tickets WHERE user_id = $1 AND status = 'open' ORDER BY created_at DESC LIMIT 1",
        user_id,
    )
    return dict(row) if row else None


async def create_ticket(user_id: int, forum_chat_id: int, forum_thread_id: int) -> dict[str, Any]:
    row = await _get_pool().fetchrow(
        """
        INSERT INTO tickets (user_id, forum_chat_id, forum_thread_id)
        VALUES ($1, $2, $3)
        RETURNING *
        """,
        user_id,
        forum_chat_id,
        forum_thread_id,
    )
    return dict(row)


async def get_ticket_by_thread(forum_chat_id: int, forum_thread_id: int) -> dict[str, Any] | None:
    row = await _get_pool().fetchrow(
        """
        SELECT * FROM tickets
        WHERE forum_chat_id = $1 AND forum_thread_id = $2
        ORDER BY created_at DESC LIMIT 1
        """,
        forum_chat_id,
        forum_thread_id,
    )
    return dict(row) if row else None


async def get_ticket_message(forum_chat_id: int, group_message_id: int) -> dict[str, Any] | None:
    row = await _get_pool().fetchrow(
        """
        SELECT tm.*, t.user_id, t.status AS ticket_status, t.forum_thread_id
        FROM ticket_messages tm
        JOIN tickets t ON t.id = tm.ticket_id
        WHERE tm.forum_chat_id = $1 AND tm.group_message_id = $2
        """,
        forum_chat_id,
        group_message_id,
    )
    return dict(row) if row else None


async def add_ticket_message(
    ticket_id: int,
    direction: str,
    forum_chat_id: int,
    group_message_id: int,
    source_chat_id: int | None = None,
    source_message_id: int | None = None,
    copied_to_user_message_id: int | None = None,
) -> None:
    if direction not in ("user", "manager"):
        raise ValueError("Invalid ticket message direction")
    await _get_pool().execute(
        """
        INSERT INTO ticket_messages (
            ticket_id, direction, forum_chat_id, group_message_id,
            source_chat_id, source_message_id, copied_to_user_message_id
        ) VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (forum_chat_id, group_message_id) DO NOTHING
        """,
        ticket_id,
        direction,
        forum_chat_id,
        group_message_id,
        source_chat_id,
        source_message_id,
        copied_to_user_message_id,
    )


async def close_ticket(ticket_id: int, closed_by: int | None) -> dict[str, Any] | None:
    row = await _get_pool().fetchrow(
        """
        UPDATE tickets
        SET status = 'closed', closed_at = NOW(), closed_by = $2
        WHERE id = $1 AND status = 'open'
        RETURNING *
        """,
        ticket_id,
        closed_by,
    )
    return dict(row) if row else None


async def get_unrated_ticket(user_id: int) -> dict[str, Any] | None:
    row = await _get_pool().fetchrow(
        """
        SELECT t.* FROM tickets t
        LEFT JOIN ratings r ON r.ticket_id = t.id
        WHERE t.user_id = $1 AND t.status = 'closed' AND r.ticket_id IS NULL
        ORDER BY t.closed_at DESC NULLS LAST, t.created_at DESC
        LIMIT 1
        """,
        user_id,
    )
    return dict(row) if row else None


async def save_rating(ticket_id: int, user_id: int, score: int) -> bool:
    if score < 1 or score > 5:
        return False
    row = await _get_pool().fetchrow(
        """
        INSERT INTO ratings (ticket_id, user_id, score)
        SELECT t.id, t.user_id, $3
        FROM tickets t
        WHERE t.id = $1 AND t.user_id = $2 AND t.status = 'closed'
        ON CONFLICT (ticket_id) DO NOTHING
        RETURNING ticket_id
        """,
        ticket_id,
        user_id,
        score,
    )
    return row is not None