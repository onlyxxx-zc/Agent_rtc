import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from urllib.parse import urlsplit

import httpx

from config import build_asr_config, build_tts_config, settings
from services.token_build import AccessToken, PRIVILEGES
from services.utils import Signer

from .repository import StoreError, Voice


logger = logging.getLogger(__name__)
# This project uses an RTC AppId provisioned for the legacy VoiceChat API.
VOICE_CHAT_API_VERSION = "2024-12-01"


class RTCAdapter:
    native_welcome: bool = True

    def __init__(self, demo: bool):
        self.demo = demo
        secret = os.getenv("CHAT_RTC_CALLBACK_SECRET")
        self._secret = secret.encode() if secret else secrets.token_bytes(32)
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop_id: int | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        loop_id = id(asyncio.get_running_loop())
        if self._http_client is not None and (
            self._http_client.is_closed or self._http_loop_id != loop_id
        ):
            self._http_client = None
            self._http_loop_id = None
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=8.0)
            self._http_loop_id = loop_id
        return self._http_client

    async def close(self):
        if self._http_client is not None:
            client = self._http_client
            loop_id = self._http_loop_id
            self._http_client = None
            self._http_loop_id = None
            if not client.is_closed and loop_id == id(asyncio.get_running_loop()):
                await client.aclose()

    def credential(self, voice_id: str, purpose: str) -> str:
        return hmac.new(self._secret, f"{purpose}:{voice_id}".encode(), hashlib.sha256).hexdigest()

    def bot_user_id(self, voice: Voice) -> str:
        prefix = (settings.RTC_BOT_USER_ID or "ChatBot").strip() or "ChatBot"
        return f"{prefix}_{voice.id[:12]}"

    def join_info(self, voice: Voice):
        if self.demo:
            return {"mode": "demo", "room_id": voice.room_id, "user_id": voice.user_id}
        if not settings.RTC_APP_ID or not settings.RTC_APP_KEY:
            raise StoreError(503, "rtc_not_configured")
        token = AccessToken(settings.RTC_APP_ID, settings.RTC_APP_KEY, voice.room_id, voice.user_id)
        token.add_privilege(PRIVILEGES["privPublishAudioStream"], 0)
        token.add_privilege(PRIVILEGES["PrivSubscribeStream"], 0)
        token.expire_time(int(time.time()) + 3600)
        return {"mode": "rtc", "app_id": settings.RTC_APP_ID, "room_id": voice.room_id,
                "user_id": voice.user_id, "bot_user_id": self.bot_user_id(voice),
                "token": token.serialize()}

    async def start(self, voice: Voice):
        if self.demo:
            return
        base = settings.SERVER_URL.rstrip("/")
        if urlsplit(base).scheme != "https" or not settings.RTC_BOT_USER_ID:
            raise StoreError(503, "rtc_callback_not_configured")
        agent_config = {
            "UserId": self.bot_user_id(voice),
            "TargetUserId": [voice.user_id],
            "EnableConversationStateCallback": True,
            "ServerMessageURLForRTS": f"{base}/internal/rtc/state/{voice.id}",
            "ServerMessageSignatureForRTS": self.credential(voice.id, "state"),
        }
        welcome_message = (voice.welcome_text or "").strip()
        if welcome_message:
            agent_config["WelcomeMessage"] = welcome_message
        await self._request("StartVoiceChat", voice, AgentConfig=agent_config, Config={
            "SubtitleConfig": {"DisableRTSSubtitle": False, "SubtitleMode": 0},
            "ASRConfig": build_asr_config(),
            "TTSConfig": build_tts_config(),
            "LLMConfig": {
                "Mode": "CustomLLM", "Url": f"{base}/internal/rtc/llm/{voice.id}",
                "Method": "POST", "ApiType": "https",
                "APIKey": self.credential(voice.id, "llm"),
            },
            "InterruptMode": 0,
        })

    async def stop(self, voice: Voice):
        if not self.demo:
            await self._request("StopVoiceChat", voice)

    async def interrupt(self, voice: Voice):
        if not self.demo:
            await self._request("UpdateVoiceChat", voice, Command="interrupt")

    async def speak(self, voice: Voice, text: str):
        if not self.demo:
            await self._request("UpdateVoiceChat", voice, Command="ExternalTextToSpeech",
                                Message=text, InterruptMode=2)

    async def trigger_llm(self, voice: Voice, text: str):
        if not self.demo:
            await self._request("UpdateVoiceChat", voice, Command="ExternalTextToLLM",
                                Message=text, InterruptMode=2)


    @staticmethod
    def speech_parts(text: str):
        # Each RTC command accepts up to 200 characters including final punctuation.
        remaining = text.strip()
        while remaining:
            size = min(len(remaining), 199)
            if size < len(remaining):
                boundaries = list(re.finditer(r"[。！？!?；;，,\s]", remaining[:size]))
                if boundaries:
                    size = boundaries[-1].end()
            part = remaining[:size].strip()
            remaining = remaining[size:].lstrip()
            if part:
                yield part if part[-1] in "。！？!?；;，,." else part + "。"

    async def _request(self, action, voice, **extra):
        if not settings.VOLC_AK or not settings.VOLC_SK:
            raise StoreError(503, "rtc_not_configured")
        host = "rtc.volcengineapi.com"
        params = {"Action": action, "Version": VOICE_CHAT_API_VERSION}
        body = {"AppId": settings.RTC_APP_ID, "RoomId": voice.room_id, "TaskId": voice.task_id, **extra}
        signed = {"method": "POST", "path": "/", "params": params, "body": body,
                  "headers": {"Host": host, "Content-Type": "application/json"}}
        try:
            Signer(signed, "rtc").add_authorization(
                {"accessKeyId": settings.VOLC_AK, "secretKey": settings.VOLC_SK}
            )
            client = self._get_http_client()
            response = await client.post(
                f"https://{host}/",
                params=params,
                headers=signed["headers"],
                content=json.dumps(body).encode("utf-8"),
            )
            metadata = response.json()["ResponseMetadata"]
            if error := metadata.get("Error"):
                code = error.get("Code", "Unknown")
                logger.warning("RTC %s rejected: code=%s request_id=%s",
                               action, code, metadata.get("RequestId", "Unknown"))
                if code == "NoPermissionForApp":
                    raise StoreError(502, "rtc_app_not_authorized")
                raise StoreError(502, "rtc_request_failed")
            response.raise_for_status()
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("RTC %s failed: %s", action, type(exc).__name__)
            raise StoreError(502, "rtc_request_failed") from exc
