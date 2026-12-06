import asyncio
import hashlib
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from chat.app import create_chat_app
from chat.sqlite_store import SQLiteConversationStore
from config import settings
from database import LocalKnowledge
from services.llm_router import LLMRouter
from services.llm_service import LLMService
from services.memory_service import (
    MemoryContext,
    analyze_dialogue_state,
    rewrite_retrieval_query,
    trim_history_by_budget,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def msg(content, **extra):
    return {"content": content, "client_message_id": str(uuid4()), **extra}


async def create_conv(client: AsyncClient, auth: dict | None = None, **extra):
    payload = extra if extra else None
    resp = await client.post("/api/chat/conversations", headers=auth or {}, json=payload)
    assert resp.status_code == 201, resp.text
    data = resp.json()
    headers = {"Authorization": f"Bearer {data['conversation_token']}"}
    return data, headers


def test_local_kb_hits_catalog_on_general_price_queries_without_breaking_negatives(tmp_path):
    kb = LocalKnowledge(tmp_path / "kb.sqlite3")

    for q in (
        "商品的价格是什么？",
        "产品价格",
        "多少钱？",
        "怎么卖？",
        "暴龙商城有哪些热门品类？",
        "有哪些产品？",
    ):
        res = kb.search(q)
        assert "29 至 499 元" in res and "99 至 6999 元" in res and "129 至 4999 元" in res, q

    # 追问具体品类价格时精准返回该品类而非只返回总览
    followup = kb.search("那价格呢？\n此前用户咨询：\n我对暴龙数码 3C 类的蓝牙耳机感兴趣")
    assert "数码 3C" in followup and "99 至 6999 元" in followup

    # 明确未上架商品（无价格词）仍保持空召回，保留防幻觉基线
    assert kb.search("你们卖二手汽车吗？") == ""
    assert kb.search("今天上海天气怎么样？\n此前用户咨询：\n暴龙数码 3C 类目") == ""


def test_dialogue_state_forbids_repeat_contact_nagging_on_short_acks():
    """防止在索要联系方式后，用户回复“好的好的→知道了知道了”仍被连环追要微信/手机号。"""
    history_turn1 = [
        {"role": "user", "content": "下单可以免费代写手写生日贺卡吗？"},
        {
            "role": "assistant",
            "content": "这块我需要帮你跟仓库专职顾问核实一下。方便留个手机号或微信吗？",
        },
    ]

    # 第 2 轮：顾客回“好的好的”
    s2 = analyze_dialogue_state(history_turn1, "好的好的", cooldown_turns=3)
    assert s2.is_short_ack is True
    assert s2.consecutive_short_acks == 1
    assert s2.last_assistant_asked_contact is True
    assert s2.turns_since_last_contact_ask == 1
    assert s2.forbid_contact_ask is True

    router = LLMRouter()
    d2 = router.route("好的好的", history_turn1, channel="voice", dialogue_state=s2)
    assert d2.tier == "fast"
    assert d2.skip_rag is True
    assert d2.reason == "ack_after_contact_ask"
    assert "严禁再次索要手机号" in d2.style_hint

    # 第 3 轮：顾客回“知道了知道了。”
    history_turn2 = history_turn1 + [
        {"role": "user", "content": "好的好的"},
        {"role": "assistant", "content": "好嘞，不急，后面想看了随时叫我。"},
    ]
    s3 = analyze_dialogue_state(history_turn2, "知道了知道了。", cooldown_turns=3)
    assert s3.is_short_ack is True
    assert s3.consecutive_short_acks == 2
    assert s3.forbid_contact_ask is True

    d3 = router.route("知道了知道了。", history_turn2, channel="voice", dialogue_state=s3)
    assert d3.tier == "fast"
    assert d3.reason == "ack_after_contact_ask"
    assert "20字以内" in d3.style_hint

    # 验证 build_messages 自动注入硬约束（即使外部未显式传 memory_context）
    built = LLMService.build_messages(
        history_turn2 + [{"role": "user", "content": "知道了知道了。"}],
        "",
        decision=d3,
    )
    sys_prompt = built[0]["content"]
    assert "# Turn State & Hard Constraints" in sys_prompt
    assert "严禁索要联系方式" in sys_prompt
    assert "20 字以内" in sys_prompt


def test_contact_provided_declined_and_cooldown_rules():
    # 1. 提供手机号后永久禁止再次索要（脱敏存储）
    hist_with_phone = [
        {"role": "user", "content": "帮我查一下大促限定礼盒库存"},
        {"role": "assistant", "content": "方便留个手机号吗？"},
        {"role": "user", "content": "我手机号是 13812345678"},
        {"role": "assistant", "content": "好的，已记录。"},
    ]
    s_phone = analyze_dialogue_state(hist_with_phone, "那具体什么时候回复我？")
    assert s_phone.contact_provided is True
    assert s_phone.contact_masked == "138****5678"
    assert s_phone.forbid_contact_ask is True

    # 2. 明确拒绝留资后永久禁止
    hist_declined = [
        {"role": "user", "content": "礼盒支持免费代写贺卡吗"},
        {"role": "assistant", "content": "方便留个微信吗？"},
        {"role": "user", "content": "不用了，我不想留微信"},
        {"role": "assistant", "content": "明白，没关系。"},
    ]
    s_decline = analyze_dialogue_state(hist_declined, "那现货什么时候发货？")
    assert s_decline.contact_declined is True
    assert s_decline.forbid_contact_ask is True

    # 3. 超过冷却轮数（3 轮）后允许在必要时重新询问
    hist_cooled = [
        {"role": "user", "content": "问个企业大宗团购报价"},
        {"role": "assistant", "content": "需要核实，方便留个手机号吗？"},
        {"role": "user", "content": "数码 3C 保修多久？"},
        {"role": "assistant", "content": "享 12 个月全国联保。"},
        {"role": "user", "content": "支持七天无理由吗？"},
        {"role": "assistant", "content": "常规商品不影响二次销售支持 7 天无理由退换。"},
        {"role": "user", "content": "能开公司发票吗？"},
        {"role": "assistant", "content": "支持开具电子增值税普通发票和专用发票。"},
    ]
    s_cooled = analyze_dialogue_state(hist_cooled, "再帮我查下定制礼盒报价", cooldown_turns=3)
    assert s_cooled.turns_since_last_contact_ask == 4
    assert s_cooled.forbid_contact_ask is False


def test_history_aware_router_and_query_rewrite_and_budget_trim(monkeypatch):
    monkeypatch.setattr(settings, "ARK_ENDPOINT_ID", "deepseek-v4-1-flash-economy-261017")
    monkeypatch.setattr(settings, "ARK_DEEP_ENDPOINT_ID", "deepseek-v4-pro-ga-260813")
    monkeypatch.setattr(settings, "ROUTER_DEEP_THINKING", "enabled")
    monkeypatch.setattr(settings, "ROUTER_DEEP_EFFORT", "low")

    router = LLMRouter()
    history = [
        {"role": "user", "content": "预算500元左右，打算给租房上班的朋友挑生日礼物"},
        {"role": "assistant", "content": "了解你的情况，可以重点看数码 3C 或家居小家电。"},
    ]
    # 第 2 轮没重复背景，但问选品对比 -> 继承历史顾客特征触发 deep
    d_plan = router.route("那我选蓝牙耳机还是空气炸锅更合适？", history, channel="text")
    assert d_plan.tier == "deep"
    assert d_plan.thinking_type == "enabled"

    # 但简单查价仍保持 standard（不被历史背景误伤拉慢）
    d_fact = router.route("充电宝多少钱？", history, channel="text")
    assert d_fact.tier == "standard"

    # 多轮 Query Rewrite 自动补全活跃品类实体
    state = analyze_dialogue_state(
        [
            {"role": "user", "content": "我对暴龙数码 3C 的蓝牙耳机和智能手表很感兴趣"},
            {"role": "assistant", "content": "数码 3C 类目参考价 99 至 6999 元，享 12 个月全国联保。"},
        ],
        "那它能分期吗？",
    )
    rewritten = rewrite_retrieval_query("那它能分期吗？", history, state)
    assert "暴龙数码3C类目" in rewritten

    # Token/字符预算裁剪保护
    long_msgs = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"消息{i}-" + "字" * 400}
        for i in range(12)
    ]
    trimmed = trim_history_by_budget(long_msgs, max_chars=1800, min_keep_messages=4)
    assert len(trimmed) < len(long_msgs)
    assert trimmed[-1] == long_msgs[-1]
    assert trimmed[0]["role"] == "user"


