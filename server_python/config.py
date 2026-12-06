import copy
import os
import re
from pathlib import Path
from typing import Any
from dotenv import load_dotenv

# 优先加载当前目录（server_python）下的 .env，不受启动工作目录影响
load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class Config:
    # 1. 火山引擎 IAM 访问密钥
    VOLC_AK = os.getenv("VOLC_ACCESS_KEY", "")
    VOLC_SK = os.getenv("VOLC_SECRET_KEY", "")

    # 2. 火山引擎 RTC 配置
    RTC_APP_ID = os.getenv("RTC_APP_ID", "")
    RTC_APP_KEY = os.getenv("RTC_APP_KEY", "")
    RTC_ROOM_ID = os.getenv("RTC_ROOM_ID", "")
    RTC_USER_ID = os.getenv("RTC_USER_ID", "")
    RTC_TOKEN = os.getenv("RTC_TOKEN", "")
    RTC_TASK_ID = os.getenv("RTC_TASK_ID", "ChatTask01")
    RTC_BOT_USER_ID = os.getenv("RTC_BOT_USER_ID", "ChatBot01")

    # 3. 火山引擎 ASR 配置（支持 bigmodel / smallmodel）
    ASR_MODE = os.getenv("ASR_MODE", "bigmodel")
    ASR_APP_ID = os.getenv("ASR_APP_ID", "")
    ASR_ACCESS_TOKEN = os.getenv("ASR_ACCESS_TOKEN", "")
    ASR_API_RESOURCE_ID = os.getenv("ASR_API_RESOURCE_ID", "volc.bigasr.sauc.duration")
    ASR_CLUSTER = os.getenv("ASR_CLUSTER", "volcengine_streaming_common")

    # 4. 火山引擎 TTS 配置（支持 volcano_bidirection / volcano）
    TTS_PROVIDER = os.getenv("TTS_PROVIDER", "volcano_bidirection")
    TTS_APP_ID = os.getenv("TTS_APP_ID", "")
    TTS_ACCESS_TOKEN = os.getenv("TTS_ACCESS_TOKEN", "")
    TTS_RESOURCE_ID = os.getenv("TTS_RESOURCE_ID", "volc.service_type.10029")
    TTS_CLUSTER = os.getenv("TTS_CLUSTER", "volcano_tts")
    TTS_VOICE_TYPE = os.getenv("TTS_VOICE_TYPE", "zh_female_tianmeiyueyue_moon_bigtts")
    TTS_SPEECH_RATE = int(os.getenv("TTS_SPEECH_RATE", "0"))

    # 5. 火山方舟 Ark 大模型接入点配置
    ARK_ENDPOINT_ID = os.getenv("ARK_ENDPOINT_ID", "")
    ARK_THINKING_TYPE = os.getenv("ARK_THINKING_TYPE", "auto")
    VISION_ENABLE = os.getenv("VISION_ENABLE", "false").lower() in ("true", "1", "yes", "on")

    # 6. 数字人配置（可选）
    AVATAR_APP_ID = os.getenv("AVATAR_APP_ID", "")
    AVATAR_TOKEN = os.getenv("AVATAR_TOKEN", "")

    # 7. 服务端监听配置
    SERVER_HOST = os.getenv("SERVER_HOST", "0.0.0.0")
    SERVER_PORT = int(os.getenv("SERVER_PORT", "3001"))


settings = Config()


def build_asr_config() -> dict:
    """根据 .env 的 ASR_MODE 构建火山引擎 ASRConfig"""
    if settings.ASR_MODE == "bigmodel":
        params = {
            "Mode": "bigmodel",
            "AppId": settings.ASR_APP_ID,
            "AccessToken": settings.ASR_ACCESS_TOKEN,
            "ApiResourceId": settings.ASR_API_RESOURCE_ID,
        }
        # 流式语音识别 2.0 不允许使用默认的 StreamMode 0
        if "seedasr" in (settings.ASR_API_RESOURCE_ID or ""):
            params["StreamMode"] = 2
            params["enable_nonstream"] = True
        return {
            "Provider": "volcano",
            "ProviderParams": params,
        }
    return {
        "Provider": "volcano",
        "ProviderParams": {
            "Mode": "smallmodel",
            "AppId": settings.ASR_APP_ID,
            "Cluster": settings.ASR_CLUSTER,
        },
    }


