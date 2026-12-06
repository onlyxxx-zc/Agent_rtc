import asyncio
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from chat.app import create_chat_app
from chat.postgres_store import PostgresConversationStore, PostgresStoreConfig, build_postgres_schema_sql
from chat.repository import InMemoryConversationStore, StoreError, build_fallback_title, sanitize_llm_title
from chat.rtc_adapter import RTCAdapter
from chat.sqlite_store import SQLiteConversationStore
from chat.store_factory import create_conversation_store
from config import Config


@pytest.fixture
def anyio_backend():
    return "asyncio"


def msg(content, **extra):
    return {"content": content, "client_message_id": str(uuid4()), **extra}


async def create_conv(client: AsyncClient, auth: dict | None = None, title: str | None = None):
    payload = {"title": title} if title is not None else None
    resp = await client.post("/api/chat/conversations", headers=auth or {}, json=payload)
    assert resp.status_code == 201, resp.text
    data = resp.json()
    headers = {"Authorization": f"Bearer {data['conversation_token']}"}
    return data, headers


@pytest.mark.anyio
async def test_sqlite_persistence_across_restart_and_followup_context(tmp_path):
    db_file = tmp_path / "chat.sqlite3"
    seen_histories = []

    async def generate(history, context):
        seen_histories.append(history)
        yield f"回复：{history[-1]['content']}"

    store1 = SQLiteConversationStore(db_file)
    app1 = create_chat_app(demo=True, store=store1, generate=generate)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client:
        c1, auth = await create_conv(client)
        r1 = await client.post(
            f"/api/chat/conversations/{c1['conversation_id']}/turns?wait=true",
            headers=auth,
            json=msg("你好，请问暴龙数码3C类目多少钱？"),
        )
        assert r1.status_code == 200
        assert r1.json()["status"] == "completed"

        # 发起并结束一次语音通话，验证欢迎语与 has_voice 持久化
        v = (await client.post(f"/api/chat/conversations/{c1['conversation_id']}/voice-sessions", headers=auth)).json()
        vid = v["voice_session_id"]
        assert (await client.post(f"/api/chat/conversations/{c1['conversation_id']}/voice-sessions/{vid}/start", headers=auth)).status_code == 200
        assert (await client.post(f"/api/chat/conversations/{c1['conversation_id']}/voice-sessions/{vid}/stop", headers=auth)).status_code == 200

        # 同一个 owner 创建第二个会话并置顶改名
        c2, auth2 = await create_conv(client, auth=auth)
        assert auth2 == auth
        patch = await client.patch(
            f"/api/chat/conversations/{c2['conversation_id']}",
            headers=auth,
            json={"title": "我的置顶规划", "pinned": True},
        )
        assert patch.status_code == 200
        assert patch.json()["pinned"] is True
        assert patch.json()["title_source"] == "manual"
    await store1.close()

    # 模拟后端进程重启：使用全新 SQLiteConversationStore 实例指向同一 DB
    store2 = SQLiteConversationStore(db_file)
    app2 = create_chat_app(demo=True, store=store2, generate=generate)
    try:
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            listed = await client.get("/api/chat/conversations", headers=auth)
            assert listed.status_code == 200
            body = listed.json()
            assert body["total"] == 2
            assert [item["conversation_id"] for item in body["items"]] == [
                c2["conversation_id"],
                c1["conversation_id"],
            ]
            assert body["items"][0]["title"] == "我的置顶规划"
            assert body["items"][0]["pinned"] is True
            assert body["items"][1]["title"] == "暴龙数码3C类目多少钱"
            assert body["items"][1]["has_voice"] is True
            assert body["items"][1]["turn_count"] == 1

            snap = (await client.get(f"/api/chat/conversations/{c1['conversation_id']}", headers=auth)).json()
            assert len(snap["turns"]) == 1
            assert snap["turns"][0]["assistant_text"] == "回复：你好，请问暴龙数码3C类目多少钱？"
            assert len(snap["voice_sessions"]) == 1
            assert snap["voice_sessions"][0]["welcome_after_turns"] == 1

            # 重启后继续追问，验证历史上下文完整恢复
            r2 = await client.post(
                f"/api/chat/conversations/{c1['conversation_id']}/turns?wait=true",
                headers=auth,
                json=msg("那优惠券码怎么领？"),
            )
            assert r2.status_code == 200
            assert len(seen_histories[-1]) == 3
            assert seen_histories[-1][0]["content"] == "你好，请问暴龙数码3C类目多少钱？"
    finally:
        await store2.close()


