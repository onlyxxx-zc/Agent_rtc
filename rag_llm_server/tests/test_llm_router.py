import pytest
from httpx import ASGITransport, AsyncClient
from uuid import uuid4

from chat.app import create_chat_app
from chat.service import strip_markdown_for_speech
from config import settings
from services.llm_router import LLMRouter
from services.llm_service import LLMService


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_router_fast_skips_rag_for_greeting_and_identity(monkeypatch):
    monkeypatch.setattr(settings, "ARK_ENDPOINT_ID", "deepseek-v4-1-flash-economy-261017")
    monkeypatch.setattr(settings, "ARK_FAST_ENDPOINT_ID", "")
    monkeypatch.setattr(settings, "ARK_DEEP_ENDPOINT_ID", "")
    monkeypatch.setattr(settings, "ARK_THINKING_TYPE", "disabled")
    router = LLMRouter()

    for q in ("你好", "你是谁", "你能干什么？", "你是谁？你能干什么？", "你好，你是谁？", "谢谢"):
        d = router.route(q, channel="text")
        assert d.tier == "fast"
        assert d.skip_rag is True
        assert d.thinking_type == "disabled"
        assert d.reasoning_effort is None
        assert d.model == "deepseek-v4-1-flash-economy-261017"


def test_router_standard_keeps_rag_for_product_and_followup(monkeypatch):
    monkeypatch.setattr(settings, "ARK_ENDPOINT_ID", "deepseek-v4-1-flash-economy-261017")
    monkeypatch.setattr(settings, "ARK_THINKING_TYPE", "disabled")
    router = LLMRouter()

    for q in ("数码3C充电宝多少钱？", "它可以分期吗？", "那价格呢？", "衣服运费险怎么用"):
        d = router.route(q, channel="text")
        assert d.tier == "standard"
        assert d.skip_rag is False
        assert d.thinking_type == "disabled"


def test_router_deep_enables_low_thinking_for_text_and_disables_for_voice(monkeypatch):
    monkeypatch.setattr(settings, "ARK_ENDPOINT_ID", "deepseek-v4-1-flash-economy-261017")
    monkeypatch.setattr(settings, "ARK_FAST_ENDPOINT_ID", "deepseek-v4-1-flash-economy-261017")
    monkeypatch.setattr(settings, "ARK_DEEP_ENDPOINT_ID", "deepseek-v4-pro-ga-260813")
    monkeypatch.setattr(settings, "ARK_THINKING_TYPE", "disabled")
    monkeypatch.setattr(settings, "ROUTER_DEEP_THINKING", "enabled")
    monkeypatch.setattr(settings, "ROUTER_DEEP_EFFORT", "low")
    router = LLMRouter()

    q = "预算500元左右，打算给租房上班的朋友挑生日礼物，帮我对比下数码蓝牙耳机和空气炸锅小家电怎么选性价比最高？"

    text_decision = router.route(q, channel="text")
    assert text_decision.tier == "deep"
    assert text_decision.skip_rag is False
    assert text_decision.model == "deepseek-v4-pro-ga-260813"
    assert text_decision.thinking_type == "enabled"
    assert text_decision.reasoning_effort == "low"

    voice_decision = router.route(q, channel="voice")
    assert voice_decision.tier == "standard"
    assert voice_decision.skip_rag is False
    assert voice_decision.model == "deepseek-v4-1-flash-economy-261017"
    assert voice_decision.thinking_type == "disabled"
    assert voice_decision.reasoning_effort is None


def test_prompt_enforces_direct_answer_and_injects_style_hint():
    router = LLMRouter()
    decision = router.route("你能干什么？", channel="text")
    raw_rag = "【仅供测试的虚构资料】暴龙官方商城：测试券码为 BL-NEW-30。示例售价为 199 元。"
    messages = LLMService.build_messages(
        [{"role": "user", "content": "你能干什么？"}], raw_rag, decision=decision
    )
    system = messages[0]["content"]
    for section in (
        "# Role / Profile",
        "# Context / Knowledge",
        "# Workflow",
        "# Constraints / Rules",
        "# Output Format",
        "# Few-Shot Examples",
    ):
        assert section in system
    assert "暴龙官方商城在线产品顾问" in system
    assert "严禁复述或改写顾客问题" in system
    assert "严禁使用 Markdown 排版" in system
    assert "不具备医疗治疗功效" in system
    assert "当前系统时间：" in system
    assert "实时人工坐席状态：" in system
    assert "防复读要求" in system and "反复读要求" not in system
    assert "不受下方示例篇幅限制" in system
    assert "【仅供测试的虚构资料】" not in system
    assert "参考售价为 199 元" in system
    assert "优惠券码为 BL-NEW-30" in system
    assert decision.style_hint in system

    # 支持后续动态注入实时人工坐席查询接口结果
    with_live_agent = LLMService.build_messages(
        [{"role": "user", "content": "转人工"}],
        "",
        decision=decision,
        agent_status="实时查询结果：当前有 2 位人工顾问在线可立即接入",
    )[0]["content"]
    assert "当前有 2 位人工顾问在线可立即接入" in with_live_agent


def test_strip_markdown_for_speech():
    raw = "### 建议\n- **优先选满减叠加**，避免`单独拆单`。\n1. 结算自动抵扣。"
    cleaned = strip_markdown_for_speech(raw)
    assert "**" not in cleaned and "#" not in cleaned and "`" not in cleaned
    assert "优先选满减叠加" in cleaned


@pytest.mark.anyio
async def test_chat_service_fast_path_skips_retrieve_and_emits_route_event():
    retrieve_calls = []
    seen_decisions = []

    async def retrieve(query):
        retrieve_calls.append(query)
        return "不应被调用"

    async def generate(history, context, decision=None):
        seen_decisions.append(decision)
        yield "你好，我是暴龙产品顾问。"

    app = create_chat_app(demo=True, retrieve=retrieve, generate=generate)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = (await client.post("/api/chat/conversations")).json()
        path = f"/api/chat/conversations/{created['conversation_id']}"
        auth = {"Authorization": f"Bearer {created['conversation_token']}"}
        resp = await client.post(
            f"{path}/turns?wait=true",
            headers=auth,
            json={"client_message_id": str(uuid4()), "content": "你能干什么？"},
        )
        assert resp.status_code == 200
        assert resp.json()["assistant_text"] == "你好，我是暴龙产品顾问。"
        events = (await client.get(f"{path}/events?after=0&once=true", headers=auth)).text
        assert "event: turn.route" in events
    assert retrieve_calls == []
    assert len(seen_decisions) == 1
    assert seen_decisions[0].tier == "fast"
    assert seen_decisions[0].skip_rag is True
