import asyncio
import base64
import logging

from anyio import CancelScope
import json
import secrets
import time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from config import settings
from services.llm_router import is_explicit_handoff_request
from .repository import StoreError
from .service import is_welcome_sentinel

logger = logging.getLogger(__name__)
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class VoiceStream(StreamingResponse):
    def __init__(self, stream, cleanup):
        super().__init__(stream, media_type="text/event-stream", headers=SSE_HEADERS)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # The transport may disconnect while sending a chunk, outside the iterator.
            with CancelScope(shield=True):
                await self.cleanup()


class CreateConversationBody(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)] | None = None
    memory_store_id: str | None = Field(default=None, description="可选：挂载的记忆库 ID（memstore-...）")


class CreateMemoryStoreBody(BaseModel):
    name: str = Field(description="记忆库名称（1-64字符）")
    description: str = Field(default="", description="记忆库描述（UTF-8 <= 2048 字节）")
    metadata: dict[str, str] | None = Field(default=None, description="自定义元数据（<=64键，UTF-8 <= 8192 字节）")


class UpdateMemoryStoreBody(BaseModel):
    name: str | None = None
    description: str | None = None
    metadata: dict[str, str] | None = None


class CreateMemoryBody(BaseModel):
    path: str = Field(description="记忆文件路径，以 '/' 开头并以 '.md' 或 '.txt' 结尾")
    content: str = Field(description="UTF-8 文本正文（<= 100 KiB）")


class BatchCreateMemoriesBody(BaseModel):
    items: list[CreateMemoryBody] = Field(min_length=1, max_length=100)
    on_conflict: str = Field(default="overwrite", description="冲突策略：overwrite 或 fail")


class UpdateMemoryBody(BaseModel):
    path: str | None = None
    content: str | None = None


class UpdateConversationBody(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)] | None = None
    pinned: bool | None = None

    @model_validator(mode="after")
    def at_least_one_field(self):
        if self.title is None and self.pinned is None:
            raise ValueError("Specify at least one of title or pinned")
        return self


class TextImageAttachment(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    name: str = Field(default="image.png", max_length=180)
    mime_type: str = Field(default="image/png", max_length=60)
    size: int = Field(default=0, ge=0, le=12 * 1024 * 1024)
    data_url: str = Field(min_length=10, max_length=16 * 1024 * 1024)


class HandoffRequestBody(BaseModel):
    trigger: str = Field(default="user_button", max_length=32)
    reason: str = Field(default="", max_length=200)
    contact: str = Field(default="", max_length=120)


class TextTurn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "client_message_id": "d9341d90-019e-4d57-b042-08f23ce9f668",
        "content": "暴龙数码 3C 类目支持免息分期和全国联保吗？"
    }]})
    client_message_id: UUID
    content: Text | None = None
    images: list[TextImageAttachment] | None = Field(default=None, max_length=4)
    replace_turn_id: str | None = None
    pending_voice_id: str | None = None

    @model_validator(mode="after")
    def valid_input(self):
        has_content_or_img = (self.content is not None) or bool(self.images)
        if has_content_or_img == (self.pending_voice_id is not None):
            raise ValueError("Specify content or pending_voice_id")
        return self


class VoiceMessage(BaseModel):
    role: str
    content: str | list[dict] | None = None


class VoiceInput(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "messages": [{"role": "user", "content": "那发货一般几天能到？"}]
    }]})
    messages: list[VoiceMessage] = Field(min_length=1, max_length=100)
    voice_request_id: str | None = Field(default=None, max_length=128)


class VoiceStage(BaseModel):
    Code: int


class VoiceState(BaseModel):
    TaskId: str
    RoundID: int = Field(ge=0)
    EventTime: int = Field(ge=0)
    Stage: VoiceStage


class StateEnvelope(BaseModel):
    signature: str
    message: str = Field(max_length=16_000)


