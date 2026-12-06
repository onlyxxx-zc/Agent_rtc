import asyncio
import json
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from chat.app import create_chat_app
from chat.business import BusinessService
from chat.repository import InMemoryConversationStore, StoreError
from chat.rtc_adapter import RTCAdapter


@pytest.fixture
def anyio_backend():
    return "asyncio"


def message(content, **extra):
    return {"content": content, "client_message_id": str(uuid4()), **extra}


@pytest.mark.anyio
async def test_wait_returns_full_answer_without_generating_twice():
    calls = []

    async def generate(history, context):
        calls.append(history)
        yield "第一段"
        await asyncio.sleep(0)
        yield "第二段"

    app = create_chat_app(demo=True, generate=generate)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        body = message("测试问题")
        first = await client.post(f"{path}/turns?wait=true", headers=auth, json=body)
        assert first.status_code == 200
        result = first.json()
        assert result["status"] == "completed"
        assert result["assistant_text"] == "第一段第二段"
        assert not result["duplicate"]
        replay = await client.post(f"{path}/turns?wait=true", headers=auth, json=body)
        assert replay.status_code == 200
        assert replay.json() == {**result, "duplicate": True}
        assert len(calls) == 1


@pytest.mark.anyio
async def test_wait_returns_upstream_failure_state():
    async def retrieve(query):
        raise RuntimeError("test upstream failure")

    app = create_chat_app(demo=True, retrieve=retrieve)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        response = await client.post(f"{path}/turns?wait=true", headers=auth, json=message("测试问题"))
        assert response.status_code == 200
        assert response.json()["status"] == "failed"
        assert response.json()["error"] == "retrieval_failed"


@pytest.mark.anyio
async def test_knowledge_miss_still_uses_model_for_identity():
    async def retrieve(query):
        return ""

    async def generate(history, context):
        assert context == ""
        assert history[-1] == {"role": "user", "content": "你是谁"}
        yield "我是暴龙产品顾问。"

    app = create_chat_app(demo=True, retrieve=retrieve, generate=generate)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        response = await client.post(f"{path}/turns?wait=true", headers=auth, json=message("你是谁"))
        assert response.json()["assistant_text"] == "我是暴龙产品顾问。"


async def create(client):
    response = await client.post("/api/chat/conversations")
    assert response.status_code == 201
    data = response.json()
    return f"/api/chat/conversations/{data['conversation_id']}", {
        "Authorization": f"Bearer {data['conversation_token']}"
    }


@pytest.mark.anyio
async def test_demo_tracking_and_return_share_text_and_rtc(tmp_path):
    from database import LocalKnowledge

    knowledge = LocalKnowledge(tmp_path / "knowledge.sqlite3", corpus_path=None)

    async def retrieve(query):
        return knowledge.search(query)

    async def generate(history, context):
        yield context or "收到。"

    rtc = RTCAdapter(demo=True)
    app = create_chat_app(
        demo=True, retrieve=retrieve, generate=generate, rtc=rtc,
        business=BusinessService(tmp_path / "orders.sqlite3"),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)

        async def send(question):
            response = await client.post(f"{path}/turns?wait=true", headers=auth, json=message(question))
            assert response.json()["status"] == "completed"
            return response.json()["assistant_text"]

        assert "暂时查不到真实订单" in await send("我的包裹到哪了？")
        assert "运输中" in await send("帮我查演示订单一零零二")
        assert "寄回运费" in await send("帮我查一下退货邮费谁出？")
        assert "哪一笔" in await send("帮我申请 DEMO-1001 和 DEMO-1002 退货")
        assert "要提交这笔演示退货申请吗" in await send("演示订单1001还能退吗？可以的话帮我申请")
        other_path, other_auth = await create(client)
        other = await client.post(f"{other_path}/turns?wait=true", headers=other_auth, json=message("确认提交"))
        assert "已提交" not in other.json()["assistant_text"]

        voice = (await client.post(f"{path}/voice-sessions", headers=auth)).json()
        voice_id = voice["voice_session_id"]
        assert (await client.post(f"{path}/voice-sessions/{voice_id}/start", headers=auth)).status_code == 200
        credential = rtc.credential(voice_id, "llm")
        response = await client.post(f"/internal/rtc/llm/{voice_id}",
                                     headers={"Authorization": f"Bearer {credential}"},
                                     json={"messages": [{"role": "user", "content": "确认提交"}]})
        frames = [json.loads(line[6:]) for line in response.text.splitlines()
                  if line.startswith("data: {")]
        reply = "".join(item["choices"][0]["delta"].get("content", "") for item in frames)
        assert "DEMO-1001 的退货申请已提交" in reply
        assert "申请已提交" in await send("帮我申请 DEMO-1001 退货")
        assert "不支持无理由退货" in await send("演示订单1003能退吗？")


