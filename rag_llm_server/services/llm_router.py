from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Literal

from config import settings
from services.memory_service import DialogueState, analyze_dialogue_state, format_owner_profile

Tier = Literal["fast", "standard", "deep"]
Channel = Literal["text", "voice"]
ThinkingType = Literal["disabled", "enabled"] | None
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high"] | None


@dataclass(frozen=True)
class RouteDecision:
    tier: Tier
    model: str
    skip_rag: bool
    thinking_type: ThinkingType
    reasoning_effort: ReasoningEffort
    style_hint: str
    reason: str
    channel: Channel = "text"


_FAST_ATOM = (
    r"(?:你好|您好|哈喽|嗨|hello|hi|hey|在吗|在不在|有人吗"
    r"|你是谁|你叫什么(?:名字)?|介绍一下你?自己|你是做什么的|你是干嘛的|你是干什么的"
    r"|你能干什么|你可以干什么|你能做什么|你可以做什么|你会干什么|你会做什么|你有什么用|帮我干什么"
    r"|谢谢(?:你)?|多谢|感谢|好的|好吧|好嘞|好哒|行|行吧|明白|了解了|知道了|收到|懂了|没问题|ok|嗯+|哦+|再见|拜拜)"
)

FAST_CHITCHAT_RE = re.compile(
    rf"^{_FAST_ATOM}(?:[呀啊呢吗嘛吧啦哈!！?？。.,，\s]*{_FAST_ATOM})?[呀啊呢吗嘛吧啦哈!！?？。.,，\s]*$",
    re.IGNORECASE,
)

BUSINESS_OR_FOLLOWUP_RE = re.compile(
    r"产品|商品|品类|类目|全类目|服饰|鞋包|衣服|外套|裙子|连衣裙|鞋子?|箱包"
    r"|数码|3c|手机|耳机|充电宝|手表|家居|家电|沙发|床品|空气炸锅|电饭煲|吹风机|扫地机器人|洗衣机"
    r"|美妆|个护|护肤|洗面奶|面膜|防晒|面霜|食品|生鲜|零食|水果|咖啡|暴龙|商城"
    r"|价格|售价|多少钱|费用|价位|优惠|打折|满减|券码|优惠券|会员|赠品|分期|发票|开票|支付|付款"
    r"|发货|物流|快递|单号|几天到|多久到|改地址|尺码|码数|颜色|现货|库存|色差|面料"
    r"|退换|退款|退货|换货|运费险|价保|质保|保修|联保|破损|错发|漏发|坏果|正品|防伪|客服时间|人工客服"
    r"|对比|区别|选哪个|推荐|搭配|送礼|礼物|性价比|值不值得|怎么选"
    r"|它|这件|这款|那件|那款|刚才那款",
    re.IGNORECASE,
)

DECISION_PLANNING_RE = re.compile(
    r"对比|比较|区别|差异|选哪个|怎么选|哪个好|哪个更|二选一|哪款好|推荐哪款|推荐一下|帮我选|更合适|选.{1,10}还是"
    r"|搭配|送礼|挑礼物|性价比|值不值得|划不划算|合不合适|适合我|尺码怎么选|选购方案",
    re.IGNORECASE,
)

BACKGROUND_PATTERNS = (
    re.compile(r"预算|以内|左右|\d{2,5}\s*(?:元|块)"),
    re.compile(r"身高|体重|\b(?:XS|S|M|L|XL|XXL)\s*码|\d{2}\s*码|干皮|油皮|混油|敏感肌|敏肌|小户型"),
    re.compile(r"送礼|生日礼物|送朋友|送女友|送男友|送长辈|送父母|自用|租房|居家|通勤|出差|夏天|冬天|学生|上班族"),
    re.compile(r"性价比|正品|免息分期|次日达|运费险|透气|防污|清爽|温和|防水|快充|全国联保"),
    re.compile(r"服饰|鞋包|数码|手机|耳机|家电|沙发|空气炸锅|吹风机|扫地机器人|美妆|护肤|食品|生鲜"),
)

DEEP_ANALYSIS_RE = re.compile(
    r"详细分析|帮我分析|分析一下|优缺点|利弊|为什么|原因是什么|给个建议|怎么权衡|全面对比",
    re.IGNORECASE,
)