def build_tts_config() -> dict:
    """根据 .env 的 TTS_PROVIDER 构建火山引擎 TTSConfig"""
    if settings.TTS_PROVIDER == "volcano_bidirection":
        return {
            "Provider": "volcano_bidirection",
            "ProviderParams": {
                "app": {
                    "appid": settings.TTS_APP_ID,
                    "token": settings.TTS_ACCESS_TOKEN,
                },
                "audio": {
                    "voice_type": settings.TTS_VOICE_TYPE,
                    "speech_rate": settings.TTS_SPEECH_RATE,
                },
                "ResourceId": settings.TTS_RESOURCE_ID,
            },
            # 2.0 默认会按用户问题切换语气，听起来像换了音色。固定为同一种声音。
            "Context": {
                "QuoteUserQuestion": False,
                "TagParse": False,
            },
        }
    return {
        "Provider": "volcano",
        "ProviderParams": {
            "app": {
                "appid": settings.TTS_APP_ID,
                "cluster": settings.TTS_CLUSTER,
            },
            "audio": {
                "voice_type": settings.TTS_VOICE_TYPE,
                "speed_ratio": 1,
                "pitch_ratio": 1,
                "volume_ratio": 1,
            },
        },
    }


def _resolve_placeholders(value: Any) -> Any:
    """递归解析场景 JSON 中的 ${ENV_VAR} 占位符"""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.getenv(m.group(1), ""), value)
    if isinstance(value, list):
        return [_resolve_placeholders(item) for item in value]
    if isinstance(value, dict):
        return {k: _resolve_placeholders(v) for k, v in value.items()}
    return value


def _fill_if_empty(container: dict, key: str, env_value: str) -> None:
    if env_value and not container.get(key):
        container[key] = env_value