async def snapshot(client, path, auth, count):
    async with asyncio.timeout(3):
        while True:
            response = await client.get(path, headers=auth)
            assert response.status_code == 200
            data = response.json()
            if len(data["turns"]) == count and data["active_turn_id"] is None:
                return data
            await asyncio.sleep(0.005)


@pytest.mark.anyio
async def test_text_voice_text_uses_one_context_and_event_stream():
    calls = []
    queries = []

    async def retrieve(query):
        queries.append(query)
        return "产品资料"

    async def generate(history, context):
        calls.append(history)
        assert context == "产品资料"
        yield "支持"
        yield "分期。"

    rtc = RTCAdapter(demo=True)
    app = create_chat_app(demo=True, retrieve=retrieve, generate=generate, rtc=rtc)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        first = await client.post(f"{path}/turns", headers=auth, json=message("暴龙数码3C耳机"))
        assert first.status_code == 202
        cursor = (await snapshot(client, path, auth, 1))["last_event_seq"]
        voice = (await client.post(f"{path}/voice-sessions", headers=auth)).json()
        assert voice["welcome_text"]
        assert isinstance(voice["tts_speech_rate"], int)
        voice_path = f"{path}/voice-sessions/{voice['voice_session_id']}"
        assert (await client.post(f"{voice_path}/start", headers=auth)).status_code == 200
        callback = f"/internal/rtc/llm/{voice['voice_session_id']}"
        transcript = {
            "messages": [
                {"role": "user", "content": "过期 RTC 历史"},
                {"role": "user", "content": "它可以分期吗？"},
            ]
        }
        assert (await client.post(callback, json=transcript)).status_code == 401
        credential = rtc.credential(voice["voice_session_id"], "llm")
        reply = await client.post(callback, headers={"Authorization": f"Bearer {credential}"},
                                  json=transcript)
        assert reply.status_code == 200
        frames = [line.removeprefix("data: ") for line in reply.text.splitlines() if line]
        assert frames.pop() == "[DONE]"
        choices = [json.loads(frame)["choices"][0] for frame in frames]
        assert choices[0]["delta"]["role"] == "assistant"
        assert "".join(choice["delta"].get("content", "") for choice in choices) == "支持分期。"
        assert choices[-1]["finish_reason"] == "stop"
        assert (await client.post(f"{voice_path}/stop", headers=auth)).status_code == 200
        assert (await client.post(f"{voice_path}/simulate", headers=auth, json={
            "messages": [{"role": "user", "content": "旧回调"}]
        })).status_code == 409
        assert (await client.post(f"{path}/turns", headers=auth,
                                  json=message("那价格呢？"))).status_code == 202
        data = await snapshot(client, path, auth, 3)
        events = (await client.get(f"{path}/events?after={cursor}&once=true", headers=auth)).text
        assert "event: turn.completed" in events and "event: answer.delta" in events
        assert "过期 RTC 历史" not in str(calls)
        assert [x["input_type"] for x in data["turns"]] == ["text", "voice", "text"]
        assert [x["content"] for x in calls[2] if x["role"] == "user"] == [
            "暴龙数码3C耳机", "它可以分期吗？", "那价格呢？"
        ]
        assert all("暴龙数码3C耳机" in q for q in queries)
        assert (await client.get(path)).status_code == 401


