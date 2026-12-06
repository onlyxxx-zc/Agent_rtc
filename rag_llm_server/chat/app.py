from contextlib import aclosing, asynccontextmanager
import asyncio
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from config import settings
from services.wechat_notifier import MockWeChatNotifier, create_wechat_notifier

from .agent_router import make_agent_router
from .business import BusinessService
from .handoff_service import HandoffService
from .repository import InMemoryConversationStore, StoreError
from .router import make_router
from .rtc_adapter import RTCAdapter
from .service import ChatService
from .store_factory import create_conversation_store


async def demo_retrieve(query):
    return "模拟知识库，用于验证会话连续性和流式响应。"


async def demo_generate(history, context):
    questions = [m["content"] for m in history[:-1] if m["role"] == "user"]
    parts = [f"收到：{history[-1]['content']}。"]
    if questions:
        parts.append("此前的问题：" + "；".join(questions) + "。")
    parts.append("这是接口演练回复。")
    for part in parts:
        await asyncio.sleep(0.3)
        yield part


async def live_retrieve(query, *, channel="text"):
    from services.rag_service import rag_service
    return await rag_service.retrieve(query, strict=True, channel=channel)


async def live_voice_policy_answer(question: str):
    from services.rag_service import rag_service
    return await rag_service.voice_policy_answer(question)

async def live_generate(history, context, decision=None, memory_context=None, *, agent_status=None):
    from services.llm_service import llm_service
    async with aclosing(
        llm_service.text_stream(
            history,
            context,
            decision=decision,
            agent_status=agent_status,
            memory_context=memory_context,
        )
    ) as upstream:
        async for text in upstream:
            yield text


async def live_draft_reply(**kwargs) -> str:
    from services.llm_service import llm_service
    return await llm_service.draft_agent_reply(**kwargs)


async def live_summarize_title(question: str, answer: str) -> str:
    from services.llm_service import llm_service
    return await llm_service.summarize_title(question, answer)


async def live_summarize_memory(existing_summary: str, evicted_turns: list[dict]) -> str:
    from services.llm_service import llm_service
    return await llm_service.summarize_memory(existing_summary, evicted_turns)


def mount_chat(
    app: FastAPI,
    *,
    demo=None,
    store=None,
    retrieve=None,
    voice_policy_answer=None,
    generate=None,
    rtc=None,
    router=None,
    business=None,
    title_generator=None,
    memory_summarizer=None,
    notifier=None,
    draft_generator=None,
    enable_handoff_watchdog=None,
    store_backend=None,
    db_path=None,
):
    if demo is None:
        demo = os.getenv("CHAT_DEMO_MODE") == "1"

    if store is None:
        if demo and store_backend is None and db_path is None:
            store = InMemoryConversationStore()
        else:
            store = create_conversation_store(backend=store_backend, db_path=db_path)

    resolved_title_generator = title_generator
    if resolved_title_generator is None and not demo and settings.CHAT_AUTO_TITLE:
        resolved_title_generator = live_summarize_title

    resolved_memory_summarizer = memory_summarizer
    if resolved_memory_summarizer is None and not demo and settings.CHAT_ROLLING_SUMMARY:
        resolved_memory_summarizer = live_summarize_memory

    resolved_retrieve = retrieve or (demo_retrieve if demo else live_retrieve)
    resolved_notifier = notifier or (MockWeChatNotifier() if demo else create_wechat_notifier())
    resolved_draft_generator = draft_generator if draft_generator is not None else (None if demo else live_draft_reply)
    resolved_watchdog = (not demo) if enable_handoff_watchdog is None else bool(enable_handoff_watchdog)

    handoff_service = HandoffService(
        store,
        resolved_notifier,
        draft_generator=resolved_draft_generator,
        retrieve=resolved_retrieve,
        enable_watchdog=resolved_watchdog,
    )

    service = ChatService(
        store,
        resolved_retrieve,
        generate or (demo_generate if demo else live_generate),
        rtc or RTCAdapter(demo),
        router=router,
        business=business or BusinessService(),
        title_generator=resolved_title_generator,
        memory_summarizer=resolved_memory_summarizer,
        handoff_service=handoff_service,
        voice_policy_answer=voice_policy_answer or (live_voice_policy_answer if not demo and retrieve is None else None),
    )
    for api_router in make_router(service, demo):
        app.include_router(api_router)
    app.include_router(make_agent_router(handoff_service))

    @app.exception_handler(StoreError)
    async def handle_store_error(request: Request, exc: StoreError):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    return service


def create_chat_app(**options):
    @asynccontextmanager
    async def lifespan(app):
        await service.startup()
        yield
        await service.close()

    app = FastAPI(
        title="智能客服统一会话 API", lifespan=lifespan,
        description=("创建会话后，将 conversation_token 填入 Swagger 的 Authorize。"
                     "支持携带同一个 token 管理多个历史会话（列表、重命名、置顶、删除）。"
                     "发送文字时选择 wait=true，在 Response body 查看 assistant_text。"),
    )
    service = mount_chat(app, **options)
    return app
