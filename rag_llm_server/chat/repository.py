from __future__ import annotations

import asyncio
import base64
from collections import deque
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import hashlib
import json
import re
import secrets
import time
from time import monotonic
from typing import Any, Protocol
from uuid import uuid4

from config import settings


DEFAULT_TITLE = "新对话"
_GREETING_PREFIX_RE = re.compile(
    r"^(?:(?:你好|您好|哈喽|嗨|请问一下|请问|麻烦问一下|麻烦问下|麻烦|帮我问一下|帮我查一下|帮我看看|我想问一下|我想问)[，,。！!：:\s]*)+"
)
_TRAILING_PUNCT_RE = re.compile(r"[？?。！!，,；;：:…\s]+$")
_LLM_TITLE_PREFIX_RE = re.compile(r"^(?:标题|对话标题|会话标题)\s*[:：]\s*")
_LLM_TITLE_STRIP_CHARS = "\"'“”‘’「」『』《》【】*_`~# \t\r\n"


def now_ms() -> int:
    return int(time.time() * 1000)


def hash_owner_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def build_preview(text: str, max_len: int = 80) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[:max_len].rstrip()


def build_fallback_title(user_text: str, max_len: int = 18) -> str:
    collapsed = re.sub(r"\s+", " ", (user_text or "")).strip()
    if not collapsed:
        return DEFAULT_TITLE
    candidate = _GREETING_PREFIX_RE.sub("", collapsed).strip()
    candidate = _TRAILING_PUNCT_RE.sub("", candidate).strip()
    if len(candidate) < 2:
        candidate = _TRAILING_PUNCT_RE.sub("", collapsed).strip() or collapsed
    if len(candidate) <= max_len:
        return candidate
    return candidate[:max_len].rstrip()


def sanitize_manual_title(raw: str, max_len: int = 60) -> str:
    cleaned = re.sub(r"\s+", " ", (raw or "")).strip()
    if not cleaned:
        raise StoreError(422, "invalid_title")
    if len(cleaned) > max_len:
        raise StoreError(422, "title_too_long", max_length=max_len)
    return cleaned


def sanitize_llm_title(raw: str, max_len: int = 24) -> str:
    first_line = next((line.strip() for line in (raw or "").splitlines() if line.strip()), "")
    cleaned = _LLM_TITLE_PREFIX_RE.sub("", first_line)
    cleaned = cleaned.strip(_LLM_TITLE_STRIP_CHARS)
    cleaned = _TRAILING_PUNCT_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) < 2:
        return ""
    return cleaned[:max_len].rstrip()


