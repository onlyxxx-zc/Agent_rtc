import uuid
import time
import httpx
import uvicorn
from fastapi import FastAPI, Request
from contextlib import asynccontextmanager
from chat.app import mount_chat
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Dict, Any

from config import settings, build_asr_config, build_tts_config
from services.llm_router import llm_router
from services.llm_service import llm_service
from services.memory_service import (
    MemoryContext,
    analyze_dialogue_state,
    rewrite_retrieval_query,
)
from services.token_build import AccessToken, PRIVILEGES
from services.utils import Signer  # 确保 utils.py 已移动到 services 目录

from fastapi.responses import JSONResponse

from fastapi import Request
from fastapi.responses import StreamingResponse  # <--- 必须导入这个
import json
from services.rag_service import rag_service  # <--- 新增这行

# 在你的 settings.py 或 main.py 顶部
from dotenv import load_dotenv

load_dotenv()  # 必须先执行这一行，后面的 settings 才能读到值

@asynccontextmanager
async def lifespan(app: FastAPI):
    await rag_service.warm_up()
    await chat_service.startup()
    yield
    await chat_service.close()
    await llm_service.close()
    await rag_service.close()


app = FastAPI(title="智能客服后台 API", lifespan=lifespan)
chat_service = mount_chat(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- 1. 获取场景 (前端展示用) ---
@app.post("/getScenes")
async def get_scenes(request: Request):
    room_id = settings.RTC_ROOM_ID
    user_id = settings.RTC_USER_ID

    # 优先使用 .env 中显式指定的 RTC_TOKEN；未配置时自动签发 RTC Token
    token = settings.RTC_TOKEN
    if not token:
        token_builder = AccessToken(
            settings.RTC_APP_ID, settings.RTC_APP_KEY, room_id, user_id
        )
        token_builder.add_privilege(PRIVILEGES["PrivSubscribeStream"], 0)
        token_builder.add_privilege(PRIVILEGES["PrivPublishStream"], 0)
        token_builder.expire_time(int(time.time()) + 3600 * 24)
        token = token_builder.serialize()

    # 构造返回结构
    return {
        "ResponseMetadata": {"Action": "getScenes"},
        "Result": {
            "scenes": [
                {
                    "scene": {
                        # --- 补全的核心字段 ---
                        "id": "Custom",  # 建议改为 Custom，通常前端会根据这个 ID 做特殊处理
                        "name": "自定义助手",
                        "botName": settings.RTC_BOT_USER_ID,
                        "icon": "https://lf3-rtc-demo.volccdn.com/obj/rtc-aigc-assets/DoubaoAvatar.png",  # 补全图标
                        # --- 功能开关 ---
                        "isInterruptMode": True,  # 是否支持打断
                        "isVision": False,  # 补全：是否开启视觉（摄像头）
                        "isScreenMode": False,  # 补全：是否开启屏幕共享
                        # --- 数字人相关 (无数字人时设为 None/null) ---
                        "isAvatarScene": None,
                        "avatarBgUrl": None,
                    },
                    "rtc": {
                        "AppId": settings.RTC_APP_ID,
                        "RoomId": room_id,
                        "UserId": user_id,
                        "Token": token,
                    },
                    # 这里的配置主要是为了兼容前端透传，实际生效主要看 proxy
                    "VoiceChat": {},
                }
            ]
        },
    }


# --- 2. 拦截前端的 StartVoiceChat 请求 (核心配置下发) ---
@app.post("/proxy")
async def proxy(request: Request):
    """
    代理转发 AIGC OpenAPI 请求，参数统一从 .env (settings) 读取
    """
    action = request.query_params.get("Action")
    version = request.query_params.get("Version", "2024-12-01")

    # 打印前端实际传过来的数据，方便观察
    incoming_body = {}
    try:
        incoming_body = await request.json()
        print(f"DEBUG: 收到前端请求 {action}, Body: {incoming_body}")
    except:
        pass

    target_app_id = settings.RTC_APP_ID
    target_room_id = settings.RTC_ROOM_ID
    target_user_id = settings.RTC_USER_ID
    target_task_id = settings.RTC_TASK_ID

    request_body = {}

    print(f"RTCCCCC  callback {settings.SERVER_URL}/api/chat_callback")
    if action == "StartVoiceChat":
        request_body = {
            "AppId": target_app_id,
            "RoomId": target_room_id,
            "TaskId": target_task_id,
            "AgentConfig": {
                "TargetUserId": [target_user_id],
                "WelcomeMessage": "你好，我是暴龙产品顾问，数码家电、服饰鞋包、美妆生鲜等全类目选品、活动优惠和物流售后都能帮你解答，有什么想问的直接说。",
                "UserId": settings.RTC_BOT_USER_ID,
                "EnableConversationStateCallback": True, 
            },
            "Config": {
                "ASRConfig": build_asr_config(),
                "TTSConfig": build_tts_config(),
                "LLMConfig": {
                    # 使用 CustomLLM 模式回调本服务
                    "Mode": "CustomLLM",
                    "Url": f"{settings.SERVER_URL}/api/chat_callback",
                    "Method": "POST",
                    "ApiType": "https"
                    if str(settings.SERVER_URL).startswith("https")
                    else "http",
                },
                "InterruptMode": 0,
            },
        }
    elif action == "StopVoiceChat":
        request_body = {
            "AppId": target_app_id,
            "RoomId": target_room_id,
            "TaskId": target_task_id,
        }
    else:
        # 其他 Action 直接返回前端传的内容
        request_body = incoming_body

    # --- 签名与发送 ---
    host = "rtc.volcengineapi.com"
    open_api_request_data = {
        "method": "POST",
        "path": "/",
        "params": {"Action": action, "Version": version},
        "headers": {"Host": host, "Content-Type": "application/json"},
        "body": request_body,
    }

    # 这里的 AK/SK 必须拥有调用 RTC OpenAPI 的权限
    account_config = {"accessKeyId": settings.VOLC_AK, "secretKey": settings.VOLC_SK}

    signer = Signer(open_api_request_data, "rtc")
    signer.add_authorization(account_config)

    url = f"https://{host}?Action={action}&Version={version}"

    # print(f"DEBUG: 发送请求到 {url} callback rtc")
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            url,
            headers=open_api_request_data["headers"],
            json=request_body,
            timeout=30.0,
        )
        result = resp.json()
        print(f"DEBUG: 火山引擎返回结果: {result}")
        return result


