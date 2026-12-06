"""单人人工客服（人工顾问）工单、坐席状态与登录会话持久化仓库。

与 chat/memory_store.py 采用一致的组合模式：
- InMemoryHandoffRepo：供 InMemoryConversationStore / 内存测试使用
- SQLiteHandoffRepo：共享 SQLiteConversationStore 的 WAL 连接与线程锁，零外部依赖持久化到 chat.sqlite3
"""

from __future__ import annotations

from copy import deepcopy
import sqlite3
import threading
import time
from typing import Any
from uuid import uuid4

from config import settings
from .repository import StoreError

PRIMARY_AGENT_ID = "primary_advisor"
VALID_MANUAL_STATUSES = frozenset({"auto", "online", "busy", "offline"})
VALID_TICKET_STATUSES = frozenset({"pending", "active", "resolved", "cancelled", "offline_message"})
OPEN_TICKET_STATUSES = frozenset({"pending", "active"})

HANDOFF_SQLITE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS handoff_tickets (
    ticket_id            TEXT PRIMARY KEY,
    conversation_id      TEXT NOT NULL REFERENCES conversations(conversation_id),
    owner_id             TEXT NOT NULL REFERENCES chat_owners(owner_id),
    status               TEXT NOT NULL,
    trigger_source       TEXT NOT NULL,
    reason               TEXT NOT NULL DEFAULT '',
    summary_snapshot     TEXT NOT NULL DEFAULT '',
    contact_info         TEXT NOT NULL DEFAULT '',
    agent_note           TEXT NOT NULL DEFAULT '',
    notify_count         INTEGER NOT NULL DEFAULT 0,
    last_notified_at     INTEGER,
    created_at           INTEGER NOT NULL,
    accepted_at          INTEGER,
    closed_at            INTEGER,
    updated_at           INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_handoff_status_time
    ON handoff_tickets(status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_handoff_conv
    ON handoff_tickets(conversation_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_handoff_owner_created
    ON handoff_tickets(owner_id, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_presence (
    agent_id             TEXT PRIMARY KEY,
    display_name         TEXT NOT NULL DEFAULT '人工顾问',
    manual_status        TEXT NOT NULL DEFAULT 'auto',
    work_hours_start     TEXT NOT NULL DEFAULT '08:30',
    work_hours_end       TEXT NOT NULL DEFAULT '23:00',
    last_heartbeat_at    INTEGER NOT NULL DEFAULT 0,
    updated_at           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_sessions (
    session_id           TEXT PRIMARY KEY,
    token_hash           TEXT NOT NULL UNIQUE,
    device_label         TEXT NOT NULL DEFAULT '',
    expires_at           INTEGER NOT NULL,
    created_at           INTEGER NOT NULL,
    last_used_at         INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_sessions_expires
    ON agent_sessions(expires_at ASC);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def _default_presence() -> dict[str, Any]:
    ts = now_ms()
    return {
        "agent_id": PRIMARY_AGENT_ID,
        "display_name": settings.AGENT_DISPLAY_NAME,
        "manual_status": "auto",
        "work_hours_start": settings.AGENT_DEFAULT_WORK_HOURS_START,
        "work_hours_end": settings.AGENT_DEFAULT_WORK_HOURS_END,
        "last_heartbeat_at": 0,
        "updated_at": ts,
    }


def _validate_hhmm(value: str, field_name: str) -> str:
    cleaned = (value or "").strip()
    parts = cleaned.split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise StoreError(422, f"invalid_{field_name}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise StoreError(422, f"invalid_{field_name}")
    return f"{hour:02d}:{minute:02d}"


class InMemoryHandoffRepo:
    """内存版工单、坐席状态与登录会话仓库。"""

    def __init__(self):
        self._presence: dict[str, Any] = _default_presence()
        self._tickets: dict[str, dict[str, Any]] = {}
        self._sessions_by_hash: dict[str, dict[str, Any]] = {}

    async def get_presence(self) -> dict[str, Any]:
        return deepcopy(self._presence)

    async def update_presence(
        self,
        *,
        manual_status: str | None = None,
        work_hours_start: str | None = None,
        work_hours_end: str | None = None,
        display_name: str | None = None,
    ) -> dict[str, Any]:
        if manual_status is not None:
            if manual_status not in VALID_MANUAL_STATUSES:
                raise StoreError(422, "invalid_manual_status")
            self._presence["manual_status"] = manual_status
        if work_hours_start is not None:
            self._presence["work_hours_start"] = _validate_hhmm(work_hours_start, "work_hours_start")
        if work_hours_end is not None:
            self._presence["work_hours_end"] = _validate_hhmm(work_hours_end, "work_hours_end")
        if display_name is not None:
            cleaned = display_name.strip()
            if not cleaned or len(cleaned) > 24:
                raise StoreError(422, "invalid_display_name")
            self._presence["display_name"] = cleaned
        self._presence["updated_at"] = now_ms()
        return deepcopy(self._presence)

    async def touch_heartbeat(self) -> int:
        ts = now_ms()
        self._presence["last_heartbeat_at"] = ts
        return ts

    async def create_agent_session(
        self, token_hash: str, *, device_label: str = "", expires_at: int
    ) -> dict[str, Any]:
        ts = now_ms()
        record = {
            "session_id": uuid4().hex,
            "token_hash": token_hash,
            "device_label": (device_label or "")[:80],
            "expires_at": int(expires_at),
            "created_at": ts,
            "last_used_at": ts,
        }
        self._sessions_by_hash[token_hash] = record
        return deepcopy(record)

    async def verify_agent_session(self, token_hash: str) -> dict[str, Any] | None:
        rec = self._sessions_by_hash.get(token_hash)
        if rec is None:
            return None
        ts = now_ms()
        if rec["expires_at"] <= ts:
            self._sessions_by_hash.pop(token_hash, None)
            return None
        rec["last_used_at"] = ts
        return deepcopy(rec)

    async def revoke_agent_session(self, token_hash: str) -> bool:
        return self._sessions_by_hash.pop(token_hash, None) is not None

    async def cleanup_expired_sessions(self) -> int:
        ts = now_ms()
        expired = [k for k, v in self._sessions_by_hash.items() if v["expires_at"] <= ts]
        for k in expired:
            self._sessions_by_hash.pop(k, None)
        return len(expired)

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
        ts = now_ms()
        ticket = {
            "ticket_id": uuid4().hex,
            "conversation_id": conversation_id,
            "owner_id": owner_id,
            "status": status,
            "trigger_source": trigger_source,
            "reason": (reason or "")[:200],
            "summary_snapshot": (summary_snapshot or "")[:1200],
            "contact_info": (contact_info or "")[:120],
            "agent_note": "",
            "notify_count": 0,
            "last_notified_at": None,
            "created_at": ts,
            "accepted_at": ts if status == "active" else None,
            "closed_at": ts if status in {"resolved", "cancelled"} else None,
            "updated_at": ts,
        }
        self._tickets[ticket["ticket_id"]] = ticket
        return deepcopy(ticket)

    async def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        rec = self._tickets.get(ticket_id)
        return deepcopy(rec) if rec is not None else None

    async def get_active_ticket_for_conv(self, conversation_id: str) -> dict[str, Any] | None:
        candidates = [
            t
            for t in self._tickets.values()
            if t["conversation_id"] == conversation_id and t["status"] in OPEN_TICKET_STATUSES
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda t: t["created_at"], reverse=True)
        return deepcopy(candidates[0])

    async def get_latest_ticket_for_conv(self, conversation_id: str) -> dict[str, Any] | None:
        candidates = [t for t in self._tickets.values() if t["conversation_id"] == conversation_id]
        if not candidates:
            return None
        candidates.sort(key=lambda t: t["created_at"], reverse=True)
        return deepcopy(candidates[0])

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
        rec = self._tickets.get(ticket_id)
        if rec is None:
            raise StoreError(404, "ticket_not_found")
        if status is not None:
            if status not in VALID_TICKET_STATUSES:
                raise StoreError(422, "invalid_ticket_status")
            rec["status"] = status
        if reason is not None:
            rec["reason"] = reason[:200]
        if contact_info is not None:
            rec["contact_info"] = contact_info[:120]
        if agent_note is not None:
            rec["agent_note"] = agent_note[:2000]
        if notify_count is not None:
            rec["notify_count"] = int(notify_count)
        if last_notified_at is not None:
            rec["last_notified_at"] = int(last_notified_at)
        if accepted_at is not None:
            rec["accepted_at"] = int(accepted_at)
        if closed_at is not None:
            rec["closed_at"] = int(closed_at)
        if touch:
            rec["updated_at"] = now_ms()
        return deepcopy(rec)

    async def list_tickets(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        max_items = max(1, min(int(limit), 200))
        items = list(self._tickets.values())
        if status and status != "all":
            if status == "closed":
                items = [t for t in items if t["status"] in {"resolved", "cancelled"}]
            elif status == "open":
                items = [t for t in items if t["status"] in {"pending", "active", "offline_message"}]
            else:
                items = [t for t in items if t["status"] == status]
        priority = {"pending": 0, "active": 1, "offline_message": 2, "resolved": 3, "cancelled": 4}
        items.sort(key=lambda t: (priority.get(t["status"], 9), -t["updated_at"]))
        return deepcopy(items[:max_items])

    async def count_tickets_by_status(self) -> dict[str, int]:
        counts = {"pending": 0, "active": 0, "offline_message": 0, "resolved": 0, "cancelled": 0}
        for t in self._tickets.values():
            st = t["status"]
            if st in counts:
                counts[st] += 1
        return counts

    async def count_recent_tickets_by_owner(self, owner_id: str, *, since_ms: int) -> int:
        return sum(
            1
            for t in self._tickets.values()
            if t["owner_id"] == owner_id and t["created_at"] >= since_ms
        )

    async def list_pending_timeout_candidates(self, *, created_before_ms: int) -> list[dict[str, Any]]:
        return deepcopy(
            [
                t
                for t in self._tickets.values()
                if t["status"] == "pending"
                and t["created_at"] <= created_before_ms
                and int(t.get("notify_count") or 0) < 2
            ]
        )

    async def list_idle_active_candidates(self, *, updated_before_ms: int) -> list[dict[str, Any]]:
        return deepcopy(
            [
                t
                for t in self._tickets.values()
                if t["status"] == "active" and t["updated_at"] <= updated_before_ms
            ]
        )

    async def close_open_tickets_for_conv(self, conversation_id: str, *, status: str = "cancelled") -> int:
        ts = now_ms()
        changed = 0
        for t in self._tickets.values():
            if t["conversation_id"] == conversation_id and t["status"] in OPEN_TICKET_STATUSES:
                t["status"] = status
                t["closed_at"] = ts
                t["updated_at"] = ts
                changed += 1
        return changed


class SQLiteHandoffRepo:
    """SQLite (WAL) 版工单、坐席状态与登录会话持久化仓库。"""

    def __init__(self, conn: sqlite3.Connection, db_lock: threading.Lock):
        self._conn = conn
        self._db_lock = db_lock
        self._ensure_default_presence()

    def _ensure_default_presence(self) -> None:
        default = _default_presence()
        with self._db_lock, self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO agent_presence (
                    agent_id, display_name, manual_status,
                    work_hours_start, work_hours_end, last_heartbeat_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    default["agent_id"],
                    default["display_name"],
                    default["manual_status"],
                    default["work_hours_start"],
                    default["work_hours_end"],
                    default["last_heartbeat_at"],
                    default["updated_at"],
                ),
            )

    @staticmethod
    def _row_to_ticket(row: sqlite3.Row) -> dict[str, Any]:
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

    async def get_presence(self) -> dict[str, Any]:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM agent_presence WHERE agent_id = ?",
                (PRIMARY_AGENT_ID,),
            ).fetchone()
        if row is None:
            self._ensure_default_presence()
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
        with self._db_lock, self._conn:
            self._conn.execute(
                """
                UPDATE agent_presence
                   SET display_name = ?, manual_status = ?,
                       work_hours_start = ?, work_hours_end = ?, updated_at = ?
                 WHERE agent_id = ?
                """,
                (next_name, next_status, next_start, next_end, ts, PRIMARY_AGENT_ID),
            )
        return await self.get_presence()

    async def touch_heartbeat(self) -> int:
        ts = now_ms()
        with self._db_lock, self._conn:
            self._conn.execute(
                "UPDATE agent_presence SET last_heartbeat_at = ? WHERE agent_id = ?",
                (ts, PRIMARY_AGENT_ID),
            )
        return ts

    async def create_agent_session(
        self, token_hash: str, *, device_label: str = "", expires_at: int
    ) -> dict[str, Any]:
        ts = now_ms()
        sid = uuid4().hex
        label = (device_label or "")[:80]
        with self._db_lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO agent_sessions (
                    session_id, token_hash, device_label, expires_at, created_at, last_used_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (sid, token_hash, label, int(expires_at), ts, ts),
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
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM agent_sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            if int(row["expires_at"]) <= ts:
                with self._conn:
                    self._conn.execute("DELETE FROM agent_sessions WHERE session_id = ?", (row["session_id"],))
                return None
            with self._conn:
                self._conn.execute(
                    "UPDATE agent_sessions SET last_used_at = ? WHERE session_id = ?",
                    (ts, row["session_id"]),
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
        with self._db_lock, self._conn:
            cur = self._conn.execute("DELETE FROM agent_sessions WHERE token_hash = ?", (token_hash,))
            return cur.rowcount > 0

    async def cleanup_expired_sessions(self) -> int:
        ts = now_ms()
        with self._db_lock, self._conn:
            cur = self._conn.execute("DELETE FROM agent_sessions WHERE expires_at <= ?", (ts,))
            return cur.rowcount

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
        with self._db_lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO handoff_tickets (
                    ticket_id, conversation_id, owner_id, status, trigger_source,
                    reason, summary_snapshot, contact_info, agent_note,
                    notify_count, last_notified_at, created_at, accepted_at, closed_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 0, NULL, ?, ?, ?, ?)
                """,
                (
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
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM handoff_tickets WHERE ticket_id = ?",
                (tid,),
            ).fetchone()
        return self._row_to_ticket(row)

    async def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM handoff_tickets WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
        return self._row_to_ticket(row) if row is not None else None

    async def get_active_ticket_for_conv(self, conversation_id: str) -> dict[str, Any] | None:
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT * FROM handoff_tickets
                 WHERE conversation_id = ? AND status IN ('pending', 'active')
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                (conversation_id,),
            ).fetchone()
        return self._row_to_ticket(row) if row is not None else None

    async def get_latest_ticket_for_conv(self, conversation_id: str) -> dict[str, Any] | None:
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT * FROM handoff_tickets
                 WHERE conversation_id = ?
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                (conversation_id,),
            ).fetchone()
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
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM handoff_tickets WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
            if row is None:
                raise StoreError(404, "ticket_not_found")
            cur = self._row_to_ticket(row)
            next_status = status if status is not None else cur["status"]
            if next_status not in VALID_TICKET_STATUSES:
                raise StoreError(422, "invalid_ticket_status")
            next_reason = reason[:200] if reason is not None else cur["reason"]
            next_contact = contact_info[:120] if contact_info is not None else cur["contact_info"]
            next_note = agent_note[:2000] if agent_note is not None else cur["agent_note"]
            next_notify = int(notify_count) if notify_count is not None else cur["notify_count"]
            next_notified_at = int(last_notified_at) if last_notified_at is not None else cur["last_notified_at"]
            next_accepted_at = int(accepted_at) if accepted_at is not None else cur["accepted_at"]
            next_closed_at = int(closed_at) if closed_at is not None else cur["closed_at"]
            next_updated = now_ms() if touch else cur["updated_at"]
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE handoff_tickets
                       SET status = ?, reason = ?, contact_info = ?, agent_note = ?,
                           notify_count = ?, last_notified_at = ?,
                           accepted_at = ?, closed_at = ?, updated_at = ?
                     WHERE ticket_id = ?
                    """,
                    (
                        next_status,
                        next_reason,
                        next_contact,
                        next_note,
                        next_notify,
                        next_notified_at,
                        next_accepted_at,
                        next_closed_at,
                        next_updated,
                        ticket_id,
                    ),
                )
            updated_row = self._conn.execute(
                "SELECT * FROM handoff_tickets WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
        return self._row_to_ticket(updated_row)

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
                where = "t.status = ?"
                params.append(status)

        with self._db_lock:
            rows = self._conn.execute(
                f"""
                SELECT t.*
                  FROM handoff_tickets t
                  JOIN conversations c ON c.conversation_id = t.conversation_id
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
                 LIMIT ?
                """,
                [*params, max_items],
            ).fetchall()
        return [self._row_to_ticket(r) for r in rows]

    async def count_tickets_by_status(self) -> dict[str, int]:
        counts = {"pending": 0, "active": 0, "offline_message": 0, "resolved": 0, "cancelled": 0}
        with self._db_lock:
            rows = self._conn.execute(
                """
                SELECT t.status, COUNT(*) AS cnt
                  FROM handoff_tickets t
                  JOIN conversations c ON c.conversation_id = t.conversation_id
                 WHERE c.deleted_at IS NULL
                 GROUP BY t.status
                """
            ).fetchall()
        for r in rows:
            if r["status"] in counts:
                counts[r["status"]] = int(r["cnt"])
        return counts

    async def count_recent_tickets_by_owner(self, owner_id: str, *, since_ms: int) -> int:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM handoff_tickets WHERE owner_id = ? AND created_at >= ?",
                (owner_id, int(since_ms)),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    async def list_pending_timeout_candidates(self, *, created_before_ms: int) -> list[dict[str, Any]]:
        with self._db_lock:
            rows = self._conn.execute(
                """
                SELECT t.*
                  FROM handoff_tickets t
                  JOIN conversations c ON c.conversation_id = t.conversation_id
                 WHERE c.deleted_at IS NULL
                   AND t.status = 'pending'
                   AND t.created_at <= ?
                   AND t.notify_count < 2
                """,
                (int(created_before_ms),),
            ).fetchall()
        return [self._row_to_ticket(r) for r in rows]

    async def list_idle_active_candidates(self, *, updated_before_ms: int) -> list[dict[str, Any]]:
        with self._db_lock:
            rows = self._conn.execute(
                """
                SELECT t.*
                  FROM handoff_tickets t
                  JOIN conversations c ON c.conversation_id = t.conversation_id
                 WHERE c.deleted_at IS NULL
                   AND t.status = 'active'
                   AND t.updated_at <= ?
                """,
                (int(updated_before_ms),),
            ).fetchall()
        return [self._row_to_ticket(r) for r in rows]

    async def close_open_tickets_for_conv(self, conversation_id: str, *, status: str = "cancelled") -> int:
        ts = now_ms()
        with self._db_lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE handoff_tickets
                   SET status = ?, closed_at = COALESCE(closed_at, ?), updated_at = ?
                 WHERE conversation_id = ? AND status IN ('pending', 'active')
                """,
                (status, ts, ts, conversation_id),
            )
            return cur.rowcount