MEMORY_RECALL_RE = re.compile(
    r"(?:我|咱们|我们)?(?:之前|上次|先前|刚才|以前|前面|历史)(?:问过|聊过|说过|咨询过|提到过|聊到|问的)(?:什么|啥|哪|哪些|了吗)"
    r"|(?:你|系统)?还?记得我(?:吗|之前|上次|是谁|问过|说过)"
    r"|我(?:历史|以前)的?(?:咨询|聊天|提问)记录",
    re.IGNORECASE,
)

HANDOFF_INFO_QUERY_RE = re.compile(
    r"(?:几点|什么时候|什么时间|多久|上班|下班|营业|服务时间|在线时间|工作时间)",
    re.IGNORECASE,
)

HANDOFF_REQUEST_RE = re.compile(
    r"(?:转|转接|接|叫|找|连线|联系|切换|换成|要|来个|请个|呼唤)\s*(?:一下|个|位)?\s*(?:人工|人工客服|真人|真人客服|人工顾问|数码顾问|专属顾问|专员)"
    r"|^(?:人工|人工客服|转人工|真人客服|人工顾问|数码顾问)[!！?？。.,，\s]*$",
    re.IGNORECASE,
)


def is_explicit_handoff_request(text: str) -> bool:
    """判断顾客本轮是否在明确请求转人工/连线人工顾问（排除询问客服上班时间等政策类问题）。"""
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > 40:
        return False
    if HANDOFF_INFO_QUERY_RE.search(cleaned):
        return False
    return bool(HANDOFF_REQUEST_RE.search(cleaned))

MULTI_CLAUSE_RE = re.compile(r"[？?]|还是|以及|同时|而且|但是|不过|另外")

STYLE_HINTS: dict[tuple[Tier, Channel], str] = {
    ("fast", "text"): "用1到2句自然口语正面回应，控制在60字以内，自然礼貌、有问必答。",
    ("fast", "voice"): "用1到2句自然口语直接回应，控制在50字以内，适合直接朗读。",
    ("standard", "text"): "先正面回答核心问题，再补充必要信息，单段自然口语，控制在100字以内。",
    ("standard", "voice"): "先给核心答案，再补1到2句关键信息，控制在80字以内，适合朗读；有英文券码可提示看文字复制。",
    ("deep", "text"): "先给明确推荐或判断，再用2到3句连贯口语讲清选品或对比建议，单段不分空行、不列序号，控制在160字以内。",
}


def _normalize_thinking(value: str | None) -> ThinkingType:
    cleaned = (value or "").strip().lower()
    if cleaned in {"disabled", "enabled"}:
        return cleaned  # type: ignore[return-value]
    return None


def _normalize_effort(value: str | None) -> ReasoningEffort:
    cleaned = (value or "").strip().lower()
    if cleaned in {"none", "minimal", "low", "medium", "high"}:
        return cleaned  # type: ignore[return-value]
    return None


