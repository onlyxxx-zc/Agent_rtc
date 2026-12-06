from collections.abc import AsyncIterator
from contextlib import aclosing
import asyncio
import inspect
import logging
import os
import re
from time import perf_counter

from config import settings
from services.llm_router import is_explicit_handoff_request, llm_router
from services.memory_service import (
    ASSISTANT_CONTACT_ASK_RE,
    ASSISTANT_DEFERRED_RE,
    CONTACT_MEMORY_PATH,
    EPISODES_MEMORY_PATH,
    PROFILE_MEMORY_PATH,
    MemoryContext,
    analyze_dialogue_state,
    assistant_asked_contact,
    build_fallback_summary,
    extract_profile_updates,
    merge_owner_profile,
    parse_profile_markdown,
    render_contact_markdown,
    render_episodes_markdown,
    render_profile_markdown,
    render_session_summary_markdown,
    rewrite_retrieval_query,
)

from .repository import Accepted, ConversationStore, StoreError, sanitize_llm_title

log = logging.getLogger(__name__)
_AFTERSALE_ESCALATE_RE = re.compile(
    r"破损|坏了|发错|错发|漏发|少发|假货|投诉|维权|赔付|查单|查一下订单|查物流|退款失败"
)
_ADVISOR_MENTION_RE = re.compile(
    r"数码顾问|人工顾问|专属顾问|实时数据|实时库存|当天价格|今日报价|按库存给你配|连线.{0,6}顾问"
)
SENTENCE_END = re.compile(r"[。！？!?\n]")
CLAUSE_END = re.compile(r"[；;，,：:]")
FIRST_CLAUSE_MIN_CHARS = 12
NEXT_CLAUSE_MIN_CHARS = 36
MARKDOWN_PREFIX_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s+|[-*•]\s+|\d+[.、]\s*)")
MARKDOWN_INLINE_RE = re.compile(r"[*_`~]+")
WELCOME_LLM_SENTINEL_CORE = "__WELCOME_GREETING__"
WELCOME_LLM_SENTINEL = f"{WELCOME_LLM_SENTINEL_CORE}。"


def is_welcome_sentinel(text: str) -> bool:
    return WELCOME_LLM_SENTINEL_CORE in (text or "")


def strip_markdown_for_speech(text: str) -> str:
    """清理偶发残留的 Markdown 符号，保证 TTS 朗读自然。"""
    cleaned = MARKDOWN_PREFIX_RE.sub("", text)
    cleaned = MARKDOWN_INLINE_RE.sub("", cleaned)
    return cleaned.strip()


async def direct_answer(text: str) -> AsyncIterator[str]:
    yield text


def pop_speech_segments(buffer: str, *, first_segment: bool = False) -> tuple[list[str], str]:
    """从流式输出缓冲区切出可播报片段；首段采用更低分句阈值以加快 TTS 起播。"""
    segments: list[str] = []
    remaining = buffer
    is_first = first_segment
    while remaining:
        match = SENTENCE_END.search(remaining)
        if match:
            cut = match.end()
            seg = remaining[:cut].strip()
            remaining = remaining[cut:].lstrip()
            if seg and seg.strip("。！？!?；;，,：:.\n\r\t "):
                segments.append(seg)
                is_first = False
            continue
        clause_threshold = FIRST_CLAUSE_MIN_CHARS if is_first else NEXT_CLAUSE_MIN_CHARS
        if len(remaining) >= clause_threshold:
            boundaries = list(CLAUSE_END.finditer(remaining[:199]))
            if boundaries:
                chosen = (
                    next((b for b in boundaries if b.end() >= FIRST_CLAUSE_MIN_CHARS), None)
                    if is_first
                    else boundaries[-1]
                )
                if chosen is not None:
                    cut = chosen.end()
                    seg = remaining[:cut].strip()
                    remaining = remaining[cut:].lstrip()
                    if seg and seg.strip("。！？!?；;，,：:.\n\r\t "):
                        segments.append(seg)
                        is_first = False
                    continue
        if len(remaining) >= 199:
            seg = remaining[:199].strip()
            remaining = remaining[199:].lstrip()
            if seg:
                segments.append(seg)
                is_first = False
            continue
        break
    return segments, remaining


