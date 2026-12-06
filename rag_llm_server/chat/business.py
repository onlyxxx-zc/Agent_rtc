"""Business routing and an isolated backend for explicitly requested demo orders."""

import asyncio
from contextlib import closing
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sqlite3
import time


@dataclass(frozen=True)
class DemoOrder:
    product: str
    tracking: str
    can_return: bool


DEMO_ORDERS = {
    "DEMO-1001": DemoOrder("跑鞋", "已签收", True),
    "DEMO-1002": DemoOrder("蓝牙耳机", "已发货，运输中", False),
    "DEMO-1003": DemoOrder("生鲜水果", "已签收", False),
}
_DEMO_ID = re.compile(r"(?:\bDEMO|演示订单)[\s-]*([0-9〇零一二三四五六七八九]{4,})", re.I | re.ASCII)
_ORDER_DIGITS = str.maketrans("〇零一二三四五六七八九", "00123456789")
_REAL_ID = re.compile(r"(?:订单号|单号)[：:\s]*[0-9]{4,}")
_TRACK = re.compile(r"查.{0,6}(?:物流|快递|订单|包裹)|查单|在哪[儿里]?|到哪[儿里]?|发货了[吗没]|寄出[了没]|进度|还没收到")
_ORDER_CONTEXT = re.compile(r"订单|我的|我.{0,6}买|这单|那单|这一单|这个包裹|这件|那件|这双|那双|这个|那个|^那")
_ELIGIBILITY = re.compile(r"(?:还能|可以|能不能|能|可不可以).{0,4}退|退货资格|符合.{0,5}退")
_APPLY = re.compile(r"(?:申请|办理|发起|提交)(?:一下|一笔|这笔|这单的)?(?:退款|退货)|(?:帮我|给我|我要|我想)(?:先|直接)?(?:退款|退货)")
_ALONG_WITH_RETURN = re.compile(r"(?:行|能|可以)的话.{0,9}(?:帮我|给我).{0,5}(?:申请|办理|提交|发起)")
_HOWTO = re.compile(r"(?:怎么|怎样|如何|流程|步骤).{0,10}(?:申请|办理|提交|发起)|(?:申请|办理|提交|发起).{0,6}(?:步骤|条件|流程|吗)")
_CANCEL = re.compile(r"(?:不用了|不退了|取消|先不办|算了)[。！!\s]*")
_YES = re.compile(r"(?:好|好的|可以|行|确认|确认提交|提交吧|同意)[。！!\s]*")
_NEGATIVE_ACTION = re.compile(r"(?:别|不要|先不|不用|无需).{0,5}(?:申请|办理|提交|发起|退款|退货)")
_CONFIRM_PROMPT = "要提交这笔演示退货申请吗？"