def apply_env_to_scene(scene_data: dict) -> dict:
    """
    将 .env 环境变量注入到场景配置中：
    1. 支持任意字符串字段使用 ${ENV_VAR} 占位符；
    2. 对敏感/核心字段，若 JSON 中留空则自动回退读取 .env。
    """
    data = _resolve_placeholders(copy.deepcopy(scene_data))

    account_config = data.setdefault("AccountConfig", {})
    _fill_if_empty(account_config, "accessKeyId", settings.VOLC_AK)
    _fill_if_empty(account_config, "secretKey", settings.VOLC_SK)

    rtc_config = data.setdefault("RTCConfig", {})
    _fill_if_empty(rtc_config, "AppId", settings.RTC_APP_ID)
    _fill_if_empty(rtc_config, "AppKey", settings.RTC_APP_KEY)
    _fill_if_empty(rtc_config, "RoomId", settings.RTC_ROOM_ID)
    _fill_if_empty(rtc_config, "UserId", settings.RTC_USER_ID)
    _fill_if_empty(rtc_config, "Token", settings.RTC_TOKEN)

    voice_chat = data.setdefault("VoiceChat", {})
    _fill_if_empty(voice_chat, "AppId", rtc_config.get("AppId") or settings.RTC_APP_ID)
    _fill_if_empty(voice_chat, "RoomId", rtc_config.get("RoomId") or settings.RTC_ROOM_ID)
    _fill_if_empty(voice_chat, "TaskId", settings.RTC_TASK_ID)

    agent_config = voice_chat.setdefault("AgentConfig", {})
    _fill_if_empty(agent_config, "UserId", settings.RTC_BOT_USER_ID)
    target_user_ids = agent_config.get("TargetUserId")
    if rtc_config.get("UserId") and (
        not isinstance(target_user_ids, list)
        or not target_user_ids
        or not target_user_ids[0]
    ):
        agent_config["TargetUserId"] = [rtc_config["UserId"]]

    vc_config = voice_chat.setdefault("Config", {})

    # ASR：若场景未配置 ASRConfig 则整体按 .env 构建，否则仅补全空字段
    if not vc_config.get("ASRConfig"):
        vc_config["ASRConfig"] = build_asr_config()
    else:
        asr_params = vc_config["ASRConfig"].setdefault("ProviderParams", {})
        _fill_if_empty(asr_params, "AppId", settings.ASR_APP_ID)
        if asr_params.get("Mode") == "bigmodel":
            _fill_if_empty(asr_params, "AccessToken", settings.ASR_ACCESS_TOKEN)
            _fill_if_empty(asr_params, "ApiResourceId", settings.ASR_API_RESOURCE_ID)
        else:
            _fill_if_empty(asr_params, "Cluster", settings.ASR_CLUSTER)

    # TTS：若场景未配置 TTSConfig 则整体按 .env 构建，否则仅补全空字段
    if not vc_config.get("TTSConfig"):
        vc_config["TTSConfig"] = build_tts_config()
    else:
        tts_cfg = vc_config["TTSConfig"]
        tts_params = tts_cfg.setdefault("ProviderParams", {})
        tts_app = tts_params.setdefault("app", {})
        _fill_if_empty(tts_app, "appid", settings.TTS_APP_ID)
        if tts_cfg.get("Provider") == "volcano_bidirection":
            _fill_if_empty(tts_app, "token", settings.TTS_ACCESS_TOKEN)
            _fill_if_empty(tts_params, "ResourceId", settings.TTS_RESOURCE_ID)
        else:
            _fill_if_empty(tts_app, "cluster", settings.TTS_CLUSTER)
        tts_audio = tts_params.setdefault("audio", {})
        _fill_if_empty(tts_audio, "voice_type", settings.TTS_VOICE_TYPE)

    llm_config = vc_config.setdefault("LLMConfig", {})
    _fill_if_empty(llm_config, "EndPointId", settings.ARK_ENDPOINT_ID)
    if settings.ARK_THINKING_TYPE and not llm_config.get("ThinkingType"):
        llm_config["ThinkingType"] = settings.ARK_THINKING_TYPE

    avatar_config = vc_config.get("AvatarConfig")
    if isinstance(avatar_config, dict):
        _fill_if_empty(avatar_config, "AvatarAppID", settings.AVATAR_APP_ID)
        _fill_if_empty(avatar_config, "AvatarToken", settings.AVATAR_TOKEN)

    return data


def build_default_scene() -> dict:
    """当 server_python/scenes 下没有 JSON 文件时，直接使用 .env 构建默认 Custom 场景"""
    template = {
        "SceneConfig": {
            "icon": "https://lf3-rtc-demo.volccdn.com/obj/rtc-aigc-assets/DoubaoAvatar.png",
            "name": "自定义助手",
        },
        "AccountConfig": {
            "accessKeyId": "",
            "secretKey": "",
        },
        "RTCConfig": {
            "AppId": "",
            "AppKey": "",
            "RoomId": "",
            "UserId": "",
            "Token": "",
        },
        "VoiceChat": {
            "AppId": "",
            "RoomId": "",
            "TaskId": "",
            "AgentConfig": {
                "TargetUserId": [""],
                "WelcomeMessage": "你好，我是小宁，有什么需要帮忙的吗？",
                "UserId": "",
                "EnableConversationStateCallback": True,
            },
            "Config": {
                "ASRConfig": build_asr_config(),
                "TTSConfig": build_tts_config(),
                "LLMConfig": {
                    "Mode": "ArkV3",
                    "EndPointId": "",
                    "SystemMessages": [
                        "你是小宁，性格幽默又善解人意。你在表达时需简明扼要，有自己的观点。"
                    ],
                    "VisionConfig": {
                        "Enable": settings.VISION_ENABLE,
                    },
                    "ThinkingType": settings.ARK_THINKING_TYPE,
                },
                "InterruptMode": 0,
            },
        },
    }
    return apply_env_to_scene(template)
