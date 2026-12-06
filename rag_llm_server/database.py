from contextlib import closing
from datetime import date
import json
from pathlib import Path
import re
import sqlite3

from knowledge_catalog import CATALOG, EXTRA_ARTICLES, Evidence, KnowledgeMetadata, expand_query, query_topics
from demo_knowledge import FAMILIES, generate_demo_knowledge

DEMO_DOCUMENTS = tuple(generate_demo_knowledge())
DOCUMENT_METADATA = CATALOG | {item[0]: item[4] for item in DEMO_DOCUMENTS}
SKU_PATTERN = re.compile(r"\bBL-(?:FS|DG|HM|BT|FD)-\d{4}\b", re.IGNORECASE | re.ASCII)


DEFAULT_KNOWLEDGE_DB = Path(__file__).with_name("knowledge.sqlite3")
DEFAULT_CORPUS_JSONL = (
    Path(__file__).resolve().parents[1]
    / "data"
    / "ecom-customer-service-synthetic"
    / "data.jsonl"
)
DEFAULT_CORPUS_SOURCE = "QingshanAI/ecom-customer-service-synthetic"

# 暴龙官方商城（全类目电商）核心产品与服务知识库种子数据（16 条）
# 场景与高频问答规则结合下载的电商客服语料（QingshanAI/ecom-customer-service-synthetic）统一整理
SEED = (
    # 1. 五大核心电商品类
    (
        "mall-apparel",
        "暴龙服饰鞋包类目与面料养护",
        "服饰|鞋包|衣服|外套|裙子|连衣裙|t恤|卫衣|裤子|鞋子|运动鞋|箱包|包包|穿搭|面料|起球|掉色|缩水|水洗|透气",
        "暴龙服饰鞋包类目覆盖男女装外套、T恤卫衣、连衣裙、休闲裤、运动休闲鞋与通勤箱包，"
        "精选透气亲肤面料并采用国标 S 至 XL 及标准鞋码；多数针织与轻薄面料建议温和洗涤剂轻柔手洗减少起球与缩水。"
        "该类目官方参考售价区间为 79 至 1599 元，常规订单赠送运费险并支持 7 天无理由退换与免费协助换码。",
    ),
    (
        "mall-digital",
        "暴龙数码 3C 类目（手机/耳机/充电宝/手表）",
        "数码|3c|手机|耳机|蓝牙耳机|充电宝|智能手表|平板|电脑配件|数据线|蓝牙|快充|续航|防水|电子产品",
        "暴龙数码 3C 类目涵盖智能手机、降噪蓝牙耳机、20000mAh 双口快充充电宝、运动智能手表及平板电脑配件，"
        "全部为品牌原封正品并支持开箱验货，手表与耳机开机后可按说明书长按电源键快速蓝牙配对。"
        "该类目官方参考售价区间为 99 至 6999 元，单笔满 500 元支持免息分期，享 12 个月官方全国联保。",
    ),
    (
        "mall-home",
        "暴龙家居家电类目（沙发/床品/大小家电）",
        "家居|家电|沙发|防污沙发|床品|四件套|家纺|空气炸锅|电饭煲|吹风机|扫地机器人|洗衣机|小家电|家具|送装",
        "暴龙家居家电类目覆盖防污耐磨布艺沙发、亲肤家纺床品、电饭煲、空气炸锅、高速吹风机、扫地机器人及洗衣机等大小家电与家具，"
        "所有电器均通过国家 3C 认证与出厂严格质检，大件家具家电支持预约送货上门与安装协调。"
        "该类目官方参考售价区间为 129 至 4999 元，家电享 12 个月官方全国联保。",
    ),
    (
        "mall-beauty",
        "暴龙美妆个护类目（洁面/面膜/防晒/护肤）",
        "美妆|个护|护肤|洗面奶|洁面|面膜|防晒|面霜|美白霜|彩妆|口红|洗护|香氛|肤质|干皮|油皮|敏肌|敏感肌|过敏",
        "暴龙美妆个护类目涵盖温和氨基酸洁面、补水保湿面膜、清爽防晒、轻薄保湿面霜及个护洗护产品，"
        "均为品牌直供或官方授权仓正品，支持防伪溯源查询，可按干性、油性或敏感肌需求匹配温和清爽配方。"
        "该类目官方参考售价区间为 59 至 1299 元；护肤美妆属日常护理用品，不具备医疗治疗功效，建议敏肌先做耳后试用。",
    ),
    (
        "mall-food",
        "暴龙食品生鲜类目（零食/咖啡乳饮/时令生鲜）",
        "食品|生鲜|零食|坚果|水果|咖啡|茶叶|乳饮|冲调|保质期|生产日期|冷链|坏果",
        "暴龙食品生鲜类目涵盖坚果零食、精品咖啡茶叶、乳饮冲调及时令产地直发生鲜水果，"
        "仓储严格管控近期生产日期与保质期，生鲜类商品采用冰袋冷链配送锁鲜。"
        "该类目官方参考售价区间为 29 至 499 元；生鲜食品因属性不支持七天无理由退货，但若遇坏果或运输破损，24 小时内凭照片包赔补发或退款。",
    ),
    # 2. 全类目总览与价格区间对照
    (
        "mall-catalog",
        "暴龙官方商城全类目商品总览与价格区间",
        "有哪些产品|有什么产品|有哪些商品|有什么商品|有哪些品类|有哪些类目|全类目|商品列表|产品列表|全部产品|全部商品"
        "|所有产品|产品体系|产品目录|卖什么|都卖什么|热门品类|主营什么"
        "|价格|售价|多少钱|费用|价位|价目表|价格表|怎么卖",
        "暴龙官方商城覆盖全类目严选正品，主推 5 大核心品类及官方参考价区间："
        "食品生鲜（29 至 499 元，零食咖啡与冷链生鲜）、"
        "美妆个护（59 至 1299 元，品牌直供护肤洗护）、"
        "服饰鞋包（79 至 1599 元，男女装鞋包配饰且常规赠运费险）、"
        "数码 3C（99 至 6999 元，手机耳机充电宝与智能穿戴，享 12 个月联保）、"
        "家居家电（129 至 4999 元，防污沙发家纺与大小家电，支持大件预约送装）。"
        "全类目支持正品溯源与省心售后。",
    ),
    # 3. 尺码库存与跨类目选品推荐
    (
        "mall-size-stock",
        "尺码选择、颜色现货库存与色差说明",
        "尺码|码数|身高|体重|偏大|偏小|国标|s码|m码|l码|xl码|37码|38码|颜色|现货|库存|有货|缺货|色差|图片不一样",
        "暴龙服饰鞋包采用标准国标尺码（S 至 XL 及常规鞋码），可对照商品详情页尺码表并结合身高、体重或脚型选择；"
        "个别宽松版型页面会注明略偏大，可按需拍小一码。商品颜色与尺码库存随仓库实时更新，有现货可直接下单，暂缺款式可登记到货提醒；"
        "因拍摄光线与不同屏幕显示可能存在轻微色差，若收到后不满意或尺码不合均支持 7 天无理由退换与换码。",
    ),
    (
        "mall-selection-guide",
        "跨类目场景选品与送礼搭配建议",
        "选品|怎么选|推荐|送礼|礼物|生日礼物|送朋友|送女友|送男友|送长辈|租房|居家|通勤|出差|自用|性价比|搭配",
        "跨类目选品可按预算与场景快速匹配：100 至 300 元实用小礼推荐蓝牙耳机、20000mAh 快充充电宝、温和补水护肤套装或咖啡零食礼盒；"
        "300 至 1000 元自用升级或送亲友推荐智能手表、空气炸锅、高速吹风机、亲肤床品或质感服饰鞋包；"
        "1000 元以上品质大礼推荐手机平板、扫地机器人或防污布艺沙发等家居家电，具体可结合使用对象和预算进一步缩小范围。",
    ),
    # 4. 优惠活动、支付分期、发票与物流
    (
        "mall-promo-coupon",
        "满减活动、优惠券叠加、会员价与赠品规则",
        "优惠|打折|折扣|便宜|满减|活动|会员|会员价|新人|优惠券|券码|双十一|周年庆|促销|赠品|买两件|叠加|改价|特价",
        "暴龙官方商城实行统一透明标价，产品顾问无个人私下改价权限；常规活动支持满 200 减 30、满 500 减 80 阶梯满减，"
        "新会员首单可使用专属优惠券码 BL-NEW-30（满 199 元立减 30 元），其他优惠券可在购物车或商品详情页领取并在结算时自动计算最优价，满足规则可与满减叠加；"
        "满额或指定活动赠品通常随主包裹发出或 1 至 3 个工作日内补寄，漏发可联系补发；双十一、周年庆等限时大促档期以首页活动专区实时公示为准。",
    ),
    (
        "mall-payment-invoice",
        "支付方式、免息分期与增值税发票政策",
        "支付|付款|微信|支付宝|银联|信用卡|分期|免息|花呗|发票|增值税|专票|普票|开票|报销|对公|支付通知|订单确认",
        "暴龙官方商城支持微信支付、支付宝、银联与主流信用卡付款；数码家电等高单价商品单笔实付满 500 元支持 3 至 6 期免息分期，最长可分 12 期，具体期数以结算页展示为准；"
        "订单签收后可申请开具个人或企业抬头的电子增值税普通发票及增值税专用发票，提交开票抬头与税号后 3 个工作日内开具；"
        "若付款后暂未收到订单确认通知，请先核对支付账单或检查邮箱垃圾箱，仍异常可提供支付截图由客服协助排查。",
    ),
    (
        "mall-order-logistics",
        "发货时效、物流配送与订单进度查询",
        "发货|物流|快递|单号|几天到|多久到|什么时候到|包裹|到哪了|催发|没发货|未收到|改地址|订单进度|下单流程",
        "暴龙现货订单常规 24 至 48 小时内发出，每日 16:00 前付款现货优先当日排单发出，发出后常规地区 2 至 3 天、偏远地区 3 至 5 天送达；"
        "大件家具家电安排物流预约送装，时令生鲜采用冷链直发。"
        "如需查询实时物流轨迹、加急催发或在未发货前修改收货地址，请提供订单号或快递单号，我们会立即为您核查跟进。",
    ),
    # 5. 退换价保、质量售后、正品与品牌
    (
        "mall-return-priceprotect",
        "七天无理由退换、换码运费险与价保政策",
        "退货|换货|退换|退款|退费|退钱|七天|7天|无理由|运费险|价保|降价|补差价|退差价|不喜欢|不合适|换码",
        "常规商品在包装吊牌完好、无污损且不影响二次销售的前提下，支持签收起 7 天内无理由退换货，尺码或颜色不合适均可协助换货，服饰鞋包等常规类目赠送运费险；"
        "生鲜食品、个性化定制及拆封后影响二次销售的贴身衣物或美妆试用商品按平台规则执行；"
        "暴龙官方商品支持签收后 15 天内价保，如官方活动降价可联系客服核实退差价。",
    ),
    (
        "mall-aftersale-warranty",
        "质量问题售后、12 个月全国联保与破损错发包赔",
        "售后|质保|保修|联保|维修|破损|坏了|划痕|异味|错发|发错|颜色不对|漏发|少发|补发|投诉|三包|质量问题",
        "暴龙数码 3C 与家电类商品享国家三包及 12 个月官方全国联保，支持 7 天质量问题免费退换、15 天质量问题换货；"
        "若收到的商品出现快递破损、划痕、发错颜色尺码、少发漏发赠品或生鲜坏果，请保留实物与快递面单照片并提供订单号，"
        "我们会在 24 小时内优先为您安排补发、换货或退款。",
    ),
    (
        "mall-authenticity",
        "正品保障、严格质检与假一赔十",
        "正品|真假|假货|防伪|防伪码|验真|验货|质检|假一赔十|假一赔|溯源|官方授权|质量保障",
        "暴龙官方商城所有全类目商品均来自品牌直供或官方授权仓，出库前经过严格质检，"
        "支持开箱验货与官方防伪溯源查询，全站承诺正品保障、假一赔十，请放心选购。",
    ),
    (
        "mall-support",
        "人工客服服务时间与订单加急对接",
        "客服时间|人工客服|转人工|上班时间|在线时间|人工|专员|查单|企业采购|团购",
        "暴龙官方商城常规在线人工客服服务时间为每日 08:30 至 23:00；"
        "如需查询具体订单物流、处理破损赔付、开具企业专票或咨询批量团购，可提供订单号或联系方式转由专职人工顾问跟进。",
    ),
    (
        "mall-brand",
        "暴龙官方商城品牌介绍与服务定位",
        "暴龙|商城|品牌|你们是谁|哪家店|平台|介绍|服务定位|优势|公司",
        "暴龙官方商城是面向全场景消费的综合全类目电商品牌，一站式覆盖服饰鞋包、数码 3C、家居家电、美妆个护与食品生鲜五大核心类目，"
        "主打品牌直供严选正品、透明标价、多仓极速发货与 7 天退换及联保售后体系。",
    ),
)