@pytest.mark.anyio
async def test_replace_blocks_late_writes_and_preserves_pending_voice():
    store = InMemoryConversationStore()
    cid = await store.create("owner")
    a = await store.accept(cid, "first", "text", "a")
    duplicate = await store.accept(cid, "first", "text", "a")
    assert not duplicate.created and duplicate.turn_id == a.turn_id
    voice = await store.voice_create(cid)
    await store.voice_transition(cid, voice.id, ("ready",), "active")
    assert await store.accept(cid, "pending", "voice", "v", voice_id=voice.id) is None
    pending = (await store.snapshot(cid))["pending_voice"][0]["id"]
    b = await store.accept(cid, "pending", "text", "b", replace_id=a.turn_id, pending_id=pending)
    assert not await store.append(cid, a.turn_id, "late")
    assert not await store.finish(cid, a.turn_id, "completed")
    assert await store.append(cid, b.turn_id, "answer")
    assert await store.finish(cid, b.turn_id, "completed")
    state = await store.snapshot(cid)
    assert [t["status"] for t in state["turns"]] == ["cancelled", "completed"]
    assert not state["pending_voice"]
    assert [m["content"] for m in await store.history(cid)] == ["pending", "answer"]
    with pytest.raises(StoreError):
        await store.authorize(cid, "other owner")



@pytest.mark.anyio
async def test_rtc_disconnect_releases_generation():
    entered = asyncio.Event()
    released = asyncio.Event()

    async def generate(history, context):
        try:
            yield "第一段"
            entered.set()
            await asyncio.Future()
        finally:
            released.set()

    app = create_chat_app(demo=True, generate=generate)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        voice = (await client.post(f"{path}/voice-sessions", headers=auth)).json()
        assert voice["welcome_text"]
        assert isinstance(voice["tts_speech_rate"], int)
        voice_path = f"{path}/voice-sessions/{voice['voice_session_id']}"
        await client.post(f"{voice_path}/start", headers=auth)
        disconnected = asyncio.Event()
        first = True

        async def receive():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b'{"messages":[{"role":"user","content":"question"}]}'}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(event):
            if event["type"] == "http.response.body" and "第一段".encode() in event.get("body", b""):
                disconnected.set()
                await asyncio.Future()

        request_path = f"{voice_path}/simulate"
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": request_path, "query_string": b"", "headers": [
                     (b"authorization", auth["Authorization"].encode()),
                     (b"content-type", b"application/json")]}
        async with asyncio.timeout(3):
            await app(scope, receive, send)
            await released.wait()
        assert disconnected.is_set() and entered.is_set()
        state = await snapshot(client, path, auth, 1)
        assert state["turns"][0]["status"] == "cancelled"
        assert state["turns"][0]["assistant_text"] == "第一段"



@pytest.mark.anyio
async def test_voice_stop_and_late_state_do_not_change_chat_history():
    started = asyncio.Event()
    released = asyncio.Event()

    async def generate(history, context):
        if history[-1]["content"] == "unanswered voice":
            try:
                yield "unfinished"
                started.set()
                await asyncio.Future()
            finally:
                released.set()
        else:
            yield "next answer"

    app = create_chat_app(demo=True, generate=generate)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        voice = (await client.post(f"{path}/voice-sessions", headers=auth)).json()
        assert voice["welcome_text"]
        assert isinstance(voice["tts_speech_rate"], int)
        voice_path = f"{path}/voice-sessions/{voice['voice_session_id']}"
        await client.post(f"{voice_path}/start", headers=auth)
        base = {"TaskId": voice["task_id"], "RoundID": 2, "EventTime": 40, "Stage": {"Code": 3}}
        assert (await client.post(f"{voice_path}/simulate-state", headers=auth, json=base)).status_code == 200
        await client.post(f"{voice_path}/simulate-state", headers=auth,
                          json={**base, "RoundID": 1, "EventTime": 50, "Stage": {"Code": 5}})
        assert (await client.get(path, headers=auth)).json()["voice_sessions"][0]["playback"] == "speaking"
        request = asyncio.create_task(client.post(f"{voice_path}/simulate", headers=auth, json={
            "messages": [{"role": "user", "content": "unanswered voice"}]
        }))
        async with asyncio.timeout(3):
            await started.wait()
            assert (await client.post(f"{voice_path}/stop", headers=auth)).status_code == 200
            await released.wait()
            await request
        assert (await client.post(f"{voice_path}/simulate-state", headers=auth, json=base)).status_code == 409
        assert (await client.post(f"{path}/turns", headers=auth, json=message("next"))).status_code == 202
        data = await snapshot(client, path, auth, 2)
        assert [turn["status"] for turn in data["turns"]] == ["cancelled", "completed"]
        assert data["voice_sessions"][0]["status"] == "closed"


