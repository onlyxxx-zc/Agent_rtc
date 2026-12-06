from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import secrets
import sqlite3
import threading
from time import monotonic
from typing import Any
from uuid import uuid4

from config import settings

from .handoff_store import HANDOFF_SQLITE_SCHEMA_SQL, SQLiteHandoffRepo
from .memory_store import MEMORY_SQLITE_SCHEMA_SQL, SQLiteMemoryStoreRepo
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


SQLITE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS chat_owners (
    owner_id      TEXT PRIMARY KEY,
    token_hash    TEXT NOT NULL UNIQUE,
    user_id       TEXT,
    created_at    INTEGER NOT NULL,
    last_seen_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id      TEXT PRIMARY KEY,
    owner_id             TEXT NOT NULL REFERENCES chat_owners(owner_id),
    title                TEXT NOT NULL DEFAULT '新对话',
    title_source         TEXT NOT NULL DEFAULT 'default',
    pinned               INTEGER NOT NULL DEFAULT 0,
    last_message_preview TEXT NOT NULL DEFAULT '',
    turn_count           INTEGER NOT NULL DEFAULT 0,
    has_voice            INTEGER NOT NULL DEFAULT 0,
    service_mode         TEXT NOT NULL DEFAULT 'ai',
    active_ticket_id     TEXT,
    unread_for_agent     INTEGER NOT NULL DEFAULT 0,
    memory_store_id      TEXT,
    created_at           INTEGER NOT NULL,
    updated_at           INTEGER NOT NULL,
    deleted_at           INTEGER
);

CREATE INDEX IF NOT EXISTS idx_conv_owner_list
    ON conversations(owner_id, deleted_at, pinned DESC, updated_at DESC, conversation_id DESC);