def encode_cursor(pinned: bool, updated_at: int, cid: str) -> str:
    payload = json.dumps(
        {"p": 1 if pinned else 0, "u": int(updated_at), "id": cid},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[int, int, str]:
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode((cursor + padding).encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        pinned = int(data["p"])
        updated_at = int(data["u"])
        cid = str(data["id"])
        if pinned not in (0, 1) or updated_at < 0 or not cid:
            raise ValueError("invalid cursor fields")
        return pinned, updated_at, cid
    except Exception as exc:
        raise StoreError(422, "invalid_cursor") from exc


class StoreError(Exception):
    def __init__(self, status: int, code: str, **fields):
        self.status = status
        self.detail = {"code": code, **fields}


@dataclass
class Voice:
    id: str
    room_id: str
    task_id: str
    user_id: str
    status: str = "ready"
    playback: str = "idle"
    round_id: int = -1
    event_time: int = -1
    welcome_after_turns: int | None = None
    welcome_text: str = "你好，我是暴龙产品顾问，数码家电、服饰鞋包、美妆生鲜等全类目选品、活动优惠和物流售后都能帮你解答，想先了解哪块？"


@dataclass(frozen=True)
class Accepted:
    turn_id: str
    created: bool = True
    cancelled_id: str | None = None
    stop_voice_id: str | None = None
    speak_voice_id: str | None = None


@dataclass
class Conversation:
    owner: str
    title: str = DEFAULT_TITLE
    title_source: str = "default"
    pinned: bool = False
    last_message_preview: str = ""
    has_voice: bool = False
    service_mode: str = "ai"  # ai | handoff_pending | human_active
    active_ticket_id: str | None = None
    unread_for_agent: int = 0
    memory_store_id: str | None = None
    rolling_summary: str = ""
    summary_upto_turn_order: int = 0
    memory_state: dict[str, Any] = field(default_factory=dict)
    created_at: int = field(default_factory=now_ms)
    updated_at: int = field(default_factory=now_ms)
    deleted_at: int | None = None
    touched: float = field(default_factory=monotonic)
    active: str | None = None
    seq: int = 0
    turns: dict = field(default_factory=dict)
    keys: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)
    voices: dict[str, Voice] = field(default_factory=dict)
    events: deque = field(default_factory=deque)


def build_llm_history_from_turns(turns: list[dict], window: int) -> list[dict]:
    """将统一时间线 turns（兼容 AI 问答、人工消息、顾客连发与系统分隔条）转换为严格 role 交替的 LLM 历史。"""
    completed = [
        t
        for t in turns
        if t.get("status") == "completed" and t.get("responder_type", "ai") != "system"
    ]
    completed.sort(key=lambda t: int(t.get("turn_order") or 0))
    raw_messages: list[dict[str, str]] = []
    for t in completed:
        rtype = t.get("responder_type", "ai")
        user_text = (t.get("user_text") or "").strip()
        assistant_text = (t.get("assistant_text") or "").strip()
        if rtype == "user_only":
            if user_text:
                raw_messages.append({"role": "user", "content": user_text})
        elif rtype == "human":
            if assistant_text:
                sender = (t.get("sender_name") or "人工顾问").strip()
                raw_messages.append({"role": "assistant", "content": f"[{sender}已回复] {assistant_text}"})
        else:
            if user_text:
                raw_messages.append({"role": "user", "content": user_text})
            if assistant_text:
                raw_messages.append({"role": "assistant", "content": assistant_text})

    # 合并相邻同角色消息，避免人工/顾客连发造成 LLM API role 顺序异常
    merged: list[dict[str, str]] = []
    for msg in raw_messages:
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1]["content"] = f"{merged[-1]['content']}\n{msg['content']}"
        else:
            merged.append(dict(msg))

    max_msgs = max(2, int(window) * 2)
    trimmed = merged[-max_msgs:]
    while len(trimmed) > 1 and trimmed[0]["role"] == "assistant":
        trimmed.pop(0)
    return trimmed


def conversation_summary(cid: str, s: Conversation) -> dict:
    return {
        "conversation_id": cid,
        "title": s.title,
        "title_source": s.title_source,
        "pinned": bool(s.pinned),
        "last_message_preview": s.last_message_preview,
        "turn_count": len(s.turns),
        "has_voice": bool(s.has_voice),
        "is_generating": s.active is not None,
        "service_mode": s.service_mode,
        "active_ticket_id": s.active_ticket_id,
        "unread_for_agent": int(s.unread_for_agent),
        "memory_store_id": s.memory_store_id,
        "created_at": s.created_at,
        "updated_at": s.updated_at,
    }


def conversation_snapshot(cid: str, s: Conversation) -> dict:
    return {
        "conversation_id": cid,
        "title": s.title,
        "title_source": s.title_source,
        "pinned": bool(s.pinned),
        "last_message_preview": s.last_message_preview,
        "turn_count": len(s.turns),
        "has_voice": bool(s.has_voice),
        "service_mode": s.service_mode,
        "active_ticket_id": s.active_ticket_id,
        "unread_for_agent": int(s.unread_for_agent),
        "memory_store_id": s.memory_store_id,
        "rolling_summary": s.rolling_summary,
        "created_at": s.created_at,
        "updated_at": s.updated_at,
        "active_turn_id": s.active,
        "last_event_seq": s.seq,
        "turns": deepcopy(list(s.turns.values())),
        "pending_voice": deepcopy(list(s.pending.values())),
        "voice_sessions": [asdict(v) for v in s.voices.values()],
    }


