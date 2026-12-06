import asyncio
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from chat.app import create_chat_app
from chat.sqlite_store import SQLiteConversationStore
from config import settings
from services.llm_router import is_explicit_handoff_request
from services.wechat_notifier import (
    MockWeChatNotifier,
    NotifyMessage,
    ServerChanNotifier,
    WxPusherNotifier,
    render_html_card,
    render_markdown_card,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def agent_access_key(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ACCESS_KEY", "test-only")


def msg(content, **extra):
    return {"content": content, "client_message_id": str(uuid4()), **extra}


async def create_conv(client: AsyncClient, auth: dict | None = None, title: str | None = None):
    payload = {"title": title} if title is not None else None
    resp = await client.post("/api/chat/conversations", headers=auth or {}, json=payload)
    assert resp.status_code == 201, resp.text
    data = resp.json()
    headers = {"Authorization": f"Bearer {data['conversation_token']}"}
    return data, headers


def _extract_magic_token(workbench_url: str) -> str:
    parsed = urlsplit(workbench_url)
    tokens = parse_qs(parsed.query).get("t") or []
    assert tokens, f"Missing magic token in URL: {workbench_url}"
    return tokens[0]


@pytest.mark.anyio
async def test_full_handoff_lifecycle_wechat_magic_link_and_ai_continuity(tmp_path):
    db_file = tmp_path / "handoff_e2e.sqlite3"
    notifier = MockWeChatNotifier()
    captured_calls: list[dict] = []

    async def fake_generate(history, context, decision=None, memory_context=None, *, agent_status=None):
        captured_calls.append({"history": history, "agent_status": agent_status, "memory_context": memory_context})
        last_q = history[-1]["content"]
        if "8000" in last_q or "游戏" in last_q:
            yield "八千打游戏主要看显卡和散热，具体型号和当天实时库存报价我可以帮你连线数码顾问按今天现货配几款。"
        else:
            yield f"好的，结合前面记录回答你：{last_q}"

    async def fake_draft(**kwargs):
        return f"你好，刚核对今天现货：{kwargs.get('hint', '')}，下单顺丰当日发。"

    store = SQLiteConversationStore(db_file)
    app = create_chat_app(
        demo=True,
        store=store,
        generate=fake_generate,
        notifier=notifier,
        draft_generator=fake_draft,
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 0. 登录工作台将坐席设为手动在线，避免夜间测试时间影响
            login_resp = await client.post(
                "/api/agent/auth/login",
                json={"access_key": settings.AGENT_ACCESS_KEY, "device_label": "pytest"},
            )
            assert login_resp.status_code == 200, login_resp.text
            agent_token = login_resp.json()["agent_token"]
            agent_headers = {"Authorization": f"Bearer {agent_token}"}

            p_resp = await client.patch(
                "/api/agent/presence",
                headers=agent_headers,
                json={"manual_status": "online"},
            )
            assert p_resp.status_code == 200
            assert p_resp.json()["status"] == "online"

            # 公开状态接口可见在线状态
            pub_status = (await client.get("/api/chat/agent/status")).json()
            assert pub_status["status"] == "online"
            assert pub_status["display_name"] == settings.AGENT_DISPLAY_NAME

            # 1. 顾客首轮咨询 -> AI 感知在线状态并在完成时下发 suggested_action
            conv, user_headers = await create_conv(client)
            cid = conv["conversation_id"]
            r1 = await client.post(
                f"/api/chat/conversations/{cid}/turns?wait=true",
                headers=user_headers,
                json=msg("预算8000元打游戏，今天有什么数码笔记本现货？"),
            )
            assert r1.status_code == 200
            assert "实时在线" in (captured_calls[-1]["agent_status"] or "")

            snap1 = (await client.get(f"/api/chat/conversations/{cid}", headers=user_headers)).json()
            assert snap1["turns"][0].get("suggested_action", {}).get("type") == "transfer_human"
            assert snap1["turns"][0]["suggested_action"]["agent_status"] == "online"

            # 普通顾客 token 严禁访问坐席工作台接口
            forbidden = await client.get("/api/agent/tickets", headers=user_headers)
            assert forbidden.status_code == 401

            # 2. 顾客点击「立即连线数码顾问」发起转人工 -> 推送 1 次微信提醒（含 Magic Link）
            h_resp = await client.post(
                f"/api/chat/conversations/{cid}/handoff",
                headers=user_headers,
                json={"trigger": "ai_card", "reason": "核实 8000 元游戏本实时现货"},
            )
            assert h_resp.status_code == 201, h_resp.text
            assert h_resp.json()["service_mode"] == "handoff_pending"
            await asyncio.sleep(0.05)  # 等待异步通知完成
            assert len(notifier.sent_messages) == 1
            sent_card = notifier.sent_messages[0]
            assert sent_card["conversation_id"] == cid
            magic_token = _extract_magic_token(sent_card["workbench_url"])

            # 幂等：重复点转人工不重复建单、不重复推微信
            h_dup = await client.post(
                f"/api/chat/conversations/{cid}/handoff",
                headers=user_headers,
                json={"trigger": "ai_card"},
            )
            assert h_dup.status_code == 201
            assert h_dup.json()["already_active"] is True
            await asyncio.sleep(0.05)
            assert len(notifier.sent_messages) == 1

            # 3. 等待期间顾客连续发 3 条补充消息 -> 绝不调 LLM、不报 409、不重复轰炸微信
            ai_calls_before = len(captured_calls)
            for extra_text in ["主要玩黑神话和 CS2", "最好 16 寸高刷屏", "有免息分期吗"]:
                mr = await client.post(
                    f"/api/chat/conversations/{cid}/turns",
                    headers=user_headers,
                    json=msg(extra_text),
                )
                assert mr.status_code == 200, mr.text
                assert mr.json()["status"] == "completed"
                assert mr.json()["assistant_text"] == ""
            assert len(captured_calls) == ai_calls_before
            await asyncio.sleep(0.05)
            assert len(notifier.sent_messages) == 1

            # 4. 微信点免登链接换票（防篡改测试 + 正常换票）
            bad_ex = await client.post(
                "/api/agent/auth/exchange",
                json={"magic_token": magic_token + "tampered"},
            )
            assert bad_ex.status_code == 401

            ex_resp = await client.post(
                "/api/agent/auth/exchange",
                json={"magic_token": magic_token, "device_label": "wechat_ios"},
            )
            assert ex_resp.status_code == 200, ex_resp.text
            wx_agent_headers = {"Authorization": f"Bearer {ex_resp.json()['agent_token']}"}
            assert ex_resp.json()["conversation_id"] == cid

            # 5. 工作台查看队列与详情（含长期画像 + 未读清零）
            tickets_resp = (await client.get("/api/agent/tickets?status=open", headers=wx_agent_headers)).json()
            assert tickets_resp["counts"]["pending"] == 1
            assert tickets_resp["items"][0]["conversation_id"] == cid
            assert tickets_resp["items"][0]["unread_for_agent"] >= 3

            detail = (await client.get(f"/api/agent/conversations/{cid}", headers=wx_agent_headers)).json()
            assert detail["conversation"]["unread_for_agent"] == 0
            assert detail["owner_profile"].get("budget") == "预算8000元"

            # 6. 工作台直接发送首条人工回复（自动接单 -> human_active）+ 连续发第二条带图片
            m1 = await client.post(
                f"/api/agent/conversations/{cid}/messages",
                headers=wx_agent_headers,
                json={
                    "client_message_id": str(uuid4()),
                    "content": "你好，拯救者 Y7000P 4060 16寸今天仓库现货 7999 元，支持 6 期免息。",
                },
            )
            assert m1.status_code == 201, m1.text

            m2 = await client.post(
                f"/api/agent/conversations/{cid}/messages",
                headers=wx_agent_headers,
                json={
                    "client_message_id": str(uuid4()),
                    "content": "这是今天的实拍配置单",
                    "images": [
                        {
                            "id": "img-1",
                            "name": "quote.png",
                            "mime_type": "image/png",
                            "size": 128,
                            "data_url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                        }
                    ],
                },
            )
            assert m2.status_code == 201, m2.text

            # AI 辅助拟稿接口
            draft_resp = await client.post(
                f"/api/agent/conversations/{cid}/draft-reply",
                headers=wx_agent_headers,
                json={"hint": "Y7000P 7999现货"},
            )
            assert draft_resp.status_code == 200
            assert "7999" in draft_resp.json()["draft"]

            # 人工模式下若工作台活跃（有心跳），顾客再发消息不触发微信轰炸
            assert (await client.post("/api/agent/heartbeat", headers=wx_agent_headers)).status_code == 204
            c_follow = await client.post(
                f"/api/chat/conversations/{cid}/turns",
                headers=user_headers,
                json=msg("太好了，那我准备下单这款 Y7000P"),
            )
            assert c_follow.status_code == 200
            assert len(captured_calls) == ai_calls_before
            await asyncio.sleep(0.05)
            assert len(notifier.sent_messages) == 1

            # 7. 结束人工服务交还 AI，同时写入顾问备注到 Memory Store
            close_resp = await client.post(
                f"/api/agent/conversations/{cid}/close",
                headers=wx_agent_headers,
                json={"agent_note": "已向顾客报价拯救者 Y7000P 4060 现货 7999 元，支持 6 期免息"},
            )
            assert close_resp.status_code == 200
            assert close_resp.json()["service_mode"] == "ai"

            # 8. 交还 AI 后顾客追问 -> AI 历史完整继承人工回复与顾问备注！
            r_after = await client.post(
                f"/api/chat/conversations/{cid}/turns?wait=true",
                headers=user_headers,
                json=msg("那刚才顾问说的那款发货几天到？"),
            )
            assert r_after.status_code == 200
            assert len(captured_calls) == ai_calls_before + 1
            last_history = captured_calls[-1]["history"]
            assert any("[人工顾问已回复]" in m["content"] and "Y7000P" in m["content"] for m in last_history)
            custom_mems = captured_calls[-1]["memory_context"].custom_memories
            assert any(path == "/notes/advisor.md" and "7999" in body for path, body in custom_mems)
    finally:
        await store.close()


@pytest.mark.anyio
async def test_voice_conflict_and_restart_persistence(tmp_path):
    db_file = tmp_path / "handoff_restart.sqlite3"
    notifier = MockWeChatNotifier()

    store1 = SQLiteConversationStore(db_file)
    app1 = create_chat_app(demo=True, store=store1, notifier=notifier)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client:
        login = (await client.post("/api/agent/auth/login", json={"access_key": settings.AGENT_ACCESS_KEY})).json()
        agent_headers = {"Authorization": f"Bearer {login['agent_token']}"}
        await client.patch("/api/agent/presence", headers=agent_headers, json={"manual_status": "online"})

        conv, user_headers = await create_conv(client)
        cid = conv["conversation_id"]

        # 开启语音通话
        v = (await client.post(f"/api/chat/conversations/{cid}/voice-sessions", headers=user_headers)).json()
        vid = v["voice_session_id"]
        assert (await client.post(f"/api/chat/conversations/{cid}/voice-sessions/{vid}/start", headers=user_headers)).status_code == 200

        # 顾客点击转人工，顾问接入 -> 自动停止活跃语音会话
        await client.post(f"/api/chat/conversations/{cid}/handoff", headers=user_headers, json={"trigger": "user_button"})
        acc = (await client.post(f"/api/agent/conversations/{cid}/accept", headers=agent_headers)).json()
        assert acc["service_mode"] == "human_active"
        assert acc["voice_stopped"] is True

        # 人工服务中禁止重新创建 AI 语音通话
        v2 = await client.post(f"/api/chat/conversations/{cid}/voice-sessions", headers=user_headers)
        assert v2.status_code == 409
        assert v2.json()["detail"]["code"] == "human_active_voice_disabled"

        await client.post(
            f"/api/agent/conversations/{cid}/messages",
            headers=agent_headers,
            json={"content": "重启前发的一条人工回复"},
        )
    await store1.close()

    # 模拟服务重启：新实例读取同一 SQLite 文件，人工状态/坐席会话/消息全部无损恢复
    store2 = SQLiteConversationStore(db_file)
    app2 = create_chat_app(demo=True, store=store2, notifier=notifier)
    try:
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            snap = (await client.get(f"/api/chat/conversations/{cid}", headers=user_headers)).json()
            assert snap["service_mode"] == "human_active"
            assert any(
                t.get("responder_type") == "human" and "重启前发的一条人工回复" in t.get("assistant_text", "")
                for t in snap["turns"]
            )
            # 原 agent_token 重启后依旧有效
            presence = await client.get("/api/agent/presence", headers=agent_headers)
            assert presence.status_code == 200
            assert presence.json()["manual_status"] == "online"
    finally:
        await store2.close()


@pytest.mark.anyio
async def test_explicit_intent_offline_mode_and_timeout_watchdog(tmp_path):
    assert is_explicit_handoff_request("转人工")
    assert is_explicit_handoff_request("帮我找人工顾问")
    assert is_explicit_handoff_request("帮我找数码顾问")
    assert not is_explicit_handoff_request("请问人工客服几点上班？")

    db_file = tmp_path / "handoff_edge.sqlite3"
    notifier = MockWeChatNotifier()
    store = SQLiteConversationStore(db_file)
    app = create_chat_app(demo=True, store=store, notifier=notifier)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login = (await client.post("/api/agent/auth/login", json={"access_key": settings.AGENT_ACCESS_KEY})).json()
            agent_headers = {"Authorization": f"Bearer {login['agent_token']}"}

            # 1. 设为离线 -> 转人工降级为 offline_message，不锁死 AI 模式
            await client.patch("/api/agent/presence", headers=agent_headers, json={"manual_status": "offline"})
            c_off, u_off = await create_conv(client)
            r_off = await client.post(
                f"/api/chat/conversations/{c_off['conversation_id']}/handoff",
                headers=u_off,
                json={"trigger": "user_button", "contact": "13800138000", "reason": "离线咨询报价"},
            )
            assert r_off.status_code == 201
            assert r_off.json()["service_mode"] == "ai"
            assert r_off.json()["ticket"]["status"] == "offline_message"
            await asyncio.sleep(0.05)
            assert notifier.sent_messages[-1]["is_offline"] is True

            # 2. 切回在线 -> 顾客直接打字「帮我找数码顾问」自动触发转人工
            await client.patch("/api/agent/presence", headers=agent_headers, json={"manual_status": "online"})
            c_on, u_on = await create_conv(client)
            r_intent = await client.post(
                f"/api/chat/conversations/{c_on['conversation_id']}/turns",
                headers=u_on,
                json=msg("帮我找数码顾问"),
            )
            assert r_intent.status_code == 200
            assert r_intent.json()["service_mode"] == "handoff_pending"
            assert r_intent.json()["handoff_triggered"] is True

            # 顾客主动取消等待 -> 恢复 AI
            c_cancel = await client.delete(
                f"/api/chat/conversations/{c_on['conversation_id']}/handoff",
                headers=u_on,
            )
            assert c_cancel.status_code == 200
            assert c_cancel.json()["service_mode"] == "ai"
    finally:
        await store.close()


def test_wechat_notifier_rendering():
    sample = NotifyMessage(
        title="数码顾问 · 新顾客转人工",
        trigger_label="顾客主动点击",
        customer_profile="预算8000元；数码3C",
        latest_question="八千打游戏有哪些现货？",
        pending_count=1,
        workbench_url="https://example.com/agent/c/abc?t=tok",
        conversation_id="abc",
        ticket_id="tid",
    )
    html = render_html_card(sample)
    assert "立即接入回复顾客" in html
    assert "https://example.com/agent/c/abc?t=tok" in html

    md = render_markdown_card(sample)
    assert "https://example.com/agent/c/abc?t=tok" in md
    assert WxPusherNotifier("", []).provider_name == "wxpusher"
    assert ServerChanNotifier("").provider_name == "serverchan"


@pytest.mark.anyio
async def test_wxpusher_reports_recipient_level_failure():
    class _FakeResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "code": 1000,
                "msg": "处理成功",
                "success": True,
                "data": [{"uid": "UUID_bad", "code": 1001, "status": "UID不合法"}],
            }

    class _FakeClient:
        is_closed = False

        async def post(self, url, json):
            return _FakeResp()

        async def aclose(self):
            return None

    notifier = WxPusherNotifier("AT_test", ["UUID_bad"])
    notifier._client = _FakeClient()  # type: ignore[assignment]
    sample = NotifyMessage(
        title="测试",
        trigger_label="测试",
        customer_profile="测试",
        latest_question="测试",
        pending_count=1,
        workbench_url="https://example.com/agent",
        conversation_id="c1",
        ticket_id="t1",
    )
    res = await notifier.send(sample)
    assert res.ok is False
    assert "UID不合法" in res.detail