@pytest.mark.anyio
async def test_startup_recovery_cleans_generating_turn_and_active_voice(tmp_path):
    db_file = tmp_path / "recover.sqlite3"
    store1 = SQLiteConversationStore(db_file)
    owner_id, _ = await store1.resolve_owner(None, create_if_missing=True)
    cid = await store1.create(owner_id)
    voice = await store1.voice_create(cid)
    await store1.voice_transition(cid, voice.id, ("ready",), "active")
    accepted = await store1.accept(cid, "进程崩溃前的问题", "text", str(uuid4()))
    assert accepted is not None and accepted.created
    # 模拟进程意外崩溃：不 finish、不 stop，直接关闭底层连接
    await store1.close()

    store2 = SQLiteConversationStore(db_file)
    try:
        snap = await store2.snapshot(cid)
        assert snap["active_turn_id"] is None
        assert snap["turns"][0]["status"] == "failed"
        assert snap["turns"][0]["error"] == "server_restarted"
        assert snap["voice_sessions"][0]["status"] == "closed"

        # 自愈后可立即继续发送新消息和开启新语音
        next_turn = await store2.accept(cid, "恢复后的新问题", "text", str(uuid4()))
        assert next_turn is not None and next_turn.created
        new_voice = await store2.voice_create(cid)
        assert new_voice.status == "ready"
    finally:
        await store2.close()


@pytest.mark.anyio
async def test_owner_isolation_anti_idor_and_token_validation(tmp_path):
    store = SQLiteConversationStore(tmp_path / "idor.sqlite3")
    app = create_chat_app(demo=True, store=store)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            conv_a, auth_a = await create_conv(client, title="用户A的私密咨询")
            conv_b, auth_b = await create_conv(client, title="用户B的咨询")
            cid_a = conv_a["conversation_id"]

            # B 无法读取/修改/删除 A 的会话（统一 404 防枚举）
            assert (await client.get(f"/api/chat/conversations/{cid_a}", headers=auth_b)).status_code == 404
            assert (
                await client.patch(f"/api/chat/conversations/{cid_a}", headers=auth_b, json={"title": "越权改名"})
            ).status_code == 404
            assert (await client.delete(f"/api/chat/conversations/{cid_a}", headers=auth_b)).status_code == 404

            # B 的列表仅可见自己的会话
            list_b = (await client.get("/api/chat/conversations", headers=auth_b)).json()
            assert [item["conversation_id"] for item in list_b["items"]] == [conv_b["conversation_id"]]

            # 伪造或未知 token 一律 401
            fake_auth = {"Authorization": "Bearer forged_unknown_token_12345"}
            assert (await client.get("/api/chat/conversations", headers=fake_auth)).status_code == 401
            assert (await client.post("/api/chat/conversations", headers=fake_auth)).status_code == 401
            assert (await client.get(f"/api/chat/conversations/{cid_a}", headers=fake_auth)).status_code == 401
    finally:
        await store.close()