@pytest.mark.anyio
async def test_ark_aligned_memory_store_full_crud_and_persistence(tmp_path):
    """全面验证对齐火山方舟 Memory Store API 的增删改查、目录折叠、版本与路径改名换 ID 语义。"""
    db_file = tmp_path / "memory_crud.sqlite3"
    store1 = SQLiteConversationStore(db_file)
    app1 = create_chat_app(demo=True, store=store1)
    try:
        async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client:
            _, auth_a = await create_conv(client)
            _, auth_b = await create_conv(client)

            # 1. 创建记忆库
            created = await client.post(
                "/api/chat/memory-stores",
                headers=auth_a,
                json={
                    "name": "顾客长期记忆_VIP%",
                    "description": "存放顾客预算、尺码与选品偏好",
                    "metadata": {"env": "prod", "tier": "vip"},
                },
            )
            assert created.status_code == 200, created.text
            ms = created.json()
            sid = ms["id"]
            assert sid.startswith("memstore-")
            assert ms["type"] == "memory_store"
            assert ms["memory_count"] == 0
            assert ms["storage_bytes"] == 0
            assert ms["session_count"] == 0
            assert ms["mountable"] is True
            assert ms["usage_ready"] is True
            assert ms["created_by"]["type"] == "user_actor"
            assert ms["created_at"].endswith("Z")

            # 2. 更新记忆库（省略字段保持不变，传 {} 清空 metadata）
            upd = await client.post(
                f"/api/chat/memory-stores/{sid}",
                headers=auth_a,
                json={"description": "更新后的描述", "metadata": {}},
            )
            assert upd.status_code == 200
            assert upd.json()["name"] == "顾客长期记忆_VIP%"
            assert upd.json()["description"] == "更新后的描述"
            assert upd.json()["metadata"] == {}

            # 3. 列表查询（name 含 % 和 _ 精确字面匹配）
            listed = await client.get(
                "/api/chat/memory-stores",
                headers=auth_a,
                params={"name": "_VIP%", "limit": 10},
            )
            assert listed.status_code == 200
            assert [item["id"] for item in listed.json()["data"]] == [sid]

            # 4. 跨用户隔离：B 无法读写删 A 的记忆库（404 InvalidMemoryStore.NotFound）
            denied = await client.get(f"/api/chat/memory-stores/{sid}", headers=auth_b)
            assert denied.status_code == 404
            assert denied.json()["detail"]["code"] == "InvalidMemoryStore.NotFound"

            # 5. 创建单条记忆（响应不含 content，含 sha256 / size / version_id）
            m1_content = "偏好高性价比数码与小家电，预算 1000 左右。"
            m1 = await client.post(
                f"/api/chat/memory-stores/{sid}/memories",
                headers=auth_a,
                json={"path": "/preferences/category.md", "content": m1_content},
            )
            assert m1.status_code == 200, m1.text
            m1_data = m1.json()
            assert m1_data["id"].startswith("mem-")
            assert m1_data["type"] == "memory"
            assert "content" not in m1_data
            assert m1_data["content_sha256"] == hashlib.sha256(m1_content.encode("utf-8")).hexdigest()
            assert m1_data["content_size_bytes"] == len(m1_content.encode("utf-8"))

            # 非法路径校验
            for bad_path in ("preferences/a.md", "/preferences/../a.md", "/preferences/a.json", "/a?b.md"):
                bad = await client.post(
                    f"/api/chat/memory-stores/{sid}/memories",
                    headers=auth_a,
                    json={"path": bad_path, "content": "x"},
                )
                assert bad.status_code == 400, bad_path

            # 6. 批量创建（含覆盖与冲突失败策略）
            batch = await client.post(
                f"/api/chat/memory-stores/{sid}/memories/batch_create",
                headers=auth_a,
                json={
                    "on_conflict": "fail",
                    "items": [
                        {"path": "/preferences/category.md", "content": "冲突项"},
                        {"path": "/preferences/shipping/express.md", "content": "偏好次日达现货发货"},
                        {"path": "/preferences/shipping/gift.txt", "content": "送礼偏好附带礼袋包装"},
                        {"path": "/preferences_other.md", "content": "用于验证目录边界隔离"},
                    ],
                },
            )
            assert batch.status_code == 200
            results = batch.json()["results"]
            assert "error" in results[0] and results[0]["error"]["type"] == "ResourceConflict"
            assert "memory" in results[1] and "memory" in results[2] and "memory" in results[3]

            # 7. 查询记忆列表：验证 path_prefix 目录边界 + depth=1 折叠为 memory_prefix
            folded = await client.get(
                f"/api/chat/memory-stores/{sid}/memories",
                headers=auth_a,
                params={"path_prefix": "/preferences", "depth": 1, "order_by": "path"},
            )
            assert folded.status_code == 200
            items = folded.json()["data"]
            paths = [x["path"] for x in items]
            assert paths == ["/preferences/category.md", "/preferences/shipping/"]
            folder_item = items[1]
            assert folder_item["type"] == "memory_prefix"
            assert folder_item["memory_count"] == 2

            # 8. 查询单条记忆详情（含完整 content）
            detail = await client.get(
                f"/api/chat/memory-stores/{sid}/memories/{m1_data['id']}",
                headers=auth_a,
            )
            assert detail.status_code == 200
            assert detail.json()["content"] == m1_content

            # 9. 更新记忆正文 -> version_id 变化；仅传相同 path -> 无变化；改 path -> 返回新 ID 且旧 ID 404
            same_path = await client.post(
                f"/api/chat/memory-stores/{sid}/memories/{m1_data['id']}",
                headers=auth_a,
                json={"path": "/preferences/category.md"},
            )
            assert same_path.status_code == 200
            assert same_path.json()["memory_version_id"] == m1_data["memory_version_id"]

            renamed = await client.post(
                f"/api/chat/memory-stores/{sid}/memories/{m1_data['id']}",
                headers=auth_a,
                json={"path": "/preferences/category_v2.md", "content": "预算提升到 1500 元"},
            )
            assert renamed.status_code == 200
            new_mid = renamed.json()["id"]
            assert new_mid != m1_data["id"]
            assert renamed.json()["memory_version_id"] != m1_data["memory_version_id"]
            old_get = await client.get(
                f"/api/chat/memory-stores/{sid}/memories/{m1_data['id']}", headers=auth_a
            )
            assert old_get.status_code == 404

            # 10. 校验统计值
            store_info = (await client.get(f"/api/chat/memory-stores/{sid}", headers=auth_a)).json()
            assert store_info["memory_count"] == 4
            assert store_info["storage_bytes"] > 0

            # 11. 删除单条记忆
            del_mem = await client.delete(
                f"/api/chat/memory-stores/{sid}/memories/{new_mid}", headers=auth_a
            )
            assert del_mem.status_code == 200
            assert del_mem.json() == {"id": new_mid, "type": "memory_deleted"}
            after_del = (await client.get(f"/api/chat/memory-stores/{sid}", headers=auth_a)).json()
            assert after_del["memory_count"] == 3
    finally:
        await store1.close()

    # 12. 模拟重启后验证 SQLite 持久化与删除整个记忆库
    store2 = SQLiteConversationStore(db_file)
    app2 = create_chat_app(demo=True, store=store2)
    try:
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            persisted = (await client.get(f"/api/chat/memory-stores/{sid}", headers=auth_a)).json()
            assert persisted["memory_count"] == 3
            deleted_store = await client.delete(f"/api/chat/memory-stores/{sid}", headers=auth_a)
            assert deleted_store.status_code == 200
            assert deleted_store.json() == {"id": sid, "type": "memory_store_deleted"}
            assert (await client.get(f"/api/chat/memory-stores/{sid}", headers=auth_a)).status_code == 404
    finally:
        await store2.close()


