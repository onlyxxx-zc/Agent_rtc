"""单人人工客服（人工顾问）坐席工作台 REST + SSE 路由（/api/agent）。"""

import json
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints, model_validator

from config import settings
from services.knowledge_publication import DocumentId, PublishKnowledge, RevisionConflict
from .handoff_service import HandoffService
from .repository import StoreError

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
AgentText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class AgentLoginBody(BaseModel):
    access_key: str = Field(min_length=1, max_length=256)
    device_label: str = Field(default="", max_length=80)


class AgentExchangeBody(BaseModel):
    magic_token: str = Field(min_length=10, max_length=512)
    device_label: str = Field(default="wechat_h5", max_length=80)


class AgentPresencePatchBody(BaseModel):
    manual_status: str | None = Field(default=None, description="auto | online | busy | offline")
    work_hours_start: str | None = Field(default=None, description="HH:MM，例如 08:30")
    work_hours_end: str | None = Field(default=None, description="HH:MM，例如 23:00")
    display_name: str | None = Field(default=None, max_length=24)


class AgentAcceptBody(BaseModel):
    greeting: str | None = Field(default=None, max_length=1000)


class AgentImageAttachment(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    name: str = Field(default="image.png", max_length=180)
    mime_type: str = Field(default="image/png", max_length=60)
    size: int = Field(default=0, ge=0, le=12 * 1024 * 1024)
    data_url: str = Field(min_length=10, max_length=16 * 1024 * 1024)


class AgentSendMessageBody(BaseModel):
    client_message_id: UUID | None = None
    content: str | None = Field(default=None, max_length=4000)
    images: list[AgentImageAttachment] | None = Field(default=None, max_length=4)

    @model_validator(mode="after")
    def validate_content_or_images(self):
        cleaned = (self.content or "").strip()
        if not cleaned and not self.images:
            raise ValueError("消息内容和图片不能同时为空")
        self.content = cleaned
        return self


class AgentDraftReplyBody(BaseModel):
    hint: str = Field(default="", max_length=600)


class AgentNoteBody(BaseModel):
    note: str = Field(default="", max_length=2000)


class AgentCloseBody(BaseModel):
    agent_note: str = Field(default="", max_length=2000)
    closing_message: str = Field(default="", max_length=1000)


def _sse_frame(event: str, data: dict[str, Any], seq: int | None = None) -> str:
    prefix = f"id: {seq}\n" if seq is not None else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _set_agent_cookie(response: Response, token: str) -> None:
    max_age = max(3600, int(settings.AGENT_SESSION_TTL_HOURS) * 3600)
    response.set_cookie(
        key="agent_session_token",
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
    )


def make_agent_router(handoff: HandoffService) -> APIRouter:
    router = APIRouter(prefix="/api/agent", tags=["人工顾问坐席工作台"])
    bearer = HTTPBearer(
        auto_error=False,
        scheme_name="AgentToken",
        description="坐席登录或微信免登换票返回的 agent_token",
    )

    async def require_agent(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
        agent_cookie: Annotated[str | None, Cookie(alias="agent_session_token")] = None,
        query_token: Annotated[str | None, Query(alias="token")] = None,
    ) -> str:
        raw = (
            (credentials.credentials if credentials else None)
            or agent_cookie
            or query_token
        )
        await handoff.authenticate_agent(raw)
        return raw or ""

    async def knowledge_catalog(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
    ):
        from services.rag_service import rag_service

        await handoff.authenticate_agent(credentials.credentials if credentials else None)
        if rag_service.publication is None:
            raise HTTPException(503, "PostgreSQL 知识发布服务未就绪")
        return rag_service.publication

    @router.get("/knowledge/{document_id}", summary="查看知识版本和同步状态")
    async def knowledge_status(document_id: DocumentId, catalog=Depends(knowledge_catalog)):
        item = await catalog.status(document_id)
        if item is None:
            raise HTTPException(404, "知识条目不存在")
        return item

    @router.post("/knowledge/{document_id}/publish", status_code=202, summary="提交知识版本并生成向量")
    async def publish_knowledge(document_id: DocumentId, body: PublishKnowledge, catalog=Depends(knowledge_catalog)):
        try:
            return await catalog.publish(document_id, body)
        except RevisionConflict:
            raise HTTPException(409, "条目版本已更新，请重新读取后提交") from None

    @router.post("/knowledge/{document_id}/withdraw", status_code=204, summary="立即下架知识")
    async def withdraw_knowledge(document_id: DocumentId, catalog=Depends(knowledge_catalog)):
        if not await catalog.withdraw(document_id):
            raise HTTPException(404, "知识条目不存在")
        return Response(status_code=204)

    @router.post("/auth/login", summary="人工顾问口令登录")
    async def agent_login(body: AgentLoginBody, response: Response):
        result = await handoff.login_with_access_key(body.access_key, device_label=body.device_label)
        _set_agent_cookie(response, result["agent_token"])
        return result

    @router.post("/auth/exchange", summary="微信推送免登链接换取坐席登录态")
    async def agent_exchange(body: AgentExchangeBody, response: Response):
        result = await handoff.exchange_magic_token(body.magic_token, device_label=body.device_label)
        _set_agent_cookie(response, result["agent_token"])
        return result

    @router.post("/auth/logout", status_code=204, summary="退出坐席登录")
    async def agent_logout(
        response: Response,
        token: Annotated[str, Depends(require_agent)],
    ):
        await handoff.logout_agent(token)
        response.delete_cookie("agent_session_token")
        return Response(status_code=204)

    @router.get("/presence", dependencies=[Depends(require_agent)], summary="获取人工顾问实时状态与排队数")
    async def get_presence():
        return await handoff.get_effective_presence()

    @router.patch("/presence", dependencies=[Depends(require_agent)], summary="切换在线/忙碌/离线或自动值班时段")
    async def patch_presence(body: AgentPresencePatchBody):
        return await handoff.update_presence(
            manual_status=body.manual_status,
            work_hours_start=body.work_hours_start,
            work_hours_end=body.work_hours_end,
            display_name=body.display_name,
        )

    @router.post("/heartbeat", status_code=204, dependencies=[Depends(require_agent)], summary="工作台活跃心跳（防微信重复推送）")
    async def agent_heartbeat():
        await handoff.touch_heartbeat()
        return Response(status_code=204)

    @router.post("/notify/test", dependencies=[Depends(require_agent)], summary="发送一条个人微信提醒测试消息")
    async def test_notify():
        res = await handoff.send_test_notification()
        return {"ok": res.ok, "provider": res.provider, "detail": res.detail}

    @router.get("/tickets", dependencies=[Depends(require_agent)], summary="获取转人工工单队列")
    async def list_tickets(
        status: Annotated[str | None, Query(description="pending | active | offline_message | open | closed | all")] = "open",
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ):
        return await handoff.list_tickets_enriched(status=status, limit=limit)

    @router.get("/conversations/{cid}", dependencies=[Depends(require_agent)], summary="读取会话完整记录、顾客画像与顾问备注")
    async def get_agent_conversation(cid: str):
        return await handoff.get_conversation_detail_for_agent(cid)

    @router.post("/conversations/{cid}/accept", dependencies=[Depends(require_agent)], summary="接入人工对话（自动停止 AI 语音防抢答）")
    async def accept_conversation(cid: str, body: AgentAcceptBody | None = None):
        return await handoff.accept_conversation(cid, greeting=body.greeting if body else None)

    @router.post("/conversations/{cid}/messages", status_code=201, dependencies=[Depends(require_agent)], summary="人工顾问发送回复（未接单时自动接单）")
    async def send_agent_message(cid: str, body: AgentSendMessageBody):
        images_payload = [img.model_dump() for img in body.images] if body.images else None
        content = body.content or ("已为您发送图片" if images_payload else "")
        res = await handoff.send_agent_message(
            cid,
            content,
            key=str(body.client_message_id) if body.client_message_id else None,
            images=images_payload,
        )
        return {
            "turn_id": res["turn"]["turn_id"],
            "turn": res["turn"],
            "duplicate": res["duplicate"],
            "ticket": res["ticket"],
        }

    @router.post("/conversations/{cid}/draft-reply", dependencies=[Depends(require_agent)], summary="AI 辅助拟定回复草稿")
    async def draft_reply(cid: str, body: AgentDraftReplyBody | None = None):
        draft = await handoff.draft_reply(cid, hint=body.hint if body else "")
        return {"draft": draft}

    @router.post("/conversations/{cid}/notes", dependencies=[Depends(require_agent)], summary="保存顾问备注并同步写入顾客 Memory Store")
    async def save_note(cid: str, body: AgentNoteBody):
        return await handoff.save_advisor_note(cid, body.note)

    @router.post("/conversations/{cid}/close", dependencies=[Depends(require_agent)], summary="结束本次人工服务并交还 AI")
    async def close_handoff(cid: str, body: AgentCloseBody | None = None):
        return await handoff.close_handoff(
            cid,
            agent_note=body.agent_note if body else "",
            closing_message=body.closing_message if body else "",
            closed_by="agent",
        )

    @router.get(
        "/events",
        dependencies=[Depends(require_agent)],
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
        summary="工作台全局 SSE 实时事件流",
    )
    async def agent_events_stream(
        after: int = 0,
        once: bool = False,
        last_event_id: Annotated[str | None, Header()] = None,
    ):
        try:
            cursor = int(last_event_id) if last_event_id is not None else after
        except ValueError:
            raise HTTPException(422, "Last-Event-ID 应为事件序号") from None
        if cursor < 0:
            raise HTTPException(422, "游标不能小于 0")

        # 首次连接未指定游标时从最新序列起推，避免重放历史旧铃声
        if cursor == 0 and not once:
            cursor = handoff.current_agent_event_seq()

        async def stream():
            nonlocal cursor
            yield _sse_frame("ready", {"event_seq": cursor}, cursor)
            if once:
                items = await handoff.agent_events(after, wait=0)
                for item in items:
                    cursor = item["event_seq"]
                    yield _sse_frame(item["event"], item, cursor)
                return
            while True:
                batch = await handoff.agent_events(cursor, wait=10.0)
                if not batch:
                    yield ": keep-alive\n\n"
                    continue
                for item in batch:
                    cursor = item["event_seq"]
                    yield _sse_frame(item["event"], item, cursor)

        return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    return router