@pytest.mark.anyio
async def test_concurrent_submit_and_replay_boundary():
    store = InMemoryConversationStore(max_events=2)
    cid = await store.create("owner")
    results = await asyncio.gather(
        store.accept(cid, "one", "text", "1"),
        store.accept(cid, "two", "text", "2"),
        return_exceptions=True,
    )
    accepted = [entry for entry in results if not isinstance(entry, Exception)]
    rejected = [entry for entry in results if isinstance(entry, StoreError)]
    assert len(accepted) == len(rejected) == 1
    assert rejected[0].detail["code"] == "turn_busy"
    tid = accepted[0].turn_id
    await store.append(cid, tid, "first")
    await store.append(cid, tid, " second")
    await store.finish(cid, tid, "completed")
    with pytest.raises(StoreError, match="snapshot_required"):
        await store.events(cid, 0)
    assert [event["event_seq"] for event in await store.events(cid, 2)] == [3, 4]


@pytest.mark.anyio
async def test_text_turn_streams_tts_sentences_before_generation_finishes():
    spoken = []
    first_spoken = asyncio.Event()
    allow_second = asyncio.Event()

    class RecordingRTC(RTCAdapter):
        async def speak(self, voice, text: str):
            spoken.append(text)
            first_spoken.set()

    async def generate(history, context):
        yield "第一句已经说完了。"
        await allow_second.wait()
        yield "第二句紧接着来"

    app = create_chat_app(demo=True, generate=generate, rtc=RecordingRTC(demo=True))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        voice = (await client.post(f"{path}/voice-sessions", headers=auth)).json()
        assert (await client.post(f"{path}/voice-sessions/{voice['voice_session_id']}/start", headers=auth)).status_code == 200
        assert (await client.post(f"{path}/turns", headers=auth, json=message("介绍一下全类目商品"))).status_code == 202
        async with asyncio.timeout(2):
            await first_spoken.wait()
            assert spoken == ["第一句已经说完了。"]
            allow_second.set()
            data = await snapshot(client, path, auth, 1)
        assert data["turns"][0]["status"] == "completed"
        assert spoken == ["第一句已经说完了。", "第二句紧接着来。"]


