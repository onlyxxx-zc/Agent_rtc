"""个人微信提醒适配器（支持 WxPusher、Server酱 Turbo 与本地 Mock 模式）。

架构特点：
1. 纯出站 HTTPS 推送，不依赖企业微信、不依赖营业执照、无个人微信 Hook 封号风险。
2. 统一 NotifyMessage 契约，支持在 .env 中通过 WECHAT_NOTIFY_PROVIDER 热切换。
3. 失败不阻塞主对话流程：所有网络调用带独立超时与日志记录。
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
import logging
from typing import Any, Protocol

import httpx

from config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NotifyMessage:
    title: str
    trigger_label: str
    customer_profile: str
    latest_question: str
    pending_count: int
    workbench_url: str
    conversation_id: str
    ticket_id: str
    is_reminder: bool = False
    is_offline: bool = False


@dataclass(frozen=True)
class NotifyResult:
    ok: bool
    provider: str
    detail: str = ""


class WeChatNotifierProtocol(Protocol):
    provider_name: str

    async def send(self, message: NotifyMessage) -> NotifyResult: ...
    async def close(self) -> None: ...


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def render_html_card(msg: NotifyMessage) -> str:
    """渲染适合 WxPusher 微信服务号内阅读的 HTML 提醒卡片（含大号一键跳转按钮）。"""
    badge = "离线留言" if msg.is_offline else ("等待催办" if msg.is_reminder else "新转人工请求")
    badge_bg = "#64748b" if msg.is_offline else ("#d97706" if msg.is_reminder else "#059669")
    profile_line = escape(msg.customer_profile or "暂无已采集画像")
    question_line = escape(_truncate(msg.latest_question or "顾客已发起转人工会话", 220))
    trigger_line = escape(msg.trigger_label or "顾客发起转接")
    safe_url = escape(msg.workbench_url, quote=True)
    title = escape(msg.title)

    return (
        "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;"
        "line-height:1.6;color:#1e293b;padding:4px 0;'>"
        f"<div style='margin-bottom:10px;'>"
        f"<span style='display:inline-block;background:{badge_bg};color:#fff;font-size:12px;"
        f"padding:2px 8px;border-radius:999px;font-weight:600;'>{badge}</span>"
        f"<strong style='margin-left:8px;font-size:16px;color:#0f172a;'>{title}</strong>"
        "</div>"
        "<div style='background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px;margin-bottom:14px;'>"
        f"<div style='margin-bottom:6px;font-size:13px;color:#475569;'><b>触发方式：</b>{trigger_line}</div>"
        f"<div style='margin-bottom:6px;font-size:13px;color:#475569;'><b>顾客画像：</b>{profile_line}</div>"
        f"<div style='margin-bottom:6px;font-size:13px;color:#475569;'><b>当前排队：</b>{msg.pending_count} 位待接入</div>"
        f"<div style='font-size:14px;color:#0f172a;'><b>顾客最新消息：</b>{question_line}</div>"
        "</div>"
        f"<a href='{safe_url}' style='display:block;text-align:center;background:#07c160;color:#ffffff;"
        "text-decoration:none;font-weight:600;font-size:15px;padding:12px 16px;border-radius:8px;margin-bottom:10px;'>"
        "立即接入回复顾客</a>"
        f"<div style='font-size:12px;color:#94a3b8;word-break:break-all;'>"
        f"若按钮未自动跳转，请点击或复制下方免登链接（30 分钟内有效）：<br/>{safe_url}</div>"
        "</div>"
    )


def render_markdown_card(msg: NotifyMessage) -> str:
    """渲染适合 Server酱 Turbo 的 Markdown 提醒内容。"""
    badge = "离线留言" if msg.is_offline else ("等待催办" if msg.is_reminder else "新转人工请求")
    profile_line = msg.customer_profile or "暂无已采集画像"
    question_line = _truncate(msg.latest_question or "顾客已发起转人工会话", 220)
    return (
        f"### 【{badge}】{msg.title}\n\n"
        f"- **触发方式**：{msg.trigger_label}\n"
        f"- **顾客画像**：{profile_line}\n"
        f"- **当前排队**：{msg.pending_count} 位待接入\n"
        f"- **最新消息**：{question_line}\n\n"
        f"[👉 点击立即接入回复（30 分钟免登）]({msg.workbench_url})\n\n"
        f"直达链接：`{msg.workbench_url}`"
    )


class MockWeChatNotifier:
    """本地开发与自动化测试使用的模拟微信推送器（控制台打印直达链接 + 内存留痕）。"""

    provider_name = "mock"

    def __init__(self):
        self.sent_messages: list[dict[str, Any]] = []

    async def send(self, message: NotifyMessage) -> NotifyResult:
        record = {
            "title": message.title,
            "trigger_label": message.trigger_label,
            "customer_profile": message.customer_profile,
            "latest_question": message.latest_question,
            "pending_count": message.pending_count,
            "workbench_url": message.workbench_url,
            "conversation_id": message.conversation_id,
            "ticket_id": message.ticket_id,
            "is_reminder": message.is_reminder,
            "is_offline": message.is_offline,
        }
        self.sent_messages.append(record)
        logger.info(
            "[WeChatMock] %s | cid=%s | ticket=%s | q=%s | url=%s",
            message.title,
            message.conversation_id[:8],
            message.ticket_id[:8],
            _truncate(message.latest_question, 60),
            message.workbench_url,
        )
        return NotifyResult(ok=True, provider=self.provider_name, detail="logged_locally")

    async def close(self) -> None:
        return None


class WxPusherNotifier:
    """WxPusher 个人微信服务号推送适配器（无需企业微信/营业执照）。"""

    provider_name = "wxpusher"

    def __init__(self, app_token: str, uids: list[str], *, api_url: str | None = None):
        self.app_token = app_token.strip()
        self.uids = [u.strip() for u in uids if u and u.strip()]
        self.api_url = (api_url or settings.WXPUSHER_API_URL).strip()
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=8.0)
        return self._client

    async def send(self, message: NotifyMessage) -> NotifyResult:
        if not self.app_token or not self.uids:
            return NotifyResult(ok=False, provider=self.provider_name, detail="wxpusher_not_configured")

        # WxPusher 限制 summary 尽量精简、url < 400 字符
        summary = _truncate(f"{message.title}：{_truncate(message.latest_question, 16)}", 30)
        payload: dict[str, Any] = {
            "appToken": self.app_token,
            "content": render_html_card(message),
            "summary": summary,
            "contentType": 2,  # HTML
            "uids": self.uids,
        }
        if message.workbench_url and len(message.workbench_url) < 395:
            payload["url"] = message.workbench_url

        try:
            resp = await self._get_client().post(self.api_url, json=payload)
            resp.raise_for_status()
            body = resp.json()
            if body.get("code") == 1000 and body.get("success", True):
                items = body.get("data")
                if isinstance(items, list) and items:
                    ok_items = [it for it in items if isinstance(it, dict) and it.get("code") == 1000]
                    if not ok_items:
                        reasons = [
                            f"{it.get('status') or it.get('code')}"
                            for it in items
                            if isinstance(it, dict)
                        ]
                        detail = "；".join(reasons) or "all_recipients_failed"
                        logger.warning("[WxPusher] recipient delivery failed: %s", detail)
                        return NotifyResult(ok=False, provider=self.provider_name, detail=detail)
                return NotifyResult(ok=True, provider=self.provider_name, detail="sent")
            detail = str(body.get("msg") or f"code={body.get('code')}")
            logger.warning("[WxPusher] send rejected: %s", detail)
            return NotifyResult(ok=False, provider=self.provider_name, detail=detail)
        except Exception as exc:
            logger.warning("[WxPusher] send failed: %s: %s", type(exc).__name__, exc)
            return NotifyResult(ok=False, provider=self.provider_name, detail=type(exc).__name__)

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None


class ServerChanNotifier:
    """Server酱 Turbo（方糖个人微信服务号）推送适配器。"""

    provider_name = "serverchan"

    def __init__(self, sendkey: str):
        self.sendkey = sendkey.strip()
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=8.0)
        return self._client

    async def send(self, message: NotifyMessage) -> NotifyResult:
        if not self.sendkey:
            return NotifyResult(ok=False, provider=self.provider_name, detail="serverchan_not_configured")

        url = f"https://sctapi.ftqq.com/{self.sendkey}.send"
        payload = {
            "title": _truncate(message.title, 32),
            "desp": render_markdown_card(message),
            "short": _truncate(message.latest_question or message.trigger_label, 64),
        }
        try:
            resp = await self._get_client().post(url, data=payload)
            resp.raise_for_status()
            body = resp.json()
            if body.get("code") == 0:
                return NotifyResult(ok=True, provider=self.provider_name, detail="sent")
            detail = str(body.get("message") or f"code={body.get('code')}")
            logger.warning("[ServerChan] send rejected: %s", detail)
            return NotifyResult(ok=False, provider=self.provider_name, detail=detail)
        except Exception as exc:
            logger.warning("[ServerChan] send failed: %s: %s", type(exc).__name__, exc)
            return NotifyResult(ok=False, provider=self.provider_name, detail=type(exc).__name__)

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None


def create_wechat_notifier(provider: str | None = None) -> WeChatNotifierProtocol:
    """根据环境变量装配个人微信通知器（支持 auto 自动选择）。"""
    chosen = (provider or settings.WECHAT_NOTIFY_PROVIDER or "auto").strip().lower()
    wx_uids = [u.strip() for u in (settings.WXPUSHER_UIDS or "").split(",") if u.strip()]

    if chosen == "auto":
        if settings.WXPUSHER_APP_TOKEN and wx_uids:
            chosen = "wxpusher"
        elif settings.SERVERCHAN_SENDKEY:
            chosen = "serverchan"
        else:
            chosen = "mock"

    if chosen == "wxpusher":
        return WxPusherNotifier(settings.WXPUSHER_APP_TOKEN, wx_uids)
    if chosen == "serverchan":
        return ServerChanNotifier(settings.SERVERCHAN_SENDKEY)
    return MockWeChatNotifier()