FOLLOWUP = re.compile(
    r"^(?:那么?|另外|还有|顺便问下?|再问下?)?\s*(?:它|这件|这款|这个|那件|那款|刚才那款|这个品类|这个类目|这类)?"
    r"\s*的?\s*(?:能|可以|支持|有|怎么|大概|一般|价格|售价|多少钱|费用|价位|优惠|打折|满减|券码|分期|发票|开票|发货|物流|快递|几天到|退换|退款|退货|运费险|价保|质保|保修|联保|尺码|颜色|现货|库存|赠品|正品)"
)
SPECIFIC_PRODUCT_IDS = frozenset(
    {"mall-apparel", "mall-digital", "mall-home", "mall-beauty", "mall-food"}
)

# 语料库 bigram 匹配清洗正则（去掉高频虚词与标点，避免无关短句误召回）
_CORPUS_CLEAN_RE = re.compile(
    r"(?:请问|您好|你好|一下|有没有|是不是|能不能|可不可以|怎么|什么|多少|哪里|哪儿|哪些|这款|这件|这个|那款|那件|那个|你们|我们|我的|可以|支持|需要|想要|想问|帮我|请问下)"
    r"|[吗呢啊呀吧嘛啦哈哦喔了的着过吗？?。.,，！!、~～:：;；“”\"'（）()\s]+"
)
_CORPUS_BOT_FIXES = (
    ("-sizing chart", "尺码表"),
    ("-sizing图", "尺码表"),
    ("-sizing", "尺码"),
    (" tomorrow", "明天"),
    ("tomorrow", "明天"),
)