class ConversationStore(Protocol):
    memory: Any
    handoff: Any
    async def startup(self) -> None: ...
    async def close(self) -> None: ...
    async def resolve_owner(self, token: str | None, *, create_if_missing: bool = False) -> tuple[str, str]: ...
    async def create(self, owner: str, *, title: str | None = None, memory_store_id: str | None = None) -> str: ...
    async def authorize(self, cid: str, owner: str) -> None: ...
    async def owner_of(self, cid: str) -> str: ...
    async def list_conversations(
        self, owner: str, *, q: str = "", limit: int = 30, cursor: str | None = None
    ) -> dict: ...
    async def update_conversation(
        self,
        cid: str,
        *,
        title: str | None = None,
        title_source: str | None = None,
        pinned: bool | None = None,
        only_if_title_source_not: str | None = None,
    ) -> dict: ...
    async def delete_conversation(self, cid: str) -> tuple[str | None, list[Voice]]: ...
    async def snapshot(self, cid: str) -> dict: ...
    async def turn_status(self, cid: str, tid: str) -> str | None: ...
    async def is_active(self, cid: str, tid: str) -> bool: ...
    async def wait_for_turn(self, cid: str, tid: str, timeout: float) -> dict: ...
    async def history(self, cid: str, *, limit: int | None = None) -> list[dict]: ...
    async def completed_turns(self, cid: str) -> list[dict]: ...
    async def recent_owner_episodes(
        self, owner: str, *, exclude_cid: str | None = None, limit: int = 6
    ) -> list[dict[str, Any]]: ...
    async def get_conversation_memory(self, cid: str) -> dict[str, Any]: ...
    async def save_conversation_memory(
        self,
        cid: str,
        *,
        memory_store_id: str | None = None,
        rolling_summary: str | None = None,
        summary_upto_turn_order: int | None = None,
        state: dict[str, Any] | None = None,
        only_if_summary_upto_lte: int | None = None,
    ) -> dict[str, Any]: ...
    async def accept(self, cid: str, content: str, kind: str, key: str | None, *,
                     replace_id: str | None = None, voice_id: str | None = None,
                     pending_id: str | None = None, attachments: list[dict] | None = None) -> Accepted | None: ...
    async def append(self, cid: str, tid: str, text: str) -> bool: ...
    async def set_turn_route(self, cid: str, tid: str, route_tier: str, thinking: bool) -> bool: ...
    async def finish(self, cid: str, tid: str, status: str, error: str | None = None, *,
                     suggested_action: dict | None = None) -> bool: ...
    async def set_service_mode(
        self,
        cid: str,
        service_mode: str,
        *,
        active_ticket_id: str | None = None,
        clear_unread: bool = False,
        event_name: str | None = None,
        event_payload: dict | None = None,
    ) -> dict: ...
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
    ) -> tuple[dict, bool]: ...
    async def clear_unread_for_agent(self, cid: str) -> None: ...
    async def cancel_active_and_stop_voices(self, cid: str) -> tuple[str | None, list[Voice]]: ...
    async def events(self, cid: str, after: int, wait: float = 0) -> list[dict]: ...
    async def voice_create(self, cid: str) -> Voice: ...
    async def voice_find(self, vid: str) -> tuple[str, Voice]: ...
    async def voice_transition(self, cid: str, vid: str, allowed: tuple[str, ...], status: str) -> Voice: ...
    async def voice_state(self, cid: str, vid: str, task: str, rid: int, at: int, state: str) -> None: ...
    async def voice_begin_stop(self, cid: str, vid: str) -> tuple[Voice, str | None]: ...