@pytest.mark.anyio
async def test_cross_session_memory_custom_memory_and_rolling_summary(tmp_path, monkeypatch):
    """验证完整双层记忆闭环：跨会话顾客画像沉淀 + 自定义挂载记忆注入 + 超窗滚动摘要与异步精炼。"""
    monkeypatch.setattr(settings, "CHAT_CONTEXT_WINDOW_TURNS", 2)
    monkeypatch.setattr(settings, "CHAT_ROLLING_SUMMARY", True)
    monkeypatch.setattr(settings, "CHAT_LONG_TERM_MEMORY", True)

    seen_memory_contexts: list[MemoryContext] = []
    summary_done = asyncio.Event()

    async def generate(history, context, decision=None, memory_context=None):
        seen_memory_contexts.append(memory_context)
        yield f"已收到：{history[-1]['content']}"

    async def fake_summarizer(existing_summary: str, evicted_turns: list[dict]) -> str:
        summary_done.set()
        return f"精炼摘要：敏感肌预算1000元顾客关注暴龙美妆与数码3C（覆盖{len(evicted_turns)}轮早期对话）。"

    store = SQLiteConversationStore(tmp_path / "dual_memory.sqlite3")
    app = create_chat_app(
        demo=True, store=store, generate=generate, memory_summarizer=fake_summarizer
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 会话 1：顾客告知肤质与尺码 + 手机号 + 多轮对话触发滚动摘要（window=2）
            c1, auth = await create_conv(client)
            cid1 = c1["conversation_id"]
            for text in (
                "我是敏感肌，身高168cm，想看看暴龙美妆个护和数码 3C 类目",
                "我手机号是 13900001234，预算1000元左右",
                "这款能分期吗？",
                "支持七天无理由退换吗？",
            ):
                resp = await client.post(
                    f"/api/chat/conversations/{cid1}/turns?wait=true",
                    headers=auth,
                    json=msg(text),
                )
                assert resp.status_code == 200

            async with asyncio.timeout(2):
                await summary_done.wait()
            await asyncio.sleep(0.05)

            snap1 = (await client.get(f"/api/chat/conversations/{cid1}", headers=auth)).json()
            assert "精炼摘要" in snap1["rolling_summary"]
            mounted_store_id = snap1["memory_store_id"]
            assert mounted_store_id and mounted_store_id.startswith("memstore-")

            # 验证挂载的记忆库已通过 session_actor 自动落盘
            mems = (
                await client.get(
                    f"/api/chat/memory-stores/{mounted_store_id}/memories", headers=auth
                )
            ).json()["data"]
            mem_paths = {item["path"]: item for item in mems}
            assert "/profile/user.md" in mem_paths
            assert "/profile/contact.md" in mem_paths
            assert "/episodes/consultations.md" in mem_paths
            assert f"/sessions/{cid1}/summary.md" in mem_paths
            assert mem_paths["/profile/user.md"]["created_by"] == {
                "type": "session_actor",
                "session_id": cid1,
            }

            # 写入自定义偏好记忆
            await client.post(
                f"/api/chat/memory-stores/{mounted_store_id}/memories",
                headers=auth,
                json={"path": "/preferences/color.md", "content": "偏好深空灰与极简包装"},
            )

            # 新建会话 2（同一 owner）：问“我之前问过什么？”自动注入跨会话历史咨询记录 + 画像 + 自定义记忆
            c2, _ = await create_conv(client, auth=auth)
            cid2 = c2["conversation_id"]
            r_c2 = await client.post(
                f"/api/chat/conversations/{cid2}/turns?wait=true",
                headers=auth,
                json=msg("我之前问过什么？"),
            )
            assert r_c2.status_code == 200
            mc_c2 = seen_memory_contexts[-1]
            assert mc_c2 is not None
            assert mc_c2.owner_profile.get("skin_or_spec") == "敏感肌"
            assert mc_c2.owner_profile.get("size_info") == "身高168cm"
            assert mc_c2.owner_profile.get("contact_provided") is True
            assert mc_c2.dialogue_state.forbid_contact_ask is True
            assert len(mc_c2.recent_episodes) == 1
            assert mc_c2.recent_episodes[0]["conversation_id"] == cid1
            assert ("/preferences/color.md", "偏好深空灰与极简包装") in mc_c2.custom_memories

            # 验证 LLMService.build_messages 将跨会话画像、历史咨询记录、自定义记忆、滚动摘要与硬约束全部正确拼入
            built = LLMService.build_messages(
                [{"role": "user", "content": "我之前问过什么？"}],
                "",
                memory_context=MemoryContext(
                    rolling_summary="早期已讨论暴龙数码3C支持12个月全国联保",
                    owner_profile=mc_c2.owner_profile,
                    recent_episodes=mc_c2.recent_episodes,
                    custom_memories=mc_c2.custom_memories,
                    dialogue_state=mc_c2.dialogue_state,
                    voice_welcome_text="你好，我是暴龙产品顾问。",
                ),
            )
            system_text = built[0]["content"]
            assert "# User Memory" in system_text
            assert "敏感肌" in system_text
            assert "此前其他会话的真实咨询记录" in system_text
            assert "这款能分期吗？" in system_text
            assert "偏好深空灰与极简包装" in system_text
            assert "# Conversation Summary" in system_text
            assert "早期已讨论暴龙数码3C支持12个月全国联保" in system_text
            assert "语音开场白已播报" in system_text
            assert "严禁索要联系方式" in system_text
    finally:
        await store.close()