def normalize(value: str) -> str:
    return "".join(value.casefold().split())


def _extract_bigrams(text: str) -> set[str]:
    cleaned = _CORPUS_CLEAN_RE.sub("", (text or "").casefold())
    if len(cleaned) < 2:
        return set()
    return {cleaned[i : i + 2] for i in range(len(cleaned) - 1)}


def _sanitize_corpus_reply(text: str) -> str:
    cleaned = (text or "").strip()
    for old, new in _CORPUS_BOT_FIXES:
        cleaned = cleaned.replace(old, new)
    return cleaned


class LocalKnowledge:
    def __init__(
        self,
        path: Path = DEFAULT_KNOWLEDGE_DB,
        *,
        corpus_path: Path | None = DEFAULT_CORPUS_JSONL,
        force_reload_corpus: bool = False,
        seed_extended_catalog: bool = True,
    ):
        self.path = Path(path)
        if self.path.is_dir():
            raise IsADirectoryError("Configured knowledge database path is a directory")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS knowledge_articles (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    keywords TEXT NOT NULL, body TEXT NOT NULL
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS corpus_qa (
                    id TEXT PRIMARY KEY,
                    scene TEXT NOT NULL,
                    user_query TEXT NOT NULL,
                    bot_reply TEXT NOT NULL,
                    tone TEXT NOT NULL,
                    source TEXT NOT NULL,
                    bigrams TEXT NOT NULL
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_corpus_qa_scene ON corpus_qa(scene)"
            )
            connection.executemany(
                """INSERT INTO knowledge_articles VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title, keywords=excluded.keywords, body=excluded.body
                WHERE title <> excluded.title OR keywords <> excluded.keywords OR body <> excluded.body""",
                (*SEED, *EXTRA_ARTICLES, *(item[:4] for item in DEMO_DOCUMENTS if seed_extended_catalog)),
            )

            existing_corpus_count = connection.execute(
                "SELECT COUNT(*) FROM corpus_qa"
            ).fetchone()[0]
            if corpus_path is not None and (force_reload_corpus or existing_corpus_count == 0):
                jsonl_file = Path(corpus_path)
                if jsonl_file.is_file():
                    self._import_corpus_connection(
                        connection, jsonl_file, source=DEFAULT_CORPUS_SOURCE
                    )

    @staticmethod
    def _import_corpus_connection(
        connection: sqlite3.Connection,
        jsonl_path: Path,
        *,
        source: str = DEFAULT_CORPUS_SOURCE,
    ) -> int:
        rows_to_insert: list[tuple[str, str, str, str, str, str, str]] = []
        prefix = re.sub(r"[^a-zA-Z0-9_-]+", "-", source).strip("-").lower() or "corpus"
        with jsonl_path.open("r", encoding="utf-8") as fh:
            for idx, raw_line in enumerate(fh, 1):
                line = raw_line.strip()
                if not line:
                    continue
                item = json.loads(line)
                user_q = (item.get("user") or "").strip()
                bot_r = _sanitize_corpus_reply(item.get("bot") or "")
                if not user_q or not bot_r:
                    continue
                scene = (item.get("scene") or "通用咨询").strip()
                tone = (item.get("tone") or "亲切").strip()
                bigrams = " ".join(sorted(_extract_bigrams(user_q)))
                rows_to_insert.append(
                    (f"{prefix}-{idx:04d}", scene, user_q, bot_r, tone, source, bigrams)
                )
        if rows_to_insert:
            connection.execute("DELETE FROM corpus_qa WHERE source = ?", (source,))
            connection.executemany(
                "INSERT OR REPLACE INTO corpus_qa VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows_to_insert,
            )
        return len(rows_to_insert)

    def import_corpus_jsonl(
        self, jsonl_path: Path, *, source: str = DEFAULT_CORPUS_SOURCE
    ) -> int:
        """将外部 JSONL 电商客服语料导入本地 SQLite 知识库的 corpus_qa 表。"""
        with closing(sqlite3.connect(self.path)) as connection, connection:
            return self._import_corpus_connection(
                connection, Path(jsonl_path), source=source
            )

    def stats(self) -> dict[str, int]:
        with closing(sqlite3.connect(self.path)) as connection:
            articles = connection.execute("SELECT COUNT(*) FROM knowledge_articles").fetchone()[0]
            corpus = connection.execute("SELECT COUNT(*) FROM corpus_qa").fetchone()[0]
        return {"knowledge_articles": articles, "corpus_qa": corpus}

    def documents(self) -> list[tuple[str, str, str, str]]:
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(
                "SELECT id, title, keywords, body FROM knowledge_articles ORDER BY id"
            ).fetchall()

    def keyword_candidates(
        self, query: str, *, as_of: date | None = None,
    ) -> tuple[dict[str, Evidence], list[str], tuple[str, ...], str]:
        return self.rank_candidates(query, self.documents(), DOCUMENT_METADATA, as_of=as_of)

    @staticmethod
    def rank_candidates(
        query: str, records: list[tuple[str, str, str, str]],
        metadata_by_id: dict[str, KnowledgeMetadata], *, as_of: date | None = None,
    ) -> tuple[dict[str, Evidence], list[str], tuple[str, ...], str]:
        question, _, history = query.partition("\n此前用户咨询：\n")
        question = expand_query(question.strip())
        normalized = normalize(question)
        topics = query_topics(question)
        requested_skus = {sku.upper() for sku in SKU_PATTERN.findall(question)}
        as_of = as_of or date.today()

        def keyword_score(keywords: str, query_text: str) -> int:
            return sum(len(term) for word in keywords.split("|")
                       if (term := normalize(word)) and term in query_text)

        def find_categories(query_text: str) -> set[str]:
            return {
                metadata_by_id[document_id].category
                for document_id, _, keywords, _ in records
                if document_id in SPECIFIC_PRODUCT_IDS and document_id in metadata_by_id
                and keyword_score(keywords, query_text)
            }

        categories = find_categories(normalized)
        categories.update(
            category for category, (_, families, _) in FAMILIES.items()
            if any(family.casefold() in normalized for family, _ in families)
        )
        explicit_categories = {
            item.category for item in metadata_by_id.values() if item.sku in requested_skus
        }
        if explicit_categories:
            categories.update(explicit_categories)
        if not categories and FOLLOWUP.match(question):
            for previous in reversed(history.splitlines()):
                categories = find_categories(normalize(previous))
                if categories:
                    break
        if "换码" in question or "羽绒服" in question:
            categories.add("服饰鞋包")

        ranked: list[tuple[int, str]] = []
        eligible: dict[str, Evidence] = {}
        for document_id, title, keywords, body in records:
            metadata = metadata_by_id.get(document_id, KnowledgeMetadata("商品知识", (), source="本地导入资料"))
            if metadata.valid_from and as_of < metadata.valid_from:
                continue
            if metadata.valid_until and as_of >= metadata.valid_until:
                continue
            if categories and metadata.category not in categories and metadata.category != "全部":
                continue
            if metadata.scope and metadata.scope not in question:
                continue
            if metadata.sku:
                if not requested_skus or metadata.sku in requested_skus:
                    eligible[document_id] = Evidence(document_id, title, body, metadata)
                    if metadata.sku in requested_skus:
                        ranked.append((1000, document_id))
                continue
            score = keyword_score(keywords, normalized)
            matched_topics = set(metadata.topics).intersection(topics)
            if "product" in matched_topics and not score and metadata.category not in categories:
                matched_topics.remove("product")
            if document_id == "mall-brand" and not matched_topics and (categories or topics):
                continue
            if document_id == "mall-catalog" and categories:
                continue
            eligible[document_id] = Evidence(document_id, title, body, metadata)
            if metadata.kind == "商品知识" and metadata.category in categories:
                score += 4
            if matched_topics:
                score += 20 * len(matched_topics)
                if metadata.kind == "政策规则":
                    score += 50
            if score:
                ranked.append((score, document_id))
        ranked.sort(key=lambda match: (-match[0], match[1]))
        if requested_skus:
            topics = ("product", *(topic for topic in topics if topic != "product"))
        semantic_query = question
        if categories and FOLLOWUP.match(question):
            semantic_query += f"（相关品类：{'、'.join(sorted(categories))}）"
        return eligible, [document_id for _, document_id in ranked], topics, semantic_query

    @staticmethod
    def select_evidence(
        ranked: list[Evidence], topics: tuple[str, ...], limit: int,
    ) -> list[Evidence]:

        hits: dict[str, Evidence] = {}
        for topic in topics:
            if len(hits) >= limit:
                break
            match = next((entry for entry in ranked if topic in entry.metadata.topics), None)
            if match:
                hits.setdefault(match.document_id, match)
        for match in ranked:
            if len(hits) >= limit:
                break
            hits.setdefault(match.document_id, match)
        return list(hits.values())

    def search_evidence(
        self, query: str, *, limit: int = 3, as_of: date | None = None,
    ) -> list[Evidence]:
        if limit <= 0:
            return []
        eligible, ranked, topics, _ = self.keyword_candidates(query, as_of=as_of)
        return self.select_evidence([eligible[document_id] for document_id in ranked], topics, limit)

    def search(self, query: str, *, limit: int = 3) -> str:
        return "\n\n".join(item.render() for item in self.search_evidence(query, limit=limit))
