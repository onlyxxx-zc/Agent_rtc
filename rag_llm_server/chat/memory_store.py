"""参考火山方舟（Volcengine Ark）Memory Store API 字段与语义设计的本地持久化记忆库。

核心资源与字段对齐 Ark 官方文档：
- MemoryStore（记忆库容器）：
  id (`memstore-...`), type (`memory_store`), name (1-64 chars), description (<= 2048 bytes),
  metadata (<= 64 keys, str->str, <= 8192 bytes), memory_count, storage_bytes, session_count,
  mountable, usage_ready, project_name, created_by (`user_actor`), created_at / updated_at (RFC 3339 UTC).
- Memory（带路径的记忆条目）：
  id (`mem-...`), type (`memory` / 列表折叠项 `memory_prefix`), memory_store_id, path (`/...(.md|.txt)`),
  content (<= 100 KiB, 仅详情接口返回), content_sha256, content_size_bytes, memory_version_id,
  created_by (`user_actor` | `session_actor`), created_at / updated_at (RFC 3339 UTC).

同时提供：
- InMemoryMemoryStoreRepo（配合 InMemoryConversationStore）
- SQLiteMemoryStoreRepo（共享 SQLite WAL 连接，与 SQLiteConversationStore 持久化到同一 DB）
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
import threading
import time
from typing import Any
from uuid import uuid4

from .repository import StoreError


MAX_STORES_PER_OWNER = 300
MAX_MEMORIES_PER_STORE = 2000
MAX_STORE_NAME_CHARS = 64
MAX_STORE_DESC_BYTES = 2048
MAX_METADATA_KEYS = 64
MAX_METADATA_BYTES = 8192
MAX_MEMORY_PATH_BYTES = 1024
MAX_MEMORY_CONTENT_BYTES = 102400  # 100 KiB
MAX_BATCH_ITEMS = 100
MAX_BATCH_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MiB

_FORBIDDEN_PATH_CHARS_RE = re.compile(r"[\x00-\x1f\x7f%;?]")

MEMORY_SQLITE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memory_stores (
    memory_store_id    TEXT PRIMARY KEY,
    owner_id           TEXT NOT NULL REFERENCES chat_owners(owner_id),
    name               TEXT NOT NULL,
    description        TEXT NOT NULL DEFAULT '',
    metadata_json      TEXT NOT NULL DEFAULT '{}',
    project_name       TEXT NOT NULL DEFAULT 'default',
    memory_count       INTEGER NOT NULL DEFAULT 0,
    storage_bytes      INTEGER NOT NULL DEFAULT 0,
    session_count      INTEGER NOT NULL DEFAULT 0,
    mountable          INTEGER NOT NULL DEFAULT 1,
    usage_ready        INTEGER NOT NULL DEFAULT 1,
    created_by_type    TEXT NOT NULL DEFAULT 'user_actor',
    created_by_user_id TEXT NOT NULL,
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memstores_owner_created
    ON memory_stores(owner_id, created_at DESC, memory_store_id DESC);

CREATE TABLE IF NOT EXISTS memories (
    memory_id             TEXT PRIMARY KEY,
    memory_store_id       TEXT NOT NULL REFERENCES memory_stores(memory_store_id) ON DELETE CASCADE,
    path                  TEXT NOT NULL,
    content               TEXT NOT NULL DEFAULT '',
    content_sha256        TEXT NOT NULL,
    content_size_bytes    INTEGER NOT NULL,
    memory_version_id     TEXT NOT NULL,
    created_by_type       TEXT NOT NULL DEFAULT 'user_actor',
    created_by_user_id    TEXT,
    created_by_session_id TEXT,
    created_at            INTEGER NOT NULL,
    updated_at            INTEGER NOT NULL,
    UNIQUE(memory_store_id, path)
);

CREATE INDEX IF NOT EXISTS idx_memories_store_path
    ON memories(memory_store_id, path ASC);

CREATE INDEX IF NOT EXISTS idx_memories_store_updated
    ON memories(memory_store_id, updated_at DESC, memory_id DESC);

CREATE TABLE IF NOT EXISTS conversation_memory (
    conversation_id          TEXT PRIMARY KEY REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    memory_store_id          TEXT,
    rolling_summary          TEXT NOT NULL DEFAULT '',
    summary_upto_turn_order  INTEGER NOT NULL DEFAULT 0,
    state_json               TEXT NOT NULL DEFAULT '{}',
    updated_at               INTEGER NOT NULL
);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def format_rfc3339_utc(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def new_store_id() -> str:
    return f"memstore-{uuid4().hex[:24]}"


def new_memory_id() -> str:
    return f"mem-{uuid4().hex[:24]}"


def new_version_id() -> str:
    return f"memver-{uuid4().hex[:20]}"


def sha256_and_size(content: str) -> tuple[str, int]:
    raw = content.encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _param_error(message: str) -> StoreError:
    return StoreError(400, "InvalidParameter", message=message)


def validate_store_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise _param_error("name 不能为空")
    if len(name) > MAX_STORE_NAME_CHARS:
        raise _param_error(f"name 长度不能超过 {MAX_STORE_NAME_CHARS} 个字符")
    return name


def validate_store_description(description: str) -> str:
    if not isinstance(description, str):
        raise _param_error("description 必须为字符串")
    if len(description.encode("utf-8")) > MAX_STORE_DESC_BYTES:
        raise _param_error(f"description UTF-8 编码后不得超过 {MAX_STORE_DESC_BYTES} 字节")
    return description


def validate_metadata(metadata: dict[str, str] | None) -> dict[str, str]:
    if metadata is None:
        return {}
    if not isinstance(metadata, dict):
        raise _param_error("metadata 必须为键值对对象")
    if len(metadata) > MAX_METADATA_KEYS:
        raise _param_error(f"metadata 最多包含 {MAX_METADATA_KEYS} 个键")
    cleaned: dict[str, str] = {}
    for k, v in metadata.items():
        if not isinstance(k, str) or not k.strip():
            raise _param_error("metadata 的键必须为非空字符串")
        if not isinstance(v, str):
            raise _param_error("metadata 的值必须为字符串")
        cleaned[k] = v
    serialized = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(serialized) > MAX_METADATA_BYTES:
        raise _param_error(f"metadata UTF-8 序列化后不得超过 {MAX_METADATA_BYTES} 字节")
    return cleaned


def validate_memory_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise _param_error("path 不能为空")
    if not path.startswith("/"):
        raise _param_error("path 必须以 '/' 开头")
    if not (path.endswith(".md") or path.endswith(".txt")):
        raise _param_error("path 必须以 '.md' 或 '.txt' 结尾")
    if len(path.encode("utf-8")) > MAX_MEMORY_PATH_BYTES:
        raise _param_error(f"path UTF-8 编码后不得超过 {MAX_MEMORY_PATH_BYTES} 字节")
    if _FORBIDDEN_PATH_CHARS_RE.search(path):
        raise _param_error("path 不得包含控制字符、'%'、';' 或 '?'")
    segments = path.split("/")[1:]
    if not segments or any(seg in ("", ".", "..") for seg in segments):
        raise _param_error("path 路径段不得为空、'.' 或 '..'")
    return path


def validate_path_prefix(path_prefix: str | None) -> str:
    if not path_prefix:
        return ""
    if not isinstance(path_prefix, str) or not path_prefix.startswith("/"):
        raise _param_error("path_prefix 非空时必须以 '/' 开头")
    if _FORBIDDEN_PATH_CHARS_RE.search(path_prefix):
        raise _param_error("path_prefix 包含非法字符")
    if path_prefix == "/":
        return "/"
    trimmed = path_prefix.rstrip("/")
    segments = trimmed.split("/")[1:]
    if any(seg in ("", ".", "..") for seg in segments):
        raise _param_error("path_prefix 路径段非法")
    return trimmed + "/"


def validate_memory_content(content: str) -> tuple[str, str, int]:
    if not isinstance(content, str):
        raise _param_error("content 必须为字符串")
    try:
        digest, size = sha256_and_size(content)
    except UnicodeEncodeError as exc:
        raise _param_error("content 必须是有效的 UTF-8 文本") from exc
    if size > MAX_MEMORY_CONTENT_BYTES:
        raise _param_error(f"content 不得超过 {MAX_MEMORY_CONTENT_BYTES} 字节（100 KiB）")
    return content, digest, size


def _encode_page_token(offset: int, filter_hash: str) -> str:
    payload = json.dumps({"o": offset, "f": filter_hash}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_page_token(page: str, expected_filter_hash: str) -> int:
    try:
        padding = "=" * (-len(page) % 4)
        raw = base64.urlsafe_b64decode((page + padding).encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        offset = int(data["o"])
        fhash = str(data["f"])
        if offset < 0 or fhash != expected_filter_hash:
            raise ValueError("filter mismatch")
        return offset
    except Exception as exc:
        raise _param_error("page 分页标识无效或与当前筛选条件不匹配") from exc


def _filter_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _make_created_by(actor_type: str, user_id: str | None = None, session_id: str | None = None) -> dict[str, str]:
    if actor_type == "session_actor":
        return {"type": "session_actor", "session_id": session_id or ""}
    return {"type": "user_actor", "user_id": user_id or ""}


def fold_memories_by_depth(
    records: list[dict[str, Any]],
    *,
    path_prefix: str,
    depth: int | None,
    order_by: str,
) -> list[dict[str, Any]]:
    """按 Ark 文档语义实现 path_prefix 边界过滤与 depth 目录折叠（生成 memory_prefix 项）。"""
    # 1. 按目录边界筛选：/foo 与 /foo/ 等价，不匹配 /foobar.md
    if path_prefix and path_prefix != "/":
        filtered = [r for r in records if r["path"].startswith(path_prefix)]
        base_prefix = path_prefix
    else:
        filtered = list(records)
        base_prefix = "/"

    # 2. depth 省略时平铺返回全部 memory
    if depth is None:
        items = list(filtered)
        if order_by == "updated_at":
            items.sort(key=lambda r: (r["_updated_at_ms"], r["id"]), reverse=True)
        elif order_by == "created_at":
            items.sort(key=lambda r: (r["_created_at_ms"], r["id"]), reverse=True)
        else:
            items.sort(key=lambda r: r["path"])
        return items

    # 3. depth >= 1 时，超出 depth 层的子目录折叠为 memory_prefix
    direct_memories: list[dict[str, Any]] = []
    prefix_buckets: dict[str, dict[str, Any]] = {}

    for rec in filtered:
        rel = rec["path"][len(base_prefix):]
        parts = rel.split("/")
        if len(parts) <= depth:
            direct_memories.append(rec)
        else:
            folder_path = base_prefix + "/".join(parts[:depth]) + "/"
            bucket = prefix_buckets.get(folder_path)
            if bucket is None:
                bucket = {
                    "type": "memory_prefix",
                    "path": folder_path,
                    "memory_count": 0,
                    "_updated_at_ms": rec["_updated_at_ms"],
                    "_created_at_ms": rec["_created_at_ms"],
                }
                prefix_buckets[folder_path] = bucket
            bucket["memory_count"] += 1
            bucket["_updated_at_ms"] = max(bucket["_updated_at_ms"], rec["_updated_at_ms"])
            bucket["_created_at_ms"] = max(bucket["_created_at_ms"], rec["_created_at_ms"])

    combined = direct_memories + list(prefix_buckets.values())
    if order_by == "updated_at":
        combined.sort(key=lambda r: (r["_updated_at_ms"], r["path"]), reverse=True)
    elif order_by == "created_at":
        combined.sort(key=lambda r: (r["_created_at_ms"], r["path"]), reverse=True)
    else:
        combined.sort(key=lambda r: r["path"])
    return combined


def _strip_internal_fields(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if not k.startswith("_")}


@dataclass
class _MemRecord:
    id: str
    memory_store_id: str
    path: str
    content: str
    content_sha256: str
    content_size_bytes: int
    memory_version_id: str
    created_by_type: str
    created_by_user_id: str | None
    created_by_session_id: str | None
    created_at: int
    updated_at: int

    def to_api(self, *, include_content: bool = False, include_internal: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "type": "memory",
            "memory_store_id": self.memory_store_id,
            "path": self.path,
            "content_sha256": self.content_sha256,
            "content_size_bytes": self.content_size_bytes,
            "memory_version_id": self.memory_version_id,
            "created_by": _make_created_by(
                self.created_by_type, self.created_by_user_id, self.created_by_session_id
            ),
            "created_at": format_rfc3339_utc(self.created_at),
            "updated_at": format_rfc3339_utc(self.updated_at),
        }
        if include_content:
            payload["content"] = self.content
        if include_internal:
            payload["_created_at_ms"] = self.created_at
            payload["_updated_at_ms"] = self.updated_at
        return payload


@dataclass
class _StoreRecord:
    id: str
    owner_id: str
    name: str
    description: str
    metadata: dict[str, str]
    project_name: str
    memory_count: int = 0
    storage_bytes: int = 0
    session_count: int = 0
    mountable: bool = True
    usage_ready: bool = True
    created_by_type: str = "user_actor"
    created_by_user_id: str = ""
    created_at: int = field(default_factory=now_ms)
    updated_at: int = field(default_factory=now_ms)
    memories: dict[str, _MemRecord] = field(default_factory=dict)  # memory_id -> _MemRecord
    path_index: dict[str, str] = field(default_factory=dict)  # path -> memory_id

    def to_api(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "memory_store",
            "name": self.name,
            "description": self.description,
            "metadata": dict(self.metadata),
            "memory_count": self.memory_count,
            "storage_bytes": self.storage_bytes,
            "session_count": self.session_count,
            "mountable": self.mountable,
            "usage_ready": self.usage_ready,
            "project_name": self.project_name,
            "created_by": _make_created_by(self.created_by_type, self.created_by_user_id),
            "created_at": format_rfc3339_utc(self.created_at),
            "updated_at": format_rfc3339_utc(self.updated_at),
        }


class InMemoryMemoryStoreRepo:
    """内存版 Ark-aligned Memory Store 实现。"""

    def __init__(self, *, project_name: str = "default"):
        self._lock = asyncio.Lock()
        self._project_name = project_name
        self._stores: dict[str, _StoreRecord] = {}

    def _require_store_locked(self, owner_id: str, store_id: str) -> _StoreRecord:
        rec = self._stores.get(store_id)
        if rec is None or rec.owner_id != owner_id:
            raise StoreError(404, "InvalidMemoryStore.NotFound", message="记忆库不存在或无权访问")
        return rec

    async def ensure_default_store(self, owner_id: str) -> dict[str, Any]:
        async with self._lock:
            for rec in self._stores.values():
                if rec.owner_id == owner_id and rec.metadata.get("default") == "true":
                    return rec.to_api()
            ts = now_ms()
            sid = new_store_id()
            rec = _StoreRecord(
                id=sid,
                owner_id=owner_id,
                name="客户默认记忆库",
                description="自动挂载的跨会话长期记忆库，存放客户画像、联系偏好与会话摘要。",
                metadata={"default": "true", "scope": "customer_service"},
                project_name=self._project_name,
                created_by_user_id=owner_id,
                created_at=ts,
                updated_at=ts,
            )
            self._stores[sid] = rec
            return rec.to_api()

    async def adjust_session_count(self, owner_id: str, store_id: str | None, delta: int) -> None:
        if not store_id:
            return
        async with self._lock:
            rec = self._stores.get(store_id)
            if rec is not None and rec.owner_id == owner_id:
                rec.session_count = max(0, rec.session_count + delta)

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
        async with self._lock:
            owned_count = sum(1 for s in self._stores.values() if s.owner_id == owner_id)
            if owned_count >= MAX_STORES_PER_OWNER:
                raise StoreError(400, "QuotaExceeded", message=f"单账号最多创建 {MAX_STORES_PER_OWNER} 个记忆库")
            ts = now_ms()
            sid = new_store_id()
            rec = _StoreRecord(
                id=sid,
                owner_id=owner_id,
                name=cleaned_name,
                description=cleaned_desc,
                metadata=cleaned_meta,
                project_name=self._project_name,
                created_by_user_id=owner_id,
                created_at=ts,
                updated_at=ts,
            )
            self._stores[sid] = rec
            return rec.to_api()

    async def get_store(self, owner_id: str, store_id: str) -> dict[str, Any]:
        async with self._lock:
            return self._require_store_locked(owner_id, store_id).to_api()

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

        async with self._lock:
            matched: list[_StoreRecord] = []
            for rec in self._stores.values():
                if rec.owner_id != owner_id:
                    continue
                if created_by and rec.created_by_user_id not in created_by:
                    continue
                if name and name not in rec.name:
                    continue
                matched.append(rec)
            matched.sort(key=lambda r: (r.created_at, r.id), reverse=True)
            chunk = matched[offset : offset + limit]
            has_more = offset + limit < len(matched)
            result: dict[str, Any] = {"data": [r.to_api() for r in chunk]}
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

        async with self._lock:
            rec = self._require_store_locked(owner_id, store_id)
            if cleaned_name is not None:
                rec.name = cleaned_name
            if cleaned_desc is not None:
                rec.description = cleaned_desc
            if metadata_provided and metadata is not None:
                rec.metadata = cleaned_meta or {}
            rec.updated_at = now_ms()
            return rec.to_api()

    async def delete_store(self, owner_id: str, store_id: str) -> dict[str, Any]:
        async with self._lock:
            self._require_store_locked(owner_id, store_id)
            self._stores.pop(store_id, None)
            return {"id": store_id, "type": "memory_store_deleted"}

    def _upsert_memory_locked(
        self,
        store: _StoreRecord,
        *,
        path: str,
        content: str,
        actor_type: str,
        user_id: str | None,
        session_id: str | None,
        on_conflict: str,
    ) -> _MemRecord:
        cleaned_path = validate_memory_path(path)
        cleaned_content, digest, size = validate_memory_content(content)
        existing_id = store.path_index.get(cleaned_path)
        ts = now_ms()
        if existing_id is not None:
            if on_conflict == "fail":
                raise StoreError(409, "ResourceConflict", message=f"目标路径已存在记忆：{cleaned_path}")
            existing = store.memories[existing_id]
            old_size = existing.content_size_bytes
            existing.content = cleaned_content
            existing.content_sha256 = digest
            existing.content_size_bytes = size
            existing.memory_version_id = new_version_id()
            existing.updated_at = ts
            store.storage_bytes = max(0, store.storage_bytes - old_size + size)
            store.updated_at = ts
            return existing

        if store.memory_count >= MAX_MEMORIES_PER_STORE:
            raise StoreError(400, "QuotaExceeded", message=f"单个记忆库最多保存 {MAX_MEMORIES_PER_STORE} 条记忆")
        mid = new_memory_id()
        mem = _MemRecord(
            id=mid,
            memory_store_id=store.id,
            path=cleaned_path,
            content=cleaned_content,
            content_sha256=digest,
            content_size_bytes=size,
            memory_version_id=new_version_id(),
            created_by_type=actor_type,
            created_by_user_id=user_id if actor_type == "user_actor" else None,
            created_by_session_id=session_id if actor_type == "session_actor" else None,
            created_at=ts,
            updated_at=ts,
        )
        store.memories[mid] = mem
        store.path_index[cleaned_path] = mid
        store.memory_count += 1
        store.storage_bytes += size
        store.updated_at = ts
        return mem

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
        async with self._lock:
            store = self._require_store_locked(owner_id, store_id)
            mem = self._upsert_memory_locked(
                store,
                path=path,
                content=content,
                actor_type=actor_type,
                user_id=owner_id,
                session_id=session_id,
                on_conflict=on_conflict,
            )
            return mem.to_api(include_content=False)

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

        async with self._lock:
            store = self._require_store_locked(owner_id, store_id)
            results: list[dict[str, Any]] = []
            for item in items:
                p = item.get("path", "")
                c = item.get("content", "")
                try:
                    mem = self._upsert_memory_locked(
                        store,
                        path=p,
                        content=c,
                        actor_type=actor_type,
                        user_id=owner_id,
                        session_id=session_id,
                        on_conflict=on_conflict,
                    )
                    results.append({"path": p, "memory": mem.to_api(include_content=False)})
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

        async with self._lock:
            store = self._require_store_locked(owner_id, store_id)
            raw = [m.to_api(include_content=False, include_internal=True) for m in store.memories.values()]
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
        async with self._lock:
            store = self._require_store_locked(owner_id, store_id)
            mem = store.memories.get(memory_id)
            if mem is None:
                raise StoreError(404, "ResourceNotFound", message="记忆不存在")
            return mem.to_api(include_content=True)

    async def get_memory_by_path(self, owner_id: str, store_id: str, path: str) -> dict[str, Any] | None:
        async with self._lock:
            store = self._require_store_locked(owner_id, store_id)
            mid = store.path_index.get(path)
            if mid is None:
                return None
            return store.memories[mid].to_api(include_content=True)

    async def read_all_with_content(
        self, owner_id: str, store_id: str, *, path_prefix: str | None = None
    ) -> list[dict[str, Any]]:
        normalized_prefix = validate_path_prefix(path_prefix)
        async with self._lock:
            store = self._stores.get(store_id)
            if store is None or store.owner_id != owner_id:
                return []
            items = [
                m.to_api(include_content=True)
                for m in store.memories.values()
                if not normalized_prefix or normalized_prefix == "/" or m.path.startswith(normalized_prefix)
            ]
            items.sort(key=lambda item: item["path"])
            return items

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

        async with self._lock:
            store = self._require_store_locked(owner_id, store_id)
            mem = store.memories.get(memory_id)
            if mem is None:
                raise StoreError(404, "ResourceNotFound", message="记忆不存在")

            # Ark 语义：仅传入与当前值相同的 path 且不传 content 时，不做实际更新
            if cleaned_path == mem.path and validated_content is None:
                return mem.to_api(include_content=False)

            ts = now_ms()
            if cleaned_path is not None and cleaned_path != mem.path:
                if cleaned_path in store.path_index:
                    raise StoreError(409, "ResourceConflict", message=f"目标路径已存在：{cleaned_path}")
                # Ark 语义：更新 path 后返回新 memory_id，旧 ID 立即失效
                del store.memories[memory_id]
                del store.path_index[mem.path]
                mem.id = new_memory_id()
                mem.path = cleaned_path
                store.memories[mem.id] = mem
                store.path_index[cleaned_path] = mem.id

            if validated_content is not None:
                new_text, digest, size = validated_content
                old_size = mem.content_size_bytes
                mem.content = new_text
                mem.content_sha256 = digest
                mem.content_size_bytes = size
                store.storage_bytes = max(0, store.storage_bytes - old_size + size)

            mem.memory_version_id = new_version_id()
            mem.updated_at = ts
            store.updated_at = ts
            return mem.to_api(include_content=False)

    async def delete_memory(self, owner_id: str, store_id: str, memory_id: str) -> dict[str, Any]:
        async with self._lock:
            store = self._require_store_locked(owner_id, store_id)
            mem = store.memories.pop(memory_id, None)
            if mem is None:
                raise StoreError(404, "ResourceNotFound", message="记忆不存在")
            store.path_index.pop(mem.path, None)
            store.memory_count = max(0, store.memory_count - 1)
            store.storage_bytes = max(0, store.storage_bytes - mem.content_size_bytes)
            store.updated_at = now_ms()
            return {"id": memory_id, "type": "memory_deleted"}


class SQLiteMemoryStoreRepo:
    """SQLite (WAL) 版 Ark-aligned Memory Store 实现，与 SQLiteConversationStore 共享连接与锁。"""

    def __init__(self, conn: sqlite3.Connection, db_lock: threading.Lock, *, project_name: str = "default"):
        self._conn = conn
        self._db_lock = db_lock
        self._project_name = project_name

    @staticmethod
    def _row_to_store_api(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["memory_store_id"],
            "type": "memory_store",
            "name": row["name"],
            "description": row["description"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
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
        row: sqlite3.Row, *, include_content: bool = False, include_internal: bool = False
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

    def _require_store_locked(self, owner_id: str, store_id: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM memory_stores WHERE memory_store_id = ? AND owner_id = ?",
            (store_id, owner_id),
        ).fetchone()
        if row is None:
            raise StoreError(404, "InvalidMemoryStore.NotFound", message="记忆库不存在或无权访问")
        return row

    async def ensure_default_store(self, owner_id: str) -> dict[str, Any]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT * FROM memory_stores WHERE owner_id = ? ORDER BY created_at ASC",
                (owner_id,),
            ).fetchall()
            for row in rows:
                meta = json.loads(row["metadata_json"] or "{}")
                if meta.get("default") == "true":
                    return self._row_to_store_api(row)
            ts = now_ms()
            sid = new_store_id()
            meta = {"default": "true", "scope": "customer_service"}
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_owners (owner_id, token_hash, user_id, created_at, last_seen_at)
                    VALUES (?, ?, NULL, ?, ?)
                    """,
                    (owner_id, hashlib.sha256(f"direct-owner:{owner_id}".encode()).hexdigest(), ts, ts),
                )
                self._conn.execute(
                    """
                    INSERT INTO memory_stores (
                        memory_store_id, owner_id, name, description, metadata_json,
                        project_name, memory_count, storage_bytes, session_count,
                        mountable, usage_ready, created_by_type, created_by_user_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, 1, 1, 'user_actor', ?, ?, ?)
                    """,
                    (
                        sid,
                        owner_id,
                        "客户默认记忆库",
                        "自动挂载的跨会话长期记忆库，存放客户画像、联系偏好与会话摘要。",
                        json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                        self._project_name,
                        owner_id,
                        ts,
                        ts,
                    ),
                )
            row = self._conn.execute(
                "SELECT * FROM memory_stores WHERE memory_store_id = ?", (sid,)
            ).fetchone()
            return self._row_to_store_api(row)

    async def adjust_session_count(self, owner_id: str, store_id: str | None, delta: int) -> None:
        if not store_id:
            return
        with self._db_lock, self._conn:
            self._conn.execute(
                """
                UPDATE memory_stores
                   SET session_count = MAX(0, session_count + ?)
                 WHERE memory_store_id = ? AND owner_id = ?
                """,
                (delta, store_id, owner_id),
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
        with self._db_lock:
            cnt = int(
                self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM memory_stores WHERE owner_id = ?", (owner_id,)
                ).fetchone()["cnt"]
            )
            if cnt >= MAX_STORES_PER_OWNER:
                raise StoreError(400, "QuotaExceeded", message=f"单账号最多创建 {MAX_STORES_PER_OWNER} 个记忆库")
            ts = now_ms()
            sid = new_store_id()
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO memory_stores (
                        memory_store_id, owner_id, name, description, metadata_json,
                        project_name, memory_count, storage_bytes, session_count,
                        mountable, usage_ready, created_by_type, created_by_user_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, 1, 1, 'user_actor', ?, ?, ?)
                    """,
                    (
                        sid,
                        owner_id,
                        cleaned_name,
                        cleaned_desc,
                        json.dumps(cleaned_meta, ensure_ascii=False, separators=(",", ":")),
                        self._project_name,
                        owner_id,
                        ts,
                        ts,
                    ),
                )
            row = self._conn.execute(
                "SELECT * FROM memory_stores WHERE memory_store_id = ?", (sid,)
            ).fetchone()
            return self._row_to_store_api(row)

    async def get_store(self, owner_id: str, store_id: str) -> dict[str, Any]:
        with self._db_lock:
            return self._row_to_store_api(self._require_store_locked(owner_id, store_id))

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

        where_parts = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if created_by:
            placeholders = ",".join("?" for _ in created_by)
            where_parts.append(f"created_by_user_id IN ({placeholders})")
            params.extend(created_by)
        if name:
            escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where_parts.append("name LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")

        sql = f"""
            SELECT * FROM memory_stores
             WHERE {' AND '.join(where_parts)}
             ORDER BY created_at DESC, memory_store_id DESC
             LIMIT ? OFFSET ?
        """
        with self._db_lock:
            rows = self._conn.execute(sql, [*params, limit + 1, offset]).fetchall()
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

        with self._db_lock:
            row = self._require_store_locked(owner_id, store_id)
            next_name = cleaned_name if cleaned_name is not None else row["name"]
            next_desc = cleaned_desc if cleaned_desc is not None else row["description"]
            next_meta_json = (
                json.dumps(cleaned_meta or {}, ensure_ascii=False, separators=(",", ":"))
                if (metadata_provided and metadata is not None)
                else row["metadata_json"]
            )
            ts = now_ms()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE memory_stores
                       SET name = ?, description = ?, metadata_json = ?, updated_at = ?
                     WHERE memory_store_id = ?
                    """,
                    (next_name, next_desc, next_meta_json, ts, store_id),
                )
            updated = self._conn.execute(
                "SELECT * FROM memory_stores WHERE memory_store_id = ?", (store_id,)
            ).fetchone()
            return self._row_to_store_api(updated)

    async def delete_store(self, owner_id: str, store_id: str) -> dict[str, Any]:
        with self._db_lock:
            self._require_store_locked(owner_id, store_id)
            with self._conn:
                self._conn.execute("DELETE FROM memory_stores WHERE memory_store_id = ?", (store_id,))
            return {"id": store_id, "type": "memory_store_deleted"}

    def _upsert_memory_locked(
        self,
        store_row: sqlite3.Row,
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
        store_id = store_row["memory_store_id"]
        ts = now_ms()

        existing = self._conn.execute(
            "SELECT * FROM memories WHERE memory_store_id = ? AND path = ?",
            (store_id, cleaned_path),
        ).fetchone()
        if existing is not None:
            if on_conflict == "fail":
                raise StoreError(409, "ResourceConflict", message=f"目标路径已存在记忆：{cleaned_path}")
            old_size = int(existing["content_size_bytes"])
            ver = new_version_id()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE memories
                       SET content = ?, content_sha256 = ?, content_size_bytes = ?,
                           memory_version_id = ?, updated_at = ?
                     WHERE memory_id = ?
                    """,
                    (cleaned_content, digest, size, ver, ts, existing["memory_id"]),
                )
                self._conn.execute(
                    """
                    UPDATE memory_stores
                       SET storage_bytes = MAX(0, storage_bytes - ? + ?), updated_at = ?
                     WHERE memory_store_id = ?
                    """,
                    (old_size, size, ts, store_id),
                )
            updated = self._conn.execute(
                "SELECT * FROM memories WHERE memory_id = ?", (existing["memory_id"],)
            ).fetchone()
            return self._row_to_memory_api(updated, include_content=False)

        cur_count = int(
            self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories WHERE memory_store_id = ?", (store_id,)
            ).fetchone()["cnt"]
        )
        if cur_count >= MAX_MEMORIES_PER_STORE:
            raise StoreError(400, "QuotaExceeded", message=f"单个记忆库最多保存 {MAX_MEMORIES_PER_STORE} 条记忆")

        mid = new_memory_id()
        ver = new_version_id()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO memories (
                    memory_id, memory_store_id, path, content, content_sha256,
                    content_size_bytes, memory_version_id, created_by_type,
                    created_by_user_id, created_by_session_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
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
                ),
            )
            self._conn.execute(
                """
                UPDATE memory_stores
                   SET memory_count = memory_count + 1,
                       storage_bytes = storage_bytes + ?,
                       updated_at = ?
                 WHERE memory_store_id = ?
                """,
                (size, ts, store_id),
            )
        inserted = self._conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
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
        with self._db_lock:
            store_row = self._require_store_locked(owner_id, store_id)
            return self._upsert_memory_locked(
                store_row,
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

        with self._db_lock:
            store_row = self._require_store_locked(owner_id, store_id)
            results: list[dict[str, Any]] = []
            for item in items:
                p = item.get("path", "")
                c = item.get("content", "")
                try:
                    mem = self._upsert_memory_locked(
                        store_row,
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

        with self._db_lock:
            self._require_store_locked(owner_id, store_id)
            rows = self._conn.execute(
                "SELECT * FROM memories WHERE memory_store_id = ? ORDER BY path ASC",
                (store_id,),
            ).fetchall()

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
        with self._db_lock:
            self._require_store_locked(owner_id, store_id)
            row = self._conn.execute(
                "SELECT * FROM memories WHERE memory_store_id = ? AND memory_id = ?",
                (store_id, memory_id),
            ).fetchone()
            if row is None:
                raise StoreError(404, "ResourceNotFound", message="记忆不存在")
            return self._row_to_memory_api(row, include_content=True)

    async def get_memory_by_path(self, owner_id: str, store_id: str, path: str) -> dict[str, Any] | None:
        with self._db_lock:
            self._require_store_locked(owner_id, store_id)
            row = self._conn.execute(
                "SELECT * FROM memories WHERE memory_store_id = ? AND path = ?",
                (store_id, path),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_memory_api(row, include_content=True)

    async def read_all_with_content(
        self, owner_id: str, store_id: str, *, path_prefix: str | None = None
    ) -> list[dict[str, Any]]:
        normalized_prefix = validate_path_prefix(path_prefix)
        with self._db_lock:
            store_row = self._conn.execute(
                "SELECT memory_store_id FROM memory_stores WHERE memory_store_id = ? AND owner_id = ?",
                (store_id, owner_id),
            ).fetchone()
            if store_row is None:
                return []
            rows = self._conn.execute(
                "SELECT * FROM memories WHERE memory_store_id = ? ORDER BY path ASC",
                (store_id,),
            ).fetchall()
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

        with self._db_lock:
            self._require_store_locked(owner_id, store_id)
            row = self._conn.execute(
                "SELECT * FROM memories WHERE memory_store_id = ? AND memory_id = ?",
                (store_id, memory_id),
            ).fetchone()
            if row is None:
                raise StoreError(404, "ResourceNotFound", message="记忆不存在")

            if cleaned_path == row["path"] and validated_content is None:
                return self._row_to_memory_api(row, include_content=False)

            next_path = cleaned_path if cleaned_path is not None else row["path"]
            path_changed = next_path != row["path"]
            if path_changed:
                conflict = self._conn.execute(
                    "SELECT 1 FROM memories WHERE memory_store_id = ? AND path = ?",
                    (store_id, next_path),
                ).fetchone()
                if conflict is not None:
                    raise StoreError(409, "ResourceConflict", message=f"目标路径已存在：{next_path}")

            next_id = new_memory_id() if path_changed else memory_id
            next_content = validated_content[0] if validated_content is not None else row["content"]
            next_sha = validated_content[1] if validated_content is not None else row["content_sha256"]
            next_size = validated_content[2] if validated_content is not None else int(row["content_size_bytes"])
            old_size = int(row["content_size_bytes"])
            next_ver = new_version_id()
            ts = now_ms()

            with self._conn:
                if path_changed:
                    self._conn.execute("DELETE FROM memories WHERE memory_id = ?", (memory_id,))
                    self._conn.execute(
                        """
                        INSERT INTO memories (
                            memory_id, memory_store_id, path, content, content_sha256,
                            content_size_bytes, memory_version_id, created_by_type,
                            created_by_user_id, created_by_session_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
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
                        ),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE memories
                           SET content = ?, content_sha256 = ?, content_size_bytes = ?,
                               memory_version_id = ?, updated_at = ?
                         WHERE memory_id = ?
                        """,
                        (next_content, next_sha, next_size, next_ver, ts, memory_id),
                    )
                self._conn.execute(
                    """
                    UPDATE memory_stores
                       SET storage_bytes = MAX(0, storage_bytes - ? + ?), updated_at = ?
                     WHERE memory_store_id = ?
                    """,
                    (old_size, next_size, ts, store_id),
                )

            updated = self._conn.execute(
                "SELECT * FROM memories WHERE memory_id = ?", (next_id,)
            ).fetchone()
            return self._row_to_memory_api(updated, include_content=False)

    async def delete_memory(self, owner_id: str, store_id: str, memory_id: str) -> dict[str, Any]:
        with self._db_lock:
            self._require_store_locked(owner_id, store_id)
            row = self._conn.execute(
                "SELECT content_size_bytes FROM memories WHERE memory_store_id = ? AND memory_id = ?",
                (store_id, memory_id),
            ).fetchone()
            if row is None:
                raise StoreError(404, "ResourceNotFound", message="记忆不存在")
            size = int(row["content_size_bytes"])
            ts = now_ms()
            with self._conn:
                self._conn.execute("DELETE FROM memories WHERE memory_id = ?", (memory_id,))
                self._conn.execute(
                    """
                    UPDATE memory_stores
                       SET memory_count = MAX(0, memory_count - 1),
                           storage_bytes = MAX(0, storage_bytes - ?),
                           updated_at = ?
                     WHERE memory_store_id = ?
                    """,
                    (size, ts, store_id),
                )
            return {"id": memory_id, "type": "memory_deleted"}