@pytest.mark.anyio
async def test_llm_service_disables_thinking_by_default_and_reuses_client(monkeypatch):
    from config import settings
    from services.llm_service import LLMService

    created_clients = []
    recorded_kwargs = []

    class FakeChunk:
        def __init__(self, content):
            self.choices = [type("Choice", (), {"delta": type("Delta", (), {"content": content})()})()]

    class FakeStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            async def _gen():
                yield FakeChunk("秒回。")
            return _gen()

    class FakeAsyncArk:
        def __init__(self, **kwargs):
            created_clients.append(kwargs)
            self.closed = False
            self.chat = type(
                "Chat",
                (),
                {"completions": type("Completions", (), {"create": self._create})()},
            )()

        async def _create(self, **kwargs):
            recorded_kwargs.append(kwargs)
            return FakeStream()

        async def close(self):
            self.closed = True

    monkeypatch.setattr("services.llm_service.AsyncArk", FakeAsyncArk)
    monkeypatch.setattr(settings, "ARK_API_KEY", "test-key")
    monkeypatch.setattr(settings, "ARK_ENDPOINT_ID", "ep-test")
    monkeypatch.setattr(settings, "ARK_THINKING_TYPE", "disabled")

    service = LLMService()
    first = [c async for c in service.text_stream([{"role": "user", "content": "hi"}], "")]
    second = [c async for c in service.text_stream([{"role": "user", "content": "hi2"}], "")]
    await service.close()

    assert first == ["秒回。"] and second == ["秒回。"]
    assert len(created_clients) == 1
    assert recorded_kwargs[0]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_pop_speech_segments_fast_first_clause_and_normal_subsequent_clauses():
    from chat.service import pop_speech_segments

    # Too short for first clause flush: avoid choppy 2-3 char fragments.
    segs, rem = pop_speech_segments("你好，商品", first_segment=True)
    assert segs == []
    assert rem == "你好，商品"

    # First clause reaching >=12 chars with comma flushes immediately for fast TTS onset.
    segs, rem = pop_speech_segments("暴龙数码充电宝售价是199元，后续还会讲", first_segment=True)
    assert segs == ["暴龙数码充电宝售价是199元，"]
    assert rem == "后续还会讲"

    # Subsequent clause below 36 chars waits for longer prosody or sentence end.
    segs, rem = pop_speech_segments("现货常规48小时内发货，快递3天送达", first_segment=False)
    assert segs == []
    assert rem == "现货常规48小时内发货，快递3天送达"

    # Subsequent clause reaching >=36 chars flushes at comma boundary.
    long_clause = "现货商品常规24到48小时内发出，服饰鞋包类目还默认赠送运费险并支持七天无理由退换货服务，购物非常省心放心"
    segs, rem = pop_speech_segments(long_clause, first_segment=False)
    assert segs == ["现货商品常规24到48小时内发出，服饰鞋包类目还默认赠送运费险并支持七天无理由退换货服务，"]
    assert rem == "购物非常省心放心"


@pytest.mark.anyio
async def test_rtc_state_endpoint_ignores_subv_tlv_and_accepts_conv_tlv():
    import base64

    rtc = RTCAdapter(demo=True)
    app = create_chat_app(demo=True, rtc=rtc)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        voice = (await client.post(f"{path}/voice-sessions", headers=auth)).json()
        vid = voice["voice_session_id"]
        await client.post(f"{path}/voice-sessions/{vid}/start", headers=auth)
        sig = rtc.credential(vid, "state")

        def pack_tlv(magic: bytes, payload: dict) -> str:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            raw = magic + len(body).to_bytes(4, "big") + body
            return base64.b64encode(raw).decode("ascii")

        subv_resp = await client.post(
            f"/internal/rtc/state/{vid}",
            json={"signature": sig, "message": pack_tlv(b"subv", {"type": "subtitle", "data": []})},
        )
        assert subv_resp.status_code == 200
        assert subv_resp.json() == {"status": "ignored"}

        unknown_resp = await client.post(
            f"/internal/rtc/state/{vid}",
            json={
                "signature": sig,
                "message": pack_tlv(
                    b"conv",
                    {"TaskId": voice["task_id"], "RoundID": 0, "EventTime": 50, "Stage": {"Code": 0}},
                ),
            },
        )
        assert unknown_resp.status_code == 200
        assert unknown_resp.json() == {"status": "ignored"}
        assert (await client.get(path, headers=auth)).json()["voice_sessions"][0]["playback"] == "idle"

        conv_resp = await client.post(
            f"/internal/rtc/state/{vid}",
            json={
                "signature": sig,
                "message": pack_tlv(
                    b"conv",
                    {"TaskId": voice["task_id"], "RoundID": 1, "EventTime": 100, "Stage": {"Code": 3}},
                ),
            },
        )
        assert conv_resp.status_code == 200
        assert conv_resp.json() == {"status": "received"}

        bad_resp = await client.post(
            f"/internal/rtc/state/{vid}",
            json={"signature": sig, "message": pack_tlv(b"xxxx", {"foo": "bar"})},
        )
        assert bad_resp.status_code == 422


