"""PostgreSQL 异步持久化存储引擎（基于 asyncpg 连接池 + 热内存缓存）。

同时承载两类持久化能力：
1. 会话历史与统一文字/语音状态（chat_owners / conversations / turns / voice_sessions / turn_idempotency / conversation_memory）
2. 对齐火山方舟（Volcengine Ark）Memory Store API 字段与语义的长期记忆库（memory_stores / memories）

启用方式（在 .env 中设置）：
- CHAT_STORE_BACKEND=postgres
- CHAT_POSTGRES_DSN=postgresql://user:pass@127.0.0.1:5432/smart_cs_chat?sslmode=prefer
  （或按分项配置 CHAT_POSTGRES_HOST / PORT / DB / USER / PASSWORD / SCHEMA）
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import re
import secrets
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from config import settings

from .handoff_store import (
    OPEN_TICKET_STATUSES,
    PRIMARY_AGENT_ID,
    VALID_MANUAL_STATUSES,
    VALID_TICKET_STATUSES,
    _default_presence,
    _validate_hhmm,
)
from .memory_store import (
    MAX_BATCH_ITEMS,
    MAX_BATCH_TOTAL_BYTES,
    MAX_MEMORIES_PER_STORE,
    MAX_STORES_PER_OWNER,
    _decode_page_token,
    _encode_page_token,
    _filter_hash,
    _make_created_by,
    _param_error,
    _strip_internal_fields,
    fold_memories_by_depth,
    format_rfc3339_utc,
    new_memory_id,
    new_store_id,
    new_version_id,
    validate_memory_content,
    validate_memory_path,
    validate_metadata,
    validate_path_prefix,
    validate_store_description,
    validate_store_name,
)
from .repository import (
    Accepted,
    Conversation,
    DEFAULT_TITLE,
    StoreError,
    Voice,
    build_fallback_title,
    build_llm_history_from_turns,
    build_preview,
    conversation_snapshot,
    conversation_summary,
    decode_cursor,
    encode_cursor,
    hash_owner_token,
    now_ms,
    sanitize_manual_title,
)

logger = logging.getLogger(__name__)
_SCHEMA_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        return json.loads(raw) if raw.strip() else {}
    return dict(raw)


@dataclass(frozen=True)
class PostgresStoreConfig:
    dsn: str
    schema: str = "public"
    pool_min: int = 2
    pool_max: int = 10
    connect_timeout: float = 5.0
    max_events: int = 256
    max_hot_conversations: int = 128
    max_turns: int = 100
    project_name: str = "default"

    def __post_init__(self) -> None:
        if not self.dsn or not self.dsn.startswith(("postgresql://", "postgres://")):
            raise ValueError("CHAT_POSTGRES_DSN must start with postgresql:// or postgres://")
        if not _SCHEMA_IDENT_RE.match(self.schema):
            raise ValueError(f"Invalid PostgreSQL schema identifier: {self.schema!r}")
        if self.pool_min < 1 or self.pool_max < self.pool_min:
            raise ValueError("Invalid PostgreSQL pool bounds: require 1 <= pool_min <= pool_max")
        if self.connect_timeout <= 0:
            raise ValueError("CHAT_POSTGRES_CONNECT_TIMEOUT must be positive")


def build_postgres_schema_sql(schema: str = "public") -> str:
    """生成与 SQLiteConversationStore + Ark Memory Store 1:1 对应的 PostgreSQL 建表 DDL。"""
    if not _SCHEMA_IDENT_RE.match(schema):
        raise ValueError(f"Invalid PostgreSQL schema identifier: {schema!r}")
    s = schema
    return f"""
CREATE SCHEMA IF NOT EXISTS {s};

