from datetime import date

import pytest

from database import LocalKnowledge
from services.rag_service import RagService


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_local_knowledge_uses_current_question_and_shared_topic(tmp_path, monkeypatch):
    path = tmp_path / "knowledge.sqlite3"
    knowledge = LocalKnowledge(path)
    stats = knowledge.stats()
    assert stats["knowledge_articles"] == 581
    assert stats["corpus_qa"] == 992

    monkeypatch.setenv("CHAT_KNOWLEDGE_SOURCE", "local")
    monkeypatch.setenv("CHAT_KNOWLEDGE_DB", str(path))
    service = RagService()
    service.ak = service.sk = service.account_id = ""

    reply = await service.retrieve("我想了解暴龙数码 3C 类目的蓝牙耳机和充电宝", strict=True)
    assert "99 至 6999 元" in reply and "12 个月官方全国联保" in reply
    followup = await service.retrieve(
        "那它可以分期吗？\n此前用户咨询：\n我想了解暴龙数码 3C 类目的蓝牙耳机和充电宝", strict=True
    )
    assert "免息分期" in followup and "99 至 6999 元" in followup
    assert "暴龙食品生鲜类目" not in followup
    assert (
        await service.retrieve(
            "今天北京天气怎么样？\n此前用户咨询：\n我想了解暴龙数码 3C 类目的蓝牙耳机",
            strict=True,
        )
        == ""
    )
    assert LocalKnowledge(path).search("暴龙家居家电类目") == knowledge.search(
        "暴龙家居家电类目"
    )
    assert path.is_file()

    # 多品类对比应同时召回两大类目
    compare = await service.retrieve("帮我对比下暴龙数码 3C 和家居家电的价位与联保", strict=True)
    assert "99 至 6999 元" in compare and "129 至 4999 元" in compare

    # 多意图追问（价格+发货时效）应同时召回历史品类与物流政策
    compound_followup = await service.retrieve(
        "那价格和发货时效呢？\n此前用户咨询：\n我想看看暴龙服饰鞋包类目",
        strict=True,
    )
    assert "79 至 1599 元" in compound_followup and "24 至 48 小时" in compound_followup

    # 多维度业务政策检索应准确命中对应条目
    refund = await service.retrieve("买后能七天无理由退货吗？", strict=True)
    assert "7 天内无理由退换货" in refund
    payment = await service.retrieve("可以分期付款并开公司增值税专用发票吗？", strict=True)
    assert "3 至 6 期免息分期" in payment and "增值税专用发票" in payment
    brand = await service.retrieve("暴龙官方商城是做什么的？有哪些优势？", strict=True)
    assert "全类目" in brand and "严选正品" in brand

    # 商品款式未确认时，审核 FAQ 不得用训练样例猜测材质。
    corpus_hit = await service.retrieve("这款羽绒服的填充物是什么？保暖吗？", strict=True)
    assert "羽绒服填充物怎么看" in corpus_hit and "无法确认" in corpus_hit
    assert "白鸭绒" not in corpus_hit

    # 明确未上架/非电商品类仍应未命中，保留防幻觉测试能力
    assert await service.retrieve("你们卖二手汽车吗？", strict=True) == ""


def test_local_knowledge_voice_aliases_and_policy_version(tmp_path):
    kb = LocalKnowledge(tmp_path / "kb.sqlite3", corpus_path=None)
    assert kb.search_evidence("从仓库什么时候寄出来，发出了吗？")[0].document_id == "mall-order-logistics"
    assert kb.search_evidence("鞋太夹脚，想要大一号，怎么办？")[0].document_id == "mall-return-priceprotect"
    assert kb.search_evidence("这款羽绒服填的是什么？")[0].document_id == "mall-faq-down-jacket"
    query = "鞋子签收后多久能退，退伙油费谁出？"
    ids = {hit.document_id for hit in kb.search_evidence(query, as_of=date(2026, 12, 4))}
    assert ids >= {"mall-return-priceprotect", "mall-return-postage-v2"}
    assert "mall-return-postage-v1" not in ids
    assert kb.search_evidence("退货运费谁出？", as_of=date(2025, 12, 31))[0].document_id == "mall-return-postage-v1"


def test_expanded_catalog_filters_sku_category_and_channel(tmp_path):
    kb = LocalKnowledge(tmp_path / "kb.sqlite3", corpus_path=None)
    sku = kb.search_evidence("BL-DG-0102是什么颜色？")
    assert sku[0].metadata.sku == "BL-DG-0102"
    assert "夜幕黑" in sku[0].content
    faq = kb.search_evidence("游戏键盘怎么核对型号？")
    assert faq[0].document_id == "demo-faq-dg-02"
    assert all(item.metadata.category in {"数码3C", "全部"} for item in faq)
    as_of = date(2026, 12, 4)
    scoped = kb.search_evidence("数码3C企业团购退货附件少一个怎么办？", as_of=as_of)
    assert scoped[0].metadata.scope == "企业团购"
    assert all(not item.metadata.scope for item in kb.search_evidence("退货附件少一个怎么办？", as_of=as_of))


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_voice_policy_answer_only_uses_matching_current_policy(monkeypatch, tmp_path, anyio_backend):
    monkeypatch.setenv("CHAT_KNOWLEDGE_SOURCE", "local")
    monkeypatch.setenv("CHAT_KNOWLEDGE_DB", str(tmp_path / "knowledge.sqlite3"))
    service = RagService()
    assert "常规 24 至 48 小时内发出" in await service.voice_policy_answer("发货要多久？")
    assert "税号" in await service.voice_policy_answer("公司抬头的发票怎么开？")
    assert await service.voice_policy_answer("我这单什么时候发货？") is None
    assert await service.voice_policy_answer("退货邮费谁出？另外怎么开发票？") is None
    monkeypatch.setenv("CHAT_KNOWLEDGE_SOURCE", "volcengine")
    assert await service.voice_policy_answer("发货要多久？") is None


@pytest.mark.anyio
async def test_local_knowledge_reports_database_error_in_strict_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAT_KNOWLEDGE_SOURCE", "local")
    monkeypatch.setenv("CHAT_KNOWLEDGE_DB", str(tmp_path))
    with pytest.raises(OSError):
        await RagService().retrieve("暴龙数码 3C", strict=True)