@pytest.mark.anyio
async def test_start_voice_chat_passes_native_welcome_and_unique_bot_user_id(monkeypatch):
    from config import settings

    requests = []

    class CapturingRTC(RTCAdapter):
        async def _request(self, action, voice, **extra):
            requests.append((action, voice, extra))

    monkeypatch.setattr(settings, "RTC_APP_ID", "app-test")
    monkeypatch.setattr(settings, "RTC_APP_KEY", "key-test")
    monkeypatch.setattr(settings, "RTC_BOT_USER_ID", "ChatBot01")
    monkeypatch.setattr(settings, "SERVER_URL", "https://example.com")

    rtc = CapturingRTC(demo=False)
    app = create_chat_app(demo=True, rtc=rtc)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        voice = (await client.post(f"{path}/voice-sessions", headers=auth)).json()
        vid = voice["voice_session_id"]
        assert voice["bot_user_id"] == f"ChatBot01_{vid[:12]}"
        assert (await client.post(f"{path}/voice-sessions/{vid}/start", headers=auth)).status_code == 200

        assert len(requests) == 1
        action, _, extra = requests[0]
        assert action == "StartVoiceChat"
        assert extra["AgentConfig"]["UserId"] == voice["bot_user_id"]
        assert extra["AgentConfig"]["WelcomeMessage"] == voice["welcome_text"]

        # Native welcome makes /welcome an idempotent no-op to prevent duplicate playback from cached clients.
        w = await client.post(f"{path}/voice-sessions/{vid}/welcome", headers=auth)
        assert w.status_code == 200
        assert w.json() == {"status": "already_started"}
        assert len(requests) == 1


@pytest.mark.anyio
async def test_trigger_welcome_uses_external_text_to_llm_and_streams_without_creating_turn():
    triggered = []
    done = asyncio.Event()

    class RecordingRTC(RTCAdapter):
        native_welcome = False

        async def trigger_llm(self, voice, text: str):
            triggered.append(text)
            done.set()

    rtc = RecordingRTC(demo=True)
    app = create_chat_app(demo=True, rtc=rtc)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path, auth = await create(client)
        voice = (await client.post(f"{path}/voice-sessions", headers=auth)).json()
        vid = voice["voice_session_id"]
        assert (await client.post(f"{path}/voice-sessions/{vid}/start", headers=auth)).status_code == 200

        first = await client.post(f"{path}/voice-sessions/{vid}/welcome", headers=auth)
        assert first.status_code == 200
        assert first.json() == {"status": "started"}

        second = await client.post(f"{path}/voice-sessions/{vid}/welcome", headers=auth)
        assert second.status_code == 200
        assert second.json() == {"status": "already_started"}

        async with asyncio.timeout(2):
            await done.wait()
        assert len(triggered) == 1
        assert "__WELCOME_GREETING__" in triggered[0]

        # Simulate Volcengine CustomLLM callback with the welcome sentinel:
        # must stream welcome_text in chunks and NOT create a fake user turn in conversation history.
        credential = rtc.credential(vid, "llm")
        cb = await client.post(
            f"/internal/rtc/llm/{vid}",
            headers={"Authorization": f"Bearer {credential}"},
            json={"messages": [{"role": "user", "content": triggered[0]}]},
        )
        assert cb.status_code == 200
        frames = [line.removeprefix("data: ") for line in cb.text.splitlines() if line]
        assert frames.pop() == "[DONE]"
        choices = [json.loads(frame)["choices"][0] for frame in frames]
        assert choices[0]["delta"]["role"] == "assistant"
        assert "".join(c["delta"].get("content", "") for c in choices) == voice["welcome_text"]
        assert choices[-1]["finish_reason"] == "stop"

        snap = (await client.get(path, headers=auth)).json()
        assert snap["turns"] == []