def split_welcome_segments(text: str) -> list[str]:
    """将欢迎语按自然标点切分为短句，配合 ExternalTextToSpeech 实现分句音字同步。"""
    cleaned = strip_markdown_for_speech(text)
    if not cleaned:
        return []
    segments: list[str] = []
    remaining = cleaned
    while remaining:
        cut = None
        for match in re.finditer(r"[。！？!?；;，,：:\n]", remaining[:199]):
            if match.group(0) in "。！？!?\n" or match.end() >= 10:
                cut = match.end()
                break
        if cut is None:
            seg = remaining[:199].strip()
            remaining = remaining[199:].lstrip()
        else:
            seg = remaining[:cut].strip()
            remaining = remaining[cut:].lstrip()
        if seg and seg.strip("。！？!?；;，,：:.\n\r\t "):
            segments.append(seg)
    return segments


def retrieval_query(
    history: list[dict],
    question: str,
    dialogue_state=None,
    *,
    owner_profile: dict | None = None,
) -> str:
    return rewrite_retrieval_query(
        question, history, dialogue_state, owner_profile=owner_profile
    )


class ChatService:
    def __init__(
        self,
        store: ConversationStore,
        retrieve,
        generate,
        rtc,
        timeout=45,
        router=None,
        business=None,
        title_generator=None,
        memory_summarizer=None,
        handoff_service=None,
        voice_policy_answer=None,
    ):
        self.store = store
        self.retrieve = retrieve
        self.voice_policy_answer = voice_policy_answer
        self._retrieve_accepts_channel = self._supports_named_param(retrieve, "channel")
        self.business = business
        self.generate = generate
        self.rtc = rtc
        self.timeout = timeout
        self.router = router or llm_router
        self.title_generator = title_generator
        self.memory_summarizer = memory_summarizer
        self.handoff_service = handoff_service
        if self.handoff_service is not None:
            self.handoff_service.bind_chat_service(self)
        self._generate_accepts_decision = self._supports_param(generate, "decision", 3)
        self._generate_accepts_memory = self._supports_param(generate, "memory_context", 4)
        self._generate_accepts_agent_status = self._supports_named_param(generate, "agent_status")
        self.tasks = {}
        self._aux_tasks: set[asyncio.Task] = set()
        self._welcomed_voices: set[str] = set()

    @staticmethod
    def _supports_param(fn, name: str, min_positional: int) -> bool:
        try:
            params = list(inspect.signature(fn).parameters.values())
        except (TypeError, ValueError):
            return False
        if any(p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) for p in params):
            return True
        if any(p.name == name for p in params):
            return True
        positional = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        return len(positional) >= min_positional

    @staticmethod
    def _supports_named_param(fn, name: str) -> bool:
        try:
            params = list(inspect.signature(fn).parameters.values())
        except (TypeError, ValueError):
            return False
        return any(p.name == name or p.kind == inspect.Parameter.VAR_KEYWORD for p in params)

    def _invoke_generate(self, history, context, decision, memory_context=None, agent_status=None):
        kwargs = {}
        if self._generate_accepts_agent_status and agent_status is not None:
            kwargs["agent_status"] = agent_status
        if self._generate_accepts_memory:
            return self.generate(history, context, decision, memory_context, **kwargs)
        if self._generate_accepts_decision:
            return self.generate(history, context, decision, **kwargs)
        return self.generate(history, context, **kwargs)

    def cancel(self, tid: str | None):
        if tid and (task := self.tasks.get(tid)):
            task.cancel()

    async def startup(self):
        if hasattr(self.store, "startup"):
            await self.store.startup()
        if self.handoff_service is not None:
            await self.handoff_service.startup()

    async def close(self):
        tasks = [*self.tasks.values(), *self._aux_tasks]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.handoff_service is not None:
            await self.handoff_service.close()
        if hasattr(self.rtc, "close"):
            await self.rtc.close()
        if hasattr(self.store, "close"):
            await self.store.close()

    async def delete_conversation(self, cid: str):
        cancelled_turn, active_voices = await self.store.delete_conversation(cid)
        self.cancel(cancelled_turn)
        for voice in active_voices:
            self._welcomed_voices.discard(voice.id)
            try:
                await self.rtc.stop(voice)
            except Exception as exc:
                log.warning("Stopping voice on conversation delete failed: %s", type(exc).__name__)

    async def trigger_welcome(self, cid: str, vid: str) -> str:
        """触发欢迎语播报（幂等）；当 RTC 已通过 StartVoiceChat.WelcomeMessage 原生下发时直接跳过，避免重复播报。"""
        bound, voice = await self.store.voice_find(vid)
        if bound != cid:
            raise StoreError(404, "voice_session_not_found")
        if vid in self._welcomed_voices:
            return "already_started"
        if voice.status != "active":
            raise StoreError(409, "voice_not_active")
        if not voice.welcome_text:
            self._welcomed_voices.add(vid)
            return "skipped"
        if getattr(self.rtc, "native_welcome", False):
            self._welcomed_voices.add(vid)
            return "already_started"

        snap = await self.store.snapshot(cid)
        if snap["active_turn_id"] is not None or (
            voice.welcome_after_turns is not None and len(snap["turns"]) > voice.welcome_after_turns
        ):
            self._welcomed_voices.add(vid)
            return "skipped"

        self._welcomed_voices.add(vid)

        async def run():
            try:
                _, latest_voice = await self.store.voice_find(vid)
                if latest_voice.status != "active":
                    return
                latest_snap = await self.store.snapshot(cid)
                if latest_snap["active_turn_id"] is not None:
                    return
                if hasattr(self.rtc, "trigger_llm"):
                    try:
                        await self.rtc.trigger_llm(latest_voice, WELCOME_LLM_SENTINEL)
                        return
                    except StoreError:
                        await asyncio.sleep(0.3)
                        _, retry_voice = await self.store.voice_find(vid)
                        if retry_voice.status != "active":
                            return
                        try:
                            await self.rtc.trigger_llm(retry_voice, WELCOME_LLM_SENTINEL)
                            return
                        except StoreError as exc:
                            log.warning("ExternalTextToLLM welcome failed, falling back to ExternalTextToSpeech: %s", exc.detail)
                cleaned = strip_markdown_for_speech(latest_voice.welcome_text)
                if cleaned:
                    await self.rtc.speak(latest_voice, cleaned)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Welcome playback failed: %s", type(exc).__name__)

        task = asyncio.create_task(run())
        self._aux_tasks.add(task)
        task.add_done_callback(self._aux_tasks.discard)
        return "started"

    def _schedule_auto_title(self, cid: str, question: str, answer: str):
        if self.title_generator is None:
            return

        async def run():
            try:
                async with asyncio.timeout(10.0):
                    raw = await self.title_generator(question, answer)
                cleaned = sanitize_llm_title(raw or "")
                if cleaned:
                    await self.store.update_conversation(
                        cid,
                        title=cleaned,
                        title_source="auto",
                        only_if_title_source_not="manual",
                    )
            except StoreError:
                pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Background auto-title failed: %s", type(exc).__name__)

        task = asyncio.create_task(run())
        self._aux_tasks.add(task)
        task.add_done_callback(self._aux_tasks.discard)

    async def _safe_upsert_session_memory(
        self, owner_id: str, store_id: str | None, path: str, content: str, cid: str
    ) -> None:
        if not store_id or not hasattr(self.store, "memory"):
            return
        try:
            await self.store.memory.create_memory(
                owner_id,
                store_id,
                path=path,
                content=content,
                actor_type="session_actor",
                session_id=cid,
                on_conflict="overwrite",
            )
            try:
                from shop_client import mirror_memory

                await mirror_memory(owner_id, path, content)
            except Exception as exc:
                log.warning("Shared memory mirror failed: %s", type(exc).__name__)
        except Exception as exc:
            log.warning("Upsert session memory %s failed: %s", path, type(exc).__name__)

    def _schedule_rolling_summary(
        self,
        cid: str,
        owner_id: str,
        store_id: str | None,
        prior_summary: str,
        evicted_turns: list[dict],
        target_upto: int,
    ):
        if self.memory_summarizer is None:
            return

        async def run():
            try:
                async with asyncio.timeout(10.0):
                    refined = (await self.memory_summarizer(prior_summary, evicted_turns) or "").strip()
                if refined:
                    await self.store.save_conversation_memory(
                        cid,
                        rolling_summary=refined,
                        summary_upto_turn_order=target_upto,
                        only_if_summary_upto_lte=target_upto,
                    )
                    await self._safe_upsert_session_memory(
                        owner_id,
                        store_id,
                        f"/sessions/{cid}/summary.md",
                        render_session_summary_markdown(cid, refined, target_upto),
                        cid,
                    )
            except StoreError:
                pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Background rolling summary failed: %s", type(exc).__name__)

        task = asyncio.create_task(run())
        self._aux_tasks.add(task)
        task.add_done_callback(self._aux_tasks.discard)

    async def _load_memory_bundle(
        self, cid: str, snapshot: dict
    ) -> tuple[str | None, str | None, dict, list[dict], list[tuple[str, str]], dict]:
        """读取当前会话挂载的记忆库、长期用户画像、跨会话咨询记录、自定义记忆条目与会话工作记忆。"""
        owner_id: str | None = None
        conv_mem: dict = {
            "memory_store_id": snapshot.get("memory_store_id"),
            "rolling_summary": snapshot.get("rolling_summary", ""),
            "summary_upto_turn_order": 0,
            "state": {},
        }
        if hasattr(self.store, "owner_of"):
            try:
                owner_id = await self.store.owner_of(cid)
            except StoreError:
                owner_id = None
        if hasattr(self.store, "get_conversation_memory"):
            try:
                conv_mem = await self.store.get_conversation_memory(cid)
            except StoreError:
                pass

        store_id = conv_mem.get("memory_store_id")
        owner_profile: dict = {}
        recent_episodes: list[dict] = []
        custom_memories: list[tuple[str, str]] = []

        if settings.CHAT_LONG_TERM_MEMORY and owner_id and hasattr(self.store, "memory"):
            try:
                store_exists = True
                if not store_id:
                    default_store = await self.store.memory.ensure_default_store(owner_id)
                    store_id = default_store["id"]
                    if hasattr(self.store, "save_conversation_memory"):
                        await self.store.save_conversation_memory(cid, memory_store_id=store_id)
                else:
                    try:
                        await self.store.memory.get_store(owner_id, store_id)
                    except StoreError:
                        store_exists = False

                if store_exists:
                    entries = await self.store.memory.read_all_with_content(owner_id, store_id)
                    for item in entries:
                        p = item["path"]
                        c = item.get("content", "")
                        if p == PROFILE_MEMORY_PATH:
                            owner_profile = merge_owner_profile(owner_profile, parse_profile_markdown(c))
                        elif p == CONTACT_MEMORY_PATH:
                            if "已提供联系方式" in c:
                                owner_profile["contact_provided"] = True
                                owner_profile["contact_declined"] = False
                            elif "明确拒绝留资" in c:
                                owner_profile["contact_declined"] = True
                        elif p == EPISODES_MEMORY_PATH:
                            continue
                        elif not p.startswith("/sessions/"):
                            custom_memories.append((p, c))

                    if hasattr(self.store, "recent_owner_episodes"):
                        recent_episodes = await self.store.recent_owner_episodes(
                            owner_id, exclude_cid=cid, limit=6
                        )
            except Exception as exc:
                log.warning("Loading mounted memory store failed: %s", type(exc).__name__)

        return owner_id, store_id, owner_profile, recent_episodes, custom_memories, conv_mem

    async def _update_memory_after_turn(
        self,
        cid: str,
        owner_id: str | None,
        store_id: str | None,
        question: str,
        answer_text: str,
        prior_profile: dict,
        dialogue_state,
        conv_mem: dict,
    ) -> None:
        """对话轮次完成后：确定性更新对话状态 + 持久化跨会话画像与咨询记录 + 触发滚动摘要。"""
        try:
            # 1. 更新本轮后的对话状态（记录本轮助手是否索要了联系方式）
            next_state = dialogue_state.to_persisted_dict()
            if assistant_asked_contact(answer_text):
                next_state["contact_ask_count"] = int(next_state.get("contact_ask_count") or 0) + 1

            if hasattr(self.store, "save_conversation_memory"):
                await self.store.save_conversation_memory(cid, state=next_state)

            # 2. 更新跨会话长期用户记忆（写入挂载的 Memory Store）
            if settings.CHAT_LONG_TERM_MEMORY and owner_id and store_id:
                updates = extract_profile_updates(question, answer_text)
                if updates:
                    merged_profile = merge_owner_profile(prior_profile, updates)
                    if merged_profile != prior_profile:
                        await self._safe_upsert_session_memory(
                            owner_id,
                            store_id,
                            PROFILE_MEMORY_PATH,
                            render_profile_markdown(merged_profile),
                            cid,
                        )
                        if (
                            "contact_provided" in updates
                            or "contact_declined" in updates
                        ):
                            await self._safe_upsert_session_memory(
                                owner_id,
                                store_id,
                                CONTACT_MEMORY_PATH,
                                render_contact_markdown(merged_profile),
                                cid,
                            )

                # 同步刷新跨会话事件记忆（/episodes/consultations.md），保障每轮有效咨询都可跨会话回溯
                if hasattr(self.store, "recent_owner_episodes"):
                    all_episodes = await self.store.recent_owner_episodes(
                        owner_id, exclude_cid=None, limit=8
                    )
                    if all_episodes:
                        await self._safe_upsert_session_memory(
                            owner_id,
                            store_id,
                            EPISODES_MEMORY_PATH,
                            render_episodes_markdown(all_episodes),
                            cid,
                        )

            # 3. 滚动摘要：超出滑动窗口的旧轮次立即生成确定性兜底摘要，再后台异步用 LLM 精炼
            if settings.CHAT_ROLLING_SUMMARY and hasattr(self.store, "completed_turns"):
                window_size = max(1, int(settings.CHAT_CONTEXT_WINDOW_TURNS))
                completed = await self.store.completed_turns(cid)
                if len(completed) > window_size:
                    latest_mem = await self.store.get_conversation_memory(cid)
                    current_summary = latest_mem.get("rolling_summary", "")
                    summary_upto = int(latest_mem.get("summary_upto_turn_order") or 0)
                    evicted_all = completed[:-window_size]
                    new_evicted = [
                        t for t in evicted_all if int(t.get("turn_order") or 0) > summary_upto
                    ]
                    if new_evicted:
                        target_upto = int(new_evicted[-1]["turn_order"])
                        fallback = build_fallback_summary(current_summary, new_evicted)
                        await self.store.save_conversation_memory(
                            cid,
                            rolling_summary=fallback,
                            summary_upto_turn_order=target_upto,
                        )
                        await self._safe_upsert_session_memory(
                            owner_id or "",
                            store_id,
                            f"/sessions/{cid}/summary.md",
                            render_session_summary_markdown(cid, fallback, target_upto),
                            cid,
                        )
                        if self.memory_summarizer is not None:
                            self._schedule_rolling_summary(
                                cid,
                                owner_id or "",
                                store_id,
                                current_summary,
                                new_evicted,
                                target_upto,
                            )
        except Exception as exc:
            log.warning("Post-turn memory update failed: %s", type(exc).__name__)

    def start_voice(self, cid: str, tid: str):
        queue = asyncio.Queue()

        async def run():
            async with aclosing(self.answer(cid, tid)) as chunks:
                async for chunk in chunks:
                    queue.put_nowait(chunk)

        task = self._track(tid, run())
        task.add_done_callback(lambda _: queue.put_nowait(None))
        return task, queue

    def submit_text(self, cid: str, accepted: Accepted):
        if not accepted.created:
            return
        self.cancel(accepted.cancelled_id)

        async def run():
            try:
                if accepted.stop_voice_id:
                    await self.interrupt(cid, accepted.stop_voice_id)
                async with aclosing(self.answer(cid, accepted.turn_id, accepted.speak_voice_id)) as chunks:
                    async for _ in chunks:
                        pass
            finally:
                await self.store.finish(cid, accepted.turn_id, "cancelled")

        self._track(accepted.turn_id, run())

    def _track(self, tid, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks[tid] = task

        def done(finished):
            self.tasks.pop(tid, None)
            if not finished.cancelled() and (error := finished.exception()):
                log.error("Background chat operation failed: %s", type(error).__name__)

        task.add_done_callback(done)
        return task

    async def interrupt(self, cid, vid):
        try:
            bound, voice = await self.store.voice_find(vid)
            if bound == cid and voice.status == "active":
                await self.rtc.interrupt(voice)
        except Exception as exc:
            log.warning("RTC interruption could not be confirmed: %s", type(exc).__name__)

    async def answer(self, cid: str, tid: str, speak_voice_id: str | None = None) -> AsyncIterator[str]:
        stage = "retrieval_failed"
        tts_queue: asyncio.Queue[str | None] | None = None
        tts_task: asyncio.Task[None] | None = None
        playback_error: str | None = None

        async def run_tts():
            nonlocal playback_error
            assert tts_queue is not None and speak_voice_id is not None
            try:
                while (part := await tts_queue.get()) is not None:
                    _, voice = await self.store.voice_find(speak_voice_id)
                    if voice.status != "active" or not await self.store.is_active(cid, tid):
                        break
                    await self.rtc.speak(voice, part)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Text reply playback failed: %s", type(exc).__name__)
                playback_error = "playback_failed"

        try:
            speech_buf = ""
            async with asyncio.timeout(self.timeout):
                snapshot = await self.store.snapshot(cid)
                if snapshot["active_turn_id"] != tid:
                    return
                turn = next(t for t in snapshot["turns"] if t["turn_id"] == tid)
                question = turn["user_text"]
                history = await self.store.history(cid)
                owner_id, store_id, owner_profile, recent_episodes, custom_memories, conv_mem = (
                    await self._load_memory_bundle(cid, snapshot)
                )
                voice_welcome_text = next(
                    (
                        v.get("welcome_text", "")
                        for v in reversed(snapshot.get("voice_sessions") or [])
                        if v.get("welcome_text") and v.get("welcome_after_turns") is not None
                    ),
                    "",
                )
                dialogue_state = analyze_dialogue_state(
                    history,
                    question,
                    persisted_state=conv_mem.get("state"),
                    owner_profile=owner_profile,
                    cooldown_turns=settings.CHAT_CONTACT_COOLDOWN_TURNS,
                )
                memory_context = MemoryContext(
                    rolling_summary=conv_mem.get("rolling_summary", ""),
                    owner_profile=owner_profile,
                    recent_episodes=recent_episodes,
                    custom_memories=custom_memories,
                    dialogue_state=dialogue_state,
                    voice_welcome_text=voice_welcome_text,
                )
                channel = "voice" if (turn.get("input_type") == "voice" or speak_voice_id) else "text"
                decision = self.router.route(
                    question,
                    history,
                    channel=channel,
                    dialogue_state=dialogue_state,
                    owner_profile=owner_profile,
                )
                log.info(
                    "[LLMRouter] channel=%s tier=%s skip_rag=%s model=%s thinking=%s effort=%s reason=%s forbid_contact=%s",
                    channel, decision.tier, decision.skip_rag, decision.model,
                    decision.thinking_type, decision.reasoning_effort, decision.reason,
                    dialogue_state.forbid_contact_ask,
                )
                if hasattr(self.store, "set_turn_route"):
                    await self.store.set_turn_route(
                        cid, tid, decision.tier, decision.thinking_type == "enabled"
                    )
                reply = None
                if self.business is not None and not is_explicit_handoff_request(question):
                    stage = "business_failed"
                    reply = await self.business.handle(
                        owner_id, cid, question, history,
                        is_active=lambda: self.store.is_active(cid, tid),
                    )
                context = ""
                if reply is None and channel == "voice" and self.voice_policy_answer is not None:
                    reply = await self.voice_policy_answer(question)
                if reply is None and not decision.skip_rag:
                    stage = "retrieval_failed"
                    started = perf_counter()
                    query = retrieval_query(history, question, dialogue_state, owner_profile=owner_profile)
                    retrieval = self.retrieve(query, channel=channel) if self._retrieve_accepts_channel else self.retrieve(query)
                    if channel == "voice":
                        try:
                            async with asyncio.timeout(float(os.getenv("CHAT_VOICE_RAG_TIMEOUT_SECONDS", "0.35"))):
                                context = await retrieval
                        except TimeoutError:
                            reply = "这条信息暂时查不到。您可以换个问法，或请人工客服核实。"
                    else:
                        context = await retrieval
                    log.info("Knowledge retrieval channel=%s ms=%.1f hit=%s",
                             channel, (perf_counter() - started) * 1000, bool(context))
                stage = "generation_failed"
                history.append({"role": "user", "content": question})
                live_agent_status: str | None = None
                if self.handoff_service is not None and reply is None:
                    try:
                        live_agent_status = await self.handoff_service.format_agent_status_for_llm()
                    except Exception:
                        live_agent_status = None
                if speak_voice_id:
                    tts_queue = asyncio.Queue()
                    tts_task = asyncio.create_task(run_tts())
                wrote_text = False
                tts_enqueued = 0
                answer_parts: list[str] = []
                stream = (
                    direct_answer(reply) if reply is not None else self._invoke_generate(
                        history,
                        context,
                        decision,
                        memory_context,
                        agent_status=live_agent_status,
                    )
                )
                async with aclosing(stream) as upstream:
                    async for text in upstream:
                        if not text:
                            continue
                        if not await self.store.append(cid, tid, text):
                            return
                        wrote_text = True
                        answer_parts.append(text)
                        if tts_queue is not None:
                            speech_buf += text
                            segments, speech_buf = pop_speech_segments(
                                speech_buf,
                                first_segment=(tts_enqueued == 0),
                            )
                            for segment in segments:
                                cleaned = strip_markdown_for_speech(segment)
                                if cleaned:
                                    for part in self.rtc.speech_parts(cleaned):
                                        tts_queue.put_nowait(part)
                                        tts_enqueued += 1
                        yield text
                if not wrote_text:
                    raise ValueError("empty model stream")
            if tts_queue is not None and tts_task is not None:
                cleaned_tail = strip_markdown_for_speech(speech_buf)
                if cleaned_tail:
                    for part in self.rtc.speech_parts(cleaned_tail):
                        tts_queue.put_nowait(part)
                tts_queue.put_nowait(None)
                await tts_task
            full_answer = "".join(answer_parts)
            suggested_action = await self._build_suggested_action(question, full_answer)
            finished = await self.store.finish(
                cid, tid, "completed", playback_error, suggested_action=suggested_action
            )
            if finished:
                await self._update_memory_after_turn(
                    cid,
                    owner_id,
                    store_id,
                    question,
                    full_answer,
                    owner_profile,
                    dialogue_state,
                    conv_mem,
                )
                if (
                    self.title_generator is not None
                    and turn.get("turn_order") == 1
                    and snapshot.get("title_source") != "manual"
                ):
                    self._schedule_auto_title(cid, question, full_answer)
        except TimeoutError:
            await self.store.finish(cid, tid, "failed", "upstream_timeout")
        except Exception as exc:
            log.warning("Chat upstream error: %s %s", stage, type(exc).__name__)
            await self.store.finish(cid, tid, "failed", stage)
        finally:
            try:
                if tts_task is not None and not tts_task.done():
                    tts_task.cancel()
                    await asyncio.gather(tts_task, return_exceptions=True)
            finally:
                await self.store.finish(cid, tid, "cancelled")

    async def _build_suggested_action(self, question: str, answer_text: str) -> dict | None:
        if self.handoff_service is None:
            return None
        needs_advisor = bool(
            ASSISTANT_DEFERRED_RE.search(answer_text or "")
            or ASSISTANT_CONTACT_ASK_RE.search(answer_text or "")
            or _ADVISOR_MENTION_RE.search(answer_text or "")
            or is_explicit_handoff_request(question or "")
            or _AFTERSALE_ESCALATE_RE.search(question or "")
        )
        if not needs_advisor:
            return None
        try:
            presence = await self.handoff_service.get_effective_presence()
        except Exception:
            return None
        name = presence["display_name"]
        st = presence["status"]
        if st == "online":
            label = f"立即连线{name}"
            subtitle = f"{name}当前在线 · 实时查库存报价与专属配单"
        elif st == "busy":
            label = f"排队连线{name}"
            subtitle = f"{name}正在服务其他顾客 · 点击进入优先排队"
        else:
            label = f"离线留言给{name}"
            subtitle = f"{name}暂未在线（{presence['work_hours']}）· 点击通知顾问上线后优先跟进"
        return {
            "type": "transfer_human",
            "label": label,
            "subtitle": subtitle,
            "agent_status": st,
            "reason": "需人工顾问核实具体型号/实时库存价格或售后跟进",
        }