# --- 3. 业务回调接口 (RTC -> 这里) ---


# ... 其他代码 ...


@app.post("/api/chat_callback")
async def chat_callback(request: Request):
    try:
        data = await request.json()
    except:
        return {"text": ""}

    messages = data.get("messages", [])

    # 校验逻辑 (保持不变)
    if not messages or messages[-1].get("role") != "user":
        return {"text": ""}

    # --- 定义异步 SSE 生成器（避免同步生成器阻塞事件循环导致 TTFT=Total） ---
    async def generate_sse():
        question = messages[-1].get("content", "")
        prior = messages[:-1]
        dialogue_state = analyze_dialogue_state(
            prior, question, cooldown_turns=settings.CHAT_CONTACT_COOLDOWN_TURNS
        )
        memory_context = MemoryContext(dialogue_state=dialogue_state)
        decision = llm_router.route(
            question, prior, channel="voice", dialogue_state=dialogue_state
        )
        rag_query = rewrite_retrieval_query(question, prior, dialogue_state)
        rag_content = "" if decision.skip_rag else await rag_service.retrieve(rag_query, channel="voice")

        req_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())
        model_name = decision.model or settings.ARK_ENDPOINT_ID or "unified-chat"

        start_chunk = {
            "id": req_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(start_chunk, ensure_ascii=False)}\n\n"

        try:
            async for text in llm_service.text_stream(
                messages, rag_content, decision=decision, memory_context=memory_context
            ):
                if text:
                    chunk_data = {
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model_name,
                        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
                    }
                    yield f"data: {json.dumps(chunk_data, ensure_ascii=False)}\n\n"
        except Exception as e:
            print(f"❌ [/api/chat_callback] 异步流失败: {type(e).__name__}: {e}")

        end_chunk = {
            "id": req_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        yield f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    # --- 返回流式响应 ---
    return StreamingResponse(
        generate_sse(),
        media_type="text/event-stream",  # <--- 必须是这个 Header
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # 如果存在跨域问题，可以加上 Access-Control-Allow-Origin
            "Access-Control-Allow-Origin": "*",
        },
    )


from typing import List, Optional


# 1. 定义消息模型
class ChatMessage(BaseModel):
    role: str  # "user" 或 "assistant"
    content: str


class DebugRequest(BaseModel):
    history: Optional[List[ChatMessage]] = []
    question: str