@pytest.mark.anyio
async def test_pagination_sorting_and_keyword_search(tmp_path):
    store = SQLiteConversationStore(tmp_path / "search.sqlite3")

    async def generate(history, context):
        yield f"回答关于 {history[-1]['content']}"

    app = create_chat_app(demo=True, store=store, generate=generate)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            c1, auth = await create_conv(client, title="对话一")
            await asyncio.sleep(0.005)
            c2, _ = await create_conv(client, auth=auth, title="对话二")
            await asyncio.sleep(0.005)
            c3, _ = await create_conv(client, auth=auth, title="对话三_特殊%符号")
            await asyncio.sleep(0.005)
            c4, _ = await create_conv(client, auth=auth, title="对话四")
            await asyncio.sleep(0.005)
            c5, _ = await create_conv(client, auth=auth, title="对话五")

            # 在对话二的历史消息里写入关键词，测试跨正文搜索
            await client.post(
                f"/api/chat/conversations/{c2['conversation_id']}/turns?wait=true",
                headers=auth,
                json=msg("我想了解企业级私有化部署"),
            )
            # 置顶对话一与对话四
            await client.patch(f"/api/chat/conversations/{c1['conversation_id']}", headers=auth, json={"pinned": True})
            await client.patch(f"/api/chat/conversations/{c4['conversation_id']}", headers=auth, json={"pinned": True})

            # 游标分页 limit=2，遍历所有页不重不漏
            collected = []
            cursor = None
            while True:
                params = {"limit": 2}
                if cursor:
                    params["cursor"] = cursor
                res = await client.get("/api/chat/conversations", headers=auth, params=params)
                assert res.status_code == 200
                data = res.json()
                assert data["total"] == 5
                collected.extend(data["items"])
                cursor = data["next_cursor"]
                if not cursor:
                    break

            assert len(collected) == 5
            assert len({item["conversation_id"] for item in collected}) == 5
            # 前两条必须是置顶项（c4 updated_at > c1）
            assert [item["conversation_id"] for item in collected[:2]] == [
                c4["conversation_id"],
                c1["conversation_id"],
            ]
            # 非置顶第一条应是刚刚发过消息的 c2
            assert collected[2]["conversation_id"] == c2["conversation_id"]

            # 搜索正文关键词
            q_turn = (await client.get("/api/chat/conversations", headers=auth, params={"q": "私有化部署"})).json()
            assert [item["conversation_id"] for item in q_turn["items"]] == [c2["conversation_id"]]

            # 搜索含 % 和 _ 的标题（验证 LIKE 转义不会把 % 当通配符）
            q_special = (await client.get("/api/chat/conversations", headers=auth, params={"q": "_特殊%"})).json()
            assert [item["conversation_id"] for item in q_special["items"]] == [c3["conversation_id"]]

            # 非法游标返回 422
            bad = await client.get("/api/chat/conversations", headers=auth, params={"cursor": "not-valid-cursor"})
            assert bad.status_code == 422
    finally:
        await store.close()


@pytest.mark.anyio
async def test_delete_cancels_active_generation_and_stops_voice(tmp_path):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    stopped_voices = []

    class RecordingRTC(RTCAdapter):
        async def stop(self, voice):
            stopped_voices.append(voice.id)

    async def generate(history, context):
        try:
            yield "开始回复"
            started.set()
            await asyncio.Future()
        finally:
            cancelled.set()

    db_file = tmp_path / "delete.sqlite3"
    store = SQLiteConversationStore(db_file)
    app = create_chat_app(demo=True, store=store, generate=generate, rtc=RecordingRTC(demo=True))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            conv, auth = await create_conv(client)
            cid = conv["conversation_id"]
            voice = (await client.post(f"/api/chat/conversations/{cid}/voice-sessions", headers=auth)).json()
            vid = voice["voice_session_id"]
            assert (await client.post(f"/api/chat/conversations/{cid}/voice-sessions/{vid}/start", headers=auth)).status_code == 200
            assert (await client.post(f"/api/chat/conversations/{cid}/turns", headers=auth, json=msg("慢查询"))).status_code == 202

            async with asyncio.timeout(3):
                await started.wait()
                deleted = await client.delete(f"/api/chat/conversations/{cid}", headers=auth)
                assert deleted.status_code == 204
                await cancelled.wait()

            assert stopped_voices == [vid]
            assert (await client.get(f"/api/chat/conversations/{cid}", headers=auth)).status_code == 404
            assert (await client.get("/api/chat/conversations", headers=auth)).json()["total"] == 0
    finally:
        await store.close()


