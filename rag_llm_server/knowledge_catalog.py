"""Taxonomy and additional demo content for the local knowledge base."""

from dataclasses import dataclass
from datetime import date
import re


@dataclass(frozen=True)
class KnowledgeMetadata:
    kind: str
    topics: tuple[str, ...]
    category: str = "全部"
    source: str = "商城演示资料"
    version: str = "1"
    valid_from: date | None = None
    valid_until: date | None = None
    sku: str = ""
    scope: str = ""


@dataclass(frozen=True)
class Evidence:
    document_id: str
    title: str
    content: str
    metadata: KnowledgeMetadata

    def render(self) -> str:
        return f"{self.title}：{self.content}"


CATALOG = {
    "mall-apparel": KnowledgeMetadata("商品知识", ("product",), "服饰鞋包"),
    "mall-digital": KnowledgeMetadata("商品知识", ("product",), "数码3C"),
    "mall-home": KnowledgeMetadata("商品知识", ("product",), "家居家电"),
    "mall-beauty": KnowledgeMetadata("商品知识", ("product",), "美妆个护"),
    "mall-food": KnowledgeMetadata("商品知识", ("product",), "食品生鲜"),
    "mall-catalog": KnowledgeMetadata("商品知识", ("product",)),
    "mall-size-stock": KnowledgeMetadata("商品知识", ("product",), "服饰鞋包"),
    "mall-selection-guide": KnowledgeMetadata("商品知识", ("product",)),
    "mall-promo-coupon": KnowledgeMetadata("政策规则", ("promotion",)),
    "mall-payment-invoice": KnowledgeMetadata("政策规则", ("payment", "invoice")),
    "mall-order-logistics": KnowledgeMetadata("政策规则", ("shipping",)),
    "mall-return-priceprotect": KnowledgeMetadata("政策规则", ("returns", "exchange", "price_protection")),
    "mall-aftersale-warranty": KnowledgeMetadata("政策规则", ("warranty",)),
    "mall-authenticity": KnowledgeMetadata("政策规则", ("authenticity",)),
    "mall-support": KnowledgeMetadata("政策规则", ("support",)),
    "mall-brand": KnowledgeMetadata("审核FAQ", ("brand",)),
    "mall-return-postage-v1": KnowledgeMetadata(
        "政策规则", ("postage",), source="商城演示售后规则",
        valid_until=date(2026, 1, 1),
    ),
    "mall-return-postage-v2": KnowledgeMetadata(
        "政策规则", ("postage",), source="商城演示售后规则", version="2",
        valid_from=date(2026, 1, 1),
    ),
    "mall-faq-down-jacket": KnowledgeMetadata("审核FAQ", ("material",), "服饰鞋包", "商城演示问答"),
    "mall-faq-shoe-exchange": KnowledgeMetadata("审核FAQ", ("exchange",), "服饰鞋包", "商城演示问答"),
    "mall-faq-shipping": KnowledgeMetadata("审核FAQ", ("shipping",), source="商城演示问答"),
}


EXTRA_ARTICLES = (
    ("mall-return-postage-v1", "退货运费规则（旧版）",
     "退货运费|退货邮费|寄回邮费|运费谁出",
     "非质量问题退货的寄回运费由顾客承担，已投保订单按保单规则理赔。"),
    ("mall-return-postage-v2", "退货运费规则",
     "退货运费|退货邮费|寄回邮费|运费谁出|邮费谁出|寄回去",
     "因质量问题或商城错发而退货的寄回运费由商城承担。无理由退货请查看订单的运费险保障，"
     "未投保或超出保障的部分由顾客承担。"),
    ("mall-faq-down-jacket", "羽绒服填充物怎么看",
     "羽绒服|填充物|填的是啥|含绒量",
     "填充物和含绒量因款式而异，请以所选商品详情和水洗标为准。没有款号时无法确认是哪种填充物。"),
    ("mall-faq-shoe-exchange", "鞋子偏小怎么换码",
     "换码|大一号|小一号|夹脚|挤脚",
     "可在订单详情进入售后，选择换货和目标尺码。保留鞋盒、吊牌和配件，办理条件见退换政策。"),
    ("mall-faq-shipping", "下单后在哪里看发货进度",
     "什么时候寄出|啥时候发|何时发货|从仓库寄出来|什么时候寄出来",
     "通用发货时间见物流政策。具体包裹是否发出，可从订单详情查看最新物流状态。"),
)


TOPIC_TERMS = {
    "postage": r"(?:运费|邮费|快递费).{0,8}(?:谁出|谁付|谁承担|谁给|我出)|退货(?:运费|邮费)|寄回(?:运费|邮费)",
    "shipping": r"发货|寄出|发出|出库|几天到|多久到|什么时候到",
    "exchange": r"换码|夹脚|挤脚|(?:大|小)一号|换尺码",
    "returns": r"退货|退换|无理由|(?:能|可以|还能)退|退货时限",
    "price_protection": r"价保|退差价|补差价|降价",
    "payment": r"分期|免息|付款|支付",
    "invoice": r"发票|开票|专票|普票",
    "promotion": r"优惠|券码|满减|赠品|叠加",
    "warranty": r"质保|联保|保修|破损|错发|漏发",
    "authenticity": r"防伪|正品|验真|假货",
    "support": r"客服时间|客服.*(?:上班|在线)|人工几点",
    "material": r"填充物|填的(?:是)?(?:啥|什么)|含绒量",
    "brand": r"(?:商城|暴龙).{0,9}(?:做什么|优势|介绍)",
    "product": r"价格|价位|多少钱|怎么选|推荐|商品总览",
}
_TOPIC_RULES = {topic: re.compile(pattern) for topic, pattern in TOPIC_TERMS.items()}
_ALIASES = (
    (re.compile(r"从仓库寄出来|什么时候寄出|哪天寄出|啥时候寄|何时寄出|什么时候发出"), "发货"),
    (re.compile(r"夹脚|挤脚|大一号|小一号"), "换码"),
    (re.compile(r"退伙|退或"), "退货"),
    (re.compile(r"油费谁出|油费谁付"), "邮费谁出"),
    (re.compile(r"运废险"), "运费险"),
)


def expand_query(query: str) -> str:
    aliases = [word for pattern, word in _ALIASES if pattern.search(query) and word not in query]
    return " ".join([query, *aliases])


def query_topics(query: str) -> tuple[str, ...]:
    return tuple(topic for topic, pattern in _TOPIC_RULES.items() if pattern.search(query))