class LLMRouter:
    """零延迟本地分级路由器：结合当前问题、历史上下文与对话状态决定 RAG 开关、模型与思考档位。"""

    def route(
        self,
        question: str,
        history: list[dict] | None = None,
        *,
        channel: Channel = "text",
        dialogue_state: DialogueState | None = None,
        owner_profile: dict[str, Any] | None = None,
    ) -> RouteDecision:
        text = (question or "").strip()
        fast_model = settings.ARK_FAST_ENDPOINT_ID or settings.ARK_ENDPOINT_ID
        deep_model = settings.ARK_DEEP_ENDPOINT_ID or settings.ARK_ENDPOINT_ID
        default_thinking = _normalize_thinking(settings.ARK_THINKING_TYPE)

        state = dialogue_state or analyze_dialogue_state(
            history or [],
            text,
            owner_profile=owner_profile,
        )

        # 0. 上下文状态快路径：顾客刚被索要联系方式/延后核实后仅作简短确认（如“好的好的”“知道了知道了”）
        if state.is_short_ack and (
            state.forbid_contact_ask
            or state.last_assistant_asked_contact
            or state.last_assistant_deferred_to_human
        ):
            if state.consecutive_short_acks >= 2:
                ack_style = (
                    "顾客已连续简短确认并准备结束，仅用1句极简自然口语礼貌收尾（控制在20字以内），"
                    "严禁再提手机号、微信、登记或反问任何新问题。"
                )
            else:
                ack_style = (
                    "顾客仅作简短礼貌确认，用1句自然口语温和承接收尾（控制在35字以内），"
                    "严禁再次索要手机号、微信或重复说帮忙登记。"
                )
            reason = (
                "ack_after_contact_ask"
                if (state.last_assistant_asked_contact or state.turns_since_last_contact_ask is not None)
                else "short_ack_close"
            )
            return RouteDecision(
                tier="fast",
                channel=channel,
                model=fast_model,
                skip_rag=True,
                thinking_type="disabled" if default_thinking is not None else None,
                reasoning_effort=None,
                style_hint=ack_style,
                reason=reason,
            )

        # 0.5 跨会话记忆回顾快路径（如“我之前问过什么？”“你还记得我吗？”）
        if text and len(text) <= 40 and MEMORY_RECALL_RE.search(text):
            return RouteDecision(
                tier="fast",
                channel=channel,
                model=fast_model,
                skip_rag=True,
                thinking_type="disabled" if default_thinking is not None else None,
                reasoning_effort=None,
                style_hint=(
                    "请直接依据【User Memory】中的跨会话历史咨询记录和长期画像自然如实回答顾客之前问过什么，"
                    "单段口语控制在90字以内；仅当【User Memory】确实完全为空时才说明暂无记录。"
                ),
                reason="memory_recall",
            )

        # 1. Fast 档位：寒暄、身份询问、简短确认，直接跳过 RAG 且不开启思考
        if (
            text
            and len(text) <= 20
            and FAST_CHITCHAT_RE.match(text)
            and not BUSINESS_OR_FOLLOWUP_RE.search(text)
        ):
            return RouteDecision(
                tier="fast",
                channel=channel,
                model=fast_model,
                skip_rag=True,
                thinking_type="disabled" if default_thinking is not None else None,
                reasoning_effort=None,
                style_hint=STYLE_HINTS[("fast", channel)],
                reason="greeting_or_identity",
            )

        # 2. 计算复杂度分值，判定是否进入 Deep 档位（阈值 >= 3）
        score = 0
        reasons: list[str] = []

        has_planning = bool(DECISION_PLANNING_RE.search(text))
        if has_planning:
            score += 2
            reasons.append("decision_or_planning")

        has_explicit_analysis = bool(DEEP_ANALYSIS_RE.search(text))

        bg_hits = sum(1 for pattern in BACKGROUND_PATTERNS if pattern.search(text))
        # 当本轮存在选款推荐/对比/分析诉求时，继承历史对话及长期记忆中的顾客特征
        if bg_hits < 2 and (has_planning or has_explicit_analysis):
            context_pieces = [text]
            for msg in (history or [])[-6:]:
                if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                    context_pieces.append(msg["content"])
            if profile_text := format_owner_profile(owner_profile):
                context_pieces.append(profile_text)
            combined_bg_text = "\n".join(context_pieces)
            bg_hits = sum(1 for pattern in BACKGROUND_PATTERNS if pattern.search(combined_bg_text))

        if bg_hits >= 2:
            score += 2
            reasons.append(f"multi_background({bg_hits})")

        clause_hits = len(MULTI_CLAUSE_RE.findall(text))
        if len(text) >= 45 or clause_hits >= 2:
            score += 1
            reasons.append("long_or_compound")

        if has_explicit_analysis:
            score += 1
            reasons.append("explicit_analysis")

        if score >= 3 and channel == "text":
            deep_thinking = _normalize_thinking(settings.ROUTER_DEEP_THINKING)
            if deep_thinking == "enabled":
                thinking_type: ThinkingType = "enabled"
                effort = _normalize_effort(settings.ROUTER_DEEP_EFFORT) or "low"
            else:
                thinking_type = "disabled" if default_thinking is not None else None
                effort = None
            return RouteDecision(
                tier="deep",
                channel=channel,
                model=deep_model,
                skip_rag=False,
                thinking_type=thinking_type,
                reasoning_effort=effort,
                style_hint=STYLE_HINTS[("deep", channel)],
                reason="+".join(reasons),
            )

        # 3. Standard 档位：常规产品咨询与多轮追问
        return RouteDecision(
            tier="standard",
            channel=channel,
            model=fast_model,
            skip_rag=False,
            thinking_type="disabled" if channel == "voice" else default_thinking,
            reasoning_effort=None,
            style_hint=STYLE_HINTS[("standard", channel)],
            reason="standard_qa",
        )


llm_router = LLMRouter()