@pytest.mark.anyio
async def test_auto_title_updates_and_respects_manual_rename(tmp_path):
    allow_summary = asyncio.Event()
    summary_done = asyncio.Event()

    async def fast_title_gen(question: str, answer: str) -> str:
        return "「暴龙商城满减与退换指南」"

    async def slow_title_gen(question: str, answer: str) -> str:
        await allow_summary.wait()
        try:
            return "不该覆盖手动标题的自动结果"
        finally:
            summary_done.set()

    async def generate(history, context):
        yield "支持满减叠加，新人券码 BL-NEW-30。"

    # 场景 1：自动标题正常更新并通过 SSE 推送 conversation.updated
    store1 = SQLiteConversationStore(tmp_path / "title1.sqlite3")
    app1 = create_chat_app(demo=True, store=store1, generate=generate, title_generator=fast_title_gen)
    try:
        async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client:
            conv, auth = await create_conv(client)
            cid = conv["conversation_id"]
            resp = await client.post(
                f"/api/chat/conversations/{cid}/turns?wait=true",
                headers=auth,
                json=msg("你好，请问暴龙商城满减优惠怎么用？"),
            )
            assert resp.status_code == 200
            # 等待后台异步自动标题完成
            async with asyncio.timeout(2):
                while True:
                    snap = (await client.get(f"/api/chat/conversations/{cid}", headers=auth)).json()
                    if snap["title_source"] == "auto":
                        break
                    await asyncio.sleep(0.01)
            assert snap["title"] == "暴龙商城满减与退换指南"
            events = (await client.get(f"/api/chat/conversations/{cid}/events?after=0&once=true", headers=auth)).text
            assert "event: conversation.updated" in events
    finally:
        await store1.close()

    # 场景 2：用户在异步标题完成前手动改名，自动标题不得覆盖 manual
    store2 = SQLiteConversationStore(tmp_path / "title2.sqlite3")
    app2 = create_chat_app(demo=True, store=store2, generate=generate, title_generator=slow_title_gen)
    try:
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            conv, auth = await create_conv(client)
            cid = conv["conversation_id"]
            await client.post(
                f"/api/chat/conversations/{cid}/turns?wait=true",
                headers=auth,
                json=msg("帮我介绍下全类目商品"),
            )
            before_ts = (await client.get(f"/api/chat/conversations/{cid}", headers=auth)).json()["updated_at"]
            renamed = await client.patch(
                f"/api/chat/conversations/{cid}",
                headers=auth,
                json={"title": "我自定义的专属标题"},
            )
            assert renamed.status_code == 200
            assert renamed.json()["title_source"] == "manual"
            # 重命名不改变 updated_at 排序时间戳
            assert renamed.json()["updated_at"] == before_ts

            allow_summary.set()
            async with asyncio.timeout(2):
                await summary_done.wait()
            await asyncio.sleep(0.05)

            final_snap = (await client.get(f"/api/chat/conversations/{cid}", headers=auth)).json()
            assert final_snap["title"] == "我自定义的专属标题"
            assert final_snap["title_source"] == "manual"
    finally:
        await store2.close()