class BusinessService:
    def __init__(self, path: Path | None = None):
        self.path = path or Path(os.getenv(
            "CHAT_DEMO_ORDERS_DB", str(Path(__file__).resolve().parents[1] / "demo_orders.sqlite3"),
        ))

    async def handle(self, owner_id, conversation_id, question, history, *, is_active):
        question = question.strip()
        if _YES.fullmatch(question) or _CANCEL.fullmatch(question):
            if not history or history[-1].get("role") != "assistant" or not history[-1].get(
                "content", "",
            ).endswith(_CONFIRM_PROMPT):
                return None
            if not await is_active():
                return None
            if not self.path.is_file():
                return None
            return await asyncio.to_thread(
                self._resolve_pending, owner_id, conversation_id, bool(_YES.fullmatch(question)),
            )
        if _NEGATIVE_ACTION.search(question):
            if self.path.is_file():
                await asyncio.to_thread(self._resolve_pending, owner_id, conversation_id, False)
            return "好的，这次不提交退货申请。"
        explicit_orders = list(_DEMO_ID.finditer(question))
        order_ids = {match.group(1).translate(_ORDER_DIGITS) for match in explicit_orders}
        if len(order_ids) > 1:
            return "您提到了几笔演示订单，请先告诉我这次要处理哪一笔。"
        order_match = explicit_orders[0] if explicit_orders else None
        demo_requested = bool(order_match or "演示订单" in question)
        order_context = demo_requested or bool(_ORDER_CONTEXT.search(question))
        action_text = re.sub(r"\s+", "", _DEMO_ID.sub("", question))
        eligibility = bool(_ELIGIBILITY.search(question) and order_context)
        apply = bool(not _HOWTO.search(action_text) and (
            _APPLY.search(action_text) or (eligibility and _ALONG_WITH_RETURN.search(action_text))
        ))
        tracking = bool(_TRACK.search(question) and (
            order_context or re.search(r"查.{0,6}(?:物流|快递|订单|包裹)|查单|还没收到", question)
        ))
        # Only a genuine follow-up to an explicit demo ID can inherit that ID.
        if not order_match and (eligibility or tracking or apply) and not _REAL_ID.search(question):
            previous = next((m.get("content", "") for m in reversed(history) if m.get("role") == "user"), "")
            order_match = _DEMO_ID.search(previous) if question.startswith(("那", "这个", "这单", "那单", "可以的话")) else None
        if not (demo_requested or order_match or tracking or eligibility or apply or _REAL_ID.search(question)):
            return None
        if not (demo_requested or order_match):
            return "我这里暂时查不到真实订单，可以在订单详情查看，或说「转人工」请顾问核实。"
        if not order_match:
            return "请选一笔演示订单：DEMO-1001 跑鞋，DEMO-1002 蓝牙耳机，或 DEMO-1003 生鲜水果。"
        order_id = "DEMO-" + order_match.group(1).translate(_ORDER_DIGITS)
        order = DEMO_ORDERS.get(order_id)
        if not order:
            return "没找到这笔演示订单。可试 DEMO-1001、DEMO-1002 或 DEMO-1003。"
        if not (eligibility or apply):
            return f"演示订单 {order_id} 的{order.product}{order.tracking}。"
        prefix = f"演示订单 {order_id} 的{order.product}{order.tracking}。"
        if not order.can_return:
            reason = "需要签收后再核验退货资格" if order_id == "DEMO-1002" else "这笔生鲜演示订单不支持无理由退货"
            return f"{prefix}{reason}。"
        if not apply:
            return f"{prefix}这笔演示订单符合退货条件。"
        if not await is_active():
            return None
        return await asyncio.to_thread(self._prepare, owner_id, conversation_id, order_id, prefix)

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=1)
        try:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS pending_return (
                    owner TEXT NOT NULL, conversation TEXT NOT NULL, order_id TEXT NOT NULL,
                    expires REAL NOT NULL, PRIMARY KEY (owner, conversation)
                );
                CREATE TABLE IF NOT EXISTS demo_return (
                    owner TEXT NOT NULL, order_id TEXT NOT NULL, created REAL NOT NULL,
                    PRIMARY KEY (owner, order_id)
                );
            """)
        except BaseException:
            connection.close()
            raise
        return connection

    def _prepare(self, owner, conversation, order_id, prefix):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute(
                "SELECT 1 FROM demo_return WHERE owner=? AND order_id=?", (owner, order_id),
            ).fetchone()
            if exists:
                return f"{prefix}演示退货申请已提交。"
            db.execute(
                "INSERT OR REPLACE INTO pending_return VALUES (?, ?, ?, ?)",
                (owner, conversation, order_id, time.time() + 300),
            )
        return f"{prefix}符合退货条件。{_CONFIRM_PROMPT}"

    def _resolve_pending(self, owner, conversation, confirm):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                "SELECT order_id, expires FROM pending_return WHERE owner=? AND conversation=?",
                (owner, conversation),
            ).fetchone()
            if not pending:
                return None
            db.execute(
                "DELETE FROM pending_return WHERE owner=? AND conversation=?", (owner, conversation),
            )
            order_id, expires = pending
            if expires < time.time():
                return "这笔演示退货的确认已过期，可以重新发起。"
            if not confirm:
                return "已取消这笔演示退货申请。"
            db.execute(
                "INSERT OR IGNORE INTO demo_return VALUES (?, ?, ?)", (owner, order_id, time.time()),
            )
        return f"演示订单 {order_id} 的退货申请已提交。"
