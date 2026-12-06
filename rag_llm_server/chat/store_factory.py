"""可插拔会话存储工厂：按 CHAT_STORE_BACKEND 装配 sqlite / memory / postgres。"""

from __future__ import annotations

from pathlib import Path

from config import settings

from .postgres_store import PostgresConversationStore
from .repository import ConversationStore, InMemoryConversationStore
from .sqlite_store import SQLiteConversationStore


def create_conversation_store(
    backend: str | None = None,
    *,
    db_path: str | Path | None = None,
    **overrides,
) -> ConversationStore:
    selected = (backend or settings.CHAT_STORE_BACKEND or "sqlite").strip().lower()

    if selected == "memory":
        return InMemoryConversationStore(
            max_events=int(overrides.get("max_events", 256)),
            ttl=int(overrides.get("ttl", 3600)),
            max_conversations=int(overrides.get("max_conversations", settings.CHAT_HOT_MAX_CONVERSATIONS)),
            max_turns=int(overrides.get("max_turns", settings.CHAT_MAX_TURNS)),
        )

    if selected == "sqlite":
        resolved_path = db_path if db_path is not None else settings.CHAT_DB_PATH
        return SQLiteConversationStore(
            resolved_path,
            max_events=int(overrides.get("max_events", 256)),
            max_hot_conversations=int(overrides.get("max_hot_conversations", settings.CHAT_HOT_MAX_CONVERSATIONS)),
            max_turns=int(overrides.get("max_turns", settings.CHAT_MAX_TURNS)),
        )

    if selected in {"postgres", "postgresql"}:
        return PostgresConversationStore.from_settings(**overrides)

    raise ValueError(
        f"Unsupported CHAT_STORE_BACKEND={selected!r}; expected one of 'sqlite', 'memory', 'postgres'."
    )