@pytest.mark.anyio
async def test_hot_cache_lru_eviction_and_cold_rehydration(tmp_path):
    store = SQLiteConversationStore(tmp_path / "lru.sqlite3", max_hot_conversations=2)
    try:
        owner_id, _ = await store.resolve_owner(None, create_if_missing=True)
        cids = []
        for idx in range(4):
            cid = await store.create(owner_id)
            acc = await store.accept(cid, f"问题 {idx}", "text", str(uuid4()))
            await store.append(cid, acc.turn_id, f"答案 {idx}")
            await store.finish(cid, acc.turn_id, "completed")
            cids.append(cid)

        # 热缓存不超过上限
        assert len(store._sessions) <= 2
        # 最早被逐出热缓存的会话仍可无损回源
        oldest = await store.snapshot(cids[0])
        assert oldest["turns"][0]["user_text"] == "问题 0"
        assert oldest["turns"][0]["assistant_text"] == "答案 0"
    finally:
        await store.close()


@pytest.mark.anyio
async def test_store_factory_and_postgres_config_reservation(tmp_path, monkeypatch):
    mem_store = create_conversation_store("memory")
    assert isinstance(mem_store, InMemoryConversationStore)

    sql_store = create_conversation_store("sqlite", db_path=tmp_path / "factory.sqlite3")
    assert isinstance(sql_store, SQLiteConversationStore)
    await sql_store.close()

    pg_store = create_conversation_store(
        "postgres",
        dsn="postgresql://admin:pass@127.0.0.1:1/smart_cs_chat?sslmode=disable",
        schema="cs_chat",
        pool_min=2,
        pool_max=16,
        connect_timeout=1.0,
    )
    assert isinstance(pg_store, PostgresConversationStore)
    assert pg_store.config.schema == "cs_chat"
    assert pg_store.config.pool_max == 16

    ddl = pg_store.schema_sql()
    for table in (
        "chat_owners",
        "conversations",
        "turns",
        "voice_sessions",
        "turn_idempotency",
        "memory_stores",
        "memories",
        "conversation_memory",
    ):
        assert f"cs_chat.{table}" in ddl
    assert "WHERE deleted_at IS NULL" in ddl

    with pytest.raises(StoreError) as exc_info:
        await pg_store.startup()
    assert exc_info.value.status == 503
    assert exc_info.value.detail["code"] == "postgres_connection_failed"

    # 测试 Config.build_postgres_dsn 特殊字符转义与显式 DSN 优先
    monkeypatch.setattr(Config, "CHAT_POSTGRES_DSN", "")
    monkeypatch.setattr(Config, "CHAT_POSTGRES_HOST", "db.internal")
    monkeypatch.setattr(Config, "CHAT_POSTGRES_PORT", 5433)
    monkeypatch.setattr(Config, "CHAT_POSTGRES_DB", "cs_prod")
    monkeypatch.setattr(Config, "CHAT_POSTGRES_USER", "app_user")
    monkeypatch.setattr(Config, "CHAT_POSTGRES_PASSWORD", "p@ss/word#1")
    monkeypatch.setattr(Config, "CHAT_POSTGRES_SSLMODE", "require")
    built = Config.build_postgres_dsn()
    assert built == "postgresql://app_user:p%40ss%2Fword%231@db.internal:5433/cs_prod?sslmode=require"

    monkeypatch.setattr(Config, "CHAT_POSTGRES_DSN", "postgresql://override@10.0.0.1:5432/custom")
    assert Config.build_postgres_dsn() == "postgresql://override@10.0.0.1:5432/custom"

    # 非法配置校验（防注入 / 非法 backend / 非法 DSN）
    with pytest.raises(ValueError):
        create_conversation_store("mysql")
    with pytest.raises(ValueError):
        build_postgres_schema_sql("public; DROP TABLE users")
    with pytest.raises(ValueError):
        PostgresStoreConfig(dsn="sqlite:///bad.db")

    # 标题清洗辅助函数单测
    assert build_fallback_title("你好，请问暴龙数码3C怎么分期？") == "暴龙数码3C怎么分期"
    assert sanitize_llm_title("标题：「暴龙数码3C分期与联保售后。」") == "暴龙数码3C分期与联保售后"
