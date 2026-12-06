"""单人人工客服（人工顾问）转接核心编排服务。

职责：
1. 实时坐席状态计算（自动值班时段 + 手动在线/忙碌/离线覆盖）与 LLM 提示词注入文本生成。
2. 坐席安全鉴权（主口令登录 + 微信卡片 30 分钟 HMAC 免登 Magic Link 换票 + 7 天会话令牌）。
3. 转人工工单全生命周期状态机（ai <-> handoff_pending <-> human_active / offline_message）。
4. 个人微信通知调度与防刷屏限流（首单必推、工作台活跃免打扰、离开后冷却补推、超时最多催办 1 次）。
5. 坐席工作台全局 SSE 事件总线、AI 辅助拟回复、顾问备注写回 Memory Store 与后台超时巡检。
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from copy import deepcopy
from datetime import datetime
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any

from config import settings
from services.memory_service import (
    CONTACT_MEMORY_PATH,
    PROFILE_MEMORY_PATH,
    extract_profile_updates,
    format_owner_profile,
    merge_owner_profile,
    parse_profile_markdown,
    render_contact_markdown,
    render_profile_markdown,
)
from services.wechat_notifier import NotifyMessage, NotifyResult, WeChatNotifierProtocol

from .repository import ConversationStore, StoreError, hash_owner_token, now_ms

logger = logging.getLogger(__name__)

ADVISOR_NOTES_MEMORY_PATH = "/notes/advisor.md"
_EPHEMERAL_AGENT_SECRET = secrets.token_bytes(32)

_TRIGGER_LABELS = {
    "user_button": "顾客主动点击「转人工顾问」",
    "user_intent": "顾客在对话中主动要求转人工",
    "ai_card": "AI 识别需核实实时型号/库存/售后，顾客点击直连卡片",
    "agent_takeover": "人工顾问主动接入对话",
}


def _parse_hhmm_minutes(hhmm: str) -> int:
    try:
        h, m = (hhmm or "08:30").strip().split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return 8 * 60 + 30


def _is_within_work_hours(start_hhmm: str, end_hhmm: str, now_dt: datetime | None = None) -> bool:
    dt = now_dt or datetime.now()
    cur = dt.hour * 60 + dt.minute
    start = _parse_hhmm_minutes(start_hhmm)
    end = _parse_hhmm_minutes(end_hhmm)
    if start <= end:
        return start <= cur <= end
    # 支持跨午夜班次（如 22:00 ~ 06:00）
    return cur >= start or cur <= end


def _compact_b64_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _compact_b64_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


class HandoffService:
    """单人人工顾问转接与工作台编排器。"""

    def __init__(
        self,
        store: ConversationStore,
        notifier: WeChatNotifierProtocol,
        *,
        chat_service: Any = None,
        draft_generator: Any = None,
        retrieve: Any = None,
        enable_watchdog: bool = True,
    ):
        self.store = store
        self.notifier = notifier
        self.chat_service = chat_service
        self.draft_generator = draft_generator
        self.retrieve = retrieve
        self._enable_watchdog = enable_watchdog

        self._agent_cond = asyncio.Condition()
        self._agent_seq = 0
        self._agent_events: deque[dict[str, Any]] = deque(maxlen=512)
        self._aux_tasks: set[asyncio.Task] = set()
        self._watchdog_task: asyncio.Task | None = None

    def bind_chat_service(self, chat_service: Any) -> None:
        self.chat_service = chat_service

    def _jwt_secret_bytes(self) -> bytes:
        raw = (settings.AGENT_JWT_SECRET or "").strip()
        if raw:
            return raw.encode("utf-8")
        if settings.AGENT_ACCESS_KEY:
            return hashlib.sha256(f"agent-magic:{settings.AGENT_ACCESS_KEY}".encode("utf-8")).digest()
        return _EPHEMERAL_AGENT_SECRET

    def _workbench_base_url(self) -> str:
        base = (settings.AGENT_WORKBENCH_BASE_URL or settings.SERVER_URL or "http://127.0.0.1:3000").strip()
        return base.rstrip("/")

    # ------------------------------------------------------------------
    # 生命周期与后台巡检
    # ------------------------------------------------------------------

    async def startup(self) -> None:
        await self.store.handoff.cleanup_expired_sessions()
        if self._enable_watchdog and self._watchdog_task is None:
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def close(self) -> None:
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            await asyncio.gather(self._watchdog_task, return_exceptions=True)
            self._watchdog_task = None
        tasks = list(self._aux_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.notifier.close()

    async def _watchdog_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(15.0)
                await self.check_timeouts_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[HandoffWatchdog] tick failed: %s", type(exc).__name__)

    async def check_timeouts_once(self) -> dict[str, int]:
        """执行一轮超时巡检（可供定时任务与单元测试直接调用）。"""
        ts = now_ms()
        pending_reminded = 0
        active_closed = 0

        pending_timeout_ms = max(10, int(settings.HANDOFF_PENDING_TIMEOUT_SECONDS)) * 1000
        pending_candidates = await self.store.handoff.list_pending_timeout_candidates(
            created_before_ms=ts - pending_timeout_ms
        )
        for ticket in pending_candidates:
            cid = ticket["conversation_id"]
            try:
                snap = await self.store.snapshot(cid)
            except StoreError:
                continue
            if snap.get("service_mode") != "handoff_pending":
                continue

            await self.store.add_message_turn(
                cid,
                responder_type="system",
                sender_name="handoff_timeout_hint",
                assistant_text=(
                    "人工顾问当前正在忙，已为您保留优先排队；您可以继续等待，"
                    "点击顶部「取消等待」随时切回智能助手，或直接留下手机号/微信号方便顾问稍后联系您。"
                ),
                emit_event="handoff.timeout_hint",
                extra_event={"ticket_id": ticket["ticket_id"]},
            )
            await self.store.handoff.update_ticket(
                ticket["ticket_id"],
                notify_count=int(ticket.get("notify_count") or 0) + 1,
                last_notified_at=ts,
                touch=False,
            )
            await self._notify_wechat(
                ticket,
                snap,
                latest_question=snap.get("last_message_preview") or ticket.get("reason") or "顾客仍在等待接入",
                is_reminder=True,
            )
            pending_reminded += 1

        idle_timeout_ms = max(60, int(settings.HANDOFF_AUTO_CLOSE_IDLE_SECONDS)) * 1000
        idle_candidates = await self.store.handoff.list_idle_active_candidates(
            updated_before_ms=ts - idle_timeout_ms
        )
        for ticket in idle_candidates:
            cid = ticket["conversation_id"]
            try:
                await self.close_handoff(cid, closed_by="timeout")
                active_closed += 1
            except StoreError:
                continue

        return {"pending_reminded": pending_reminded, "active_closed": active_closed}

    # ------------------------------------------------------------------
    # 工作台全局 SSE 事件总线
    # ------------------------------------------------------------------

    async def _emit_agent_event(self, event: str, **payload: Any) -> None:
        async with self._agent_cond:
            self._agent_seq += 1
            self._agent_events.append({"event_seq": self._agent_seq, "event": event, **payload})
            self._agent_cond.notify_all()

    async def agent_events(self, after: int = 0, wait: float = 10.0) -> list[dict[str, Any]]:
        async with self._agent_cond:
            if after > self._agent_seq:
                after = self._agent_seq
            items = [e for e in self._agent_events if e["event_seq"] > after]
            if not items and wait > 0:
                try:
                    await asyncio.wait_for(
                        self._agent_cond.wait_for(lambda: self._agent_seq > after),
                        wait,
                    )
                except TimeoutError:
                    pass
                items = [e for e in self._agent_events if e["event_seq"] > after]
            return deepcopy(items)

    def current_agent_event_seq(self) -> int:
        return self._agent_seq

    # ------------------------------------------------------------------
    # 坐席鉴权与微信短链 Magic Link
    # ------------------------------------------------------------------

    def sign_magic_token(self, ticket_id: str, conversation_id: str, *, ttl_seconds: int | None = None) -> str:
        ttl = int(ttl_seconds if ttl_seconds is not None else settings.AGENT_MAGIC_LINK_TTL_SECONDS)
        payload = {
            "tid": ticket_id,
            "cid": conversation_id,
            "exp": int(time.time()) + max(60, ttl),
            "n": secrets.token_hex(4),
        }
        body = _compact_b64_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = hmac.new(self._jwt_secret_bytes(), body.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        return f"{body}.{sig}"

    def verify_magic_token(self, token: str) -> tuple[str, str]:
        cleaned = (token or "").strip()
        if "." not in cleaned:
            raise StoreError(401, "invalid_magic_token")
        body, supplied_sig = cleaned.split(".", 1)
        expected_sig = hmac.new(
            self._jwt_secret_bytes(), body.encode("ascii"), hashlib.sha256
        ).hexdigest()[:32]
        if not hmac.compare_digest(supplied_sig, expected_sig):
            raise StoreError(401, "invalid_magic_token")
        try:
            data = json.loads(_compact_b64_decode(body).decode("utf-8"))
            exp = int(data["exp"])
            tid = str(data["tid"])
            cid = str(data["cid"])
        except Exception as exc:
            raise StoreError(401, "invalid_magic_token") from exc
        if exp < int(time.time()):
            raise StoreError(401, "magic_token_expired")
        if not tid or not cid:
            raise StoreError(401, "invalid_magic_token")
        return tid, cid

    async def _issue_agent_session(self, device_label: str = "") -> dict[str, Any]:
        raw_token = f"agt_{secrets.token_urlsafe(32)}"
        expires_at = now_ms() + max(1, int(settings.AGENT_SESSION_TTL_HOURS)) * 3600 * 1000
        await self.store.handoff.create_agent_session(
            hash_owner_token(raw_token),
            device_label=device_label,
            expires_at=expires_at,
        )
        return {"agent_token": raw_token, "expires_at": expires_at}

    async def login_with_access_key(self, access_key: str, *, device_label: str = "") -> dict[str, Any]:
        expected = (settings.AGENT_ACCESS_KEY or "").strip()
        if not expected or not access_key or not secrets.compare_digest(access_key.strip(), expected):
            raise StoreError(401, "invalid_agent_key")
        return await self._issue_agent_session(device_label=device_label)

    async def exchange_magic_token(self, magic_token: str, *, device_label: str = "wechat") -> dict[str, Any]:
        ticket_id, cid = self.verify_magic_token(magic_token)
        # 校验目标会话仍存在
        await self.store.snapshot(cid)
        session = await self._issue_agent_session(device_label=device_label)
        return {**session, "conversation_id": cid, "ticket_id": ticket_id}

    async def authenticate_agent(self, token: str | None) -> dict[str, Any]:
        cleaned = (token or "").strip()
        if not cleaned or not cleaned.isascii():
            raise StoreError(401, "agent_unauthorized")
        rec = await self.store.handoff.verify_agent_session(hash_owner_token(cleaned))
        if rec is None:
            raise StoreError(401, "agent_unauthorized")
        return rec

    async def logout_agent(self, token: str | None) -> None:
        cleaned = (token or "").strip()
        if cleaned:
            await self.store.handoff.revoke_agent_session(hash_owner_token(cleaned))

    # ------------------------------------------------------------------
    # 单人坐席实时状态（在线 / 忙碌 / 离线 + 自动时段）
    # ------------------------------------------------------------------

    async def get_effective_presence(self, *, now_dt: datetime | None = None) -> dict[str, Any]:
        presence = await self.store.handoff.get_presence()
        counts = await self.store.handoff.count_tickets_by_status()
        manual = presence.get("manual_status", "auto")
        start = presence.get("work_hours_start", settings.AGENT_DEFAULT_WORK_HOURS_START)
        end = presence.get("work_hours_end", settings.AGENT_DEFAULT_WORK_HOURS_END)

        if manual in {"online", "busy", "offline"}:
            effective = manual
        else:
            if _is_within_work_hours(start, end, now_dt=now_dt):
                effective = "busy" if counts.get("active", 0) > 0 else "online"
            else:
                effective = "offline"

        ts = now_ms()
        last_hb = int(presence.get("last_heartbeat_at") or 0)
        return {
            "agent_id": presence["agent_id"],
            "display_name": presence["display_name"],
            "status": effective,
            "manual_status": manual,
            "work_hours_start": start,
            "work_hours_end": end,
            "work_hours": f"{start}-{end}",
            "pending_count": int(counts.get("pending", 0)),
            "active_count": int(counts.get("active", 0)),
            "offline_message_count": int(counts.get("offline_message", 0)),
            "workbench_active": (ts - last_hb) <= 25_000,
            "last_heartbeat_at": last_hb,
            "notify_provider": self.notifier.provider_name,
        }

    async def update_presence(
        self,
        *,
        manual_status: str | None = None,
        work_hours_start: str | None = None,
        work_hours_end: str | None = None,
        display_name: str | None = None,
    ) -> dict[str, Any]:
        await self.store.handoff.update_presence(
            manual_status=manual_status,
            work_hours_start=work_hours_start,
            work_hours_end=work_hours_end,
            display_name=display_name,
        )
        effective = await self.get_effective_presence()
        await self._emit_agent_event("presence.updated", presence=effective)
        return effective

    async def touch_heartbeat(self) -> int:
        return await self.store.handoff.touch_heartbeat()

    async def is_workbench_active(self, *, within_seconds: int = 25) -> bool:
        presence = await self.store.handoff.get_presence()
        last_hb = int(presence.get("last_heartbeat_at") or 0)
        return (now_ms() - last_hb) <= max(5, int(within_seconds)) * 1000

    async def format_agent_status_for_llm(self) -> str:
        info = await self.get_effective_presence()
        name = info["display_name"]
        status = info["status"]
        pending = info["pending_count"]
        work_hours = info["work_hours"]
        if status == "online":
            return (
                f"实时查询结果：暴龙官方商城{name}坐席当前实时在线（待排队 {pending} 人）。"
                f"遇到需要核实实时机型库存、当天价格、具体订单物流或售后赔付时，请先答清通用参考信息，"
                f"再自然告知顾客可直接点击下方「立即连线{name}」按钮实时接入，不必强求留手机号干等。"
            )
        if status == "busy":
            return (
                f"实时查询结果：暴龙官方商城{name}当前在线但正在接待其他顾客（当前排队 {pending} 人）。"
                f"可告知顾客支持点击下方「转接{name}」进入排队等待接入，或方便时留下手机号/微信号由顾问优先回电。"
            )
        return (
            f"实时查询结果：暴龙官方商城{name}当前暂未在线（常规人工服务时段 {work_hours}）。"
            f"严禁承诺此刻一定有真人立即接入；请坦诚说明当前为非在线时段，先帮顾客梳理预算与选购方向，"
            f"并温和引导顾客点击「离线留言给{name}」或留下联系方式待顾问上线后优先跟进。"
        )

    # ------------------------------------------------------------------
    # 顾客记忆画像与顾问备注工具
    # ------------------------------------------------------------------

    async def _load_owner_context(self, owner_id: str, cid: str) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        owner_profile: dict[str, Any] = {}
        recent_episodes: list[dict[str, Any]] = []
        advisor_note = ""
        if hasattr(self.store, "memory"):
            try:
                conv_mem = (
                    await self.store.get_conversation_memory(cid)
                    if hasattr(self.store, "get_conversation_memory")
                    else {}
                )
                store_id = conv_mem.get("memory_store_id")
                if not store_id:
                    default_store = await self.store.memory.ensure_default_store(owner_id)
                    store_id = default_store["id"]
                entries = await self.store.memory.read_all_with_content(owner_id, store_id)
                for item in entries:
                    p = item["path"]
                    c = item.get("content", "")
                    if p == PROFILE_MEMORY_PATH:
                        owner_profile = merge_owner_profile(owner_profile, parse_profile_markdown(c))
                    elif p == CONTACT_MEMORY_PATH:
                        if "已提供联系方式" in c:
                            owner_profile["contact_provided"] = True
                            owner_profile["contact_declined"] = False
                        elif "明确拒绝留资" in c:
                            owner_profile["contact_declined"] = True
                    elif p == ADVISOR_NOTES_MEMORY_PATH:
                        advisor_note = c
            except Exception as exc:
                logger.warning("Loading owner context for agent failed: %s", type(exc).__name__)
        if hasattr(self.store, "recent_owner_episodes"):
            try:
                recent_episodes = await self.store.recent_owner_episodes(owner_id, exclude_cid=cid, limit=5)
            except Exception:
                recent_episodes = []
        return owner_profile, recent_episodes, advisor_note

    async def _upsert_profile_from_customer_text(self, cid: str, owner_id: str, text: str) -> None:
        if not settings.CHAT_LONG_TERM_MEMORY or not hasattr(self.store, "memory"):
            return
        updates = extract_profile_updates(text)
        if not updates:
            return
        try:
            conv_mem = await self.store.get_conversation_memory(cid)
            store_id = conv_mem.get("memory_store_id")
            if not store_id:
                default_store = await self.store.memory.ensure_default_store(owner_id)
                store_id = default_store["id"]
                await self.store.save_conversation_memory(cid, memory_store_id=store_id)
            prior_profile, _, _ = await self._load_owner_context(owner_id, cid)
            merged = merge_owner_profile(prior_profile, updates)
            if merged != prior_profile:
                await self.store.memory.create_memory(
                    owner_id,
                    store_id,
                    path=PROFILE_MEMORY_PATH,
                    content=render_profile_markdown(merged),
                    actor_type="session_actor",
                    session_id=cid,
                    on_conflict="overwrite",
                )
                if "contact_provided" in updates or "contact_declined" in updates:
                    await self.store.memory.create_memory(
                        owner_id,
                        store_id,
                        path=CONTACT_MEMORY_PATH,
                        content=render_contact_markdown(merged),
                        actor_type="session_actor",
                        session_id=cid,
                        on_conflict="overwrite",
                    )
        except Exception as exc:
            logger.warning("Updating customer profile during handoff failed: %s", type(exc).__name__)

    async def _build_summary_snapshot(self, owner_id: str, cid: str, snap: dict[str, Any]) -> tuple[str, str]:
        owner_profile, _, _ = await self._load_owner_context(owner_id, cid)
        profile_line = format_owner_profile(owner_profile)
        recent_questions = [
            (t.get("user_text") or "").strip()[:80]
            for t in (snap.get("turns") or [])[-6:]
            if (t.get("user_text") or "").strip() and t.get("responder_type", "ai") != "system"
        ]
        parts = []
        if profile_line:
            parts.append(f"画像：{profile_line}")
        if recent_questions:
            parts.append("近几轮提问：" + " / ".join(recent_questions[-3:]))
        return profile_line, "；".join(parts)

    # ------------------------------------------------------------------
    # 个人微信通知推送
    # ------------------------------------------------------------------

    async def _notify_wechat(
        self,
        ticket: dict[str, Any],
        snap: dict[str, Any],
        *,
        latest_question: str,
        is_reminder: bool = False,
        is_offline: bool = False,
    ) -> NotifyResult:
        cid = ticket["conversation_id"]
        owner_id = ticket["owner_id"]
        presence = await self.get_effective_presence()
        profile_line, _ = await self._build_summary_snapshot(owner_id, cid, snap)
        magic_token = self.sign_magic_token(ticket["ticket_id"], cid)
        workbench_url = f"{self._workbench_base_url()}/agent/c/{cid}?t={magic_token}"

        display_name = presence["display_name"]
        if is_offline:
            title = f"{display_name} · 收到离线留言"
        elif is_reminder:
            title = f"{display_name} · 顾客等待提醒"
        else:
            title = f"{display_name} · 新顾客转人工"

        msg = NotifyMessage(
            title=title,
            trigger_label=_TRIGGER_LABELS.get(ticket.get("trigger_source", ""), ticket.get("reason") or "顾客请求转接"),
            customer_profile=profile_line or "暂未采集到顾客画像",
            latest_question=latest_question or snap.get("last_message_preview") or snap.get("title") or "顾客发起了转人工请求",
            pending_count=max(1, presence["pending_count"]) if not is_offline else presence["pending_count"],
            workbench_url=workbench_url,
            conversation_id=cid,
            ticket_id=ticket["ticket_id"],
            is_reminder=is_reminder,
            is_offline=is_offline,
        )
        return await self.notifier.send(msg)

    def _fire_notify_background(
        self,
        ticket: dict[str, Any],
        snap: dict[str, Any],
        *,
        latest_question: str,
        is_reminder: bool = False,
        is_offline: bool = False,
    ) -> None:
        async def run():
            try:
                await self._notify_wechat(
                    ticket,
                    snap,
                    latest_question=latest_question,
                    is_reminder=is_reminder,
                    is_offline=is_offline,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[WeChatNotify] background send error: %s", type(exc).__name__)

        task = asyncio.create_task(run())
        self._aux_tasks.add(task)
        task.add_done_callback(self._aux_tasks.discard)

    async def send_test_notification(self) -> NotifyResult:
        """从坐席工作台发起一次个人微信连通性测试。"""
        presence = await self.get_effective_presence()
        workbench_url = f"{self._workbench_base_url()}/agent"
        msg = NotifyMessage(
            title=f"{presence['display_name']} · 微信提醒测试",
            trigger_label="工作台一键测试推送",
            customer_profile="预算 8000 元 · 数码 3C 游戏本（测试样例）",
            latest_question="你好，如果你在个人微信收到这条提醒，说明人工顾问转人工微信推送已成功连通！",
            pending_count=presence["pending_count"],
            workbench_url=workbench_url,
            conversation_id="test_conv",
            ticket_id="test_ticket",
        )
        return await self.notifier.send(msg)

    # ------------------------------------------------------------------
    # 顾客端转人工操作
    # ------------------------------------------------------------------

    async def request_handoff(
        self,
        cid: str,
        owner_id: str,
        *,
        trigger: str = "user_button",
        reason: str = "",
        contact: str = "",
        sync_notify: bool = False,
    ) -> dict[str, Any]:
        snap = await self.store.snapshot(cid)
        presence = await self.get_effective_presence()

        # 幂等：已在等待或人工服务中，直接返回现有工单，不重复推微信
        if snap.get("service_mode") in {"handoff_pending", "human_active"}:
            existing = await self.store.handoff.get_active_ticket_for_conv(cid)
            if existing is not None:
                if contact and not existing.get("contact_info"):
                    existing = await self.store.handoff.update_ticket(existing["ticket_id"], contact_info=contact)
                return {
                    "ticket": existing,
                    "service_mode": snap["service_mode"],
                    "agent_status": presence["status"],
                    "already_active": True,
                }

        # 防恶意刷微信限流（同一顾客 10 分钟最多发起 N 次工单）
        since_ms = now_ms() - 10 * 60 * 1000
        recent_count = await self.store.handoff.count_recent_tickets_by_owner(owner_id, since_ms=since_ms)
        if recent_count >= max(1, int(settings.HANDOFF_RATE_LIMIT_MAX_PER_10MIN)):
            raise StoreError(429, "handoff_rate_limited")

        # 取消该会话正在进行的 AI 生成任务（避免 AI 与系统提示冲突）
        if snap.get("active_turn_id") and self.chat_service is not None:
            self.chat_service.cancel(snap["active_turn_id"])
            await self.store.finish(cid, snap["active_turn_id"], "cancelled")

        _, summary_snapshot = await self._build_summary_snapshot(owner_id, cid, snap)
        latest_q = reason or snap.get("last_message_preview") or snap.get("title") or "顾客发起转人工咨询"
        for t in reversed(snap.get("turns") or []):
            if (t.get("user_text") or "").strip() and t.get("responder_type", "ai") != "system":
                latest_q = t["user_text"].strip()
                break

        display_name = presence["display_name"]
        is_offline = presence["status"] == "offline"
        ts = now_ms()

        if is_offline:
            ticket = await self.store.handoff.create_ticket(
                conversation_id=cid,
                owner_id=owner_id,
                status="offline_message",
                trigger_source=trigger,
                reason=reason or "离线留言给人工顾问",
                summary_snapshot=summary_snapshot,
                contact_info=contact,
            )
            contact_hint = f"（已记录联系方式：{contact}）" if contact else ""
            sys_turn, _ = await self.store.add_message_turn(
                cid,
                responder_type="system",
                sender_name="handoff_offline",
                assistant_text=(
                    f"{display_name}当前暂未在线（常规服务时段 {presence['work_hours']}），"
                    f"已将您的需求同步通知顾问{contact_hint}。您也可以继续向智能助手咨询，或补充联系方式方便顾问上线后第一时间回复。"
                ),
                increment_unread=True,
                emit_event="handoff.requested",
                extra_event={
                    "ticket": ticket,
                    "service_mode": "ai",
                    "agent_status": "offline",
                },
            )
            ticket = await self.store.handoff.update_ticket(
                ticket["ticket_id"], notify_count=1, last_notified_at=ts, touch=False
            )
            await self._emit_agent_event(
                "ticket.created",
                ticket=ticket,
                conversation_id=cid,
                title=snap.get("title", "新对话"),
                latest_question=latest_q,
            )
            if sync_notify:
                await self._notify_wechat(ticket, snap, latest_question=latest_q, is_offline=True)
            else:
                self._fire_notify_background(ticket, snap, latest_question=latest_q, is_offline=True)
            return {
                "ticket": ticket,
                "service_mode": "ai",
                "agent_status": "offline",
                "system_turn": sys_turn,
                "already_active": False,
            }

        # 在线或忙碌 -> 进入 handoff_pending，首单必推微信
        ticket = await self.store.handoff.create_ticket(
            conversation_id=cid,
            owner_id=owner_id,
            status="pending",
            trigger_source=trigger,
            reason=reason or "顾客请求转接人工顾问",
            summary_snapshot=summary_snapshot,
            contact_info=contact,
        )
        ticket = await self.store.handoff.update_ticket(
            ticket["ticket_id"], notify_count=1, last_notified_at=ts, touch=False
        )
        busy_note = "（当前顾问正在接待其他顾客，已为您优先排队）" if presence["status"] == "busy" else ""
        sys_turn, _ = await self.store.add_message_turn(
            cid,
            responder_type="system",
            sender_name="handoff_requested",
            assistant_text=(
                f"正在为您呼叫{display_name}{busy_note}，请稍候。"
                "等待期间您可以继续补充预算、型号、使用场景或上传图片。"
            ),
            increment_unread=True,
            emit_event="",
        )
        await self.store.set_service_mode(
            cid,
            "handoff_pending",
            active_ticket_id=ticket["ticket_id"],
            event_name="handoff.requested",
            event_payload={
                "ticket": ticket,
                "system_turn": sys_turn,
                "agent_status": presence["status"],
            },
        )
        await self._emit_agent_event(
            "ticket.created",
            ticket=ticket,
            conversation_id=cid,
            title=snap.get("title", "新对话"),
            latest_question=latest_q,
        )
        if sync_notify:
            await self._notify_wechat(ticket, snap, latest_question=latest_q)
        else:
            self._fire_notify_background(ticket, snap, latest_question=latest_q)
        return {
            "ticket": ticket,
            "service_mode": "handoff_pending",
            "agent_status": presence["status"],
            "system_turn": sys_turn,
            "already_active": False,
        }

    async def handle_customer_message_in_handoff(
        self,
        cid: str,
        owner_id: str,
        content: str,
        *,
        key: str | None = None,
        images: list[dict] | None = None,
    ) -> dict[str, Any]:
        """人工等待/人工接管态下，顾客发消息：直接落库并推送给坐席台，不触发 AI 抢答。"""
        turn, created = await self.store.add_message_turn(
            cid,
            responder_type="user_only",
            user_text=content,
            assistant_text="",
            input_type="text",
            attachments=images,
            key=key,
            increment_unread=True,
            emit_event="turn.accepted",
        )
        snap = await self.store.snapshot(cid)
        ticket = await self.store.handoff.get_active_ticket_for_conv(cid)
        if created:
            if ticket is not None:
                ticket = await self.store.handoff.update_ticket(ticket["ticket_id"], touch=True)
            await self._upsert_profile_from_customer_text(cid, owner_id, content)
            await self._emit_agent_event(
                "customer.message",
                conversation_id=cid,
                ticket_id=ticket["ticket_id"] if ticket else None,
                turn=turn,
                unread_for_agent=snap.get("unread_for_agent", 1),
            )

            # 智能防刷屏微信补推：仅当已接入人工且顾问离开工作台超过 45 秒、且超出冷却窗口时补推 1 次
            if ticket is not None and snap.get("service_mode") == "human_active":
                workbench_active = await self.is_workbench_active(within_seconds=45)
                cooldown_ms = max(15, int(settings.WECHAT_NOTIFY_COOLDOWN_SECONDS)) * 1000
                last_sent = int(ticket.get("last_notified_at") or 0)
                ts = now_ms()
                if not workbench_active and (ts - last_sent) >= cooldown_ms:
                    ticket = await self.store.handoff.update_ticket(
                        ticket["ticket_id"],
                        notify_count=int(ticket.get("notify_count") or 0) + 1,
                        last_notified_at=ts,
                        touch=False,
                    )
                    self._fire_notify_background(ticket, snap, latest_question=content)

        return {
            "turn_id": turn["turn_id"],
            "duplicate": not created,
            "status": "completed",
            "service_mode": snap.get("service_mode", "human_active"),
            "assistant_text": "",
        }

    async def cancel_or_close_by_customer(self, cid: str) -> dict[str, Any]:
        snap = await self.store.snapshot(cid)
        mode = snap.get("service_mode", "ai")
        if mode == "ai":
            return {"service_mode": "ai", "closed": False}
        closed_status = "cancelled" if mode == "handoff_pending" else "resolved"
        return await self.close_handoff(cid, closed_by="user", target_status=closed_status)

    # ------------------------------------------------------------------
    # 坐席工作台操作（接单 / 回复 / 拟稿 / 备注 / 交还 AI）
    # ------------------------------------------------------------------

    async def list_tickets_enriched(self, *, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        tickets = await self.store.handoff.list_tickets(status=status, limit=limit)
        counts = await self.store.handoff.count_tickets_by_status()
        enriched: list[dict[str, Any]] = []
        for t in tickets:
            cid = t["conversation_id"]
            try:
                snap = await self.store.snapshot(cid)
            except StoreError:
                continue
            enriched.append(
                {
                    **t,
                    "title": snap.get("title", "新对话"),
                    "last_message_preview": snap.get("last_message_preview", ""),
                    "service_mode": snap.get("service_mode", "ai"),
                    "unread_for_agent": int(snap.get("unread_for_agent", 0)),
                    "has_voice": bool(snap.get("has_voice", False)),
                    "turn_count": int(snap.get("turn_count", 0)),
                }
            )
        return {"counts": counts, "items": enriched}

    async def get_conversation_detail_for_agent(self, cid: str) -> dict[str, Any]:
        snap = await self.store.snapshot(cid)
        await self.store.clear_unread_for_agent(cid)
        snap["unread_for_agent"] = 0
        owner_id = await self.store.owner_of(cid)
        owner_profile, recent_episodes, advisor_note = await self._load_owner_context(owner_id, cid)
        ticket = (
            await self.store.handoff.get_active_ticket_for_conv(cid)
            or await self.store.handoff.get_latest_ticket_for_conv(cid)
        )
        return {
            "conversation": snap,
            "ticket": ticket,
            "owner_profile": owner_profile,
            "recent_episodes": recent_episodes,
            "advisor_note": advisor_note,
        }

    async def accept_conversation(self, cid: str, *, greeting: str | None = None) -> dict[str, Any]:
        snap = await self.store.snapshot(cid)
        owner_id = await self.store.owner_of(cid)
        presence = await self.get_effective_presence()
        display_name = presence["display_name"]
        ts = now_ms()

        # 停止任何在途 AI 生成任务及活跃 AI 语音会话（防语音抢答）
        cancelled_turn, active_voices = await self.store.cancel_active_and_stop_voices(cid)
        if self.chat_service is not None:
            if cancelled_turn:
                self.chat_service.cancel(cancelled_turn)
            for voice in active_voices:
                try:
                    await self.chat_service.rtc.stop(voice)
                except Exception as exc:
                    logger.warning("Stopping voice for human takeover failed: %s", type(exc).__name__)
        voice_stopped = len(active_voices) > 0

        ticket = await self.store.handoff.get_active_ticket_for_conv(cid)
        if ticket is None:
            latest = await self.store.handoff.get_latest_ticket_for_conv(cid)
            if latest is not None and latest["status"] == "offline_message":
                ticket = await self.store.handoff.update_ticket(
                    latest["ticket_id"], status="active", accepted_at=ts
                )
            else:
                _, summary_snapshot = await self._build_summary_snapshot(owner_id, cid, snap)
                ticket = await self.store.handoff.create_ticket(
                    conversation_id=cid,
                    owner_id=owner_id,
                    status="active",
                    trigger_source="agent_takeover",
                    reason="人工顾问主动介入对话",
                    summary_snapshot=summary_snapshot,
                )
        elif ticket["status"] != "active":
            ticket = await self.store.handoff.update_ticket(
                ticket["ticket_id"], status="active", accepted_at=ts
            )

        already_human = snap.get("service_mode") == "human_active"
        sys_turn = None
        if not already_human:
            voice_hint = "，已为您切换为文字沟通" if voice_stopped else ""
            sys_turn, _ = await self.store.add_message_turn(
                cid,
                responder_type="system",
                sender_name="handoff_accepted",
                assistant_text=f"{display_name}已接入为您服务{voice_hint}。",
                clear_unread=True,
                emit_event="",
            )
            await self.store.set_service_mode(
                cid,
                "human_active",
                active_ticket_id=ticket["ticket_id"],
                clear_unread=True,
                event_name="handoff.accepted",
                event_payload={
                    "ticket": ticket,
                    "agent_name": display_name,
                    "voice_stopped": voice_stopped,
                    "system_turn": sys_turn,
                },
            )
            await self._emit_agent_event(
                "ticket.updated",
                ticket=ticket,
                conversation_id=cid,
                service_mode="human_active",
            )

        greeting_turn = None
        if greeting and greeting.strip():
            msg_res = await self.send_agent_message(cid, greeting.strip())
            greeting_turn = msg_res["turn"]

        return {
            "service_mode": "human_active",
            "ticket": ticket,
            "voice_stopped": voice_stopped,
            "system_turn": sys_turn,
            "greeting_turn": greeting_turn,
        }

    async def send_agent_message(
        self,
        cid: str,
        content: str,
        *,
        key: str | None = None,
        images: list[dict] | None = None,
    ) -> dict[str, Any]:
        snap = await self.store.snapshot(cid)
        # 移动端极致省一步：如果还没点「接入对话」，发送第一条消息时自动完成接单！
        if snap.get("service_mode") != "human_active":
            await self.accept_conversation(cid)

        presence = await self.get_effective_presence()
        display_name = presence["display_name"]
        turn, created = await self.store.add_message_turn(
            cid,
            responder_type="human",
            user_text="",
            assistant_text=content,
            sender_name=display_name,
            input_type="human_agent",
            attachments=images,
            key=key,
            clear_unread=True,
            emit_event="human.message",
            extra_event={"agent_name": display_name},
        )
        ticket = await self.store.handoff.get_active_ticket_for_conv(cid)
        if created and ticket is not None:
            ticket = await self.store.handoff.update_ticket(ticket["ticket_id"], touch=True)
        if created:
            await self._emit_agent_event(
                "agent.message",
                conversation_id=cid,
                ticket_id=ticket["ticket_id"] if ticket else None,
                turn=turn,
            )
        return {"turn": turn, "duplicate": not created, "ticket": ticket}

    async def save_advisor_note(self, cid: str, note: str) -> dict[str, Any]:
        cleaned = (note or "").strip()
        owner_id = await self.store.owner_of(cid)
        ticket = (
            await self.store.handoff.get_active_ticket_for_conv(cid)
            or await self.store.handoff.get_latest_ticket_for_conv(cid)
        )
        if ticket is not None:
            await self.store.handoff.update_ticket(ticket["ticket_id"], agent_note=cleaned, touch=False)

        if hasattr(self.store, "memory") and cleaned:
            conv_mem = await self.store.get_conversation_memory(cid)
            store_id = conv_mem.get("memory_store_id")
            if not store_id:
                default_store = await self.store.memory.ensure_default_store(owner_id)
                store_id = default_store["id"]
                await self.store.save_conversation_memory(cid, memory_store_id=store_id)
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
            md_body = f"# 人工顾问跟进备注\n- 更新时间：{stamp}\n- 会话 ID：{cid}\n\n{cleaned}\n"
            await self.store.memory.create_memory(
                owner_id,
                store_id,
                path=ADVISOR_NOTES_MEMORY_PATH,
                content=md_body,
                actor_type="user_actor",
                on_conflict="overwrite",
            )
        return {"saved": True, "advisor_note": cleaned}

    async def close_handoff(
        self,
        cid: str,
        *,
        agent_note: str = "",
        closing_message: str = "",
        closed_by: str = "agent",
        target_status: str = "resolved",
    ) -> dict[str, Any]:
        snap = await self.store.snapshot(cid)
        presence = await self.get_effective_presence()
        display_name = presence["display_name"]

        if closing_message and closing_message.strip():
            await self.send_agent_message(cid, closing_message.strip())

        if agent_note and agent_note.strip():
            await self.save_advisor_note(cid, agent_note.strip())

        ts = now_ms()
        ticket = await self.store.handoff.get_active_ticket_for_conv(cid)
        if ticket is not None:
            ticket = await self.store.handoff.update_ticket(
                ticket["ticket_id"],
                status=target_status,
                closed_at=ts,
                agent_note=agent_note.strip() if agent_note.strip() else None,
            )

        if closed_by == "user":
            sys_text = "已为您切回智能产品顾问，随时继续为您解答。"
        elif closed_by == "timeout":
            sys_text = f"因长时间未继续交流，本次{display_name}服务已自动结束，智能产品顾问随时为您继续解答。"
        else:
            sys_text = f"{display_name}本次服务已结束，智能产品顾问随时为您继续解答。"

        sys_turn, _ = await self.store.add_message_turn(
            cid,
            responder_type="system",
            sender_name="handoff_closed",
            assistant_text=sys_text,
            clear_unread=True,
            emit_event="",
        )
        await self.store.set_service_mode(
            cid,
            "ai",
            active_ticket_id=None,
            clear_unread=True,
            event_name="handoff.closed",
            event_payload={
                "ticket": ticket,
                "closed_by": closed_by,
                "system_turn": sys_turn,
            },
        )
        await self._emit_agent_event(
            "ticket.closed",
            ticket=ticket,
            conversation_id=cid,
            closed_by=closed_by,
        )
        return {"service_mode": "ai", "ticket": ticket, "system_turn": sys_turn, "closed": True}

    async def draft_reply(self, cid: str, *, hint: str = "") -> str:
        """AI 辅助拟回复：供坐席工作台一键起草回复草稿，不直接发给顾客。"""
        snap = await self.store.snapshot(cid)
        owner_id = await self.store.owner_of(cid)
        owner_profile, _, advisor_note = await self._load_owner_context(owner_id, cid)
        history = await self.store.history(cid)

        latest_q = ""
        for m in reversed(history):
            if m.get("role") == "user":
                latest_q = m["content"]
                break

        rag_context = ""
        if self.retrieve is not None and latest_q:
            try:
                rag_context = await self.retrieve(latest_q)
            except Exception:
                rag_context = ""

        if self.draft_generator is not None:
            draft = await self.draft_generator(
                history=history,
                rag_context=rag_context,
                owner_profile=owner_profile,
                advisor_note=advisor_note,
                hint=hint,
            )
            if draft and draft.strip():
                return draft.strip()

        # 离线/演练模式本地兜底草稿
        if hint and hint.strip():
            return f"您好，刚帮您核对了仓库今天的实时情况：{hint.strip()}。如果您看中哪款，我可以再帮您核对具体配置和发车时间。"
        return (
            f"您好，我是暴龙{settings.AGENT_DISPLAY_NAME}，已经看到您刚才咨询的「{snap.get('title', '选购需求')}」了，"
            "我这边正帮您核对今天的实时现货和到手价，稍等一两分钟马上把推荐方案发给您。"
        )