CREATE TABLE IF NOT EXISTS {s}.chat_owners (
    owner_id      TEXT PRIMARY KEY,
    token_hash    TEXT NOT NULL UNIQUE,
    user_id       TEXT,
    created_at    BIGINT NOT NULL,
    last_seen_at  BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS {s}.conversations (
    conversation_id      TEXT PRIMARY KEY,
    owner_id             TEXT NOT NULL REFERENCES {s}.chat_owners(owner_id),
    title                TEXT NOT NULL DEFAULT '新对话',
    title_source         TEXT NOT NULL DEFAULT 'default',
    pinned               BOOLEAN NOT NULL DEFAULT FALSE,
    last_message_preview TEXT NOT NULL DEFAULT '',
    turn_count           INTEGER NOT NULL DEFAULT 0,
    has_voice            BOOLEAN NOT NULL DEFAULT FALSE,
    service_mode         TEXT NOT NULL DEFAULT 'ai',
    active_ticket_id     TEXT,
    unread_for_agent     INTEGER NOT NULL DEFAULT 0,
    memory_store_id      TEXT,
    created_at           BIGINT NOT NULL,
    updated_at           BIGINT NOT NULL,
    deleted_at           BIGINT
);

ALTER TABLE {s}.conversations ADD COLUMN IF NOT EXISTS memory_store_id TEXT;
ALTER TABLE {s}.conversations ADD COLUMN IF NOT EXISTS service_mode TEXT NOT NULL DEFAULT 'ai';
ALTER TABLE {s}.conversations ADD COLUMN IF NOT EXISTS active_ticket_id TEXT;
ALTER TABLE {s}.conversations ADD COLUMN IF NOT EXISTS unread_for_agent INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_conv_owner_list
    ON {s}.conversations (owner_id, pinned DESC, updated_at DESC, conversation_id DESC)
    WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS {s}.turns (
    turn_id               TEXT PRIMARY KEY,
    conversation_id       TEXT NOT NULL REFERENCES {s}.conversations(conversation_id),
    turn_order            INTEGER NOT NULL,
    input_type            TEXT NOT NULL,
    user_text             TEXT NOT NULL,
    assistant_text        TEXT NOT NULL DEFAULT '',
    responder_type        TEXT NOT NULL DEFAULT 'ai',
    sender_name           TEXT NOT NULL DEFAULT '',
    attachments_json      JSONB NOT NULL DEFAULT '[]'::jsonb,
    suggested_action_json JSONB,
    status                TEXT NOT NULL,
    error                 TEXT,
    route_tier            TEXT,
    thinking              BOOLEAN NOT NULL DEFAULT FALSE,
    voice_session_id      TEXT,
    created_at            BIGINT NOT NULL,
    updated_at            BIGINT NOT NULL
);

ALTER TABLE {s}.turns ADD COLUMN IF NOT EXISTS responder_type TEXT NOT NULL DEFAULT 'ai';
ALTER TABLE {s}.turns ADD COLUMN IF NOT EXISTS sender_name TEXT NOT NULL DEFAULT '';
ALTER TABLE {s}.turns ADD COLUMN IF NOT EXISTS attachments_json JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE {s}.turns ADD COLUMN IF NOT EXISTS suggested_action_json JSONB;

CREATE INDEX IF NOT EXISTS idx_turns_conv_order
    ON {s}.turns (conversation_id, turn_order ASC);

CREATE TABLE IF NOT EXISTS {s}.voice_sessions (
    voice_session_id    TEXT PRIMARY KEY,
    conversation_id     TEXT NOT NULL REFERENCES {s}.conversations(conversation_id),
    room_id             TEXT NOT NULL,
    task_id             TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    status              TEXT NOT NULL,
    welcome_after_turns INTEGER,
    welcome_text        TEXT NOT NULL DEFAULT '',
    created_at          BIGINT NOT NULL,
    closed_at           BIGINT
);

CREATE INDEX IF NOT EXISTS idx_voice_conv
    ON {s}.voice_sessions (conversation_id, created_at ASC);

CREATE TABLE IF NOT EXISTS {s}.turn_idempotency (
    conversation_id   TEXT NOT NULL REFERENCES {s}.conversations(conversation_id),
    kind              TEXT NOT NULL,
    voice_session_id  TEXT NOT NULL DEFAULT '',
    idempotency_key   TEXT NOT NULL,
    turn_id           TEXT,
    fingerprint       TEXT NOT NULL,
    created_at        BIGINT NOT NULL,
    PRIMARY KEY (conversation_id, kind, voice_session_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS {s}.memory_stores (
    memory_store_id    TEXT PRIMARY KEY,
    owner_id           TEXT NOT NULL REFERENCES {s}.chat_owners(owner_id),
    name               TEXT NOT NULL,
    description        TEXT NOT NULL DEFAULT '',
    metadata_json      JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    project_name       TEXT NOT NULL DEFAULT 'default',
    memory_count       INTEGER NOT NULL DEFAULT 0,
    storage_bytes      BIGINT NOT NULL DEFAULT 0,
    session_count      INTEGER NOT NULL DEFAULT 0,
    mountable          BOOLEAN NOT NULL DEFAULT TRUE,
    usage_ready        BOOLEAN NOT NULL DEFAULT TRUE,
    created_by_type    TEXT NOT NULL DEFAULT 'user_actor',
    created_by_user_id TEXT NOT NULL,
    created_at         BIGINT NOT NULL,
    updated_at         BIGINT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memstores_owner_created
    ON {s}.memory_stores (owner_id, created_at DESC, memory_store_id DESC);

CREATE TABLE IF NOT EXISTS {s}.memories (
    memory_id             TEXT PRIMARY KEY,
    memory_store_id       TEXT NOT NULL REFERENCES {s}.memory_stores(memory_store_id) ON DELETE CASCADE,
    path                  TEXT NOT NULL,
    content               TEXT NOT NULL DEFAULT '',
    content_sha256        TEXT NOT NULL,
    content_size_bytes    INTEGER NOT NULL,
    memory_version_id     TEXT NOT NULL,
    created_by_type       TEXT NOT NULL DEFAULT 'user_actor',
    created_by_user_id    TEXT,
    created_by_session_id TEXT,
    created_at            BIGINT NOT NULL,
    updated_at            BIGINT NOT NULL,
    UNIQUE (memory_store_id, path)
);

CREATE INDEX IF NOT EXISTS idx_memories_store_path
    ON {s}.memories (memory_store_id, path ASC);

CREATE INDEX IF NOT EXISTS idx_memories_store_updated
    ON {s}.memories (memory_store_id, updated_at DESC, memory_id DESC);

CREATE TABLE IF NOT EXISTS {s}.conversation_memory (
    conversation_id          TEXT PRIMARY KEY REFERENCES {s}.conversations(conversation_id) ON DELETE CASCADE,
    memory_store_id          TEXT,
    rolling_summary          TEXT NOT NULL DEFAULT '',
    summary_upto_turn_order  INTEGER NOT NULL DEFAULT 0,
    state_json               JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    updated_at               BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS {s}.handoff_tickets (
    ticket_id            TEXT PRIMARY KEY,
    conversation_id      TEXT NOT NULL REFERENCES {s}.conversations(conversation_id),
    owner_id             TEXT NOT NULL REFERENCES {s}.chat_owners(owner_id),
    status               TEXT NOT NULL,
    trigger_source       TEXT NOT NULL,
    reason               TEXT NOT NULL DEFAULT '',
    summary_snapshot     TEXT NOT NULL DEFAULT '',
    contact_info         TEXT NOT NULL DEFAULT '',
    agent_note           TEXT NOT NULL DEFAULT '',
    notify_count         INTEGER NOT NULL DEFAULT 0,
    last_notified_at     BIGINT,
    created_at           BIGINT NOT NULL,
    accepted_at          BIGINT,
    closed_at            BIGINT,
    updated_at           BIGINT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_handoff_status_time
    ON {s}.handoff_tickets (status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_handoff_conv
    ON {s}.handoff_tickets (conversation_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {s}.agent_presence (
    agent_id             TEXT PRIMARY KEY,
    display_name         TEXT NOT NULL DEFAULT '人工顾问',
    manual_status        TEXT NOT NULL DEFAULT 'auto',
    work_hours_start     TEXT NOT NULL DEFAULT '08:30',
    work_hours_end       TEXT NOT NULL DEFAULT '23:00',
    last_heartbeat_at    BIGINT NOT NULL DEFAULT 0,
    updated_at           BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS {s}.agent_sessions (
    session_id           TEXT PRIMARY KEY,
    token_hash           TEXT NOT NULL UNIQUE,
    device_label         TEXT NOT NULL DEFAULT '',
    expires_at           BIGINT NOT NULL,
    created_at           BIGINT NOT NULL,
    last_used_at         BIGINT NOT NULL
);
""".strip()


class PostgresMemoryStoreRepo:
    """PostgreSQL (asyncpg) 版 Ark-aligned Memory Store 实现。"""

    def __init__(self, parent: PostgresConversationStore, *, schema: str, project_name: str = "default"):
        self._parent = parent
        self._s = schema
        self._project_name = project_name

    def _pool(self):
        return self._parent._require_pool()

    @staticmethod
    def _row_to_store_api(row: Any) -> dict[str, Any]:
        return {
            "id": row["memory_store_id"],
            "type": "memory_store",
            "name": row["name"],
            "description": row["description"],
            "metadata": _parse_json_obj(row["metadata_json"]),
            "memory_count": int(row["memory_count"]),
            "storage_bytes": int(row["storage_bytes"]),
            "session_count": int(row["session_count"]),
            "mountable": bool(row["mountable"]),
            "usage_ready": bool(row["usage_ready"]),
            "project_name": row["project_name"],
            "created_by": _make_created_by(row["created_by_type"], row["created_by_user_id"]),
            "created_at": format_rfc3339_utc(int(row["created_at"])),
            "updated_at": format_rfc3339_utc(int(row["updated_at"])),
        }

    @staticmethod
    def _row_to_memory_api(
        row: Any, *, include_content: bool = False, include_internal: bool = False
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": row["memory_id"],
            "type": "memory",
            "memory_store_id": row["memory_store_id"],
            "path": row["path"],
            "content_sha256": row["content_sha256"],
            "content_size_bytes": int(row["content_size_bytes"]),
            "memory_version_id": row["memory_version_id"],
            "created_by": _make_created_by(
                row["created_by_type"], row["created_by_user_id"], row["created_by_session_id"]
            ),
            "created_at": format_rfc3339_utc(int(row["created_at"])),
            "updated_at": format_rfc3339_utc(int(row["updated_at"])),
        }
        if include_content:
            payload["content"] = row["content"]
        if include_internal:
            payload["_created_at_ms"] = int(row["created_at"])
            payload["_updated_at_ms"] = int(row["updated_at"])
        return payload

    async def _require_store(self, conn: Any, owner_id: str, store_id: str) -> Any:
        row = await conn.fetchrow(
            f"SELECT * FROM {self._s}.memory_stores WHERE memory_store_id = $1 AND owner_id = $2",
            store_id,
            owner_id,
        )
        if row is None:
            raise StoreError(404, "InvalidMemoryStore.NotFound", message="记忆库不存在或无权访问")
        return row

    async def ensure_default_store(self, owner_id: str) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT * FROM {self._s}.memory_stores
                 WHERE owner_id = $1 AND metadata_json->>'default' = 'true'
                 ORDER BY created_at ASC
                 LIMIT 1
                """,
                owner_id,
            )
            if row is not None:
                return self._row_to_store_api(row)
            ts = now_ms()
            sid = new_store_id()
            meta = {"default": "true", "scope": "customer_service"}
            async with conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {self._s}.chat_owners (owner_id, token_hash, user_id, created_at, last_seen_at)
                    VALUES ($1, $2, NULL, $3, $4)
                    ON CONFLICT (owner_id) DO NOTHING
                    """,
                    owner_id,
                    hashlib.sha256(f"direct-owner:{owner_id}".encode()).hexdigest(),
                    ts,
                    ts,
                )
                row = await conn.fetchrow(
                    f"""
                    INSERT INTO {self._s}.memory_stores (
                        memory_store_id, owner_id, name, description, metadata_json,
                        project_name, memory_count, storage_bytes, session_count,
                        mountable, usage_ready, created_by_type, created_by_user_id,
                        created_at, updated_at
                    ) VALUES ($1, $2, $3, $4, $5::jsonb, $6, 0, 0, 0, TRUE, TRUE, 'user_actor', $7, $8, $9)
                    RETURNING *
                    """,
                    sid,
                    owner_id,
                    "客户默认记忆库",
                    "自动挂载的跨会话长期记忆库，存放客户画像、联系偏好与会话摘要。",
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                    self._project_name,
                    owner_id,
                    ts,
                    ts,
                )
            return self._row_to_store_api(row)

    async def adjust_session_count(self, owner_id: str, store_id: str | None, delta: int) -> None:
        if not store_id:
            return
        pool = self._pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""
                UPDATE {self._s}.memory_stores
                   SET session_count = GREATEST(0, session_count + $1)
                 WHERE memory_store_id = $2 AND owner_id = $3
                """,
                delta,
                store_id,
                owner_id,
            )

    async def create_store(
        self,
        owner_id: str,
        *,
        name: str,
        description: str = "",
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        cleaned_name = validate_store_name(name)
        cleaned_desc = validate_store_description(description or "")
        cleaned_meta = validate_metadata(metadata)
        pool = self._pool()
        async with pool.acquire() as conn:
            cnt = int(
                await conn.fetchval(
                    f"SELECT COUNT(*) FROM {self._s}.memory_stores WHERE owner_id = $1", owner_id
                )
            )
            if cnt >= MAX_STORES_PER_OWNER:
                raise StoreError(400, "QuotaExceeded", message=f"单账号最多创建 {MAX_STORES_PER_OWNER} 个记忆库")
            ts = now_ms()
            sid = new_store_id()
            row = await conn.fetchrow(
                f"""
                INSERT INTO {self._s}.memory_stores (
                    memory_store_id, owner_id, name, description, metadata_json,
                    project_name, memory_count, storage_bytes, session_count,
                    mountable, usage_ready, created_by_type, created_by_user_id,
                    created_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5::jsonb, $6, 0, 0, 0, TRUE, TRUE, 'user_actor', $7, $8, $9)
                RETURNING *
                """,
                sid,
                owner_id,
                cleaned_name,
                cleaned_desc,
                json.dumps(cleaned_meta, ensure_ascii=False, separators=(",", ":")),
                self._project_name,
                owner_id,
                ts,
                ts,
            )
            return self._row_to_store_api(row)

    async def get_store(self, owner_id: str, store_id: str) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await self._require_store(conn, owner_id, store_id)
            return self._row_to_store_api(row)

    async def list_stores(
        self,
        owner_id: str,
        *,
        name: str | None = None,
        created_by: list[str] | None = None,
        exclude_dreaming: bool = False,
        limit: int = 20,
        page: str | None = None,
    ) -> dict[str, Any]:
        if limit < 1 or limit > 100:
            raise _param_error("limit 取值范围为 [1, 100]")
        fhash = _filter_hash({
            "name": name or "",
            "created_by": sorted(created_by or []),
            "exclude_dreaming": bool(exclude_dreaming),
            "limit": limit,
        })
        offset = _decode_page_token(page, fhash) if page else 0

        where_parts = ["owner_id = $1"]
        params: list[Any] = [owner_id]
        if created_by:
            params.append(created_by)
            where_parts.append(f"created_by_user_id = ANY(${len(params)}::text[])")
        if name:
            params.append(f"%{_escape_like(name)}%")
            where_parts.append(f"name LIKE ${len(params)} ESCAPE '\\'")

        params.extend([limit + 1, offset])
        sql = f"""
            SELECT * FROM {self._s}.memory_stores
             WHERE {' AND '.join(where_parts)}
             ORDER BY created_at DESC, memory_store_id DESC
             LIMIT ${len(params) - 1} OFFSET ${len(params)}
        """
        pool = self._pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        has_more = len(rows) > limit
        result: dict[str, Any] = {"data": [self._row_to_store_api(r) for r in rows[:limit]]}
        if has_more:
            result["next_page"] = _encode_page_token(offset + limit, fhash)
        return result

    async def update_store(
        self,
        owner_id: str,
        store_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        metadata: dict[str, str] | None = None,
        metadata_provided: bool = False,
    ) -> dict[str, Any]:
        if name is None and description is None and not metadata_provided:
            raise _param_error("至少提供 name、description 或 metadata 之一")
        cleaned_name = validate_store_name(name) if name is not None else None
        cleaned_desc = validate_store_description(description) if description is not None else None
        cleaned_meta = validate_metadata(metadata) if (metadata_provided and metadata is not None) else None

        pool = self._pool()
        async with pool.acquire() as conn:
            row = await self._require_store(conn, owner_id, store_id)
            next_name = cleaned_name if cleaned_name is not None else row["name"]
            next_desc = cleaned_desc if cleaned_desc is not None else row["description"]
            next_meta = (
                json.dumps(cleaned_meta or {}, ensure_ascii=False, separators=(",", ":"))
                if (metadata_provided and metadata is not None)
                else json.dumps(_parse_json_obj(row["metadata_json"]), ensure_ascii=False, separators=(",", ":"))
            )
            ts = now_ms()
            updated = await conn.fetchrow(
                f"""
                UPDATE {self._s}.memory_stores
                   SET name = $1, description = $2, metadata_json = $3::jsonb, updated_at = $4
                 WHERE memory_store_id = $5
                RETURNING *
                """,
                next_name,
                next_desc,
                next_meta,
                ts,
                store_id,
            )
            return self._row_to_store_api(updated)

    async def delete_store(self, owner_id: str, store_id: str) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as conn:
            await self._require_store(conn, owner_id, store_id)
            await conn.execute(
                f"DELETE FROM {self._s}.memory_stores WHERE memory_store_id = $1", store_id
            )
            return {"id": store_id, "type": "memory_store_deleted"}

    async def _upsert_memory_conn(
        self,
        conn: Any,
        store_id: str,
        *,
        path: str,
        content: str,
        actor_type: str,
        user_id: str | None,
        session_id: str | None,
        on_conflict: str,
    ) -> dict[str, Any]:
        cleaned_path = validate_memory_path(path)
        cleaned_content, digest, size = validate_memory_content(content)
        ts = now_ms()

        async with conn.transaction():
            existing = await conn.fetchrow(
                f"SELECT * FROM {self._s}.memories WHERE memory_store_id = $1 AND path = $2",
                store_id,
                cleaned_path,
            )
            if existing is not None:
                if on_conflict == "fail":
                    raise StoreError(409, "ResourceConflict", message=f"目标路径已存在记忆：{cleaned_path}")
                old_size = int(existing["content_size_bytes"])
                ver = new_version_id()
                updated = await conn.fetchrow(
                    f"""
                    UPDATE {self._s}.memories
                       SET content = $1, content_sha256 = $2, content_size_bytes = $3,
                           memory_version_id = $4, updated_at = $5
                     WHERE memory_id = $6
                    RETURNING *
                    """,
                    cleaned_content,
                    digest,
                    size,
                    ver,
                    ts,
                    existing["memory_id"],
                )
                await conn.execute(
                    f"""
                    UPDATE {self._s}.memory_stores
                       SET storage_bytes = GREATEST(0, storage_bytes - $1 + $2), updated_at = $3
                     WHERE memory_store_id = $4
                    """,
                    old_size,
                    size,
                    ts,
                    store_id,
                )
                return self._row_to_memory_api(updated, include_content=False)

            cur_count = int(
                await conn.fetchval(
                    f"SELECT COUNT(*) FROM {self._s}.memories WHERE memory_store_id = $1", store_id
                )
            )
            if cur_count >= MAX_MEMORIES_PER_STORE:
                raise StoreError(400, "QuotaExceeded", message=f"单个记忆库最多保存 {MAX_MEMORIES_PER_STORE} 条记忆")

            mid = new_memory_id()
            ver = new_version_id()
            inserted = await conn.fetchrow(
                f"""
                INSERT INTO {self._s}.memories (
                    memory_id, memory_store_id, path, content, content_sha256,
                    content_size_bytes, memory_version_id, created_by_type,
                    created_by_user_id, created_by_session_id, created_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                RETURNING *
                """,
                mid,
                store_id,
                cleaned_path,
                cleaned_content,
                digest,
                size,
                ver,
                actor_type,
                user_id if actor_type == "user_actor" else None,
                session_id if actor_type == "session_actor" else None,
                ts,
                ts,
            )
            await conn.execute(
                f"""
                UPDATE {self._s}.memory_stores
                   SET memory_count = memory_count + 1,
                       storage_bytes = storage_bytes + $1,
                       updated_at = $2
                 WHERE memory_store_id = $3
                """,
                size,
                ts,
                store_id,
            )
            return self._row_to_memory_api(inserted, include_content=False)

    async def create_memory(
        self,
        owner_id: str,
        store_id: str,
        *,
        path: str,
        content: str,
        actor_type: str = "user_actor",
        session_id: str | None = None,
        on_conflict: str = "fail",
    ) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as conn:
            await self._require_store(conn, owner_id, store_id)
            return await self._upsert_memory_conn(
                conn,
                store_id,
                path=path,
                content=content,
                actor_type=actor_type,
                user_id=owner_id,
                session_id=session_id,
                on_conflict=on_conflict,
            )

    async def batch_create_memories(
        self,
        owner_id: str,
        store_id: str,
        *,
        items: list[dict[str, str]],
        on_conflict: str = "overwrite",
        actor_type: str = "user_actor",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not items or len(items) > MAX_BATCH_ITEMS:
            raise _param_error(f"单批必须包含 1-{MAX_BATCH_ITEMS} 条记忆")
        if on_conflict not in ("overwrite", "fail"):
            raise _param_error("on_conflict 仅支持 overwrite 或 fail")
        seen_paths: set[str] = set()
        total_bytes = 0
        for item in items:
            p = item.get("path", "")
            c = item.get("content", "")
            if p in seen_paths:
                raise _param_error(f"批内路径重复：{p}")
            seen_paths.add(p)
            total_bytes += len(c.encode("utf-8")) if isinstance(c, str) else 0
        if total_bytes > MAX_BATCH_TOTAL_BYTES:
            raise _param_error("批量总内容不得超过 50 MiB")

        pool = self._pool()
        async with pool.acquire() as conn:
            await self._require_store(conn, owner_id, store_id)
            results: list[dict[str, Any]] = []
            for item in items:
                p = item.get("path", "")
                c = item.get("content", "")
                try:
                    mem = await self._upsert_memory_conn(
                        conn,
                        store_id,
                        path=p,
                        content=c,
                        actor_type=actor_type,
                        user_id=owner_id,
                        session_id=session_id,
                        on_conflict=on_conflict,
                    )
                    results.append({"path": p, "memory": mem})
                except StoreError as exc:
                    results.append({
                        "path": p,
                        "error": {
                            "type": exc.detail.get("code", "InvalidParameter"),
                            "message": exc.detail.get("message", exc.detail.get("code", "error")),
                        },
                    })
            return {"results": results}

    async def list_memories(
        self,
        owner_id: str,
        store_id: str,
        *,
        path_prefix: str | None = None,
        depth: int | None = None,
        order_by: str = "path",
        limit: int = 100,
        page: str | None = None,
    ) -> dict[str, Any]:
        normalized_prefix = validate_path_prefix(path_prefix)
        if depth is not None and depth < 1:
            raise _param_error("depth 最小值必须为 1")
        if order_by not in ("path", "updated_at", "created_at"):
            raise _param_error("order_by 仅支持 path、updated_at、created_at")
        if limit < 1 or limit > 2000:
            raise _param_error("limit 取值范围为 [1, 2000]")

        fhash = _filter_hash({
            "path_prefix": normalized_prefix,
            "depth": depth,
            "order_by": order_by,
            "limit": limit,
        })
        offset = _decode_page_token(page, fhash) if page else 0

        pool = self._pool()
        async with pool.acquire() as conn:
            await self._require_store(conn, owner_id, store_id)
            rows = await conn.fetch(
                f"SELECT * FROM {self._s}.memories WHERE memory_store_id = $1 ORDER BY path ASC",
                store_id,
            )

        raw = [self._row_to_memory_api(r, include_content=False, include_internal=True) for r in rows]
        folded = fold_memories_by_depth(
            raw, path_prefix=normalized_prefix, depth=depth, order_by=order_by
        )
        chunk = [_strip_internal_fields(item) for item in folded[offset : offset + limit]]
        has_more = offset + limit < len(folded)
        resp: dict[str, Any] = {"data": chunk, "prefixes": []}
        if has_more:
            resp["next_page"] = _encode_page_token(offset + limit, fhash)
        return resp

    async def get_memory(self, owner_id: str, store_id: str, memory_id: str) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as conn:
            await self._require_store(conn, owner_id, store_id)
            row = await conn.fetchrow(
                f"SELECT * FROM {self._s}.memories WHERE memory_store_id = $1 AND memory_id = $2",
                store_id,
                memory_id,
            )
            if row is None:
                raise StoreError(404, "ResourceNotFound", message="记忆不存在")
            return self._row_to_memory_api(row, include_content=True)

    async def get_memory_by_path(self, owner_id: str, store_id: str, path: str) -> dict[str, Any] | None:
        pool = self._pool()
        async with pool.acquire() as conn:
            await self._require_store(conn, owner_id, store_id)
            row = await conn.fetchrow(
                f"SELECT * FROM {self._s}.memories WHERE memory_store_id = $1 AND path = $2",
                store_id,
                path,
            )
            if row is None:
                return None
            return self._row_to_memory_api(row, include_content=True)

    async def read_all_with_content(
        self, owner_id: str, store_id: str, *, path_prefix: str | None = None
    ) -> list[dict[str, Any]]:
        normalized_prefix = validate_path_prefix(path_prefix)
        pool = self._pool()
        async with pool.acquire() as conn:
            exists = await conn.fetchval(
                f"SELECT 1 FROM {self._s}.memory_stores WHERE memory_store_id = $1 AND owner_id = $2",
                store_id,
                owner_id,
            )
            if not exists:
                return []
            rows = await conn.fetch(
                f"SELECT * FROM {self._s}.memories WHERE memory_store_id = $1 ORDER BY path ASC",
                store_id,
            )
        return [
            self._row_to_memory_api(r, include_content=True)
            for r in rows
            if not normalized_prefix or normalized_prefix == "/" or r["path"].startswith(normalized_prefix)
        ]

    async def update_memory(
        self,
        owner_id: str,
        store_id: str,
        memory_id: str,
        *,
        path: str | None = None,
        content: str | None = None,
    ) -> dict[str, Any]:
        if path is None and content is None:
            raise _param_error("content 与 path 至少提供一个")
        cleaned_path = validate_memory_path(path) if path is not None else None
        validated_content = validate_memory_content(content) if content is not None else None

        pool = self._pool()
        async with pool.acquire() as conn:
            await self._require_store(conn, owner_id, store_id)
            async with conn.transaction():
                row = await conn.fetchrow(
                    f"SELECT * FROM {self._s}.memories WHERE memory_store_id = $1 AND memory_id = $2",
                    store_id,
                    memory_id,
                )
                if row is None:
                    raise StoreError(404, "ResourceNotFound", message="记忆不存在")
                if cleaned_path == row["path"] and validated_content is None:
                    return self._row_to_memory_api(row, include_content=False)

                next_path = cleaned_path if cleaned_path is not None else row["path"]
                path_changed = next_path != row["path"]
                if path_changed:
                    conflict = await conn.fetchval(
                        f"SELECT 1 FROM {self._s}.memories WHERE memory_store_id = $1 AND path = $2",
                        store_id,
                        next_path,
                    )
                    if conflict:
                        raise StoreError(409, "ResourceConflict", message=f"目标路径已存在：{next_path}")

                next_id = new_memory_id() if path_changed else memory_id
                next_content = validated_content[0] if validated_content is not None else row["content"]
                next_sha = validated_content[1] if validated_content is not None else row["content_sha256"]
                next_size = validated_content[2] if validated_content is not None else int(row["content_size_bytes"])
                old_size = int(row["content_size_bytes"])
                next_ver = new_version_id()
                ts = now_ms()

                if path_changed:
                    await conn.execute(f"DELETE FROM {self._s}.memories WHERE memory_id = $1", memory_id)
                    updated = await conn.fetchrow(
                        f"""
                        INSERT INTO {self._s}.memories (
                            memory_id, memory_store_id, path, content, content_sha256,
                            content_size_bytes, memory_version_id, created_by_type,
                            created_by_user_id, created_by_session_id, created_at, updated_at
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                        RETURNING *
                        """,
                        next_id,
                        store_id,
                        next_path,
                        next_content,
                        next_sha,
                        next_size,
                        next_ver,
                        row["created_by_type"],
                        row["created_by_user_id"],
                        row["created_by_session_id"],
                        int(row["created_at"]),
                        ts,
                    )
                else:
                    updated = await conn.fetchrow(
                        f"""
                        UPDATE {self._s}.memories
                           SET content = $1, content_sha256 = $2, content_size_bytes = $3,
                               memory_version_id = $4, updated_at = $5
                         WHERE memory_id = $6
                        RETURNING *
                        """,
                        next_content,
                        next_sha,
                        next_size,
                        next_ver,
                        ts,
                        memory_id,
                    )
                await conn.execute(
                    f"""
                    UPDATE {self._s}.memory_stores
                       SET storage_bytes = GREATEST(0, storage_bytes - $1 + $2), updated_at = $3
                     WHERE memory_store_id = $4
                    """,
                    old_size,
                    next_size,
                    ts,
                    store_id,
                )
                return self._row_to_memory_api(updated, include_content=False)

    async def delete_memory(self, owner_id: str, store_id: str, memory_id: str) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as conn:
            await self._require_store(conn, owner_id, store_id)
            async with conn.transaction():
                row = await conn.fetchrow(
                    f"SELECT content_size_bytes FROM {self._s}.memories WHERE memory_store_id = $1 AND memory_id = $2",
                    store_id,
                    memory_id,
                )
                if row is None:
                    raise StoreError(404, "ResourceNotFound", message="记忆不存在")
                size = int(row["content_size_bytes"])
                ts = now_ms()
                await conn.execute(f"DELETE FROM {self._s}.memories WHERE memory_id = $1", memory_id)
                await conn.execute(
                    f"""
                    UPDATE {self._s}.memory_stores
                       SET memory_count = GREATEST(0, memory_count - 1),
                           storage_bytes = GREATEST(0, storage_bytes - $1),
                           updated_at = $2
                     WHERE memory_store_id = $3
                    """,
                    size,
                    ts,
                    store_id,
                )
            return {"id": memory_id, "type": "memory_deleted"}


class PostgresHandoffRepo:
    """PostgreSQL (asyncpg) 版单人人工客服工单、坐席状态与登录会话持久化仓库。"""

    def __init__(self, parent: PostgresConversationStore, *, schema: str):
        self._parent = parent
        self._s = schema

    def _pool(self):
        return self._parent._require_pool()

    @staticmethod
    def _row_to_ticket(row: Any) -> dict[str, Any]:
        return {
            "ticket_id": row["ticket_id"],
            "conversation_id": row["conversation_id"],
            "owner_id": row["owner_id"],
            "status": row["status"],
            "trigger_source": row["trigger_source"],
            "reason": row["reason"],
            "summary_snapshot": row["summary_snapshot"],
            "contact_info": row["contact_info"],
            "agent_note": row["agent_note"],
            "notify_count": int(row["notify_count"]),
            "last_notified_at": int(row["last_notified_at"]) if row["last_notified_at"] is not None else None,
            "created_at": int(row["created_at"]),
            "accepted_at": int(row["accepted_at"]) if row["accepted_at"] is not None else None,
            "closed_at": int(row["closed_at"]) if row["closed_at"] is not None else None,
            "updated_at": int(row["updated_at"]),
        }

    async def ensure_default_presence(self) -> None:
        d = _default_presence()
        pool = self._pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""
                INSERT INTO {self._s}.agent_presence (
                    agent_id, display_name, manual_status,
                    work_hours_start, work_hours_end, last_heartbeat_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (agent_id) DO NOTHING
                """,
                d["agent_id"],
                d["display_name"],
                d["manual_status"],
                d["work_hours_start"],
                d["work_hours_end"],
                d["last_heartbeat_at"],
                d["updated_at"],
            )

    async def get_presence(self) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {self._s}.agent_presence WHERE agent_id = $1",
                PRIMARY_AGENT_ID,
            )
        if row is None:
            await self.ensure_default_presence()
            return _default_presence()
        return {
            "agent_id": row["agent_id"],
            "display_name": row["display_name"],
            "manual_status": row["manual_status"],
            "work_hours_start": row["work_hours_start"],
            "work_hours_end": row["work_hours_end"],
            "last_heartbeat_at": int(row["last_heartbeat_at"]),
            "updated_at": int(row["updated_at"]),
        }

    async def update_presence(
        self,
        *,
        manual_status: str | None = None,
        work_hours_start: str | None = None,
        work_hours_end: str | None = None,
        display_name: str | None = None,
    ) -> dict[str, Any]:
        current = await self.get_presence()
        next_status = current["manual_status"]
        next_start = current["work_hours_start"]
        next_end = current["work_hours_end"]
        next_name = current["display_name"]
        if manual_status is not None:
            if manual_status not in VALID_MANUAL_STATUSES:
                raise StoreError(422, "invalid_manual_status")
            next_status = manual_status
        if work_hours_start is not None:
            next_start = _validate_hhmm(work_hours_start, "work_hours_start")
        if work_hours_end is not None:
            next_end = _validate_hhmm(work_hours_end, "work_hours_end")
        if display_name is not None:
            cleaned = display_name.strip()
            if not cleaned or len(cleaned) > 24:
                raise StoreError(422, "invalid_display_name")
            next_name = cleaned
        ts = now_ms()
        pool = self._pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""
                UPDATE {self._s}.agent_presence
                   SET display_name = $1, manual_status = $2,
                       work_hours_start = $3, work_hours_end = $4, updated_at = $5
                 WHERE agent_id = $6
                """,
                next_name,
                next_status,
                next_start,
                next_end,
                ts,
                PRIMARY_AGENT_ID,
            )
        return await self.get_presence()

    async def touch_heartbeat(self) -> int:
        ts = now_ms()
        pool = self._pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {self._s}.agent_presence SET last_heartbeat_at = $1 WHERE agent_id = $2",
                ts,
                PRIMARY_AGENT_ID,
            )
        return ts

    async def create_agent_session(
        self, token_hash: str, *, device_label: str = "", expires_at: int
    ) -> dict[str, Any]:
        ts = now_ms()
        sid = uuid4().hex
        label = (device_label or "")[:80]
        pool = self._pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""
                INSERT INTO {self._s}.agent_sessions (
                    session_id, token_hash, device_label, expires_at, created_at, last_used_at
                ) VALUES ($1, $2, $3, $4, $5, $6)
                """,
                sid,
                token_hash,
                label,
                int(expires_at),
                ts,
                ts,
            )
        return {
            "session_id": sid,
            "token_hash": token_hash,
            "device_label": label,
            "expires_at": int(expires_at),
            "created_at": ts,
            "last_used_at": ts,
        }

    async def verify_agent_session(self, token_hash: str) -> dict[str, Any] | None:
        ts = now_ms()
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {self._s}.agent_sessions WHERE token_hash = $1",
                token_hash,
            )
            if row is None:
                return None
            if int(row["expires_at"]) <= ts:
                await conn.execute(
                    f"DELETE FROM {self._s}.agent_sessions WHERE session_id = $1",
                    row["session_id"],
                )
                return None
            await conn.execute(
                f"UPDATE {self._s}.agent_sessions SET last_used_at = $1 WHERE session_id = $2",
                ts,
                row["session_id"],
            )
            return {
                "session_id": row["session_id"],
                "token_hash": row["token_hash"],
                "device_label": row["device_label"],
                "expires_at": int(row["expires_at"]),
                "created_at": int(row["created_at"]),
                "last_used_at": ts,
            }

    async def revoke_agent_session(self, token_hash: str) -> bool:
        pool = self._pool()
        async with pool.acquire() as conn:
            tag = await conn.execute(
                f"DELETE FROM {self._s}.agent_sessions WHERE token_hash = $1",
                token_hash,
            )
            return not tag.endswith("0")

    async def cleanup_expired_sessions(self) -> int:
        ts = now_ms()
        pool = self._pool()
        async with pool.acquire() as conn:
            tag = await conn.execute(
                f"DELETE FROM {self._s}.agent_sessions WHERE expires_at <= $1",
                ts,
            )
        try:
            return int(tag.split()[-1])
        except Exception:
            return 0

    async def create_ticket(
        self,
        *,
        conversation_id: str,
        owner_id: str,
        status: str,
        trigger_source: str,
        reason: str = "",
        summary_snapshot: str = "",
        contact_info: str = "",
    ) -> dict[str, Any]:
        if status not in VALID_TICKET_STATUSES:
            raise StoreError(422, "invalid_ticket_status")
        tid = uuid4().hex
        ts = now_ms()
        accepted_at = ts if status == "active" else None
        closed_at = ts if status in {"resolved", "cancelled"} else None
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                INSERT INTO {self._s}.handoff_tickets (
                    ticket_id, conversation_id, owner_id, status, trigger_source,
                    reason, summary_snapshot, contact_info, agent_note,
                    notify_count, last_notified_at, created_at, accepted_at, closed_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, '', 0, NULL, $9, $10, $11, $12)
                RETURNING *
                """,
                tid,
                conversation_id,
                owner_id,
                status,
                trigger_source,
                (reason or "")[:200],
                (summary_snapshot or "")[:1200],
                (contact_info or "")[:120],
                ts,
                accepted_at,
                closed_at,
                ts,
            )
        return self._row_to_ticket(row)

    async def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {self._s}.handoff_tickets WHERE ticket_id = $1",
                ticket_id,
            )
        return self._row_to_ticket(row) if row is not None else None

    async def get_active_ticket_for_conv(self, conversation_id: str) -> dict[str, Any] | None:
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT * FROM {self._s}.handoff_tickets
                 WHERE conversation_id = $1 AND status IN ('pending', 'active')
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                conversation_id,
            )
        return self._row_to_ticket(row) if row is not None else None

    async def get_latest_ticket_for_conv(self, conversation_id: str) -> dict[str, Any] | None:
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT * FROM {self._s}.handoff_tickets
                 WHERE conversation_id = $1
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                conversation_id,
            )
        return self._row_to_ticket(row) if row is not None else None

    async def update_ticket(
        self,
        ticket_id: str,
        *,
        status: str | None = None,
        reason: str | None = None,
        contact_info: str | None = None,
        agent_note: str | None = None,
        notify_count: int | None = None,
        last_notified_at: int | None = None,
        accepted_at: int | None = None,
        closed_at: int | None = None,
        touch: bool = True,
    ) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {self._s}.handoff_tickets WHERE ticket_id = $1",
                ticket_id,
            )
            if row is None:
                raise StoreError(404, "ticket_not_found")
            cur = self._row_to_ticket(row)
            next_status = status if status is not None else cur["status"]
            if next_status not in VALID_TICKET_STATUSES:
                raise StoreError(422, "invalid_ticket_status")
            updated = await conn.fetchrow(
                f"""
                UPDATE {self._s}.handoff_tickets
                   SET status = $1, reason = $2, contact_info = $3, agent_note = $4,
                       notify_count = $5, last_notified_at = $6,
                       accepted_at = $7, closed_at = $8, updated_at = $9
                 WHERE ticket_id = $10
                RETURNING *
                """,
                next_status,
                reason[:200] if reason is not None else cur["reason"],
                contact_info[:120] if contact_info is not None else cur["contact_info"],
                agent_note[:2000] if agent_note is not None else cur["agent_note"],
                int(notify_count) if notify_count is not None else cur["notify_count"],
                int(last_notified_at) if last_notified_at is not None else cur["last_notified_at"],
                int(accepted_at) if accepted_at is not None else cur["accepted_at"],
                int(closed_at) if closed_at is not None else cur["closed_at"],
                now_ms() if touch else cur["updated_at"],
                ticket_id,
            )
        return self._row_to_ticket(updated)

    async def list_tickets(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        max_items = max(1, min(int(limit), 200))
        where = "1 = 1"
        params: list[Any] = []
        if status and status != "all":
            if status == "closed":
                where = "t.status IN ('resolved', 'cancelled')"
            elif status == "open":
                where = "t.status IN ('pending', 'active', 'offline_message')"
            else:
                params.append(status)
                where = f"t.status = ${len(params)}"
        params.append(max_items)
        limit_idx = len(params)
        pool = self._pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT t.*
                  FROM {self._s}.handoff_tickets t
                  JOIN {self._s}.conversations c ON c.conversation_id = t.conversation_id
                 WHERE c.deleted_at IS NULL AND {where}
                 ORDER BY
                    CASE t.status
                        WHEN 'pending' THEN 0
                        WHEN 'active' THEN 1
                        WHEN 'offline_message' THEN 2
                        WHEN 'resolved' THEN 3
                        ELSE 4
                    END ASC,
                    t.updated_at DESC
                 LIMIT ${limit_idx}
                """,
                *params,
            )
        return [self._row_to_ticket(r) for r in rows]

    async def count_tickets_by_status(self) -> dict[str, int]:
        counts = {"pending": 0, "active": 0, "offline_message": 0, "resolved": 0, "cancelled": 0}
        pool = self._pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT t.status, COUNT(*) AS cnt
                  FROM {self._s}.handoff_tickets t
                  JOIN {self._s}.conversations c ON c.conversation_id = t.conversation_id
                 WHERE c.deleted_at IS NULL
                 GROUP BY t.status
                """
            )
        for r in rows:
            if r["status"] in counts:
                counts[r["status"]] = int(r["cnt"])
        return counts

    async def count_recent_tickets_by_owner(self, owner_id: str, *, since_ms: int) -> int:
        pool = self._pool()
        async with pool.acquire() as conn:
            cnt = await conn.fetchval(
                f"SELECT COUNT(*) FROM {self._s}.handoff_tickets WHERE owner_id = $1 AND created_at >= $2",
                owner_id,
                int(since_ms),
            )
        return int(cnt or 0)

    async def list_pending_timeout_candidates(self, *, created_before_ms: int) -> list[dict[str, Any]]:
        pool = self._pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT t.*
                  FROM {self._s}.handoff_tickets t
                  JOIN {self._s}.conversations c ON c.conversation_id = t.conversation_id
                 WHERE c.deleted_at IS NULL
                   AND t.status = 'pending'
                   AND t.created_at <= $1
                   AND t.notify_count < 2
                """,
                int(created_before_ms),
            )
        return [self._row_to_ticket(r) for r in rows]

    async def list_idle_active_candidates(self, *, updated_before_ms: int) -> list[dict[str, Any]]:
        pool = self._pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT t.*
                  FROM {self._s}.handoff_tickets t
                  JOIN {self._s}.conversations c ON c.conversation_id = t.conversation_id
                 WHERE c.deleted_at IS NULL
                   AND t.status = 'active'
                   AND t.updated_at <= $1
                """,
                int(updated_before_ms),
            )
        return [self._row_to_ticket(r) for r in rows]

    async def close_open_tickets_for_conv(self, conversation_id: str, *, status: str = "cancelled") -> int:
        ts = now_ms()
        pool = self._pool()
        async with pool.acquire() as conn:
            tag = await conn.execute(
                f"""
                UPDATE {self._s}.handoff_tickets
                   SET status = $1, closed_at = COALESCE(closed_at, $2), updated_at = $3
                 WHERE conversation_id = $4 AND status IN ('pending', 'active')
                """,
                status,
                ts,
                ts,
                conversation_id,
            )
        try:
            return int(tag.split()[-1])
        except Exception:
            return 0


class PostgresConversationStore:
    """PostgreSQL (asyncpg) 持久化会话与记忆库存储 + 热内存缓存（零延迟 SSE 广播）。"""

    def __init__(self, config: PostgresStoreConfig):
        self.config = config
        self._s = config.schema
        self._pool: Any = None
        self._changed = asyncio.Condition()
        self._sessions: dict[str, Conversation] = {}
        self._voice_to_session: dict[str, str] = {}
        self.memory = PostgresMemoryStoreRepo(
            self, schema=config.schema, project_name=config.project_name
        )
        self.handoff = PostgresHandoffRepo(self, schema=config.schema)

    @classmethod
    def from_settings(cls, **overrides) -> PostgresConversationStore:
        cfg = PostgresStoreConfig(
            dsn=overrides.get("dsn") or settings.build_postgres_dsn(),
            schema=overrides.get("schema", settings.CHAT_POSTGRES_SCHEMA),
            pool_min=int(overrides.get("pool_min", settings.CHAT_POSTGRES_POOL_MIN)),
            pool_max=int(overrides.get("pool_max", settings.CHAT_POSTGRES_POOL_MAX)),
            connect_timeout=float(overrides.get("connect_timeout", settings.CHAT_POSTGRES_CONNECT_TIMEOUT)),
            max_events=int(overrides.get("max_events", 256)),
            max_hot_conversations=int(overrides.get("max_hot_conversations", settings.CHAT_HOT_MAX_CONVERSATIONS)),
            max_turns=int(overrides.get("max_turns", settings.CHAT_MAX_TURNS)),
            project_name=overrides.get("project_name", settings.CHAT_MEMORY_PROJECT_NAME),
        )
        return cls(cfg)

    def schema_sql(self) -> str:
        return build_postgres_schema_sql(self.config.schema)

    def _require_pool(self):
        if self._pool is None:
            raise StoreError(
                503,
                "postgres_not_started",
                message="PostgreSQL 连接池尚未初始化，请确认服务已执行 startup()。",
            )
        return self._pool

    async def startup(self) -> None:
        if self._pool is not None:
            return
        try:
            import asyncpg
        except ImportError as exc:
            raise StoreError(
                503,
                "postgres_driver_missing",
                message="缺少 asyncpg 驱动，请执行 `uv add asyncpg` 后重启服务。",
            ) from exc

        try:
            self._pool = await asyncpg.create_pool(
                dsn=self.config.dsn,
                min_size=self.config.pool_min,
                max_size=self.config.pool_max,
                timeout=self.config.connect_timeout,
            )
            async with self._pool.acquire() as conn:
                await conn.execute(self.schema_sql())
                ts = now_ms()
                async with conn.transaction():
                    await conn.execute(
                        f"""
                        UPDATE {self._s}.turns
                           SET status = 'failed',
                               error = COALESCE(error, 'server_restarted'),
                               updated_at = $1
                         WHERE status = 'generating'
                        """,
                        ts,
                    )
                    await conn.execute(
                        f"""
                        UPDATE {self._s}.voice_sessions
                           SET status = 'closed',
                               closed_at = COALESCE(closed_at, $1)
                         WHERE status != 'closed'
                        """,
                        ts,
                    )
            await self.handoff.ensure_default_presence()
            parsed = urlsplit(self.config.dsn)
            logger.info(
                "PostgreSQL store ready: host=%s port=%s db=%s schema=%s",
                parsed.hostname,
                parsed.port or 5432,
                parsed.path.lstrip("/"),
                self._s,
            )
        except StoreError:
            raise
        except Exception as exc:
            if self._pool is not None:
                await self._pool.close()
                self._pool = None
            raise StoreError(
                503,
                "postgres_connection_failed",
                message=f"连接本地 PostgreSQL 失败：{type(exc).__name__}: {exc}",
            ) from exc

    async def close(self) -> None:
        pool = self._pool
        self._pool = None
        if pool is not None:
            await pool.close()

    def _evict_hot_locked(self) -> None:
        while len(self._sessions) > self.config.max_hot_conversations:
            idle = [
                (cid, s)
                for cid, s in self._sessions.items()
                if not s.active
                and s.service_mode == "ai"
                and all(v.status == "closed" for v in s.voices.values())
            ]
            if not idle:
                return
            evict_cid, evict_session = min(idle, key=lambda pair: pair[1].touched)
            for vid in evict_session.voices:
                self._voice_to_session.pop(vid, None)
            self._sessions.pop(evict_cid, None)

    def _emit(self, session: Conversation, name: str, **data) -> None:
        session.seq += 1
        session.touched = monotonic()
        session.events.append({"event_seq": session.seq, "event": name, **data})
        while len(session.events) > self.config.max_events:
            session.events.popleft()
        self._changed.notify_all()

    async def _hydrate_locked(self, cid: str) -> Conversation | None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            conv_row = await conn.fetchrow(
                f"SELECT * FROM {self._s}.conversations WHERE conversation_id = $1 AND deleted_at IS NULL",
                cid,
            )
            if conv_row is None:
                return None
            turn_rows = await conn.fetch(
                f"SELECT * FROM {self._s}.turns WHERE conversation_id = $1 ORDER BY turn_order ASC",
                cid,
            )
            voice_rows = await conn.fetch(
                f"SELECT * FROM {self._s}.voice_sessions WHERE conversation_id = $1 ORDER BY created_at ASC",
                cid,
            )
            idem_rows = await conn.fetch(
                f"SELECT * FROM {self._s}.turn_idempotency WHERE conversation_id = $1",
                cid,
            )
            mem_row = await conn.fetchrow(
                f"SELECT * FROM {self._s}.conversation_memory WHERE conversation_id = $1",
                cid,
            )

        session = Conversation(
            owner=conv_row["owner_id"],
            title=conv_row["title"],
            title_source=conv_row["title_source"],
            pinned=bool(conv_row["pinned"]),
            last_message_preview=conv_row["last_message_preview"],
            has_voice=bool(conv_row["has_voice"]),
            service_mode=conv_row.get("service_mode") or "ai",
            active_ticket_id=conv_row.get("active_ticket_id"),
            unread_for_agent=int(conv_row.get("unread_for_agent") or 0),
            memory_store_id=(
                (mem_row["memory_store_id"] if mem_row and mem_row["memory_store_id"] else None)
                or conv_row["memory_store_id"]
            ),
            rolling_summary=mem_row["rolling_summary"] if mem_row else "",
            summary_upto_turn_order=int(mem_row["summary_upto_turn_order"]) if mem_row else 0,
            memory_state=_parse_json_obj(mem_row["state_json"]) if mem_row else {},
            created_at=int(conv_row["created_at"]),
            updated_at=int(conv_row["updated_at"]),
            deleted_at=None,
            touched=monotonic(),
        )
        for row in turn_rows:
            turn: dict[str, Any] = {
                "turn_id": row["turn_id"],
                "turn_order": int(row["turn_order"]),
                "input_type": row["input_type"],
                "responder_type": row.get("responder_type") or "ai",
                "sender_name": row.get("sender_name") or "",
                "user_text": row["user_text"],
                "assistant_text": row["assistant_text"],
                "status": row["status"],
                "voice_session_id": row["voice_session_id"],
                "created_at": int(row["created_at"]),
                "updated_at": int(row["updated_at"]),
            }
            if row["error"] is not None:
                turn["error"] = row["error"]
            if row["route_tier"] is not None:
                turn["route_tier"] = row["route_tier"]
            if row["thinking"]:
                turn["thinking"] = True
            raw_att = row.get("attachments_json")
            if raw_att:
                parsed_att = json.loads(raw_att) if isinstance(raw_att, str) else raw_att
                if isinstance(parsed_att, list) and parsed_att:
                    turn["images"] = parsed_att
            raw_act = row.get("suggested_action_json")
            if raw_act:
                parsed_act = json.loads(raw_act) if isinstance(raw_act, str) else raw_act
                if isinstance(parsed_act, dict):
                    turn["suggested_action"] = parsed_act
            session.turns[row["turn_id"]] = turn
            if row["status"] == "generating":
                session.active = row["turn_id"]

        for row in voice_rows:
            voice = Voice(
                id=row["voice_session_id"],
                room_id=row["room_id"],
                task_id=row["task_id"],
                user_id=row["user_id"],
                status=row["status"],
                welcome_after_turns=row["welcome_after_turns"],
                welcome_text=row["welcome_text"],
            )
            session.voices[voice.id] = voice
            self._voice_to_session[voice.id] = cid

        for row in idem_rows:
            voice_id = row["voice_session_id"] or None
            identity = (row["kind"], voice_id, row["idempotency_key"])
            fp_list = json.loads(row["fingerprint"])
            session.keys[identity] = (row["turn_id"], tuple(fp_list))

        self._sessions[cid] = session
        self._evict_hot_locked()
        return session

    async def _session_locked(self, cid: str) -> Conversation:
        session = self._sessions.get(cid)
        if session is not None:
            if session.deleted_at is not None:
                raise StoreError(404, "conversation_not_found")
            session.touched = monotonic()
            return session
        hydrated = await self._hydrate_locked(cid)
        if hydrated is None:
            raise StoreError(404, "conversation_not_found")
        return hydrated

    async def resolve_owner(self, token: str | None, *, create_if_missing: bool = False) -> tuple[str, str]:
        pool = self._require_pool()
        ts = now_ms()
        if not token:
            if not create_if_missing:
                raise StoreError(401, "invalid_token")
            new_token = secrets.token_urlsafe(32)
            owner_id = uuid4().hex
            token_hash = hash_owner_token(new_token)
            async with pool.acquire() as conn:
                await conn.execute(
                    f"""
                    INSERT INTO {self._s}.chat_owners (owner_id, token_hash, user_id, created_at, last_seen_at)
                    VALUES ($1, $2, NULL, $3, $4)
                    """,
                    owner_id,
                    token_hash,
                    ts,
                    ts,
                )
            return owner_id, new_token

        token_hash = hash_owner_token(token)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT owner_id FROM {self._s}.chat_owners WHERE token_hash = $1",
                token_hash,
            )
            if row is None:
                raise StoreError(401, "invalid_token")
            owner_id = row["owner_id"]
            await conn.execute(
                f"UPDATE {self._s}.chat_owners SET last_seen_at = $1 WHERE owner_id = $2",
                ts,
                owner_id,
            )
        return owner_id, token

    async def create(
        self, owner: str, *, title: str | None = None, memory_store_id: str | None = None
    ) -> str:
        if memory_store_id:
            await self.memory.get_store(owner, memory_store_id)
        pool = self._require_pool()
        async with self._changed:
            cid = uuid4().hex
            ts = now_ms()
            if title is not None:
                cleaned_title = sanitize_manual_title(title)
                title_source = "manual"
            else:
                cleaned_title = DEFAULT_TITLE
                title_source = "default"
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {self._s}.chat_owners (owner_id, token_hash, user_id, created_at, last_seen_at)
                    VALUES ($1, $2, NULL, $3, $4)
                    ON CONFLICT (owner_id) DO NOTHING
                    """,
                    owner,
                    hash_owner_token(f"direct-owner:{owner}"),
                    ts,
                    ts,
                )
                await conn.execute(
                    f"""
                    INSERT INTO {self._s}.conversations (
                        conversation_id, owner_id, title, title_source, pinned,
                        last_message_preview, turn_count, has_voice, memory_store_id,
                        created_at, updated_at, deleted_at
                    ) VALUES ($1, $2, $3, $4, FALSE, '', 0, FALSE, $5, $6, $7, NULL)
                    """,
                    cid,
                    owner,
                    cleaned_title,
                    title_source,
                    memory_store_id,
                    ts,
                    ts,
                )
            self._sessions[cid] = Conversation(
                owner=owner,
                title=cleaned_title,
                title_source=title_source,
                memory_store_id=memory_store_id,
                created_at=ts,
                updated_at=ts,
            )
            self._evict_hot_locked()
        if memory_store_id:
            await self.memory.adjust_session_count(owner, memory_store_id, +1)
        return cid

    async def authorize(self, cid: str, owner: str) -> None:
        async with self._changed:
            session = await self._session_locked(cid)
            if not secrets.compare_digest(session.owner, owner):
                raise StoreError(404, "conversation_not_found")
            session.touched = monotonic()

    async def owner_of(self, cid: str) -> str:
        async with self._changed:
            return (await self._session_locked(cid)).owner

    async def list_conversations(
        self, owner: str, *, q: str = "", limit: int = 30, cursor: str | None = None
    ) -> dict:
        pool = self._require_pool()
        limit = max(1, min(int(limit), 100))
        keyword = (q or "").strip()
        cursor_tuple = decode_cursor(cursor) if cursor else None

        where_parts = ["c.owner_id = $1", "c.deleted_at IS NULL"]
        base_params: list[Any] = [owner]

        if keyword:
            pattern = f"%{_escape_like(keyword)}%"
            base_params.append(pattern)
            p = f"${len(base_params)}"
            where_parts.append(
                f"""(
                    c.title ILIKE {p} ESCAPE '\\'
                    OR c.last_message_preview ILIKE {p} ESCAPE '\\'
                    OR EXISTS (
                        SELECT 1 FROM {self._s}.turns t
                        WHERE t.conversation_id = c.conversation_id
                          AND (t.user_text ILIKE {p} ESCAPE '\\' OR t.assistant_text ILIKE {p} ESCAPE '\\')
                    )
                )"""
            )

        base_where = " AND ".join(where_parts)
        page_where = base_where
        page_params = list(base_params)
        if cursor_tuple is not None:
            c_pinned, c_updated_at, c_cid = cursor_tuple
            p_bool = bool(c_pinned)
            i1 = len(page_params) + 1
            i2 = len(page_params) + 2
            i3 = len(page_params) + 3
            page_where += f"""
                AND (
                    (c.pinned::int < ${i1}::int)
                    OR (c.pinned = ${i1} AND c.updated_at < ${i2})
                    OR (c.pinned = ${i1} AND c.updated_at = ${i2} AND c.conversation_id < ${i3})
                )
            """
            page_params.extend([p_bool, c_updated_at, c_cid])

        limit_idx = len(page_params) + 1
        async with self._changed:
            async with pool.acquire() as conn:
                total = int(
                    await conn.fetchval(
                        f"SELECT COUNT(*) FROM {self._s}.conversations c WHERE {base_where}",
                        *base_params,
                    )
                )
                rows = await conn.fetch(
                    f"""
                    SELECT c.conversation_id, c.title, c.title_source, c.pinned,
                           c.last_message_preview, c.turn_count, c.has_voice,
                           c.service_mode, c.active_ticket_id, c.unread_for_agent,
                           c.memory_store_id, c.created_at, c.updated_at
                      FROM {self._s}.conversations c
                     WHERE {page_where}
                     ORDER BY c.pinned DESC, c.updated_at DESC, c.conversation_id DESC
                     LIMIT ${limit_idx}
                    """,
                    *page_params,
                    limit + 1,
                )

            has_more = len(rows) > limit
            items = []
            for row in rows[:limit]:
                cid = row["conversation_id"]
                hot = self._sessions.get(cid)
                items.append(
                    {
                        "conversation_id": cid,
                        "title": row["title"],
                        "title_source": row["title_source"],
                        "pinned": bool(row["pinned"]),
                        "last_message_preview": row["last_message_preview"],
                        "turn_count": int(row["turn_count"]),
                        "has_voice": bool(row["has_voice"]),
                        "is_generating": hot is not None and hot.active is not None,
                        "service_mode": (hot.service_mode if hot is not None else (row["service_mode"] or "ai")),
                        "active_ticket_id": (hot.active_ticket_id if hot is not None else row["active_ticket_id"]),
                        "unread_for_agent": int(hot.unread_for_agent if hot is not None else (row["unread_for_agent"] or 0)),
                        "memory_store_id": row["memory_store_id"],
                        "created_at": int(row["created_at"]),
                        "updated_at": int(row["updated_at"]),
                    }
                )
            next_cursor = (
                encode_cursor(items[-1]["pinned"], items[-1]["updated_at"], items[-1]["conversation_id"])
                if has_more and items
                else None
            )
            return {"items": items, "next_cursor": next_cursor, "total": total}

    async def update_conversation(
        self,
        cid: str,
        *,
        title: str | None = None,
        title_source: str | None = None,
        pinned: bool | None = None,
        only_if_title_source_not: str | None = None,
    ) -> dict:
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            if only_if_title_source_not is not None and s.title_source == only_if_title_source_not:
                return conversation_summary(cid, s)

            new_title = s.title
            new_source = s.title_source
            new_pinned = s.pinned
            changed = False

            if title is not None:
                cleaned = sanitize_manual_title(title)
                target_source = title_source or "manual"
                if cleaned != s.title or target_source != s.title_source:
                    new_title = cleaned
                    new_source = target_source
                    changed = True

            if pinned is not None and bool(pinned) != s.pinned:
                new_pinned = bool(pinned)
                changed = True

            if changed:
                async with pool.acquire() as conn:
                    if only_if_title_source_not is not None:
                        tag = await conn.execute(
                            f"""
                            UPDATE {self._s}.conversations
                               SET title = $1, title_source = $2, pinned = $3
                             WHERE conversation_id = $4 AND deleted_at IS NULL AND title_source != $5
                            """,
                            new_title,
                            new_source,
                            new_pinned,
                            cid,
                            only_if_title_source_not,
                        )
                        if tag.endswith("0"):
                            return conversation_summary(cid, s)
                    else:
                        await conn.execute(
                            f"""
                            UPDATE {self._s}.conversations
                               SET title = $1, title_source = $2, pinned = $3
                             WHERE conversation_id = $4 AND deleted_at IS NULL
                            """,
                            new_title,
                            new_source,
                            new_pinned,
                            cid,
                        )
                s.title = new_title
                s.title_source = new_source
                s.pinned = new_pinned

            summary = conversation_summary(cid, s)
            if changed:
                self._emit(s, "conversation.updated", conversation=deepcopy(summary))
            return summary

    async def delete_conversation(self, cid: str) -> tuple[str | None, list[Voice]]:
        pool = self._require_pool()
        mounted_store_id: str | None = None
        owner_id = ""
        async with self._changed:
            s = await self._session_locked(cid)
            owner_id = s.owner
            mounted_store_id = s.memory_store_id
            ts = now_ms()
            cancelled_turn = s.active
            active_voices: list[Voice] = []
            for vid, voice in s.voices.items():
                if voice.status != "closed":
                    active_voices.append(deepcopy(voice))
                    voice.status = "closed"
                    voice.playback = "idle"
                self._voice_to_session.pop(vid, None)

            async with pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"UPDATE {self._s}.conversations SET deleted_at = $1 WHERE conversation_id = $2 AND deleted_at IS NULL",
                    ts,
                    cid,
                )
                if cancelled_turn:
                    await conn.execute(
                        f"UPDATE {self._s}.turns SET status = 'cancelled', updated_at = $1 WHERE turn_id = $2 AND status = 'generating'",
                        ts,
                        cancelled_turn,
                    )
                if active_voices:
                    await conn.execute(
                        f"""
                        UPDATE {self._s}.voice_sessions
                           SET status = 'closed', closed_at = COALESCE(closed_at, $1)
                         WHERE conversation_id = $2 AND status != 'closed'
                        """,
                        ts,
                        cid,
                    )

            s.deleted_at = ts
            if cancelled_turn and cancelled_turn in s.turns:
                s.turns[cancelled_turn]["status"] = "cancelled"
            s.active = None
            self._sessions.pop(cid, None)
            self._changed.notify_all()
        if mounted_store_id:
            await self.memory.adjust_session_count(owner_id, mounted_store_id, -1)
        await self.handoff.close_open_tickets_for_conv(cid, status="cancelled")
        return cancelled_turn, active_voices

    async def snapshot(self, cid: str) -> dict:
        async with self._changed:
            s = await self._session_locked(cid)
            return conversation_snapshot(cid, s)

    async def turn_status(self, cid: str, tid: str) -> str | None:
        async with self._changed:
            try:
                s = await self._session_locked(cid)
            except StoreError:
                return None
            turn = s.turns.get(tid)
            return turn["status"] if turn else None

    async def is_active(self, cid: str, tid: str) -> bool:
        async with self._changed:
            s = self._sessions.get(cid)
            return s is not None and s.deleted_at is None and s.active == tid

    async def wait_for_turn(self, cid: str, tid: str, timeout: float) -> dict:
        async with self._changed:
            turn = (await self._session_locked(cid)).turns.get(tid)
            if turn is None:
                raise StoreError(404, "turn_not_found")
            try:
                async with asyncio.timeout(timeout):
                    await self._changed.wait_for(
                        lambda: cid not in self._sessions or turn["status"] != "generating"
                    )
            except TimeoutError:
                pass
            return deepcopy(turn)

    async def history(self, cid: str, *, limit: int | None = None) -> list[dict]:
        window = max(1, int(limit if limit is not None else settings.CHAT_CONTEXT_WINDOW_TURNS))
        async with self._changed:
            return build_llm_history_from_turns(list((await self._session_locked(cid)).turns.values()), window)

    async def completed_turns(self, cid: str) -> list[dict]:
        async with self._changed:
            turns = [deepcopy(t) for t in (await self._session_locked(cid)).turns.values() if t["status"] == "completed"]
            turns.sort(key=lambda t: int(t.get("turn_order") or 0))
            return turns

    async def recent_owner_episodes(
        self, owner: str, *, exclude_cid: str | None = None, limit: int = 6
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        max_items = max(1, int(limit))
        params: list[Any] = [owner]
        where = "c.owner_id = $1 AND c.deleted_at IS NULL AND c.turn_count > 0"
        if exclude_cid:
            params.append(exclude_cid)
            where += f" AND c.conversation_id != ${len(params)}"
        params.append(max_items)
        limit_idx = len(params)

        async with pool.acquire() as conn:
            conv_rows = await conn.fetch(
                f"""
                SELECT c.conversation_id, c.title, c.updated_at,
                       COALESCE(cm.rolling_summary, '') AS rolling_summary
                  FROM {self._s}.conversations c
                  LEFT JOIN {self._s}.conversation_memory cm ON cm.conversation_id = c.conversation_id
                 WHERE {where}
                 ORDER BY c.updated_at DESC, c.conversation_id DESC
                 LIMIT ${limit_idx}
                """,
                *params,
            )
            episodes: list[dict[str, Any]] = []
            for row in conv_rows:
                cid = row["conversation_id"]
                t_rows = await conn.fetch(
                    f"""
                    SELECT turn_order, user_text, assistant_text
                      FROM {self._s}.turns
                     WHERE conversation_id = $1 AND status = 'completed'
                     ORDER BY turn_order DESC
                     LIMIT 4
                    """,
                    cid,
                )
                if not t_rows:
                    continue
                turns = [
                    {
                        "turn_order": int(tr["turn_order"]),
                        "user_text": tr["user_text"],
                        "assistant_text": tr["assistant_text"],
                    }
                    for tr in reversed(t_rows)
                ]
                episodes.append({
                    "conversation_id": cid,
                    "title": row["title"],
                    "updated_at": int(row["updated_at"]),
                    "rolling_summary": row["rolling_summary"],
                    "turns": turns,
                })
        return episodes

    async def get_conversation_memory(self, cid: str) -> dict[str, Any]:
        async with self._changed:
            s = await self._session_locked(cid)
            return {
                "memory_store_id": s.memory_store_id,
                "rolling_summary": s.rolling_summary,
                "summary_upto_turn_order": s.summary_upto_turn_order,
                "state": deepcopy(s.memory_state),
            }

    async def save_conversation_memory(
        self,
        cid: str,
        *,
        memory_store_id: str | None = None,
        rolling_summary: str | None = None,
        summary_upto_turn_order: int | None = None,
        state: dict[str, Any] | None = None,
        only_if_summary_upto_lte: int | None = None,
    ) -> dict[str, Any]:
        pool = self._require_pool()
        old_store: str | None = None
        new_store: str | None = None
        owner_id = ""
        async with self._changed:
            s = await self._session_locked(cid)
            owner_id = s.owner
            next_store = s.memory_store_id
            if memory_store_id is not None and memory_store_id != s.memory_store_id:
                old_store = s.memory_store_id
                new_store = memory_store_id
                next_store = memory_store_id

            next_summary = s.rolling_summary
            next_upto = s.summary_upto_turn_order
            if rolling_summary is not None:
                allow_summary = (
                    only_if_summary_upto_lte is None
                    or s.summary_upto_turn_order <= only_if_summary_upto_lte
                )
                if allow_summary:
                    next_summary = rolling_summary
                    if summary_upto_turn_order is not None:
                        next_upto = int(summary_upto_turn_order)
            elif summary_upto_turn_order is not None:
                next_upto = max(next_upto, int(summary_upto_turn_order))

            next_state = deepcopy(state) if state is not None else deepcopy(s.memory_state)
            ts = now_ms()
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {self._s}.conversation_memory (
                        conversation_id, memory_store_id, rolling_summary,
                        summary_upto_turn_order, state_json, updated_at
                    ) VALUES ($1, $2, $3, $4, $5::jsonb, $6)
                    ON CONFLICT (conversation_id) DO UPDATE SET
                        memory_store_id = EXCLUDED.memory_store_id,
                        rolling_summary = EXCLUDED.rolling_summary,
                        summary_upto_turn_order = EXCLUDED.summary_upto_turn_order,
                        state_json = EXCLUDED.state_json,
                        updated_at = EXCLUDED.updated_at
                    """,
                    cid,
                    next_store,
                    next_summary,
                    next_upto,
                    json.dumps(next_state, ensure_ascii=False, separators=(",", ":")),
                    ts,
                )
                if new_store is not None:
                    await conn.execute(
                        f"UPDATE {self._s}.conversations SET memory_store_id = $1 WHERE conversation_id = $2",
                        new_store,
                        cid,
                    )
            s.memory_store_id = next_store
            s.rolling_summary = next_summary
            s.summary_upto_turn_order = next_upto
            s.memory_state = next_state
            result = {
                "memory_store_id": s.memory_store_id,
                "rolling_summary": s.rolling_summary,
                "summary_upto_turn_order": s.summary_upto_turn_order,
                "state": deepcopy(s.memory_state),
            }
        if old_store:
            await self.memory.adjust_session_count(owner_id, old_store, -1)
        if new_store:
            await self.memory.adjust_session_count(owner_id, new_store, +1)
        return result

    async def accept(self, cid, content, kind, key, *, replace_id=None, voice_id=None, pending_id=None, attachments=None):
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            if kind == "voice":
                voice = s.voices.get(voice_id)
                if not voice or voice.status != "active":
                    raise StoreError(409, "voice_not_active")
            identity = (kind, voice_id, key) if key else None
            fingerprint = (content, replace_id, pending_id)
            if identity in s.keys:
                existing, prior = s.keys[identity]
                if prior != fingerprint:
                    raise StoreError(409, "message_id_reused")
                return Accepted(existing, False) if existing else None
            if pending_id and pending_id not in s.pending:
                raise StoreError(404, "draft_not_found")
            if replace_id and replace_id != s.active:
                raise StoreError(409, "turn_changed", active_turn_id=s.active)
            if s.active and not replace_id:
                if kind == "voice":
                    if len(s.pending) >= 8:
                        oldest = next(iter(s.pending))
                        s.pending.pop(oldest)
                        self._emit(s, "voice.input_removed", pending_voice_id=oldest)
                    draft = {"id": uuid4().hex, "content": content, "voice_session_id": voice_id}
                    s.pending[draft["id"]] = draft
                    if identity and len(s.keys) < self.config.max_turns * 2:
                        s.keys[identity] = (None, fingerprint)
                        async with pool.acquire() as conn:
                            await conn.execute(
                                f"""
                                INSERT INTO {self._s}.turn_idempotency (
                                    conversation_id, kind, voice_session_id, idempotency_key,
                                    turn_id, fingerprint, created_at
                                ) VALUES ($1, $2, $3, $4, NULL, $5, $6)
                                ON CONFLICT (conversation_id, kind, voice_session_id, idempotency_key)
                                DO UPDATE SET turn_id = NULL, fingerprint = EXCLUDED.fingerprint, created_at = EXCLUDED.created_at
                                """,
                                cid,
                                kind,
                                voice_id or "",
                                key,
                                json.dumps(list(fingerprint), ensure_ascii=False),
                                now_ms(),
                            )
                    self._emit(s, "voice.input_pending", draft=deepcopy(draft))
                    return None
                raise StoreError(409, "turn_busy", active_turn_id=s.active)
            if len(s.turns) >= self.config.max_turns:
                raise StoreError(409, "turn_capacity")

            old = s.turns.get(replace_id)
            stop_voice = old["voice_session_id"] if old else None
            if not stop_voice and kind == "text":
                stop_voice = next(
                    (v.id for v in s.voices.values() if v.status == "active" and v.playback == "speaking"),
                    None,
                )
            if pending_id:
                content = s.pending.pop(pending_id)["content"]

            tid = uuid4().hex
            ts = now_ms()
            turn_order = len(s.turns) + 1
            new_title = s.title
            new_title_source = s.title_source
            if turn_order == 1 and s.title_source == "default":
                new_title = build_fallback_title(content)
                new_title_source = "fallback"
            new_preview = build_preview(content)
            new_has_voice = s.has_voice or (kind == "voice")
            attachments_json = json.dumps(attachments or [], ensure_ascii=False, separators=(",", ":"))

            async with pool.acquire() as conn, conn.transaction():
                if old:
                    await conn.execute(
                        f"UPDATE {self._s}.turns SET status = 'cancelled', updated_at = $1 WHERE turn_id = $2",
                        ts,
                        replace_id,
                    )
                await conn.execute(
                    f"""
                    INSERT INTO {self._s}.turns (
                        turn_id, conversation_id, turn_order, input_type, user_text,
                        assistant_text, responder_type, sender_name, attachments_json,
                        suggested_action_json, status, error, route_tier, thinking,
                        voice_session_id, created_at, updated_at
                    ) VALUES ($1, $2, $3, $4, $5, '', 'ai', '', $6::jsonb, NULL, 'generating', NULL, NULL, FALSE, $7, $8, $9)
                    """,
                    tid,
                    cid,
                    turn_order,
                    kind,
                    content,
                    attachments_json,
                    voice_id,
                    ts,
                    ts,
                )
                await conn.execute(
                    f"""
                    UPDATE {self._s}.conversations
                       SET title = $1, title_source = $2, last_message_preview = $3,
                           turn_count = $4, has_voice = $5, updated_at = $6
                     WHERE conversation_id = $7
                    """,
                    new_title,
                    new_title_source,
                    new_preview,
                    turn_order,
                    new_has_voice,
                    ts,
                    cid,
                )
                if identity:
                    await conn.execute(
                        f"""
                        INSERT INTO {self._s}.turn_idempotency (
                            conversation_id, kind, voice_session_id, idempotency_key,
                            turn_id, fingerprint, created_at
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                        ON CONFLICT (conversation_id, kind, voice_session_id, idempotency_key)
                        DO UPDATE SET turn_id = EXCLUDED.turn_id, fingerprint = EXCLUDED.fingerprint, created_at = EXCLUDED.created_at
                        """,
                        cid,
                        kind,
                        voice_id or "",
                        key,
                        tid,
                        json.dumps(list(fingerprint), ensure_ascii=False),
                        ts,
                    )

            if old:
                old["status"] = "cancelled"
                old["updated_at"] = ts
                self._emit(s, "turn.cancelled", turn_id=replace_id)

            turn: dict[str, Any] = {
                "turn_id": tid,
                "turn_order": turn_order,
                "input_type": kind,
                "responder_type": "ai",
                "sender_name": "",
                "user_text": content,
                "assistant_text": "",
                "status": "generating",
                "voice_session_id": voice_id,
                "created_at": ts,
                "updated_at": ts,
            }
            if attachments:
                turn["images"] = deepcopy(attachments)
            s.turns[tid] = turn
            s.active = tid
            s.title = new_title
            s.title_source = new_title_source
            s.last_message_preview = new_preview
            s.has_voice = new_has_voice
            s.updated_at = ts
            if identity:
                s.keys[identity] = (tid, fingerprint)

            self._emit(
                s,
                "turn.accepted",
                turn_id=tid,
                turn=deepcopy(turn),
                pending_voice_id=pending_id,
                conversation=deepcopy(conversation_summary(cid, s)),
            )
            speak_voice = next((v.id for v in s.voices.values() if v.status == "active"), None)
            return Accepted(tid, True, replace_id, stop_voice, speak_voice if kind == "text" else None)

    async def append(self, cid, tid, text):
        async with self._changed:
            s = await self._session_locked(cid)
            if s.active != tid:
                return False
            turn = s.turns[tid]
            if len(turn["assistant_text"]) + len(text) > 16_000:
                raise StoreError(500, "answer_too_long")
            turn["assistant_text"] += text
            self._emit(s, "answer.delta", turn_id=tid, text=text)
            return True

    async def set_turn_route(self, cid, tid, route_tier, thinking):
        async with self._changed:
            s = await self._session_locked(cid)
            if s.active != tid:
                return False
            turn = s.turns[tid]
            turn["route_tier"] = route_tier
            turn["thinking"] = thinking
            self._emit(s, "turn.route", turn_id=tid, route_tier=route_tier, thinking=thinking)
            return True

    async def finish(self, cid, tid, status, error=None, *, suggested_action=None):
        pool = self._require_pool()
        async with self._changed:
            s = self._sessions.get(cid)
            if s is None or s.deleted_at is not None or s.active != tid:
                return False
            ts = now_ms()
            turn = s.turns[tid]
            preview = build_preview(turn["assistant_text"] or turn["user_text"])
            action_json = (
                json.dumps(suggested_action, ensure_ascii=False, separators=(",", ":"))
                if suggested_action is not None
                else None
            )
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"""
                    UPDATE {self._s}.turns
                       SET assistant_text = $1, status = $2, error = $3,
                           route_tier = $4, thinking = $5, suggested_action_json = $6::jsonb, updated_at = $7
                     WHERE turn_id = $8
                    """,
                    turn["assistant_text"],
                    status,
                    error,
                    turn.get("route_tier"),
                    bool(turn.get("thinking")),
                    action_json,
                    ts,
                    tid,
                )
                await conn.execute(
                    f"""
                    UPDATE {self._s}.conversations
                       SET last_message_preview = $1, updated_at = $2
                     WHERE conversation_id = $3
                    """,
                    preview,
                    ts,
                    cid,
                )
            turn["status"] = status
            turn["updated_at"] = ts
            if error:
                turn["error"] = error
            if suggested_action is not None:
                turn["suggested_action"] = deepcopy(suggested_action)
            s.active = None
            s.updated_at = ts
            s.last_message_preview = preview
            extra: dict[str, Any] = {}
            if suggested_action is not None:
                extra["suggested_action"] = deepcopy(suggested_action)
            self._emit(
                s,
                f"turn.{status}",
                turn_id=tid,
                error=error,
                conversation=deepcopy(conversation_summary(cid, s)),
                **extra,
            )
            return True

    async def set_service_mode(
        self,
        cid: str,
        service_mode: str,
        *,
        active_ticket_id: str | None = None,
        clear_unread: bool = False,
        event_name: str | None = None,
        event_payload: dict | None = None,
    ) -> dict:
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            ts = now_ms()
            next_unread = 0 if clear_unread else s.unread_for_agent
            async with pool.acquire() as conn:
                await conn.execute(
                    f"""
                    UPDATE {self._s}.conversations
                       SET service_mode = $1, active_ticket_id = $2, unread_for_agent = $3, updated_at = $4
                     WHERE conversation_id = $5
                    """,
                    service_mode,
                    active_ticket_id,
                    next_unread,
                    ts,
                    cid,
                )
            s.service_mode = service_mode
            s.active_ticket_id = active_ticket_id
            s.unread_for_agent = next_unread
            s.updated_at = ts
            summary = conversation_summary(cid, s)
            if event_name:
                self._emit(
                    s,
                    event_name,
                    service_mode=service_mode,
                    active_ticket_id=active_ticket_id,
                    conversation=deepcopy(summary),
                    **(deepcopy(event_payload) if event_payload else {}),
                )
            return summary

    async def add_message_turn(
        self,
        cid: str,
        *,
        responder_type: str,
        user_text: str = "",
        assistant_text: str = "",
        sender_name: str = "",
        input_type: str = "text",
        attachments: list[dict] | None = None,
        key: str | None = None,
        increment_unread: bool = False,
        clear_unread: bool = False,
        emit_event: str = "turn.accepted",
        extra_event: dict | None = None,
    ) -> tuple[dict, bool]:
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            identity = (responder_type, None, key) if key else None
            fingerprint = (user_text, assistant_text, sender_name)
            if identity in s.keys:
                existing_tid, prior = s.keys[identity]
                if prior != fingerprint:
                    raise StoreError(409, "message_id_reused")
                if existing_tid and existing_tid in s.turns:
                    return deepcopy(s.turns[existing_tid]), False
            if len(s.turns) >= self.config.max_turns:
                raise StoreError(409, "turn_capacity")

            tid = uuid4().hex
            ts = now_ms()
            turn_order = len(s.turns) + 1
            new_title = s.title
            new_title_source = s.title_source
            if turn_order == 1 and s.title_source == "default" and user_text:
                new_title = build_fallback_title(user_text)
                new_title_source = "fallback"
            preview_source = user_text or assistant_text
            new_preview = (
                build_preview(preview_source)
                if (responder_type != "system" and preview_source)
                else s.last_message_preview
            )
            next_unread = s.unread_for_agent
            if increment_unread:
                next_unread += 1
            if clear_unread:
                next_unread = 0
            attachments_json = json.dumps(attachments or [], ensure_ascii=False, separators=(",", ":"))

            async with pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {self._s}.turns (
                        turn_id, conversation_id, turn_order, input_type, user_text,
                        assistant_text, responder_type, sender_name, attachments_json,
                        suggested_action_json, status, error, route_tier, thinking,
                        voice_session_id, created_at, updated_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, NULL, 'completed', NULL, NULL, FALSE, NULL, $10, $11)
                    """,
                    tid,
                    cid,
                    turn_order,
                    input_type,
                    user_text,
                    assistant_text,
                    responder_type,
                    sender_name,
                    attachments_json,
                    ts,
                    ts,
                )
                await conn.execute(
                    f"""
                    UPDATE {self._s}.conversations
                       SET title = $1, title_source = $2, last_message_preview = $3,
                           turn_count = $4, unread_for_agent = $5, updated_at = $6
                     WHERE conversation_id = $7
                    """,
                    new_title,
                    new_title_source,
                    new_preview,
                    turn_order,
                    next_unread,
                    ts,
                    cid,
                )
                if identity:
                    await conn.execute(
                        f"""
                        INSERT INTO {self._s}.turn_idempotency (
                            conversation_id, kind, voice_session_id, idempotency_key,
                            turn_id, fingerprint, created_at
                        ) VALUES ($1, $2, '', $3, $4, $5, $6)
                        ON CONFLICT (conversation_id, kind, voice_session_id, idempotency_key)
                        DO UPDATE SET turn_id = EXCLUDED.turn_id, fingerprint = EXCLUDED.fingerprint, created_at = EXCLUDED.created_at
                        """,
                        cid,
                        responder_type,
                        key,
                        tid,
                        json.dumps(list(fingerprint), ensure_ascii=False),
                        ts,
                    )

            turn: dict[str, Any] = {
                "turn_id": tid,
                "turn_order": turn_order,
                "input_type": input_type,
                "responder_type": responder_type,
                "sender_name": sender_name,
                "user_text": user_text,
                "assistant_text": assistant_text,
                "status": "completed",
                "voice_session_id": None,
                "created_at": ts,
                "updated_at": ts,
            }
            if attachments:
                turn["images"] = deepcopy(attachments)
            s.turns[tid] = turn
            s.title = new_title
            s.title_source = new_title_source
            s.last_message_preview = new_preview
            s.unread_for_agent = next_unread
            s.updated_at = ts
            if identity:
                s.keys[identity] = (tid, fingerprint)
            if emit_event:
                self._emit(
                    s,
                    emit_event,
                    turn_id=tid,
                    turn=deepcopy(turn),
                    conversation=deepcopy(conversation_summary(cid, s)),
                    **(deepcopy(extra_event) if extra_event else {}),
                )
            return deepcopy(turn), True

    async def clear_unread_for_agent(self, cid: str) -> None:
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            if s.unread_for_agent != 0:
                async with pool.acquire() as conn:
                    await conn.execute(
                        f"UPDATE {self._s}.conversations SET unread_for_agent = 0 WHERE conversation_id = $1",
                        cid,
                    )
                s.unread_for_agent = 0

    async def cancel_active_and_stop_voices(self, cid: str) -> tuple[str | None, list[Voice]]:
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            ts = now_ms()
            cancelled = s.active
            active_voices: list[Voice] = [
                deepcopy(v) for v in s.voices.values() if v.status != "closed"
            ]
            async with pool.acquire() as conn, conn.transaction():
                if cancelled:
                    await conn.execute(
                        f"UPDATE {self._s}.turns SET status = 'cancelled', updated_at = $1 WHERE turn_id = $2 AND status = 'generating'",
                        ts,
                        cancelled,
                    )
                if active_voices:
                    await conn.execute(
                        f"""
                        UPDATE {self._s}.voice_sessions
                           SET status = 'closed', closed_at = COALESCE(closed_at, $1)
                         WHERE conversation_id = $2 AND status != 'closed'
                        """,
                        ts,
                        cid,
                    )
            if cancelled and cancelled in s.turns:
                s.turns[cancelled]["status"] = "cancelled"
                s.turns[cancelled]["updated_at"] = ts
                s.active = None
                self._emit(s, "turn.cancelled", turn_id=cancelled)
            for voice in s.voices.values():
                if voice.status != "closed":
                    voice.status = "closed"
                    voice.playback = "idle"
                    self._emit(s, "voice.session", voice=asdict(voice))
            return cancelled, active_voices

    async def events(self, cid, after, wait=0):
        async with self._changed:
            s = await self._session_locked(cid)

            def batch():
                current = self._sessions.get(cid)
                if current is None or current.deleted_at is not None:
                    raise StoreError(404, "conversation_not_found")
                if after > current.seq or (current.events and after < current.events[0]["event_seq"] - 1):
                    raise StoreError(409, "snapshot_required")
                return [e for e in current.events if e["event_seq"] > after]

            items = batch()
            if not items and wait:
                try:
                    await asyncio.wait_for(
                        self._changed.wait_for(
                            lambda: cid not in self._sessions
                            or self._sessions[cid].deleted_at is not None
                            or s.seq > after
                        ),
                        wait,
                    )
                except TimeoutError:
                    pass
                items = batch()
            return deepcopy(items)

    async def voice_create(self, cid):
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            if s.service_mode == "human_active":
                raise StoreError(409, "human_active_voice_disabled")
            if len(s.voices) >= 32:
                raise StoreError(409, "voice_capacity")
            if any(v.status != "closed" for v in s.voices.values()):
                raise StoreError(409, "voice_session_exists")
            vid = uuid4().hex
            ts = now_ms()
            voice = Voice(vid, f"room_{vid}", f"task_{vid}", f"user_{vid}")
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {self._s}.voice_sessions (
                        voice_session_id, conversation_id, room_id, task_id, user_id,
                        status, welcome_after_turns, welcome_text, created_at, closed_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, NULL, $7, $8, NULL)
                    """,
                    vid,
                    cid,
                    voice.room_id,
                    voice.task_id,
                    voice.user_id,
                    voice.status,
                    voice.welcome_text,
                    ts,
                )
                await conn.execute(
                    f"UPDATE {self._s}.conversations SET has_voice = TRUE, updated_at = $1 WHERE conversation_id = $2",
                    ts,
                    cid,
                )
            s.voices[vid] = voice
            s.has_voice = True
            s.updated_at = ts
            self._voice_to_session[vid] = cid
            self._emit(s, "voice.session", voice=asdict(voice))
            return deepcopy(voice)

    async def voice_find(self, vid):
        pool = self._require_pool()
        async with self._changed:
            cid = self._voice_to_session.get(vid)
            if not cid:
                async with pool.acquire() as conn:
                    cid = await conn.fetchval(
                        f"""
                        SELECT v.conversation_id
                          FROM {self._s}.voice_sessions v
                          JOIN {self._s}.conversations c ON c.conversation_id = v.conversation_id
                         WHERE v.voice_session_id = $1 AND c.deleted_at IS NULL
                        """,
                        vid,
                    )
                if not cid:
                    raise StoreError(404, "voice_session_not_found")
            session = await self._session_locked(cid)
            voice = session.voices.get(vid)
            if voice is None:
                raise StoreError(404, "voice_session_not_found")
            return cid, deepcopy(voice)

    async def voice_transition(self, cid, vid, allowed, status):
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            voice = s.voices.get(vid)
            if not voice:
                raise StoreError(404, "voice_session_not_found")
            if voice.status not in allowed:
                raise StoreError(409, "voice_state_changed")
            new_welcome_after = voice.welcome_after_turns
            if status == "active" and new_welcome_after is None:
                new_welcome_after = len(s.turns)
            closed_at = now_ms() if status == "closed" else None
            async with pool.acquire() as conn:
                await conn.execute(
                    f"""
                    UPDATE {self._s}.voice_sessions
                       SET status = $1,
                           welcome_after_turns = $2,
                           closed_at = COALESCE($3, closed_at)
                     WHERE voice_session_id = $4
                    """,
                    status,
                    new_welcome_after,
                    closed_at,
                    vid,
                )
            voice.status = status
            voice.welcome_after_turns = new_welcome_after
            if status in {"closing", "closed"}:
                voice.playback = "idle"
            self._emit(s, "voice.session", voice=asdict(voice))
            return deepcopy(voice)

    async def voice_begin_stop(self, cid, vid):
        pool = self._require_pool()
        async with self._changed:
            s = await self._session_locked(cid)
            voice = s.voices.get(vid)
            if not voice:
                raise StoreError(404, "voice_session_not_found")
            if voice.status == "closed":
                return deepcopy(voice), None
            if voice.status not in {"ready", "active", "stop_failed"}:
                raise StoreError(409, "voice_state_changed")
            next_status = "closed" if voice.status == "ready" else "closing"
            ts = now_ms()
            turn = s.turns.get(s.active)
            cancelled = s.active if (turn and turn["voice_session_id"] == vid) else None

            async with pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"""
                    UPDATE {self._s}.voice_sessions
                       SET status = $1,
                           closed_at = CASE WHEN $1 = 'closed' THEN COALESCE(closed_at, $2) ELSE closed_at END
                     WHERE voice_session_id = $3
                    """,
                    next_status,
                    ts,
                    vid,
                )
                if cancelled:
                    await conn.execute(
                        f"UPDATE {self._s}.turns SET status = 'cancelled', updated_at = $1 WHERE turn_id = $2",
                        ts,
                        cancelled,
                    )

            voice.status = next_status
            voice.playback = "idle"
            self._emit(s, "voice.session", voice=asdict(voice))
            if cancelled and turn is not None:
                turn["status"] = "cancelled"
                turn["updated_at"] = ts
                s.active = None
                self._emit(s, "turn.cancelled", turn_id=cancelled)
            return deepcopy(voice), cancelled

    async def voice_state(self, cid, vid, task, rid, at, state):
        async with self._changed:
            s = await self._session_locked(cid)
            voice = s.voices[vid]
            if voice.task_id != task:
                raise StoreError(409, "voice_task_mismatch")
            if voice.status not in {"active", "starting"}:
                raise StoreError(409, "voice_not_active")
            if (rid, at) <= (voice.round_id, voice.event_time):
                return
            voice.round_id, voice.event_time, voice.playback = rid, at, state
            self._emit(s, "voice.state", voice=asdict(voice))