def frame(event, data, seq=None):
    prefix = f"id: {seq}\n" if seq is not None else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def rtc_frame(tid, part=None, finish=None, *, start=False, created=None):
    delta = {"role": "assistant"} if start else ({"content": part} if part else {})
    data = {"id": tid, "object": "chat.completion.chunk", "created": created if created is not None else int(time.time()),
            "model": "unified-chat", "choices": [{"index": 0, "delta": delta,
                                                  "finish_reason": finish}]}
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def make_router(service, demo):
    public = APIRouter(prefix="/api/chat/conversations", tags=["统一会话"])
    chat_meta = APIRouter(prefix="/api/chat", tags=["统一会话"])
    memory_api = APIRouter(prefix="/api/chat/memory-stores", tags=["记忆库 Memory Store"])
    internal = APIRouter(prefix="/internal/rtc", tags=["RTC 回调"])
    store, rtc = service.store, service.rtc
    handoff = getattr(service, "handoff_service", None)
    bearer = HTTPBearer(auto_error=False, scheme_name="ConversationToken",
                        description="创建会话返回的 conversation_token / 客户端 owner_token")

    @chat_meta.get("/agent/status", summary="查询人工顾问坐席实时在线状态")
    async def public_agent_status():
        if handoff is None:
            return {
                "status": "offline",
                "display_name": settings.AGENT_DISPLAY_NAME,
                "pending_count": 0,
                "work_hours": f"{settings.AGENT_DEFAULT_WORK_HOURS_START}-{settings.AGENT_DEFAULT_WORK_HOURS_END}",
            }
        info = await handoff.get_effective_presence()
        return {
            "status": info["status"],
            "display_name": info["display_name"],
            "pending_count": info["pending_count"],
            "work_hours": info["work_hours"],
        }

    async def require_owner(token: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
        if token is None or not token.credentials.isascii():
            raise HTTPException(401, "需要会话 token", headers={"WWW-Authenticate": "Bearer"})
        owner_id, _ = await store.resolve_owner(token.credentials, create_if_missing=False)
        return owner_id

    async def owner(cid: str, owner_id: Annotated[str, Depends(require_owner)]) -> str:
        await store.authorize(cid, owner_id)
        return owner_id

    def check_secret(supplied, vid, purpose):
        if not supplied or not supplied.isascii() or not secrets.compare_digest(supplied, rtc.credential(vid, purpose)):
            raise HTTPException(401, "无效 RTC 回调凭证")

    async def voice_for(cid, vid):
        bound, voice = await store.voice_find(vid)
        if bound != cid:
            raise StoreError(404, "voice_session_not_found")
        return voice

    @public.post("", status_code=201, summary="创建会话（可复用既有 token 归属同一用户）")
    async def create(
        body: CreateConversationBody | None = None,
        token: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
    ):
        if token is not None:
            if not token.credentials.isascii():
                raise HTTPException(401, "需要会话 token", headers={"WWW-Authenticate": "Bearer"})
            owner_id, issued_token = await store.resolve_owner(token.credentials, create_if_missing=False)
        else:
            owner_id, issued_token = await store.resolve_owner(None, create_if_missing=True)
        cid = await store.create(
            owner_id,
            title=body.title if body else None,
            memory_store_id=body.memory_store_id if body else None,
        )
        snap = await store.snapshot(cid)
        return {
            "conversation_id": cid,
            "conversation_token": issued_token,
            "title": snap["title"],
            "title_source": snap["title_source"],
            "pinned": snap["pinned"],
            "memory_store_id": snap.get("memory_store_id"),
            "created_at": snap["created_at"],
            "updated_at": snap["updated_at"],
        }

    @public.get("", summary="获取当前用户的历史会话列表（支持分页与关键词搜索）")
    async def list_conversations(
        owner_id: Annotated[str, Depends(require_owner)],
        q: Annotated[str, Query(max_length=120, description="按标题或历史消息模糊搜索")] = "",
        limit: Annotated[int, Query(ge=1, le=100, description="单页数量（1~100）")] = 30,
        cursor: Annotated[str | None, Query(description="下一页游标 next_cursor")] = None,
    ):
        return await store.list_conversations(owner_id, q=q, limit=limit, cursor=cursor)

    @public.get("/{cid}", dependencies=[Depends(owner)], summary="读取消息、通话状态和事件游标")
    async def snapshot(cid: str):
        snap = await store.snapshot(cid)
        if handoff is not None:
            active_ticket = await store.handoff.get_active_ticket_for_conv(cid)
            presence = await handoff.get_effective_presence()
            snap["active_ticket"] = active_ticket
            snap["agent_display_name"] = presence["display_name"]
            snap["agent_status"] = presence["status"]
        return snap

    @public.post("/{cid}/handoff", status_code=201, summary="顾客发起转人工（呼叫人工顾问 / 离线留言）")
    async def request_handoff(
        cid: str,
        owner_id: Annotated[str, Depends(owner)],
        body: HandoffRequestBody | None = None,
    ):
        if handoff is None:
            raise HTTPException(503, "人工转接服务未启用")
        req = body or HandoffRequestBody()
        return await handoff.request_handoff(
            cid,
            owner_id,
            trigger=req.trigger,
            reason=req.reason,
            contact=req.contact,
        )

    @public.delete("/{cid}/handoff", summary="顾客取消转人工等待或结束人工切回智能助手")
    async def cancel_handoff(cid: str, _owner_id: Annotated[str, Depends(owner)]):
        if handoff is None:
            raise HTTPException(503, "人工转接服务未启用")
        return await handoff.cancel_or_close_by_customer(cid)

    @public.patch("/{cid}", dependencies=[Depends(owner)], summary="更新会话标题或置顶状态")
    async def update_conversation(cid: str, body: UpdateConversationBody):
        return await store.update_conversation(
            cid,
            title=body.title,
            title_source="manual" if body.title is not None else None,
            pinned=body.pinned,
        )

    @public.delete("/{cid}", status_code=204, dependencies=[Depends(owner)], summary="删除历史会话（软删除并清理活动任务）")
    async def delete_conversation(cid: str):
        await service.delete_conversation(cid)
        return Response(status_code=204)

    @public.post(
        "/{cid}/turns", status_code=202,
        summary="发送文字（Swagger 选 wait=true 直接看回复）",
        description="每条新问题请使用新的 client_message_id。wait=true 时，"
                    "答案见 Response body 的 assistant_text；失败时查看 status 和 error。",
        responses={200: {"description": "该轮已结束，包含回复或失败原因。"}},
    )
    async def text(
        cid: str,
        body: TextTurn,
        response: Response,
        owner_id: Annotated[str, Depends(owner)],
        wait: Annotated[bool, Query(description="true：等待本轮结束并返回完整回复；"
                                              "false：立即返回轮次 ID，通过 SSE 读取回复。")] = False,
    ):
        images_payload = [img.model_dump() for img in body.images] if body.images else None
        text_content = body.content or (
            "请帮我看看这张图片" if images_payload and len(images_payload) == 1
            else (f"请帮我看看这 {len(images_payload)} 张图片" if images_payload else "")
        )

        # 人工等待 / 人工服务中：直接落库并同步坐席工作台，绝不触发 AI 抢答，支持顾客自由连发
        if handoff is not None and body.pending_voice_id is None:
            current_snap = await store.snapshot(cid)
            if current_snap.get("service_mode") in {"handoff_pending", "human_active"}:
                response.status_code = 200
                return await handoff.handle_customer_message_in_handoff(
                    cid,
                    owner_id,
                    text_content,
                    key=str(body.client_message_id),
                    images=images_payload,
                )
            # AI 模式下顾客明确输入「转人工 / 找人工顾问」且坐席在线/忙碌时，自动切换等待人工并推送微信
            if (
                not body.replace_turn_id
                and is_explicit_handoff_request(text_content)
            ):
                presence = await handoff.get_effective_presence()
                if presence["status"] in {"online", "busy"}:
                    msg_res = await handoff.handle_customer_message_in_handoff(
                        cid,
                        owner_id,
                        text_content,
                        key=str(body.client_message_id),
                        images=images_payload,
                    )
                    handoff_res = await handoff.request_handoff(
                        cid,
                        owner_id,
                        trigger="user_intent",
                        reason=text_content,
                    )
                    response.status_code = 200
                    return {
                        **msg_res,
                        "service_mode": handoff_res["service_mode"],
                        "ticket_id": handoff_res["ticket"]["ticket_id"],
                        "handoff_triggered": True,
                    }

        accepted = await store.accept(
            cid,
            text_content,
            "text",
            str(body.client_message_id),
            replace_id=body.replace_turn_id,
            pending_id=body.pending_voice_id,
            attachments=images_payload,
        )
        service.submit_text(cid, accepted)
        result = {"turn_id": accepted.turn_id, "duplicate": not accepted.created}
        if wait:
            turn = await store.wait_for_turn(cid, accepted.turn_id, timeout=55)
            if turn["status"] != "generating":
                response.status_code = 200
            result.update(status=turn["status"], assistant_text=turn["assistant_text"],
                          error=turn.get("error"))
        return result

    @public.get("/{cid}/events", dependencies=[Depends(owner)], response_class=StreamingResponse,
                responses={200: {"content": {"text/event-stream": {}}}},
                summary="读取 SSE，Swagger 测试时将 once 设为 true")
    async def events(cid: str, after: int = 0, once: bool = False,
                     last_event_id: Annotated[str | None, Header()] = None):
        try:
            cursor = int(last_event_id) if last_event_id is not None else after
        except ValueError:
            raise HTTPException(422, "Last-Event-ID 应为事件序号") from None
        if cursor < 0:
            raise HTTPException(422, "游标不能小于 0")
        initial = await store.events(cid, cursor)

        async def stream():
            nonlocal cursor
            batch = initial
            while True:
                for item in batch:
                    cursor = item["event_seq"]
                    yield frame(item["event"], item, cursor)
                if once:
                    return
                try:
                    batch = await store.events(cid, cursor, wait=10)
                except StoreError as exc:
                    yield frame(exc.detail["code"], exc.detail)
                    return
                if not batch:
                    yield ": keep-alive\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    @public.post("/{cid}/voice-sessions", status_code=201, dependencies=[Depends(owner)],
                 summary="准备当前聊天的语音会话")
    async def create_voice(cid: str):
        voice = await store.voice_create(cid)
        try:
            info = rtc.join_info(voice)
        except StoreError:
            await store.voice_transition(cid, voice.id, ("ready",), "closed")
            raise
        return {
            "voice_session_id": voice.id,
            "task_id": voice.task_id,
            "welcome_text": voice.welcome_text,
            "tts_speech_rate": settings.TTS_SPEECH_RATE,
            **info,
        }

    @public.post("/{cid}/voice-sessions/{vid}/start", dependencies=[Depends(owner)],
                 summary="启动语音会话，真实模式下应先完成进房")
    async def start_voice(cid: str, vid: str):
        if (await voice_for(cid, vid)).status == "active":
            return {"status": "active"}
        voice = await store.voice_transition(cid, vid, ("ready",), "starting")
        try:
            await rtc.start(voice)
        except StoreError:
            await store.voice_transition(cid, vid, ("starting",), "ready")
            raise
        await store.voice_transition(cid, vid, ("starting",), "active")
        return {"status": "active"}

    @public.post("/{cid}/voice-sessions/{vid}/welcome", dependencies=[Depends(owner)],
                 summary="在远端音频通道就绪后分句触发欢迎语播报（幂等）")
    async def trigger_welcome(cid: str, vid: str):
        status = await service.trigger_welcome(cid, vid)
        return {"status": status}

    @public.post("/{cid}/voice-sessions/{vid}/stop", dependencies=[Depends(owner)],
                 summary="结束语音会话并保留聊天记录")
    async def stop_voice(cid: str, vid: str):
        voice, cancelled = await store.voice_begin_stop(cid, vid)
        service.cancel(cancelled)
        if voice.status == "closed":
            return {"status": "closed"}
        try:
            await rtc.stop(voice)
        except StoreError:
            await store.voice_transition(cid, vid, ("closing",), "stop_failed")
            raise
        await store.voice_transition(cid, vid, ("closing",), "closed")
        return {"status": "closed"}

    async def handle_callback(cid, vid, body, request_key=None):
        final = body.messages[-1]
        if final.role != "user":
            raise HTTPException(422, "最后一条消息应为用户转写")
        content = final.content
        if isinstance(content, list):
            content = " ".join(item["text"] for item in content
                               if item.get("type") == "text" and isinstance(item.get("text"), str))
        if not content or not content.strip() or len(content.strip()) > 4000:
            raise HTTPException(422, "用户转写必须包含 1 到 4000 个字符")
        if is_welcome_sentinel(content):
            voice = await voice_for(cid, vid)
            welcome_text = (voice.welcome_text or "").strip()

            async def welcome_stream():
                wid = f"welcome-{vid}"
                created = int(time.time())
                yield rtc_frame(wid, start=True, created=created)
                if welcome_text:
                    yield rtc_frame(wid, welcome_text, created=created)
                yield rtc_frame(wid, finish="stop", created=created)
                yield "data: [DONE]\n\n"

            return StreamingResponse(welcome_stream(), media_type="text/event-stream", headers=SSE_HEADERS)

        if handoff is not None:
            snap_voice = await store.snapshot(cid)
            if snap_voice.get("service_mode") == "human_active":
                async def human_active_stream():
                    hid = f"human-active-{vid}"
                    created = int(time.time())
                    yield rtc_frame(hid, start=True, created=created)
                    yield rtc_frame(hid, "人工顾问已在文字窗口为您服务，请查看聊天窗口回复。", created=created)
                    yield rtc_frame(hid, finish="stop", created=created)
                    yield "data: [DONE]\n\n"

                return StreamingResponse(human_active_stream(), media_type="text/event-stream", headers=SSE_HEADERS)
            if snap_voice.get("service_mode") == "ai" and is_explicit_handoff_request(content.strip()):
                owner_id_voice = await store.owner_of(cid)
                await handoff.request_handoff(
                    cid,
                    owner_id_voice,
                    trigger="user_intent",
                    reason=f"语音通话转人工：{content.strip()[:80]}",
                )

        accepted = await store.accept(cid, content.strip(), "voice", request_key, voice_id=vid)

        tid = accepted.turn_id if accepted and accepted.created else None
        task, queue = service.start_voice(cid, tid) if tid else (None, None)

        async def stream():
            started_at = time.monotonic()
            first_chunk_ms: float | None = None
            chunk_count = 0
            char_count = 0
            final_status: str | None = None
            try:
                if queue is not None:
                    created = int(time.time())
                    yield rtc_frame(tid, start=True, created=created)
                    while (chunk := await queue.get()) is not None:
                        if await store.turn_status(cid, tid) in {"cancelled", "failed", None}:
                            break
                        if chunk:
                            if first_chunk_ms is None:
                                first_chunk_ms = (time.monotonic() - started_at) * 1000
                            chunk_count += 1
                            char_count += len(chunk)
                        yield rtc_frame(tid, chunk, created=created)
                    final_status = await store.turn_status(cid, tid)
                    if final_status == "completed":
                        yield rtc_frame(tid, finish="stop", created=created)
                yield "data: [DONE]\n\n"
            finally:
                if tid:
                    total_ms = (time.monotonic() - started_at) * 1000
                    logger.info(
                        "[RTC LLM Stream] voice_id=%s turn_id=%s chunks=%d chars=%d ttft_ms=%s total_ms=%.0f status=%s",
                        vid,
                        tid,
                        chunk_count,
                        char_count,
                        f"{first_chunk_ms:.0f}" if first_chunk_ms is not None else "-",
                        total_ms,
                        final_status or "unknown",
                    )

        async def cleanup():
            if task is not None:
                await store.finish(cid, tid, "cancelled")
                if not task.done() and not task.cancelling():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        return VoiceStream(stream(), cleanup)

    @internal.post("/llm/{vid}", response_class=StreamingResponse)
    async def llm(vid: str, body: VoiceInput,
                  credential: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        check_secret(credential.credentials if credential else None, vid, "llm")
        cid, _ = await store.voice_find(vid)
        return await handle_callback(cid, vid, body)

    async def apply_voice_state(cid, vid, state):
        # Volcengine AGENT_BRIEF enum: 0 = UNKNOWN (emitted when bot joins room before first utterance);
        # only 1..5 are real playback states.
        names = {1: "listening", 2: "thinking", 3: "speaking",
                 4: "interrupted", 5: "finished"}
        if state.Stage.Code not in names:
            return {"status": "ignored"}
        await store.voice_state(cid, vid, state.TaskId, state.RoundID, state.EventTime,
                                names[state.Stage.Code])
        return {"status": "received"}

    @internal.post("/state/{vid}")
    async def rtc_state(vid: str, request: Request):
        try:
            envelope = StateEnvelope.model_validate_json(await request.body())
        except ValueError:
            raise HTTPException(422, "无效 RTC 状态信封") from None
        check_secret(envelope.signature, vid, "state")
        try:
            raw = base64.b64decode(envelope.message, validate=True)
            if len(raw) < 8 or int.from_bytes(raw[4:8], "big") != len(raw) - 8:
                raise ValueError("invalid TLV")
            header = raw[:4]
            if header == b"subv":
                # ServerMessageURLForRTS also receives server-side subtitle pushes;
                # client-side RTC DataChannel handles subtitles directly.
                return {"status": "ignored"}
            if header != b"conv":
                raise ValueError("invalid TLV")
            state = VoiceState.model_validate_json(raw[8:])
        except ValueError:
            raise HTTPException(422, "无效 RTC 状态消息") from None
        cid, _ = await store.voice_find(vid)
        return await apply_voice_state(cid, vid, state)

    if demo:
        @public.post("/{cid}/voice-sessions/{vid}/simulate", dependencies=[Depends(owner)],
                     response_class=StreamingResponse,
                     summary="演练：提交 ASR 最终转写")
        async def simulate(cid: str, vid: str, body: VoiceInput):
            await voice_for(cid, vid)
            return await handle_callback(cid, vid, body, body.voice_request_id)

        @public.post("/{cid}/voice-sessions/{vid}/simulate-state", dependencies=[Depends(owner)],
                     summary="演练：提交 RTC 播报状态")
        async def simulate_state(cid: str, vid: str, state: VoiceState):
            await voice_for(cid, vid)
            return await apply_voice_state(cid, vid, state)

    # --- 记忆库 Memory Store CRUD（字段与参数对齐火山方舟 Memory Store API） ---
    @memory_api.post("", status_code=200, summary="创建记忆库（对齐 Ark POST /memory_stores）")
    async def create_memory_store(
        body: CreateMemoryStoreBody,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.create_store(
            owner_id,
            name=body.name,
            description=body.description,
            metadata=body.metadata,
        )

    @memory_api.get("", summary="查询记忆库列表（对齐 Ark GET /memory_stores）")
    async def list_memory_stores(
        owner_id: Annotated[str, Depends(require_owner)],
        created_by: Annotated[list[str] | None, Query(description="按创建者 user_id 筛选")] = None,
        exclude_dreaming: Annotated[bool, Query(description="是否排除未完成 Dream 输出库")] = False,
        limit: Annotated[int, Query(description="每页数量 [1, 100]")] = 20,
        name: Annotated[str | None, Query(description="按记忆库名称子串筛选")] = None,
        page: Annotated[str | None, Query(description="下一页标识 next_page")] = None,
    ):
        return await store.memory.list_stores(
            owner_id,
            name=name,
            created_by=created_by,
            exclude_dreaming=exclude_dreaming,
            limit=limit,
            page=page,
        )

    @memory_api.get("/{memory_store_id}", summary="查询记忆库详情（对齐 Ark GET /memory_stores/{id}）")
    async def get_memory_store(
        memory_store_id: str,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.get_store(owner_id, memory_store_id)

    @memory_api.post("/{memory_store_id}", summary="更新记忆库（对齐 Ark POST /memory_stores/{id}）")
    async def update_memory_store(
        memory_store_id: str,
        body: UpdateMemoryStoreBody,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.update_store(
            owner_id,
            memory_store_id,
            name=body.name,
            description=body.description,
            metadata=body.metadata,
            metadata_provided=("metadata" in body.model_fields_set),
        )

    @memory_api.delete("/{memory_store_id}", summary="删除记忆库及其全部记忆条目")
    async def delete_memory_store(
        memory_store_id: str,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.delete_store(owner_id, memory_store_id)

    @memory_api.post(
        "/{memory_store_id}/memories",
        summary="创建记忆条目（响应不含 content，对齐 Ark POST /memories）",
    )
    async def create_memory(
        memory_store_id: str,
        body: CreateMemoryBody,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.create_memory(
            owner_id,
            memory_store_id,
            path=body.path,
            content=body.content,
            actor_type="user_actor",
            on_conflict="fail",
        )

    @memory_api.post(
        "/{memory_store_id}/memories/batch_create",
        summary="批量创建记忆条目（对齐 Ark POST /memories/batch_create）",
    )
    async def batch_create_memories(
        memory_store_id: str,
        body: BatchCreateMemoriesBody,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.batch_create_memories(
            owner_id,
            memory_store_id,
            items=[{"path": item.path, "content": item.content} for item in body.items],
            on_conflict=body.on_conflict,
            actor_type="user_actor",
        )

    @memory_api.get(
        "/{memory_store_id}/memories",
        summary="查询记忆列表（支持 path_prefix / depth 折叠 / order_by / page）",
    )
    async def list_memories(
        memory_store_id: str,
        owner_id: Annotated[str, Depends(require_owner)],
        path_prefix: Annotated[str | None, Query(description="按目录前缀筛选，须以 '/' 开头")] = None,
        depth: Annotated[int | None, Query(description="折叠层数（>= 1）")] = None,
        order_by: Annotated[str, Query(description="排序字段：path | updated_at | created_at")] = "path",
        limit: Annotated[int, Query(description="每页数量 [1, 2000]")] = 100,
        page: Annotated[str | None, Query(description="下一页标识 next_page")] = None,
    ):
        return await store.memory.list_memories(
            owner_id,
            memory_store_id,
            path_prefix=path_prefix,
            depth=depth,
            order_by=order_by,
            limit=limit,
            page=page,
        )

    @memory_api.get(
        "/{memory_store_id}/memories/{memory_id}",
        summary="查询单条记忆详情（含 content 正文）",
    )
    async def get_memory(
        memory_store_id: str,
        memory_id: str,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.get_memory(owner_id, memory_store_id, memory_id)

    @memory_api.post(
        "/{memory_store_id}/memories/{memory_id}",
        summary="更新记忆正文或路径（改路径返回新 memory_id）",
    )
    async def update_memory(
        memory_store_id: str,
        memory_id: str,
        body: UpdateMemoryBody,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.update_memory(
            owner_id,
            memory_store_id,
            memory_id,
            path=body.path,
            content=body.content,
        )

    @memory_api.delete(
        "/{memory_store_id}/memories/{memory_id}",
        summary="删除单条记忆条目",
    )
    async def delete_memory(
        memory_store_id: str,
        memory_id: str,
        owner_id: Annotated[str, Depends(require_owner)],
    ):
        return await store.memory.delete_memory(owner_id, memory_store_id, memory_id)

    return public, chat_meta, memory_api, internal
