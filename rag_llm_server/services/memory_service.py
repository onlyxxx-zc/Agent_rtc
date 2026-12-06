"""对话状态追踪（Working Memory）、跨会话顾客画像记忆（Long-Term Memory）、
上下文窗口裁剪与多轮检索改写模块。

设计目标：
1. 零延迟确定性状态机：不依赖额外同步 LLM 调用即可在代码层追踪留资冷却、
   顾客简短确认/敷衍、活跃品类槽位与已提供/拒资状态，从根源杜绝连环催留资复读。
2. 跨会话顾客长期记忆：按 owner_id 持续沉淀顾客预算、尺码/肤质特征、购物场景、意向品类与联系方式状态，
   在新会话中自动注入，避免重复盘问。
3. 滚动摘要辅助：超出近期滑动窗口的旧轮次提供确定性即时摘要 + 异步 LLM 精炼摘要，
   保证长对话不失忆且上下文 Token 可控。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any


# 电商品类实体归一化映射：匹配文本 -> 标准品类名
PRODUCT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "暴龙服饰鞋包类目",
        re.compile(r"服饰|鞋包|衣服|外套|裙子|连衣裙|t恤|卫衣|裤子|鞋子?|运动鞋|箱包|包包|穿搭", re.IGNORECASE),
    ),
    (
        "暴龙数码3C类目",
        re.compile(r"数码|3c|手机|耳机|蓝牙耳机|充电宝|智能手表|平板|电脑配件|数据线", re.IGNORECASE),
    ),
    (
        "暴龙家居家电类目",
        re.compile(r"家居|家电|沙发|床品|四件套|家纺|空气炸锅|电饭煲|吹风机|扫地机器人|洗衣机|小家电|家具", re.IGNORECASE),
    ),
    (
        "暴龙美妆个护类目",
        re.compile(r"美妆|个护|护肤|洗面奶|洁面|面膜|防晒|面霜|美白霜|彩妆|口红|洗护|香氛", re.IGNORECASE),
    ),
    (
        "暴龙食品生鲜类目",
        re.compile(r"食品|生鲜|零食|坚果|水果|咖啡|茶叶|乳饮|冲调", re.IGNORECASE),
    ),
)

# 助手索要联系方式检测（用于硬冷却计数）
ASSISTANT_CONTACT_ASK_RE = re.compile(
    r"(?:方便|可以|麻烦|请|先)?(?:留个|留下|留一下|发个|提供一下?|给个|告诉我)"
    r".{0,8}(?:手机号|电话|微信|联系方式)"
    r"|(?:手机号|微信|联系方式).{0,6}(?:方便吗|发我|给我|留一下)"
    r"|留资",
    re.IGNORECASE,
)

# 助手延后核实 / 转人工检测
ASSISTANT_DEFERRED_RE = re.compile(
    r"跟专职.{0,4}核实|跟负责.{0,4}核实|跟仓库.{0,4}核实|帮你核实|先帮你登记|让顾问.{0,8}发给|安排.{0,6}顾问对接|转交售后|专员跟进"
)

# 用户简短确认 / 敷衍应答检测（不含实质业务信息与联系方式）
_SHORT_ACK_ATOM = (
    r"(?:好(?:的|吧|嘞|呀|啊|滴|哒|咯)?|行(?:吧|啊|的)?|可以(?:呀|啊|的)?|嗯+(?:嗯|好|行)?|哦+(?:哦)?"
    r"|知(?:道|到)了?|明白(?:了)?|了解(?:了)?|收到(?:了)?|懂了|没事了?|没问题|ok|okay|get)"
)
SHORT_ACK_RE = re.compile(
    rf"^(?:{_SHORT_ACK_ATOM}[，,。！!？?、\s~～]*){{1,4}}$",
    re.IGNORECASE,
)

# 用户明确拒绝留资检测
CONTACT_DECLINE_RE = re.compile(
    r"(?:不想|不方便|先不|别|不要|不用|没必要|暂不|拒绝).{0,6}(?:留|加|给|提供|发).{0,6}(?:电话|手机|微信|联系)"
    r"|(?:不用|不需要|先不|别)(?:找顾问|找客服|联系我|打电话|加微信|登记|核实)"
    r"|不用了.*(?:联系方式|电话|微信|登记)",
    re.IGNORECASE,
)

# 用户提供联系方式检测（手机号 / 明确标注的微信号）
PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
WECHAT_RE = re.compile(
    r"(?:微信号?|vx|wechat|v信)\s*(?:是|为|:|：|叫)?\s*([a-zA-Z][a-zA-Z0-9_-]{4,19})",
    re.IGNORECASE,
)

# 话题分类检测
TOPIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("退换与价保", re.compile(r"退货|退换|退款|退费|退钱|七天|7天|无理由|运费险|价保|降价|退差价|换货|换码")),
    ("售后与质保", re.compile(r"质保|保修|联保|售后|维修|破损|划痕|异味|错发|发错|漏发|少发|坏果|包赔|投诉")),
    ("物流与订单", re.compile(r"发货|物流|快递|单号|几天到|多久到|什么时候到|包裹|催发|改地址|订单号|冷链|送装")),
    ("价格与优惠", re.compile(r"价格|售价|多少钱|费用|价位|优惠|打折|折扣|满减|券码|优惠券|会员|赠品|分期|发票|开票|支付|付款")),
    ("尺码与选品", re.compile(r"尺码|码数|身高|体重|颜色|现货|库存|色差|面料|起球|送礼|礼物|推荐|对比|区别|怎么选|适合")),
    ("正品与品牌", re.compile(r"正品|真假|防伪|质检|假一赔|溯源|保质期|生产日期|暴龙|商城|客服时间", re.IGNORECASE)),
)

# 指代性/省略性追问检测（用于多轮检索 Query Rewrite）
ELLIPTICAL_FOLLOWUP_RE = re.compile(
    r"(?:^|(?:那么?|另外|还有|顺便问下?|再问下?)\s*)"
    r"(?:它|这件|这款|这个|那件|那款|刚才那款|这个品类|这个类目|这类)?\s*的?\s*"
    r"(?:能|可以|支持|有没有|有|怎么|大概|一般|需要|要|是)?\s*"
    r"(?:价格|售价|多少钱|费用|价位|分期|优惠|打折|满减|券码|发票|开票|发货|物流|几天到"
    r"|退换|退款|退货|运费险|价保|质保|保修|联保|尺码|颜色|现货|库存|赠品|正品|适合|值不值得)",
    re.IGNORECASE,
)

# 顾客画像抽取正则（用于跨会话长期记忆）
_SIZE_RE = re.compile(
    r"(身高\s*\d{3}\s*(?:cm|厘米)?(?:\s*[，,、]?\s*体重\s*\d{2,3}\s*(?:斤|kg|公斤)?)?"
    r"|体重\s*\d{2,3}\s*(?:斤|kg|公斤)?"
    r"|\b(?:XS|S|M|L|XL|XXL)\s*码|\d{2}\s*码)",
    re.IGNORECASE,
)
_SPEC_RE = re.compile(r"(干皮|油皮|混油|混干|敏感肌|敏肌|痘肌|小户型|大户型)")
_BUDGET_RE = re.compile(
    r"(?:预算\s*(?:大概|大约|在)?\s*\d{2,5}\s*(?:元|块)?(?:左右|以内|以下)?|\d{2,5}\s*(?:元|块)(?:左右|以内|以下))"
)
_SCENE_RE = re.compile(
    r"(送礼|生日礼物|送朋友|送女友|送男友|送长辈|送父母|自用|通勤|出差|居家|租房|搬家|夏天|冬天|双十一|周年庆|聚会|学生|上班族)",
    re.IGNORECASE,
)
_PREF_RE = re.compile(
    r"(性价比|正品|免息分期|分期|次日达|包邮|运费险|透气|防污|清爽|温和|轻便|防水|快充|全国联保)",
    re.IGNORECASE,
)


def mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11:
        return f"{digits[:3]}****{digits[-4:]}"
    return digits


def mask_wechat(wechat_id: str) -> str:
    cleaned = (wechat_id or "").strip()
    if len(cleaned) <= 4:
        return "***"
    return f"{cleaned[:2]}***{cleaned[-2:]}"


def detect_products(text: str) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    for name, pattern in PRODUCT_PATTERNS:
        if pattern.search(text) and name not in found:
            found.append(name)
    return found


def detect_topic(text: str) -> str | None:
    if not text:
        return None
    for name, pattern in TOPIC_PATTERNS:
        if pattern.search(text):
            return name
    return None


def is_short_acknowledgement(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > 16:
        return False
    if PHONE_RE.search(cleaned) or WECHAT_RE.search(cleaned):
        return False
    if detect_products(cleaned) or detect_topic(cleaned):
        return False
    return bool(SHORT_ACK_RE.match(cleaned))


def assistant_asked_contact(text: str) -> bool:
    return bool(text and ASSISTANT_CONTACT_ASK_RE.search(text))


def extract_contact_from_text(text: str) -> tuple[str | None, str | None]:
    """返回 (contact_type, masked_value)，未提取到返回 (None, None)。"""
    if not text:
        return None, None
    if phone := PHONE_RE.search(text):
        return "phone", mask_phone(phone.group(1))
    if wechat := WECHAT_RE.search(text):
        return "wechat", mask_wechat(wechat.group(1))
    return None, None


@dataclass
class DialogueState:
    """单轮实时对话状态（Working Memory + 硬约束策略）。"""

    contact_provided: bool = False
    contact_masked: str | None = None
    contact_declined: bool = False
    contact_ask_count: int = 0
    turns_since_last_contact_ask: int | None = None
    last_assistant_asked_contact: bool = False
    last_assistant_deferred_to_human: bool = False

    is_short_ack: bool = False
    consecutive_short_acks: int = 0

    active_product: str | None = None
    mentioned_products: list[str] = field(default_factory=list)
    active_topic: str | None = None

    forbid_contact_ask: bool = False
    contact_policy_reason: str = ""

    def to_persisted_dict(self) -> dict[str, Any]:
        return {
            "contact_provided": self.contact_provided,
            "contact_masked": self.contact_masked,
            "contact_declined": self.contact_declined,
            "contact_ask_count": self.contact_ask_count,
            "active_product": self.active_product,
            "mentioned_products": list(self.mentioned_products),
            "active_topic": self.active_topic,
        }


@dataclass
class MemoryContext:
    """注入给 LLM 的完整双层记忆与上下文状态包。"""

    rolling_summary: str = ""
    owner_profile: dict[str, Any] = field(default_factory=dict)
    recent_episodes: list[dict[str, Any]] = field(default_factory=list)
    custom_memories: list[tuple[str, str]] = field(default_factory=list)  # [(path, content), ...]
    dialogue_state: DialogueState = field(default_factory=DialogueState)
    voice_welcome_text: str = ""


PROFILE_MEMORY_PATH = "/profile/user.md"
CONTACT_MEMORY_PATH = "/profile/contact.md"
EPISODES_MEMORY_PATH = "/episodes/consultations.md"
_PROFILE_JSON_RE = re.compile(r"<!--\s*profile_json:(.*?)\s*-->", re.DOTALL)
_NAME_RE = re.compile(r"(?:我叫|叫我|我是|本人姓|我姓)\s*([\u4e00-\u9fa5A-Za-z]{1,8})")
_NAME_STOPWORDS = frozenset({
    "干皮", "油皮", "混油", "混干", "敏感肌", "敏肌", "小户型", "大户型",
    "学生", "上班族", "老顾客", "新会员", "买家", "想买", "咨询", "来问", "之前", "租房",
})


def render_profile_markdown(profile: dict[str, Any]) -> str:
    """将结构化顾客画像渲染为可读 Markdown（对齐 Ark Memory Store 的 .md 文件模型）。"""
    lines = ["# 顾客长期画像"]
    field_labels = (
        ("budget", "预算区间"),
        ("size_info", "尺码身材"),
        ("skin_or_spec", "肤质或居家特征"),
    )
    for key, label in field_labels:
        if val := profile.get(key):
            lines.append(f"- {label}：{val}")
    if scenes := profile.get("shopping_scenes"):
        lines.append(f"- 购物场景：{'、'.join(scenes)}")
    if prefs := profile.get("preferences"):
        lines.append(f"- 选购偏好：{'、'.join(prefs)}")
    if products := profile.get("interested_products"):
        lines.append(f"- 历史意向品类：{'、'.join(products)}")
    if topics := profile.get("interested_topics"):
        lines.append(f"- 历史关注话题：{'、'.join(topics)}")
    if nick := profile.get("nickname"):
        lines.append(f"- 称呼：{nick}")
    if profile.get("price_sensitive"):
        lines.append("- 价格偏好：较关注价格、满减优惠或分期")
    if profile.get("contact_provided"):
        lines.append(f"- 联系方式：已提供（{profile.get('contact_masked') or '已登记'}）")
    elif profile.get("contact_declined"):
        lines.append("- 联系方式：明确表示暂不留资")

    meta_json = json.dumps(profile, ensure_ascii=False, separators=(",", ":"))
    lines.append("")
    lines.append(f"<!-- profile_json:{meta_json} -->")
    return "\n".join(lines)


def parse_profile_markdown(content: str) -> dict[str, Any]:
    """从 /profile/user.md 解析结构化顾客画像；若人工手改过纯文本也自动兼容。"""
    text = (content or "").strip()
    if not text:
        return {}
    if match := _PROFILE_JSON_RE.search(text):
        try:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    # 纯手写文本降级抽取
    return extract_profile_updates(text)


def render_contact_markdown(profile: dict[str, Any]) -> str:
    lines = ["# 联系方式与留资偏好"]
    if profile.get("contact_provided"):
        lines.append(f"- 状态：已提供联系方式（{profile.get('contact_masked') or '已登记'}）")
        lines.append("- 规则：跨会话严禁重复索要手机号或微信号")
    elif profile.get("contact_declined"):
        lines.append("- 状态：已明确拒绝留资")
        lines.append("- 规则：除非顾客主动提供，严禁再次索要手机号或微信号")
    else:
        lines.append("- 状态：尚未留资")
    return "\n".join(lines)


def render_session_summary_markdown(cid: str, summary: str, upto_turn: int) -> str:
    return f"# 会话滚动摘要 ({cid})\n- 已压缩至第 {upto_turn} 轮\n\n{summary.strip()}\n"


def render_episodes_markdown(episodes: list[dict[str, Any]]) -> str:
    """将顾客历史会话咨询记录渲染为 Ark Memory Store 可读 Markdown（/episodes/consultations.md）。"""
    lines = ["# 历史跨会话咨询记录"]
    if not episodes:
        lines.append("- 暂无历史咨询记录")
        return "\n".join(lines) + "\n"

    for ep in episodes[:8]:
        title = (ep.get("title") or "历史对话").strip()
        cid = ep.get("conversation_id") or ""
        turns = ep.get("turns") or []
        questions = [
            re.sub(r"\s+", " ", (t.get("user_text") or "")).strip()[:80]
            for t in turns
            if (t.get("user_text") or "").strip()
        ]
        if not questions:
            continue
        lines.append(f"## {title} (`{cid[:8]}`)")
        for q in questions[-4:]:
            lines.append(f"- 曾提问：{q}")
        if summary := (ep.get("rolling_summary") or "").strip():
            lines.append(f"- 摘要：{summary[:120]}")
    return "\n".join(lines) + "\n"


def format_recent_episodes(
    episodes: list[dict[str, Any]] | None,
    *,
    max_chars: int = 700,
) -> str:
    """将跨会话历史咨询记录格式化为精简提示块，供模型准确回应“我之前问过什么”及承接上下文。"""
    if not episodes:
        return ""
    lines: list[str] = []
    used = 0
    for idx, ep in enumerate(episodes[:6], 1):
        turns = ep.get("turns") or []
        questions = [
            re.sub(r"\s+", " ", (t.get("user_text") or "")).strip()[:70]
            for t in turns
            if (t.get("user_text") or "").strip()
        ]
        if not questions:
            continue
        title = (ep.get("title") or "").strip()
        q_joined = "；".join(f"「{q}」" for q in questions[-3:])
        entry = f"{idx}. [{title}] 曾问过：{q_joined}" if title else f"{idx}. 曾问过：{q_joined}"
        if summary := (ep.get("rolling_summary") or "").strip():
            entry += f"（摘要：{summary[:90]}）"
        if used + len(entry) > max_chars and lines:
            break
        lines.append(entry)
        used += len(entry)
    return "\n".join(lines)


def format_custom_memories(custom_memories: list[tuple[str, str]], *, max_chars: int = 600) -> str:
    """将顾客/人工顾问通过 Memory Store API 写入的自定义记忆条目精简拼接，控制字符预算。"""
    if not custom_memories:
        return ""
    blocks: list[str] = []
    used = 0
    for path, content in custom_memories:
        cleaned = re.sub(r"\s+", " ", (content or "")).strip()
        if not cleaned:
            continue
        remaining = max_chars - used
        if remaining <= 20:
            break
        snippet = cleaned[:remaining]
        line = f"[{path}] {snippet}"
        blocks.append(line)
        used += len(line)
    return "\n".join(blocks)


def _iter_turn_pairs(history_messages: list[dict]) -> list[tuple[str, str]]:
    """将扁平 messages（user/assistant 交替）整理为 (user_text, assistant_text) 列表。"""
    pairs: list[tuple[str, str]] = []
    pending_user: str | None = None
    for msg in history_messages or []:
        role = msg.get("role")
        content = (msg.get("content") or "").strip() if isinstance(msg.get("content"), str) else ""
        if role == "user":
            if pending_user is not None:
                pairs.append((pending_user, ""))
            pending_user = content
        elif role == "assistant":
            if pending_user is not None:
                pairs.append((pending_user, content))
                pending_user = None
            elif content:
                pairs.append(("", content))
    if pending_user is not None:
        pairs.append((pending_user, ""))
    return pairs


def analyze_dialogue_state(
    history_messages: list[dict],
    current_question: str,
    *,
    persisted_state: dict[str, Any] | None = None,
    owner_profile: dict[str, Any] | None = None,
    cooldown_turns: int = 3,
) -> DialogueState:
    """基于历史对话、会话持久化状态与跨会话顾客画像，确定性计算本轮对话状态与硬约束。"""
    persisted = persisted_state or {}
    profile = owner_profile or {}
    pairs = _iter_turn_pairs(history_messages)

    state = DialogueState(
        contact_provided=bool(persisted.get("contact_provided") or profile.get("contact_provided")),
        contact_masked=persisted.get("contact_masked") or profile.get("contact_masked"),
        contact_declined=bool(persisted.get("contact_declined") or profile.get("contact_declined")),
        active_product=persisted.get("active_product"),
        mentioned_products=list(persisted.get("mentioned_products") or []),
        active_topic=persisted.get("active_topic"),
    )

    last_ask_index: int | None = None
    ask_count = 0

    for idx, (user_text, assistant_text) in enumerate(pairs):
        c_type, c_masked = extract_contact_from_text(user_text)
        if c_type is not None:
            state.contact_provided = True
            state.contact_masked = c_masked
            state.contact_declined = False
        elif CONTACT_DECLINE_RE.search(user_text):
            state.contact_declined = True

        for product in detect_products(user_text):
            if product not in state.mentioned_products:
                state.mentioned_products.append(product)
            state.active_product = product
        if topic := detect_topic(user_text):
            state.active_topic = topic

        if assistant_asked_contact(assistant_text):
            ask_count += 1
            last_ask_index = idx

    # 结合本轮用户输入更新
    q_text = (current_question or "").strip()
    c_type, c_masked = extract_contact_from_text(q_text)
    if c_type is not None:
        state.contact_provided = True
        state.contact_masked = c_masked
        state.contact_declined = False
    elif CONTACT_DECLINE_RE.search(q_text):
        state.contact_declined = True

    for product in detect_products(q_text):
        if product not in state.mentioned_products:
            state.mentioned_products.append(product)
        state.active_product = product
    if topic := detect_topic(q_text):
        state.active_topic = topic

    state.contact_ask_count = max(ask_count, int(persisted.get("contact_ask_count") or 0))
    if last_ask_index is not None:
        state.turns_since_last_contact_ask = len(pairs) - last_ask_index
        state.last_assistant_asked_contact = last_ask_index == len(pairs) - 1

    if pairs:
        last_assistant = pairs[-1][1]
        state.last_assistant_deferred_to_human = bool(ASSISTANT_DEFERRED_RE.search(last_assistant))

    state.is_short_ack = is_short_acknowledgement(q_text)
    if state.is_short_ack:
        streak = 1
        for prev_user, _ in reversed(pairs):
            if is_short_acknowledgement(prev_user):
                streak += 1
            else:
                break
        state.consecutive_short_acks = streak

    # --- 核心硬策略判定：本轮是否禁止索要手机号 / 微信 ---
    if state.contact_provided:
        state.forbid_contact_ask = True
        state.contact_policy_reason = "顾客已提供联系方式，严禁重复索要。"
    elif state.contact_declined:
        state.forbid_contact_ask = True
        state.contact_policy_reason = "顾客已明确表示暂不留资/不需要联系，严禁再次索要。"
    elif state.is_short_ack and (
        state.last_assistant_asked_contact or state.turns_since_last_contact_ask is not None
    ):
        state.forbid_contact_ask = True
        state.contact_policy_reason = (
            "顾客本轮仅作简短确认（如“好的好的/知道了”），并非要求你再次索要联系方式；"
            "严禁复读追问手机号、微信或重复说“先帮你登记”，应直接自然礼貌收尾。"
        )
    elif (
        state.turns_since_last_contact_ask is not None
        and state.turns_since_last_contact_ask < max(1, cooldown_turns)
    ):
        state.forbid_contact_ask = True
        state.contact_policy_reason = (
            f"距上次索要联系方式仅隔 {state.turns_since_last_contact_ask} 轮（冷却阈值 {cooldown_turns} 轮），"
            "本轮处于留资冷却期，严禁再次索要手机号或微信。"
        )
    elif state.contact_ask_count >= 2:
        state.forbid_contact_ask = True
        state.contact_policy_reason = "本会话已索要过 2 次联系方式，顾客未提供，严禁继续催问。"

    return state


def extract_profile_updates(user_text: str, assistant_text: str = "") -> dict[str, Any]:
    """从单轮用户输入中确定性抽取跨会话长期记忆增量（零延迟，无外部依赖）。"""
    text = (user_text or "").strip()
    if not text:
        return {}

    updates: dict[str, Any] = {}

    if m := _BUDGET_RE.search(text):
        updates["budget"] = re.sub(r"\s+", "", m.group(0))
    if m := _SIZE_RE.search(text):
        updates["size_info"] = re.sub(r"\s+", "", m.group(1))
    if m := _SPEC_RE.search(text):
        updates["skin_or_spec"] = m.group(1)

    scenes = [re.sub(r"\s+", "", m.group(1)) for m in _SCENE_RE.finditer(text)]
    if scenes:
        updates["shopping_scenes"] = list(dict.fromkeys(scenes))

    prefs = [re.sub(r"\s+", "", m.group(1)) for m in _PREF_RE.finditer(text)]
    if prefs:
        updates["preferences"] = list(dict.fromkeys(prefs))

    products = detect_products(text)
    if products:
        updates["interested_products"] = products

    topic = detect_topic(text)
    if not topic and re.search(
        r"有哪些.{0,6}(?:产品|商品|品类|类目)|(?:产品|商品)(?:列表|体系|目录)|全类目|卖什么",
        text,
        re.IGNORECASE,
    ):
        topic = "全类目商品总览"
    if topic:
        updates["interested_topics"] = [topic]

    if m := _NAME_RE.search(text):
        cand = m.group(1).strip()
        if cand and cand not in _NAME_STOPWORDS and not re.search(r"码|斤|元|块|皮|肌|货|单", cand):
            updates["nickname"] = cand

    c_type, c_masked = extract_contact_from_text(text)
    if c_type is not None:
        updates["contact_provided"] = True
        updates["contact_type"] = c_type
        updates["contact_masked"] = c_masked
        updates["contact_declined"] = False
    elif CONTACT_DECLINE_RE.search(text):
        updates["contact_declined"] = True

    if re.search(r"太贵|贵了|预算|打折|优惠|满减|券码|分期|划算吗|便宜点", text):
        updates["price_sensitive"] = True

    return updates


def merge_owner_profile(existing: dict[str, Any] | None, updates: dict[str, Any] | None) -> dict[str, Any]:
    """合并顾客长期画像：标量字段新值覆盖，列表字段去重保序并限长。"""
    merged: dict[str, Any] = dict(existing or {})
    if not updates:
        return merged

    list_limits = {
        "interested_products": 5,
        "interested_topics": 6,
        "shopping_scenes": 6,
        "preferences": 6,
    }
    for key, value in updates.items():
        if value is None or value == "" or value == []:
            continue
        if key in list_limits and isinstance(value, list):
            current = list(merged.get(key) or [])
            for item in value:
                if item in current:
                    current.remove(item)
                current.append(item)
            merged[key] = current[-list_limits[key]:]
        else:
            merged[key] = value
    return merged


def rewrite_retrieval_query(
    question: str,
    history_messages: list[dict],
    dialogue_state: DialogueState | None = None,
    *,
    owner_profile: dict[str, Any] | None = None,
) -> str:
    """多轮 RAG 检索改写：保留原始问题与近期上下文，同时对指代/省略追问显式补全活跃品类实体。"""
    q = (question or "").strip()
    if not q:
        return ""

    effective_question = q
    explicit_products = detect_products(q)

    # 当顾客问的是指代/省略追问（如“它能分期吗”“那发货多久”）且当前句未明说品类时，
    # 自动补齐活跃品类名，使本地检索和云端知识库都能精准命中对应类目。
    if not explicit_products and ELLIPTICAL_FOLLOWUP_RE.search(q):
        resolved_product = None
        if dialogue_state is not None and dialogue_state.active_product:
            resolved_product = dialogue_state.active_product
        elif owner_profile:
            products = owner_profile.get("interested_products") or []
            if len(products) == 1:
                resolved_product = products[0]
        if resolved_product and resolved_product not in effective_question:
            effective_question = f"{effective_question}（相关品类：{resolved_product}）"

    previous_users = [
        m["content"].strip()
        for m in (history_messages or [])
        if m.get("role") == "user" and isinstance(m.get("content"), str) and m["content"].strip()
    ]
    if not previous_users:
        return effective_question

    topics = "\n".join(text[:240] for text in previous_users[-3:])
    return f"{effective_question}\n此前用户咨询：\n{topics}"


def trim_history_by_budget(
    history_messages: list[dict],
    *,
    max_chars: int = 3200,
    min_keep_messages: int = 4,
) -> list[dict]:
    """按字符预算裁剪近期对话窗口，始终保留最新用户输入及最近若干轮完整问答。"""
    if not history_messages:
        return []
    if max_chars <= 0:
        return list(history_messages)

    total = sum(len(str(m.get("content") or "")) for m in history_messages)
    if total <= max_chars:
        return list(history_messages)

    kept: list[dict] = []
    used = 0
    for msg in reversed(history_messages):
        length = len(str(msg.get("content") or ""))
        if kept and len(kept) >= min_keep_messages and used + length > max_chars:
            break
        kept.append(msg)
        used += length
    kept.reverse()
    # 避免从孤立 assistant 消息开头
    while len(kept) > 1 and kept[0].get("role") == "assistant":
        kept.pop(0)
    return kept


def build_fallback_summary(
    existing_summary: str,
    evicted_turns: list[dict],
    *,
    max_chars: int = 360,
) -> str:
    """确定性本地滚动摘要兜底：在异步 LLM 摘要完成前（或离线模式下）保证滑出窗口的旧对话不丢失。"""
    parts: list[str] = []
    if (existing_summary or "").strip():
        parts.append(existing_summary.strip())

    for turn in evicted_turns:
        u = re.sub(r"\s+", " ", (turn.get("user_text") or "")).strip()
        a = re.sub(r"\s+", " ", (turn.get("assistant_text") or "")).strip()
        if not u and not a:
            continue
        snippet = f"顾客问「{u[:36]}」"
        if a:
            snippet += f"，答复要点：{a[:48]}"
        parts.append(snippet)

    combined = "；".join(parts)
    if len(combined) <= max_chars:
        return combined
    return "…" + combined[-(max_chars - 1):]


def format_owner_profile(profile: dict[str, Any] | None) -> str:
    """将结构化顾客长期记忆格式化为精简可读提示块。"""
    if not profile:
        return ""
    segments: list[str] = []
    feature_parts = [
        f"预算{profile['budget']}" if profile.get("budget") else None,
        profile.get("size_info"),
        profile.get("skin_or_spec"),
    ]
    features = "、".join(p for p in feature_parts if p)
    if features:
        segments.append(f"顾客特征：{features}")
    if scenes := profile.get("shopping_scenes"):
        segments.append(f"购物场景：{'、'.join(scenes)}")
    if prefs := profile.get("preferences"):
        segments.append(f"选购偏好：{'、'.join(prefs)}")
    if nick := profile.get("nickname"):
        segments.append(f"顾客称呼：{nick}")
    if products := profile.get("interested_products"):
        segments.append(f"历史意向品类：{'、'.join(products)}")
    if topics := profile.get("interested_topics"):
        segments.append(f"历史关注话题：{'、'.join(topics)}")
    if profile.get("price_sensitive"):
        segments.append("关注点：对价格/满减优惠或分期较敏感")
    if profile.get("contact_provided"):
        masked = profile.get("contact_masked") or "已登记"
        segments.append(f"留资状态：已提供联系方式（{masked}），严禁重复索要")
    elif profile.get("contact_declined"):
        segments.append("留资状态：曾明确表示暂不留资，严禁主动索要")
    return "；".join(segments)


def format_dialogue_state_block(
    state: DialogueState | None,
    *,
    voice_welcome_text: str = "",
) -> str:
    """生成注入给 LLM 的本轮状态与硬约束区块。"""
    if state is None and not voice_welcome_text:
        return ""

    lines: list[str] = []
    if voice_welcome_text:
        lines.append(
            f"- 语音开场白已播报：「{voice_welcome_text}」（你已打过招呼并介绍过身份，后续无需重复长篇自我介绍）"
        )

    if state is not None:
        if state.active_product:
            lines.append(f"- 当前焦点品类：{state.active_product}")
        if state.active_topic:
            lines.append(f"- 当前咨询话题：{state.active_topic}")

        if state.forbid_contact_ask:
            lines.append(
                f"- 【硬约束 · 严禁索要联系方式】{state.contact_policy_reason}"
                "本轮回复中绝对禁止出现“留个手机号”“留个微信”“留个联系方式”“先帮你登记”等催留资措辞。"
            )
            if state.is_short_ack and state.consecutive_short_acks >= 2:
                lines.append(
                    "- 【硬约束 · 简短收尾】顾客已连续多轮简短应答（如“好的/知道了”），"
                    "请仅用 1 句 20 字以内的温和口语自然收尾（例如“好嘞，有需要随时叫我”），不要再反问或推销。"
                )
            elif state.is_short_ack:
                lines.append(
                    "- 【硬约束 · 避免误判】顾客的“好的/知道了/行”是礼貌确认而非要求你重复索要号码，"
                    "请温和收尾或轻问是否还有其他想了解的商品，不要追要手机号或微信。"
                )
        elif state.contact_ask_count > 0:
            lines.append(
                f"- 联系方式采集记录：本会话此前已询问过 {state.contact_ask_count} 次"
                f"（距上次隔 {state.turns_since_last_contact_ask} 轮），仅在确实无法查证且确需人工介入时才可轻提一次。"
            )

    return "\n".join(lines)