# 2. 调试接口
@app.post("/debug/chat")
async def debug_chat(request: DebugRequest):


    # 构造当前发送给 LLM 的消息列表
    current_messages = []
    for msg in request.history:
        current_messages.append({"role": msg.role, "content": msg.content})

    # 放入用户最新问题
    current_messages.append({"role": "user", "content": request.question})

    async def generate_text():
        full_ai_response = ""
        total_usage = None

        # 1. 路由判定与知识库检索
        start_t = time.time()
        prior = current_messages[:-1]
        dialogue_state = analyze_dialogue_state(
            prior, request.question, cooldown_turns=settings.CHAT_CONTACT_COOLDOWN_TURNS
        )
        memory_context = MemoryContext(dialogue_state=dialogue_state)
        decision = llm_router.route(
            request.question, prior, channel="text", dialogue_state=dialogue_state
        )
        print(
            f"DEBUG: [LLMRouter] tier={decision.tier} skip_rag={decision.skip_rag} "
            f"model={decision.model} thinking={decision.thinking_type} "
            f"effort={decision.reasoning_effort} reason={decision.reason} "
            f"forbid_contact={dialogue_state.forbid_contact_ask}"
        )
        rag_query = rewrite_retrieval_query(request.question, prior, dialogue_state)
        rag_content = "" if decision.skip_rag else await rag_service.retrieve(rag_query)

        rag_duration = time.time() - start_t

        print(f"DEBUG: 知识库查询耗时: {rag_duration:.2f}s")
        # print(f"DEBUG: 知识库返回检索内容: {rag_content}")

        # 2. 记录 LLM 调用开始时间
        llm_start_t = time.time()

        # 调用 llm_service
        stream = llm_service.chat_stream(
            current_messages, rag_content, decision=decision, memory_context=memory_context
        )

        for chunk in stream:
            if chunk and chunk.choices:
                delta = chunk.choices[0].delta
                if delta.content:
                    content = delta.content
                    full_ai_response += content  # 累积 AI 的回答
                    yield content
            # 记录 Token 消耗
            if hasattr(chunk, "usage") and chunk.usage:
                total_usage = chunk.usage

        # 3. 记录 LLM 调用耗时
        llm_duration = time.time() - llm_start_t
        print(f"DEBUG: LLM 调用耗时: {llm_duration:.2f}s")

        if total_usage:
            print(
                f"🎫 Token 统计: Total={total_usage.total_tokens} (P:{total_usage.prompt_tokens}, C:{total_usage.completion_tokens})"
            )

        # --- 重点：在流结束后构造并打印 history 结构 ---
        # 构造完整的 history 列表
        new_history = []
        # 添加旧历史
        for m in request.history:
            new_history.append({"role": m.role, "content": m.content})
        # 添加最新的一轮对话
        new_history.append({"role": "user", "content": request.question})
        new_history.append({"role": "assistant", "content": full_ai_response})

        # 打印到控制台，方便你直接复制
        print("\n" + "=" * 50)
        print("🐞 调试完成！以下是可用于下次请求的 history 结构：")
        print(json.dumps({"history": new_history}, ensure_ascii=False, indent=2))
        print("=" * 50 + "\n")

    return StreamingResponse(generate_text(), media_type="text/plain")


# ... 其他导入保持不变 ...
from services.rag_service import rag_service  # 确保已导入 rag_service


# --- 新增：知识库调试接口 ---
@app.get("/debug/rag")
async def debug_rag(query: str):
    """
    调试接口：直接返回知识库检索到的原始文本内容
    用法：浏览器访问 http://127.0.0.1:8000/debug/rag?query=你的问题
    """
    if not query:
        return {"error": "请提供 query 参数"}

    print(f"🔍 [Debug] 正在检索知识库: {query}")

    # 调用我们在 rag_service.py 中实现的异步 retrieve 方法
    context = await rag_service.retrieve(query)

    return {
        "query": query,
        "retrieved_context": context,
        "length": len(context) if context else 0,
        "status": "success" if context else "no_results_or_error",
    }






if __name__ == "__main__":
    import uvicorn

    print(f"🚀 Server running at {settings.SERVER_URL}")
    uvicorn.run(
        "main:app",
        host=settings.SERVER_HOST,
        port=settings.SERVER_PORT,
        reload=True,
        reload_dirs=[".", "chat", "services"],
        # 依然建议排除缓存文件，防止编译行为触发重启
        reload_excludes=[
            "*/__pycache__/*",
            "*.pyc",
            ".venv/*",  # 排除根目录下的虚拟环境
            "*/.venv/*",
        ],
        timeout_graceful_shutdown=2,
    )