class InMemoryConversationStore:
    """Atomic short state operations under one asyncio condition. No I/O under the lock."""

    def __init__(self, max_events=256, ttl=3600, max_conversations=128, max_turns=100):
        from .handoff_store import InMemoryHandoffRepo
        from .memory_store import InMemoryMemoryStoreRepo

        self._changed = asyncio.Condition()
        self._owners_by_hash: dict[str, str] = {}
        self._sessions: dict[str, Conversation] = {}
        self._voice_to_session: dict[str, str] = {}
        self._max_events = max_events
        self._ttl = ttl
        self._max_conversations = max_conversations
        self._max_turns = max_turns
        self.memory = InMemoryMemoryStoreRepo(project_name=settings.CHAT_MEMORY_PROJECT_NAME)
        self.handoff = InMemoryHandoffRepo()

    async def startup(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def _purge(self):
        now = monotonic()
        for cid, session in list(self._sessions.items()):
            if (
                not session.active
                and session.service_mode == "ai"
                and all(v.status == "closed" for v in session.voices.values())
            ):
                if now - session.touched >= self._ttl:
                    for vid in session.voices:
                        self._voice_to_session.pop(vid, None)
                    del self._sessions[cid]

    def _session(self, cid: str) -> Conversation:
        session = self._sessions.get(cid)
        if session is None or session.deleted_at is not None:
            raise StoreError(404, "conversation_not_found")
        return session

    def _emit(self, session: Conversation, name: str, **data):
        session.seq += 1
        session.touched = monotonic()
        session.events.append({"event_seq": session.seq, "event": name, **data})
        while len(session.events) > self._max_events:
            session.events.popleft()
        self._changed.notify_all()

    async def resolve_owner(self, token: str | None, *, create_if_missing: bool = False) -> tuple[str, str]:
        async with self._changed:
            if not token:
                if not create_if_missing:
                    raise StoreError(401, "invalid_token")
                new_token = secrets.token_urlsafe(32)
                owner_id = uuid4().hex
                self._owners_by_hash[hash_owner_token(new_token)] = owner_id
                return owner_id, new_token
            owner_id = self._owners_by_hash.get(hash_owner_token(token))
            if owner_id is None:
                raise StoreError(401, "invalid_token")
            return owner_id, token

    async def create(
        self, owner: str, *, title: str | None = None, memory_store_id: str | None = None
    ) -> str:
        if memory_store_id:
            await self.memory.get_store(owner, memory_store_id)
        async with self._changed:
            self._purge()
            if len(self._sessions) >= self._max_conversations:
                raise StoreError(503, "conversation_capacity")
            cid = uuid4().hex
            ts = now_ms()
            if title is not None:
                cleaned_title = sanitize_manual_title(title)
                title_source = "manual"
            else:
                cleaned_title = DEFAULT_TITLE
                title_source = "default"
            self._sessions[cid] = Conversation(
                owner=owner,
                title=cleaned_title,
                title_source=title_source,
                memory_store_id=memory_store_id,
                created_at=ts,
                updated_at=ts,
            )
        if memory_store_id:
            await self.memory.adjust_session_count(owner, memory_store_id, +1)
        return cid

    async def authorize(self, cid: str, owner: str) -> None:
        async with self._changed:
            self._purge()
            session = self._session(cid)
            if not secrets.compare_digest(session.owner, owner):
                raise StoreError(404, "conversation_not_found")
            session.touched = monotonic()

    async def owner_of(self, cid: str) -> str:
        async with self._changed:
            return self._session(cid).owner

    async def list_conversations(
        self, owner: str, *, q: str = "", limit: int = 30, cursor: str | None = None
    ) -> dict:
        limit = max(1, min(int(limit), 100))
        keyword = (q or "").strip().casefold()
        cursor_tuple = decode_cursor(cursor) if cursor else None

        async with self._changed:
            self._purge()
            matched: list[tuple[tuple[int, int, str], dict]] = []
            for cid, s in self._sessions.items():
                if s.deleted_at is not None or not secrets.compare_digest(s.owner, owner):
                    continue
                if keyword:
                    in_meta = (
                        keyword in s.title.casefold()
                        or keyword in s.last_message_preview.casefold()
                    )
                    in_turns = any(
                        keyword in (t.get("user_text") or "").casefold()
                        or keyword in (t.get("assistant_text") or "").casefold()
                        for t in s.turns.values()
                    )
                    if not (in_meta or in_turns):
                        continue
                sort_key = (1 if s.pinned else 0, s.updated_at, cid)
                matched.append((sort_key, conversation_summary(cid, s)))

            matched.sort(key=lambda item: item[0], reverse=True)
            total = len(matched)
            if cursor_tuple is not None:
                matched = [item for item in matched if item[0] < cursor_tuple]

            page = matched[:limit]
            has_more = len(matched) > limit
            items = [summary for _, summary in page]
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
            s = self._session(cid)
            if only_if_title_source_not is not None and s.title_source == only_if_title_source_not:
                return conversation_summary(cid, s)
            changed = False
            if title is not None:
                cleaned = sanitize_manual_title(title)
                if s.title != cleaned or (title_source and s.title_source != title_source):
                    s.title = cleaned
                    s.title_source = title_source or "manual"
                    changed = True
            if pinned is not None and s.pinned != bool(pinned):
                s.pinned = bool(pinned)
                changed = True
            summary = conversation_summary(cid, s)
            if changed:
                self._emit(s, "conversation.updated", conversation=deepcopy(summary))
            return summary

    async def delete_conversation(self, cid: str) -> tuple[str | None, list[Voice]]:
        mounted_store_id: str | None = None
        owner_id = ""
        async with self._changed:
            s = self._session(cid)
            owner_id = s.owner
            mounted_store_id = s.memory_store_id
            s.deleted_at = now_ms()
            cancelled_turn = s.active
            if cancelled_turn and cancelled_turn in s.turns:
                s.turns[cancelled_turn]["status"] = "cancelled"
            s.active = None
            active_voices: list[Voice] = []
            for vid, voice in s.voices.items():
                if voice.status != "closed":
                    active_voices.append(deepcopy(voice))
                    voice.status = "closed"
                    voice.playback = "idle"
                self._voice_to_session.pop(vid, None)
            self._sessions.pop(cid, None)
            self._changed.notify_all()
        if mounted_store_id:
            await self.memory.adjust_session_count(owner_id, mounted_store_id, -1)
        await self.handoff.close_open_tickets_for_conv(cid, status="cancelled")
        return cancelled_turn, active_voices

    async def snapshot(self, cid: str) -> dict:
        async with self._changed:
            s = self._session(cid)
            return conversation_snapshot(cid, s)

    async def turn_status(self, cid: str, tid: str) -> str | None:
        async with self._changed:
            s = self._sessions.get(cid)
            if s is None or s.deleted_at is not None:
                return None
            turn = s.turns.get(tid)
            return turn["status"] if turn else None

    async def is_active(self, cid: str, tid: str) -> bool:
        async with self._changed:
            s = self._sessions.get(cid)
            return s is not None and s.deleted_at is None and s.active == tid

    async def wait_for_turn(self, cid: str, tid: str, timeout: float) -> dict:
        async with self._changed:
            turn = self._session(cid).turns.get(tid)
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
            return build_llm_history_from_turns(list(self._session(cid).turns.values()), window)

    async def completed_turns(self, cid: str) -> list[dict]:
        async with self._changed:
            turns = [deepcopy(t) for t in self._session(cid).turns.values() if t["status"] == "completed"]
            turns.sort(key=lambda t: int(t.get("turn_order") or 0))
            return turns

    async def recent_owner_episodes(
        self, owner: str, *, exclude_cid: str | None = None, limit: int = 6
    ) -> list[dict[str, Any]]:
        async with self._changed:
            candidates = []
            for cid, s in self._sessions.items():
                if s.deleted_at is not None or not secrets.compare_digest(s.owner, owner):
                    continue
                if exclude_cid and cid == exclude_cid:
                    continue
                done = [t for t in s.turns.values() if t["status"] == "completed"]
                if not done:
                    continue
                done.sort(key=lambda t: int(t.get("turn_order") or 0))
                candidates.append((s.updated_at, cid, s, done))
            candidates.sort(key=lambda item: item[0], reverse=True)
            episodes: list[dict[str, Any]] = []
            for _, cid, s, done in candidates[: max(1, int(limit))]:
                episodes.append({
                    "conversation_id": cid,
                    "title": s.title,
                    "updated_at": s.updated_at,
                    "rolling_summary": s.rolling_summary,
                    "turns": [
                        {
                            "turn_order": int(t.get("turn_order") or 0),
                            "user_text": t["user_text"],
                            "assistant_text": t["assistant_text"],
                        }
                        for t in done[-4:]
                    ],
                })
            return episodes

    async def get_conversation_memory(self, cid: str) -> dict[str, Any]:
        async with self._changed:
            s = self._session(cid)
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
            s = self._session(cid)
            owner_id = s.owner
            if memory_store_id is not None and memory_store_id != s.memory_store_id:
                old_store = s.memory_store_id
                new_store = memory_store_id
                s.memory_store_id = memory_store_id
            if rolling_summary is not None:
                allow_summary = (
                    only_if_summary_upto_lte is None
                    or s.summary_upto_turn_order <= only_if_summary_upto_lte
                )
                if allow_summary:
                    s.rolling_summary = rolling_summary
                    if summary_upto_turn_order is not None:
                        s.summary_upto_turn_order = int(summary_upto_turn_order)
            elif summary_upto_turn_order is not None:
                s.summary_upto_turn_order = max(s.summary_upto_turn_order, int(summary_upto_turn_order))
            if state is not None:
                s.memory_state = deepcopy(state)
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
            s = self._session(cid)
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
                    self._emit(s, "voice.input_pending", draft=deepcopy(draft))
                    return None
                raise StoreError(409, "turn_busy", active_turn_id=s.active)
            if len(s.turns) >= self._max_turns:
                raise StoreError(409, "turn_capacity")
            old = s.turns.get(replace_id)
            stop_voice = old["voice_session_id"] if old else None
            if not stop_voice and kind == "text":
                stop_voice = next((v.id for v in s.voices.values()
                                   if v.status == "active" and v.playback == "speaking"), None)
            if old:
                old["status"] = "cancelled"
                self._emit(s, "turn.cancelled", turn_id=replace_id)
            if pending_id:
                content = s.pending.pop(pending_id)["content"]
            tid = uuid4().hex
            ts = now_ms()
            turn: dict[str, Any] = {
                "turn_id": tid,
                "turn_order": len(s.turns) + 1,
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
            s.updated_at = ts
            s.last_message_preview = build_preview(content)
            if kind == "voice":
                s.has_voice = True
            if turn["turn_order"] == 1 and s.title_source == "default":
                s.title = build_fallback_title(content)
                s.title_source = "fallback"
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
            s = self._session(cid)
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
            s = self._session(cid)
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
            turn["status"] = status
            turn["updated_at"] = ts
            if error:
                turn["error"] = error
            if suggested_action is not None:
                turn["suggested_action"] = deepcopy(suggested_action)
            s.active = None
            s.updated_at = ts
            s.last_message_preview = build_preview(turn["assistant_text"] or turn["user_text"])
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
            s = self._session(cid)
            s.service_mode = service_mode
            s.active_ticket_id = active_ticket_id
            if clear_unread:
                s.unread_for_agent = 0
            s.updated_at = now_ms()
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
            s = self._session(cid)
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
            s.updated_at = ts
            preview_source = user_text or assistant_text
            if responder_type != "system" and preview_source:
                s.last_message_preview = build_preview(preview_source)
            if turn_order == 1 and s.title_source == "default" and user_text:
                s.title = build_fallback_title(user_text)
                s.title_source = "fallback"
            if increment_unread:
                s.unread_for_agent += 1
            if clear_unread:
                s.unread_for_agent = 0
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
            s = self._session(cid)
            s.unread_for_agent = 0

    async def cancel_active_and_stop_voices(self, cid: str) -> tuple[str | None, list[Voice]]:
        async with self._changed:
            s = self._session(cid)
            ts = now_ms()
            cancelled = s.active
            if cancelled and cancelled in s.turns:
                s.turns[cancelled]["status"] = "cancelled"
                s.turns[cancelled]["updated_at"] = ts
                s.active = None
                self._emit(s, "turn.cancelled", turn_id=cancelled)
            active_voices: list[Voice] = []
            for voice in s.voices.values():
                if voice.status != "closed":
                    active_voices.append(deepcopy(voice))
                    voice.status = "closed"
                    voice.playback = "idle"
                    self._emit(s, "voice.session", voice=asdict(voice))
            return cancelled, active_voices

    async def events(self, cid, after, wait=0):
        async with self._changed:
            s = self._session(cid)

            def batch():
                current = self._session(cid)
                if after > current.seq or (current.events and after < current.events[0]["event_seq"] - 1):
                    raise StoreError(409, "snapshot_required")
                return [e for e in current.events if e["event_seq"] > after]

            items = batch()
            if not items and wait:
                try:
                    await asyncio.wait_for(
                        self._changed.wait_for(lambda: cid not in self._sessions or s.seq > after),
                        wait,
                    )
                except TimeoutError:
                    pass
                items = batch()
            return deepcopy(items)

    async def voice_create(self, cid):
        async with self._changed:
            s = self._session(cid)
            if s.service_mode == "human_active":
                raise StoreError(409, "human_active_voice_disabled")
            if len(s.voices) >= 32:
                raise StoreError(409, "voice_capacity")
            if any(v.status != "closed" for v in s.voices.values()):
                raise StoreError(409, "voice_session_exists")
            vid = uuid4().hex
            voice = Voice(vid, f"room_{vid}", f"task_{vid}", f"user_{vid}")
            s.voices[vid] = voice
            s.has_voice = True
            s.updated_at = now_ms()
            self._voice_to_session[vid] = cid
            self._emit(s, "voice.session", voice=asdict(voice))
            return deepcopy(voice)

    async def voice_find(self, vid):
        async with self._changed:
            cid = self._voice_to_session.get(vid)
            if not cid:
                raise StoreError(404, "voice_session_not_found")
            return cid, deepcopy(self._session(cid).voices[vid])

    async def voice_transition(self, cid, vid, allowed, status):
        async with self._changed:
            s = self._session(cid)
            voice = s.voices.get(vid)
            if not voice:
                raise StoreError(404, "voice_session_not_found")
            if voice.status not in allowed:
                raise StoreError(409, "voice_state_changed")
            voice.status = status
            if status == "active" and voice.welcome_after_turns is None:
                voice.welcome_after_turns = len(s.turns)
            if status in {"closing", "closed"}:
                voice.playback = "idle"
            self._emit(s, "voice.session", voice=asdict(voice))
            return deepcopy(voice)

    async def voice_begin_stop(self, cid, vid):
        async with self._changed:
            s = self._session(cid)
            voice = s.voices.get(vid)
            if not voice:
                raise StoreError(404, "voice_session_not_found")
            if voice.status == "closed":
                return deepcopy(voice), None
            if voice.status not in {"ready", "active", "stop_failed"}:
                raise StoreError(409, "voice_state_changed")
            voice.status = "closed" if voice.status == "ready" else "closing"
            voice.playback = "idle"
            self._emit(s, "voice.session", voice=asdict(voice))
            turn = s.turns.get(s.active)
            cancelled = None
            if turn and turn["voice_session_id"] == vid:
                cancelled = s.active
                turn["status"] = "cancelled"
                s.active = None
                self._emit(s, "turn.cancelled", turn_id=cancelled)
            return deepcopy(voice), cancelled

    async def voice_state(self, cid, vid, task, rid, at, state):
        async with self._changed:
            s = self._session(cid)
            voice = s.voices[vid]
            if voice.task_id != task:
                raise StoreError(409, "voice_task_mismatch")
            if voice.status not in {"active", "starting"}:
                raise StoreError(409, "voice_not_active")
            if (rid, at) <= (voice.round_id, voice.event_time):
                return
            voice.round_id, voice.event_time, voice.playback = rid, at, state
            self._emit(s, "voice.state", voice=asdict(voice))