CREATE TABLE IF NOT EXISTS turns (
    turn_id               TEXT PRIMARY KEY,
    conversation_id       TEXT NOT NULL REFERENCES conversations(conversation_id),
    turn_order            INTEGER NOT NULL,
    input_type            TEXT NOT NULL,
    user_text             TEXT NOT NULL,
    assistant_text        TEXT NOT NULL DEFAULT '',
    responder_type        TEXT NOT NULL DEFAULT 'ai',
    sender_name           TEXT NOT NULL DEFAULT '',
    attachments_json      TEXT NOT NULL DEFAULT '[]',
    suggested_action_json TEXT,
    status                TEXT NOT NULL,
    error                 TEXT,
    route_tier            TEXT,
    thinking              INTEGER NOT NULL DEFAULT 0,
    voice_session_id      TEXT,
    created_at            INTEGER NOT NULL,
    updated_at            INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_conv_order
    ON turns(conversation_id, turn_order ASC);

CREATE TABLE IF NOT EXISTS voice_sessions (
    voice_session_id    TEXT PRIMARY KEY,
    conversation_id     TEXT NOT NULL REFERENCES conversations(conversation_id),
    room_id             TEXT NOT NULL,
    task_id             TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    status              TEXT NOT NULL,
    welcome_after_turns INTEGER,
    welcome_text        TEXT NOT NULL DEFAULT '',
    created_at          INTEGER NOT NULL,
    closed_at           INTEGER
);

CREATE INDEX IF NOT EXISTS idx_voice_conv
    ON voice_sessions(conversation_id, created_at ASC);

CREATE TABLE IF NOT EXISTS turn_idempotency (
    conversation_id   TEXT NOT NULL REFERENCES conversations(conversation_id),
    kind              TEXT NOT NULL,
    voice_session_id  TEXT NOT NULL DEFAULT '',
    idempotency_key   TEXT NOT NULL,
    turn_id           TEXT,
    fingerprint       TEXT NOT NULL,
    created_at        INTEGER NOT NULL,
    PRIMARY KEY (conversation_id, kind, voice_session_id, idempotency_key)
);
"""


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SQLiteConversationStore:
    """SQLite (WAL) durable store + in-memory hot runtime cache for zero-latency SSE fan-out."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        max_events: int = 256,
        max_hot_conversations: int = 128,
        max_turns: int = 100,
    ):
        self.db_path = Path(db_path)
        if self.db_path.is_dir():
            raise IsADirectoryError(f"Configured chat database path is a directory: {self.db_path}")
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._max_events = max_events
        self._max_hot_conversations = max(1, int(max_hot_conversations))
        self._max_turns = max_turns

        self._changed = asyncio.Condition()
        self._db_lock = threading.Lock()
        self._sessions: dict[str, Conversation] = {}
        self._voice_to_session: dict[str, str] = {}
        self._closed = False

        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._init_db()
        self.memory = SQLiteMemoryStoreRepo(
            self._conn, self._db_lock, project_name=settings.CHAT_MEMORY_PROJECT_NAME
        )
        self.handoff = SQLiteHandoffRepo(self._conn, self._db_lock)

    def _init_db(self) -> None:
        with self._db_lock:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 5000")
            self._conn.executescript(SQLITE_SCHEMA_SQL)
            # 兼容既有 chat.sqlite3 库的无损列迁移
            conv_cols = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(conversations)").fetchall()
            }
            if "memory_store_id" not in conv_cols:
                self._conn.execute("ALTER TABLE conversations ADD COLUMN memory_store_id TEXT")
            if "service_mode" not in conv_cols:
                self._conn.execute("ALTER TABLE conversations ADD COLUMN service_mode TEXT NOT NULL DEFAULT 'ai'")
            if "active_ticket_id" not in conv_cols:
                self._conn.execute("ALTER TABLE conversations ADD COLUMN active_ticket_id TEXT")
            if "unread_for_agent" not in conv_cols:
                self._conn.execute("ALTER TABLE conversations ADD COLUMN unread_for_agent INTEGER NOT NULL DEFAULT 0")

            turn_cols = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(turns)").fetchall()
            }
            if "responder_type" not in turn_cols:
                self._conn.execute("ALTER TABLE turns ADD COLUMN responder_type TEXT NOT NULL DEFAULT 'ai'")
            if "sender_name" not in turn_cols:
                self._conn.execute("ALTER TABLE turns ADD COLUMN sender_name TEXT NOT NULL DEFAULT ''")
            if "attachments_json" not in turn_cols:
                self._conn.execute("ALTER TABLE turns ADD COLUMN attachments_json TEXT NOT NULL DEFAULT '[]'")
            if "suggested_action_json" not in turn_cols:
                self._conn.execute("ALTER TABLE turns ADD COLUMN suggested_action_json TEXT")

            self._conn.executescript(MEMORY_SQLITE_SCHEMA_SQL)
            self._conn.executescript(HANDOFF_SQLITE_SCHEMA_SQL)
            self._recover_unfinished_state_locked()

    def _recover_unfinished_state_locked(self) -> None:
        ts = now_ms()
        with self._conn:
            self._conn.execute(
                """
                UPDATE turns
                   SET status = 'failed',
                       error = COALESCE(error, 'server_restarted'),
                       updated_at = ?
                 WHERE status = 'generating'
                """,
                (ts,),
            )
            self._conn.execute(
                """
                UPDATE voice_sessions
                   SET status = 'closed',
                       closed_at = COALESCE(closed_at, ?)
                 WHERE status != 'closed'
                """,
                (ts,),
            )

    async def startup(self) -> None:
        return None

    async def close(self) -> None:
        with self._db_lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def _evict_hot_locked(self) -> None:
        while len(self._sessions) > self._max_hot_conversations:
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
        while len(session.events) > self._max_events:
            session.events.popleft()
        self._changed.notify_all()

    def _hydrate_from_db_locked(self, cid: str) -> Conversation | None:
        with self._db_lock:
            conv_row = self._conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ? AND deleted_at IS NULL",
                (cid,),
            ).fetchone()
            if conv_row is None:
                return None

            turn_rows = self._conn.execute(
                "SELECT * FROM turns WHERE conversation_id = ? ORDER BY turn_order ASC",
                (cid,),
            ).fetchall()
            voice_rows = self._conn.execute(
                "SELECT * FROM voice_sessions WHERE conversation_id = ? ORDER BY created_at ASC",
                (cid,),
            ).fetchall()
            idem_rows = self._conn.execute(
                "SELECT * FROM turn_idempotency WHERE conversation_id = ?",
                (cid,),
            ).fetchall()
            mem_row = self._conn.execute(
                "SELECT * FROM conversation_memory WHERE conversation_id = ?",
                (cid,),
            ).fetchone()

        session = Conversation(
            owner=conv_row["owner_id"],
            title=conv_row["title"],
            title_source=conv_row["title_source"],
            pinned=bool(conv_row["pinned"]),
            last_message_preview=conv_row["last_message_preview"],
            has_voice=bool(conv_row["has_voice"]),
            service_mode=conv_row["service_mode"] or "ai",
            active_ticket_id=conv_row["active_ticket_id"],
            unread_for_agent=int(conv_row["unread_for_agent"] or 0),
            memory_store_id=(
                (mem_row["memory_store_id"] if mem_row and mem_row["memory_store_id"] else None)
                or conv_row["memory_store_id"]
            ),
            rolling_summary=mem_row["rolling_summary"] if mem_row else "",
            summary_upto_turn_order=int(mem_row["summary_upto_turn_order"]) if mem_row else 0,
            memory_state=json.loads(mem_row["state_json"] or "{}") if mem_row else {},
            created_at=int(conv_row["created_at"]),
            updated_at=int(conv_row["updated_at"]),
            deleted_at=None,
            touched=monotonic(),
        )
        for row in turn_rows:
            turn: dict = {
                "turn_id": row["turn_id"],
                "turn_order": int(row["turn_order"]),
                "input_type": row["input_type"],
                "responder_type": row["responder_type"] or "ai",
                "sender_name": row["sender_name"] or "",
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
            raw_attachments = row["attachments_json"] or "[]"
            try:
                parsed_attachments = json.loads(raw_attachments)
                if isinstance(parsed_attachments, list) and parsed_attachments:
                    turn["images"] = parsed_attachments
            except json.JSONDecodeError:
                pass
            if row["suggested_action_json"]:
                try:
                    parsed_action = json.loads(row["suggested_action_json"])
                    if isinstance(parsed_action, dict):
                        turn["suggested_action"] = parsed_action
                except json.JSONDecodeError:
                    pass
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

    def _session_locked(self, cid: str) -> Conversation:
        session = self._sessions.get(cid)
        if session is not None:
            if session.deleted_at is not None:
                raise StoreError(404, "conversation_not_found")
            session.touched = monotonic()
            return session
        hydrated = self._hydrate_from_db_locked(cid)
        if hydrated is None:
            raise StoreError(404, "conversation_not_found")
        return hydrated

    async def resolve_owner(self, token: str | None, *, create_if_missing: bool = False) -> tuple[str, str]:
        ts = now_ms()
        if not token:
            if not create_if_missing:
                raise StoreError(401, "invalid_token")
            new_token = secrets.token_urlsafe(32)
            owner_id = uuid4().hex
            token_hash = hash_owner_token(new_token)
            with self._db_lock, self._conn:
                self._conn.execute(
                    """
                    INSERT INTO chat_owners (owner_id, token_hash, user_id, created_at, last_seen_at)
                    VALUES (?, ?, NULL, ?, ?)
                    """,
                    (owner_id, token_hash, ts, ts),
                )
            return owner_id, new_token

        token_hash = hash_owner_token(token)
        with self._db_lock:
            row = self._conn.execute(
                "SELECT owner_id FROM chat_owners WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                raise StoreError(401, "invalid_token")
            owner_id = row["owner_id"]
            with self._conn:
                self._conn.execute(
                    "UPDATE chat_owners SET last_seen_at = ? WHERE owner_id = ?",
                    (ts, owner_id),
                )
        return owner_id, token

    async def create(
        self, owner: str, *, title: str | None = None, memory_store_id: str | None = None
    ) -> str:
        if memory_store_id:
            await self.memory.get_store(owner, memory_store_id)
        async with self._changed:
            cid = uuid4().hex
            ts = now_ms()
            if title is not None:
                cleaned_title = sanitize_manual_title(title)
                title_source = "manual"
            else:
                cleaned_title = DEFAULT_TITLE
                title_source = "default"

            with self._db_lock, self._conn:
                # Direct store.create("owner-id") compatibility for contract tests.
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_owners (owner_id, token_hash, user_id, created_at, last_seen_at)
                    VALUES (?, ?, NULL, ?, ?)
                    """,
                    (owner, hash_owner_token(f"direct-owner:{owner}"), ts, ts),
                )
                self._conn.execute(
                    """
                    INSERT INTO conversations (
                        conversation_id, owner_id, title, title_source, pinned,
                        last_message_preview, turn_count, has_voice, memory_store_id,
                        created_at, updated_at, deleted_at
                    ) VALUES (?, ?, ?, ?, 0, '', 0, 0, ?, ?, ?, NULL)
                    """,
                    (cid, owner, cleaned_title, title_source, memory_store_id, ts, ts),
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
            session = self._session_locked(cid)
            if not secrets.compare_digest(session.owner, owner):
                raise StoreError(404, "conversation_not_found")
            session.touched = monotonic()

    async def owner_of(self, cid: str) -> str:
        async with self._changed:
            return self._session_locked(cid).owner

    async def list_conversations(
        self, owner: str, *, q: str = "", limit: int = 30, cursor: str | None = None
    ) -> dict:
        limit = max(1, min(int(limit), 100))
        keyword = (q or "").strip()
        cursor_tuple = decode_cursor(cursor) if cursor else None

        where_parts = ["c.owner_id = ?", "c.deleted_at IS NULL"]
        base_params: list = [owner]

        if keyword:
            pattern = f"%{_escape_like(keyword)}%"
            where_parts.append(
                """(
                    c.title LIKE ? ESCAPE '\\'
                    OR c.last_message_preview LIKE ? ESCAPE '\\'
                    OR EXISTS (
                        SELECT 1 FROM turns t
                        WHERE t.conversation_id = c.conversation_id
                          AND (t.user_text LIKE ? ESCAPE '\\' OR t.assistant_text LIKE ? ESCAPE '\\')
                    )
                )"""
            )
            base_params.extend([pattern, pattern, pattern, pattern])

        base_where = " AND ".join(where_parts)

        page_where = base_where
        page_params = list(base_params)
        if cursor_tuple is not None:
            c_pinned, c_updated_at, c_cid = cursor_tuple
            page_where += """
                AND (
                    c.pinned < ?
                    OR (c.pinned = ? AND c.updated_at < ?)
                    OR (c.pinned = ? AND c.updated_at = ? AND c.conversation_id < ?)
                )
            """
            page_params.extend([c_pinned, c_pinned, c_updated_at, c_pinned, c_updated_at, c_cid])

        async with self._changed:
            with self._db_lock:
                total = int(
                    self._conn.execute(
                        f"SELECT COUNT(*) AS cnt FROM conversations c WHERE {base_where}",
                        base_params,
                    ).fetchone()["cnt"]
                )
                rows = self._conn.execute(
                    f"""
                    SELECT c.conversation_id, c.title, c.title_source, c.pinned,
                           c.last_message_preview, c.turn_count, c.has_voice,
                           c.service_mode, c.active_ticket_id, c.unread_for_agent,
                           c.memory_store_id, c.created_at, c.updated_at
                      FROM conversations c
                     WHERE {page_where}
                     ORDER BY c.pinned DESC, c.updated_at DESC, c.conversation_id DESC
                     LIMIT ?
                    """,
                    [*page_params, limit + 1],
                ).fetchall()

            has_more = len(rows) > limit
            page_rows = rows[:limit]
            items = []
            for row in page_rows:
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
        async with self._changed:
            s = self._session_locked(cid)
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
                with self._db_lock, self._conn:
                    if only_if_title_source_not is not None:
                        cur = self._conn.execute(
                            """
                            UPDATE conversations
                               SET title = ?, title_source = ?, pinned = ?
                             WHERE conversation_id = ? AND deleted_at IS NULL AND title_source != ?
                            """,
                            (new_title, new_source, 1 if new_pinned else 0, cid, only_if_title_source_not),
                        )
                        if cur.rowcount == 0:
                            return conversation_summary(cid, s)
                    else:
                        self._conn.execute(
                            """
                            UPDATE conversations
                               SET title = ?, title_source = ?, pinned = ?
                             WHERE conversation_id = ? AND deleted_at IS NULL
                            """,
                            (new_title, new_source, 1 if new_pinned else 0, cid),
                        )
                s.title = new_title
                s.title_source = new_source
                s.pinned = new_pinned

            summary = conversation_summary(cid, s)
            if changed:
                self._emit(s, "conversation.updated", conversation=deepcopy(summary))
            return summary

    async def delete_conversation(self, cid: str) -> tuple[str | None, list[Voice]]:
        mounted_store_id: str | None = None
        owner_id = ""
        async with self._changed:
            s = self._session_locked(cid)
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

            with self._db_lock, self._conn:
                self._conn.execute(
                    "UPDATE conversations SET deleted_at = ? WHERE conversation_id = ? AND deleted_at IS NULL",
                    (ts, cid),
                )
                if cancelled_turn:
                    self._conn.execute(
                        "UPDATE turns SET status = 'cancelled', updated_at = ? WHERE turn_id = ? AND status = 'generating'",
                        (ts, cancelled_turn),
                    )
                if active_voices:
                    self._conn.execute(
                        """
                        UPDATE voice_sessions
                           SET status = 'closed', closed_at = COALESCE(closed_at, ?)
                         WHERE conversation_id = ? AND status != 'closed'
                        """,
                        (ts, cid),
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
            s = self._session_locked(cid)
            return conversation_snapshot(cid, s)

    async def turn_status(self, cid: str, tid: str) -> str | None:
        async with self._changed:
            s = self._sessions.get(cid)
            if s is None:
                try:
                    s = self._session_locked(cid)
                except StoreError:
                    return None
            if s.deleted_at is not None:
                return None
            turn = s.turns.get(tid)
            return turn["status"] if turn else None

    async def is_active(self, cid: str, tid: str) -> bool:
        async with self._changed:
            s = self._sessions.get(cid)
            return s is not None and s.deleted_at is None and s.active == tid

    async def wait_for_turn(self, cid: str, tid: str, timeout: float) -> dict:
        async with self._changed:
            turn = self._session_locked(cid).turns.get(tid)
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
            return build_llm_history_from_turns(list(self._session_locked(cid).turns.values()), window)

    async def completed_turns(self, cid: str) -> list[dict]:
        async with self._changed:
            turns = [deepcopy(t) for t in self._session_locked(cid).turns.values() if t["status"] == "completed"]
            turns.sort(key=lambda t: int(t.get("turn_order") or 0))
            return turns

    async def recent_owner_episodes(
        self, owner: str, *, exclude_cid: str | None = None, limit: int = 6
    ) -> list[dict[str, Any]]:
        max_items = max(1, int(limit))
        where = "c.owner_id = ? AND c.deleted_at IS NULL AND c.turn_count > 0"
        params: list[Any] = [owner]
        if exclude_cid:
            where += " AND c.conversation_id != ?"
            params.append(exclude_cid)

        with self._db_lock:
            conv_rows = self._conn.execute(
                f"""
                SELECT c.conversation_id, c.title, c.updated_at,
                       COALESCE(cm.rolling_summary, '') AS rolling_summary
                  FROM conversations c
                  LEFT JOIN conversation_memory cm ON cm.conversation_id = c.conversation_id
                 WHERE {where}
                 ORDER BY c.updated_at DESC, c.conversation_id DESC
                 LIMIT ?
                """,
                [*params, max_items],
            ).fetchall()
            episodes: list[dict[str, Any]] = []
            for row in conv_rows:
                cid = row["conversation_id"]
                t_rows = self._conn.execute(
                    """
                    SELECT turn_order, user_text, assistant_text
                      FROM turns
                     WHERE conversation_id = ? AND status = 'completed'
                     ORDER BY turn_order DESC
                     LIMIT 4
                    """,
                    (cid,),
                ).fetchall()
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
            s = self._session_locked(cid)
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
        old_store: str | None = None
        new_store: str | None = None
        owner_id = ""
        async with self._changed:
            s = self._session_locked(cid)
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
            with self._db_lock, self._conn:
                self._conn.execute(
                    """
                    INSERT INTO conversation_memory (
                        conversation_id, memory_store_id, rolling_summary,
                        summary_upto_turn_order, state_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        memory_store_id = excluded.memory_store_id,
                        rolling_summary = excluded.rolling_summary,
                        summary_upto_turn_order = excluded.summary_upto_turn_order,
                        state_json = excluded.state_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        cid,
                        next_store,
                        next_summary,
                        next_upto,
                        json.dumps(next_state, ensure_ascii=False, separators=(",", ":")),
                        ts,
                    ),
                )
                if new_store is not None:
                    self._conn.execute(
                        "UPDATE conversations SET memory_store_id = ? WHERE conversation_id = ?",
                        (new_store, cid),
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
        async with self._changed:
            s = self._session_locked(cid)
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
                    if identity and len(s.keys) < self._max_turns * 2:
                        s.keys[identity] = (None, fingerprint)
                        with self._db_lock, self._conn:
                            self._conn.execute(
                                """
                                INSERT OR REPLACE INTO turn_idempotency (
                                    conversation_id, kind, voice_session_id, idempotency_key,
                                    turn_id, fingerprint, created_at
                                ) VALUES (?, ?, ?, ?, NULL, ?, ?)
                                """,
                                (cid, kind, voice_id or "", key, json.dumps(list(fingerprint), ensure_ascii=False), now_ms()),
                            )
                    self._emit(s, "voice.input_pending", draft=deepcopy(draft))
                    return None
                raise StoreError(409, "turn_busy", active_turn_id=s.active)
            if len(s.turns) >= self._max_turns:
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

            with self._db_lock, self._conn:
                if old:
                    self._conn.execute(
                        "UPDATE turns SET status = 'cancelled', updated_at = ? WHERE turn_id = ?",
                        (ts, replace_id),
                    )
                self._conn.execute(
                    """
                    INSERT INTO turns (
                        turn_id, conversation_id, turn_order, input_type, user_text,
                        assistant_text, responder_type, sender_name, attachments_json,
                        suggested_action_json, status, error, route_tier, thinking,
                        voice_session_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, '', 'ai', '', ?, NULL, 'generating', NULL, NULL, 0, ?, ?, ?)
                    """,
                    (tid, cid, turn_order, kind, content, attachments_json, voice_id, ts, ts),
                )
                self._conn.execute(
                    """
                    UPDATE conversations
                       SET title = ?, title_source = ?, last_message_preview = ?,
                           turn_count = ?, has_voice = ?, updated_at = ?
                     WHERE conversation_id = ?
                    """,
                    (new_title, new_title_source, new_preview, turn_order, 1 if new_has_voice else 0, ts, cid),
                )
                if identity:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO turn_idempotency (
                            conversation_id, kind, voice_session_id, idempotency_key,
                            turn_id, fingerprint, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (cid, kind, voice_id or "", key, tid, json.dumps(list(fingerprint), ensure_ascii=False), ts),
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
            s = self._session_locked(cid)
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
            s = self._session_locked(cid)
            if s.active != tid:
                return False
            turn = s.turns[tid]
            turn["route_tier"] = route_tier
            turn["thinking"] = thinking
            self._emit(s, "turn.route", turn_id=tid, route_tier=route_tier, thinking=thinking)
            return True

    async def finish(self, cid, tid, status, error=None, *, suggested_action=None):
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

            with self._db_lock, self._conn:
                self._conn.execute(
                    """
                    UPDATE turns
                       SET assistant_text = ?, status = ?, error = ?,
                           route_tier = ?, thinking = ?, suggested_action_json = ?, updated_at = ?
                     WHERE turn_id = ?
                    """,
                    (
                        turn["assistant_text"],
                        status,
                        error,
                        turn.get("route_tier"),
                        1 if turn.get("thinking") else 0,
                        action_json,
                        ts,
                        tid,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE conversations
                       SET last_message_preview = ?, updated_at = ?
                     WHERE conversation_id = ?
                    """,
                    (preview, ts, cid),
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
        async with self._changed:
            s = self._session_locked(cid)
            ts = now_ms()
            next_unread = 0 if clear_unread else s.unread_for_agent
            with self._db_lock, self._conn:
                self._conn.execute(
                    """
                    UPDATE conversations
                       SET service_mode = ?, active_ticket_id = ?, unread_for_agent = ?, updated_at = ?
                     WHERE conversation_id = ?
                    """,
                    (service_mode, active_ticket_id, next_unread, ts, cid),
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
        async with self._changed:
            s = self._session_locked(cid)
            identity = (responder_type, None, key) if key else None
            fingerprint = (user_text, assistant_text, sender_name)
            if identity in s.keys:
                existing_tid, prior = s.keys[identity]
                if prior != fingerprint:
                    raise StoreError(409, "message_id_reused")
                if existing_tid and existing_tid in s.turns:
                    return deepcopy(s.turns[existing_tid]), False
            if len(s.turns) >= self._max_turns:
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

            with self._db_lock, self._conn:
                self._conn.execute(
                    """
                    INSERT INTO turns (
                        turn_id, conversation_id, turn_order, input_type, user_text,
                        assistant_text, responder_type, sender_name, attachments_json,
                        suggested_action_json, status, error, route_tier, thinking,
                        voice_session_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'completed', NULL, NULL, 0, NULL, ?, ?)
                    """,
                    (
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
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE conversations
                       SET title = ?, title_source = ?, last_message_preview = ?,
                           turn_count = ?, unread_for_agent = ?, updated_at = ?
                     WHERE conversation_id = ?
                    """,
                    (new_title, new_title_source, new_preview, turn_order, next_unread, ts, cid),
                )
                if identity:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO turn_idempotency (
                            conversation_id, kind, voice_session_id, idempotency_key,
                            turn_id, fingerprint, created_at
                        ) VALUES (?, ?, '', ?, ?, ?, ?)
                        """,
                        (cid, responder_type, key, tid, json.dumps(list(fingerprint), ensure_ascii=False), ts),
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
        async with self._changed:
            s = self._session_locked(cid)
            if s.unread_for_agent != 0:
                with self._db_lock, self._conn:
                    self._conn.execute(
                        "UPDATE conversations SET unread_for_agent = 0 WHERE conversation_id = ?",
                        (cid,),
                    )
                s.unread_for_agent = 0

    async def cancel_active_and_stop_voices(self, cid: str) -> tuple[str | None, list[Voice]]:
        async with self._changed:
            s = self._session_locked(cid)
            ts = now_ms()
            cancelled = s.active
            active_voices: list[Voice] = []
            for voice in s.voices.values():
                if voice.status != "closed":
                    active_voices.append(deepcopy(voice))
            with self._db_lock, self._conn:
                if cancelled:
                    self._conn.execute(
                        "UPDATE turns SET status = 'cancelled', updated_at = ? WHERE turn_id = ? AND status = 'generating'",
                        (ts, cancelled),
                    )
                if active_voices:
                    self._conn.execute(
                        """
                        UPDATE voice_sessions
                           SET status = 'closed', closed_at = COALESCE(closed_at, ?)
                         WHERE conversation_id = ? AND status != 'closed'
                        """,
                        (ts, cid),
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
            s = self._session_locked(cid)

            def batch():
                current = self._session_locked(cid)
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
        async with self._changed:
            s = self._session_locked(cid)
            if s.service_mode == "human_active":
                raise StoreError(409, "human_active_voice_disabled")
            if len(s.voices) >= 32:
                raise StoreError(409, "voice_capacity")
            if any(v.status != "closed" for v in s.voices.values()):
                raise StoreError(409, "voice_session_exists")
            vid = uuid4().hex
            ts = now_ms()
            voice = Voice(vid, f"room_{vid}", f"task_{vid}", f"user_{vid}")
            with self._db_lock, self._conn:
                self._conn.execute(
                    """
                    INSERT INTO voice_sessions (
                        voice_session_id, conversation_id, room_id, task_id, user_id,
                        status, welcome_after_turns, welcome_text, created_at, closed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL)
                    """,
                    (vid, cid, voice.room_id, voice.task_id, voice.user_id, voice.status, voice.welcome_text, ts),
                )
                self._conn.execute(
                    "UPDATE conversations SET has_voice = 1, updated_at = ? WHERE conversation_id = ?",
                    (ts, cid),
                )
            s.voices[vid] = voice
            s.has_voice = True
            s.updated_at = ts
            self._voice_to_session[vid] = cid
            self._emit(s, "voice.session", voice=asdict(voice))
            return deepcopy(voice)

    async def voice_find(self, vid):
        async with self._changed:
            cid = self._voice_to_session.get(vid)
            if not cid:
                with self._db_lock:
                    row = self._conn.execute(
                        """
                        SELECT v.conversation_id
                          FROM voice_sessions v
                          JOIN conversations c ON c.conversation_id = v.conversation_id
                         WHERE v.voice_session_id = ? AND c.deleted_at IS NULL
                        """,
                        (vid,),
                    ).fetchone()
                if row is None:
                    raise StoreError(404, "voice_session_not_found")
                cid = row["conversation_id"]
            session = self._session_locked(cid)
            voice = session.voices.get(vid)
            if voice is None:
                raise StoreError(404, "voice_session_not_found")
            return cid, deepcopy(voice)

    async def voice_transition(self, cid, vid, allowed, status):
        async with self._changed:
            s = self._session_locked(cid)
            voice = s.voices.get(vid)
            if not voice:
                raise StoreError(404, "voice_session_not_found")
            if voice.status not in allowed:
                raise StoreError(409, "voice_state_changed")
            new_welcome_after = voice.welcome_after_turns
            if status == "active" and new_welcome_after is None:
                new_welcome_after = len(s.turns)
            closed_at = now_ms() if status == "closed" else None
            with self._db_lock, self._conn:
                self._conn.execute(
                    """
                    UPDATE voice_sessions
                       SET status = ?,
                           welcome_after_turns = ?,
                           closed_at = COALESCE(?, closed_at)
                     WHERE voice_session_id = ?
                    """,
                    (status, new_welcome_after, closed_at, vid),
                )
            voice.status = status
            voice.welcome_after_turns = new_welcome_after
            if status in {"closing", "closed"}:
                voice.playback = "idle"
            self._emit(s, "voice.session", voice=asdict(voice))
            return deepcopy(voice)

    async def voice_begin_stop(self, cid, vid):
        async with self._changed:
            s = self._session_locked(cid)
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

            with self._db_lock, self._conn:
                self._conn.execute(
                    """
                    UPDATE voice_sessions
                       SET status = ?,
                           closed_at = CASE WHEN ? = 'closed' THEN COALESCE(closed_at, ?) ELSE closed_at END
                     WHERE voice_session_id = ?
                    """,
                    (next_status, next_status, ts, vid),
                )
                if cancelled:
                    self._conn.execute(
                        "UPDATE turns SET status = 'cancelled', updated_at = ? WHERE turn_id = ?",
                        (ts, cancelled),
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
            s = self._session_locked(cid)
            voice = s.voices[vid]
            if voice.task_id != task:
                raise StoreError(409, "voice_task_mismatch")
            if voice.status not in {"active", "starting"}:
                raise StoreError(409, "voice_not_active")
            if (rid, at) <= (voice.round_id, voice.event_time):
                return
            voice.round_id, voice.event_time, voice.playback = rid, at, state
            self._emit(s, "voice.state", voice=asdict(voice))
