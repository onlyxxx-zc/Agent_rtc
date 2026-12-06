import os
from pathlib import Path
from urllib.parse import quote_plus
from dotenv import load_dotenv

# 优先加载当前目录（rag_llm_server）下的 .env，不受启动工作目录影响
load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

_SERVER_DIR = Path(__file__).resolve().parent


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


class Config:
    # 1. 火山引擎 IAM 访问密钥
    VOLC_AK = os.getenv("VOLC_ACCESS_KEY", "")
    VOLC_SK = os.getenv("VOLC_SECRET_KEY", "")

    # 2. 火山方舟 Ark 大模型配置（同时兼容预置推理 Model ID 与自定义 EP）
    ARK_ENDPOINT_ID = os.getenv("ARK_ENDPOINT_ID", "")
    ARK_FAST_ENDPOINT_ID = os.getenv("ARK_FAST_ENDPOINT_ID", "").strip()
    ARK_DEEP_ENDPOINT_ID = os.getenv("ARK_DEEP_ENDPOINT_ID", "").strip()
    ARK_API_KEY = os.getenv("ARK_API_KEY", "")
    ARK_BASE_URL = os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
    # 常规档位默认关闭深度思考以降低首字延迟（可选: disabled / enabled，留空则不传）
    ARK_THINKING_TYPE = os.getenv("ARK_THINKING_TYPE", "disabled").strip()
    # 复杂规划档位（deep）在纯文字模式下的思考开关与强度（语音模式自动关闭思考防冷场）
    ROUTER_DEEP_THINKING = os.getenv("ROUTER_DEEP_THINKING", "enabled").strip()
    ROUTER_DEEP_EFFORT = os.getenv("ROUTER_DEEP_EFFORT", "low").strip()

    # 3. 火山引擎 RTC 配置
    RTC_APP_ID = os.getenv("RTC_APP_ID", "")
    RTC_APP_KEY = os.getenv("RTC_APP_KEY", "")
    RTC_ROOM_ID = os.getenv("RTC_ROOM_ID", "ChatRoom01")
    RTC_USER_ID = os.getenv("RTC_USER_ID", "Huoshan01")
    RTC_TASK_ID = os.getenv("RTC_TASK_ID", "ChatTask01")
    RTC_BOT_USER_ID = os.getenv("RTC_BOT_USER_ID", "ChatBot01")
    # 可选：若留空则由服务端根据 RTC_APP_ID / RTC_APP_KEY 自动签发
    RTC_TOKEN = os.getenv("RTC_TOKEN", "")

    # 4. 火山引擎语音识别（ASR）配置（支持 bigmodel / smallmodel）
    ASR_MODE = os.getenv("ASR_MODE", "bigmodel")
    ASR_APP_ID = os.getenv("ASR_APP_ID", "")
    ASR_ACCESS_TOKEN = os.getenv("ASR_ACCESS_TOKEN", "")
    ASR_API_RESOURCE_ID = os.getenv("ASR_API_RESOURCE_ID", "volc.seedasr.sauc.duration")
    ASR_CLUSTER = os.getenv("ASR_CLUSTER", "volcengine_streaming_common")
    RTC_ASR_FAST_TURN = _env_bool("RTC_ASR_FAST_TURN", True)
    RTC_ASR_SILENCE_MS = min(2999, max(500, int(os.getenv("RTC_ASR_SILENCE_MS", "650"))))
    RTC_COMPACT_PROMPT = _env_bool("RTC_COMPACT_PROMPT", True)

    # 5. 火山引擎语音合成（TTS）配置（支持 volcano_bidirection / volcano）
    TTS_PROVIDER = os.getenv("TTS_PROVIDER", "volcano_bidirection")
    TTS_APP_ID = os.getenv("TTS_APP_ID", "")
    TTS_ACCESS_TOKEN = os.getenv("TTS_ACCESS_TOKEN", "")
    TTS_RESOURCE_ID = os.getenv("TTS_RESOURCE_ID", "seed-tts-2.0")
    TTS_CLUSTER = os.getenv("TTS_CLUSTER", "volcano_tts")
    TTS_VOICE_TYPE = os.getenv("TTS_VOICE_TYPE", "zh_female_vv_uranus_bigtts")
    TTS_SPEECH_RATE = int(os.getenv("TTS_SPEECH_RATE", "0"))

    # 6. 服务端回调与监听配置
    SERVER_URL = os.getenv("SERVER_URL", "").rstrip("/")
    SERVER_HOST = os.getenv("SERVER_HOST", "0.0.0.0")
    SERVER_PORT = int(os.getenv("SERVER_PORT", "3001"))

    # 7. 火山引擎知识库（RAG）配置
    VOLC_ACCOUNT_ID = os.getenv("VOLC_ACCOUNT_ID", "")
    KB_PROJECT_NAME = os.getenv("KB_PROJECT_NAME", "default")
    KB_COLLECTION_NAME = os.getenv("KB_COLLECTION_NAME", "baolong_mall")
    KB_HOST = os.getenv("KB_HOST", "api-knowledgebase.mlp.cn-beijing.volces.com")
    KB_REGION = os.getenv("KB_REGION", "cn-north-1")
    KB_SERVICE = os.getenv("KB_SERVICE", "air")

    # 8. 会话历史持久化与存储引擎配置（支持 sqlite / postgres / memory）
    CHAT_STORE_BACKEND = os.getenv("CHAT_STORE_BACKEND", "sqlite").strip().lower()
    CHAT_DB_PATH = os.getenv("CHAT_DB_PATH", str(_SERVER_DIR / "chat.sqlite3")).strip()
    CHAT_HOT_MAX_CONVERSATIONS = int(os.getenv("CHAT_HOT_MAX_CONVERSATIONS", "128"))
    CHAT_MAX_TURNS = int(os.getenv("CHAT_MAX_TURNS", "100"))
    CHAT_AUTO_TITLE = _env_bool("CHAT_AUTO_TITLE", True)

    # 8.5 上下文管理与双层记忆配置（对齐 Ark Memory Store）
    CHAT_CONTEXT_WINDOW_TURNS = int(os.getenv("CHAT_CONTEXT_WINDOW_TURNS", "8"))
    CHAT_CONTEXT_MAX_CHARS = int(os.getenv("CHAT_CONTEXT_MAX_CHARS", "3200"))
    CHAT_ROLLING_SUMMARY = _env_bool("CHAT_ROLLING_SUMMARY", True)
    CHAT_LONG_TERM_MEMORY = _env_bool("CHAT_LONG_TERM_MEMORY", True)
    CHAT_CONTACT_COOLDOWN_TURNS = int(os.getenv("CHAT_CONTACT_COOLDOWN_TURNS", "3"))
    CHAT_MEMORY_PROJECT_NAME = os.getenv("CHAT_MEMORY_PROJECT_NAME", "default").strip() or "default"

    # 9. PostgreSQL 预留配置（后续将 CHAT_STORE_BACKEND 切为 postgres 时生效）
    CHAT_POSTGRES_DSN = os.getenv("CHAT_POSTGRES_DSN", "").strip()
    CHAT_POSTGRES_HOST = os.getenv("CHAT_POSTGRES_HOST", "127.0.0.1").strip()
    CHAT_POSTGRES_PORT = int(os.getenv("CHAT_POSTGRES_PORT", "5432"))
    CHAT_POSTGRES_DB = os.getenv("CHAT_POSTGRES_DB", "smart_cs_chat").strip()
    CHAT_POSTGRES_USER = os.getenv("CHAT_POSTGRES_USER", "postgres").strip()
    CHAT_POSTGRES_PASSWORD = os.getenv("CHAT_POSTGRES_PASSWORD", "").strip()
    CHAT_POSTGRES_SCHEMA = os.getenv("CHAT_POSTGRES_SCHEMA", "public").strip()
    CHAT_POSTGRES_SSLMODE = os.getenv("CHAT_POSTGRES_SSLMODE", "prefer").strip()
    CHAT_POSTGRES_POOL_MIN = int(os.getenv("CHAT_POSTGRES_POOL_MIN", "2"))
    CHAT_POSTGRES_POOL_MAX = int(os.getenv("CHAT_POSTGRES_POOL_MAX", "10"))
    CHAT_POSTGRES_CONNECT_TIMEOUT = float(os.getenv("CHAT_POSTGRES_CONNECT_TIMEOUT", "5.0"))

    # 10. 单人人工客服（人工顾问）与个人微信提醒配置
    AGENT_DISPLAY_NAME = os.getenv("AGENT_DISPLAY_NAME", "人工顾问").strip() or "人工顾问"
    AGENT_ACCESS_KEY = os.getenv("AGENT_ACCESS_KEY", "").strip()
    AGENT_JWT_SECRET = os.getenv("AGENT_JWT_SECRET", "").strip()
    AGENT_WORKBENCH_BASE_URL = os.getenv("AGENT_WORKBENCH_BASE_URL", "").strip().rstrip("/")
    AGENT_SESSION_TTL_HOURS = int(os.getenv("AGENT_SESSION_TTL_HOURS", "168"))
    AGENT_MAGIC_LINK_TTL_SECONDS = int(os.getenv("AGENT_MAGIC_LINK_TTL_SECONDS", "1800"))
    AGENT_DEFAULT_WORK_HOURS_START = os.getenv("AGENT_DEFAULT_WORK_HOURS_START", "08:30").strip() or "08:30"
    AGENT_DEFAULT_WORK_HOURS_END = os.getenv("AGENT_DEFAULT_WORK_HOURS_END", "23:00").strip() or "23:00"
    HANDOFF_PENDING_TIMEOUT_SECONDS = int(os.getenv("HANDOFF_PENDING_TIMEOUT_SECONDS", "120"))
    HANDOFF_AUTO_CLOSE_IDLE_SECONDS = int(os.getenv("HANDOFF_AUTO_CLOSE_IDLE_SECONDS", "1800"))
    HANDOFF_RATE_LIMIT_MAX_PER_10MIN = int(os.getenv("HANDOFF_RATE_LIMIT_MAX_PER_10MIN", "6"))

    # 个人微信通知通道：auto | wxpusher | serverchan | mock
    # auto 模式：配了 WxPusher 自动用 wxpusher，配了 Server酱自动用 serverchan，否则降级 mock 打印控制台
    WECHAT_NOTIFY_PROVIDER = os.getenv("WECHAT_NOTIFY_PROVIDER", "auto").strip().lower() or "auto"
    WECHAT_NOTIFY_COOLDOWN_SECONDS = int(os.getenv("WECHAT_NOTIFY_COOLDOWN_SECONDS", "60"))
    WXPUSHER_APP_TOKEN = os.getenv("WXPUSHER_APP_TOKEN", "").strip()
    WXPUSHER_UIDS = os.getenv("WXPUSHER_UIDS", "").strip()
    WXPUSHER_API_URL = (
        os.getenv("WXPUSHER_API_URL", "https://wxpusher.zjiecode.com/api/send/message").strip()
        or "https://wxpusher.zjiecode.com/api/send/message"
    )
    SERVERCHAN_SENDKEY = os.getenv("SERVERCHAN_SENDKEY", "").strip()

    @classmethod
    def build_postgres_dsn(cls) -> str:
        """构造 PostgreSQL 连接 DSN；优先使用显式 CHAT_POSTGRES_DSN。"""
        if cls.CHAT_POSTGRES_DSN:
            return cls.CHAT_POSTGRES_DSN
        user = quote_plus(cls.CHAT_POSTGRES_USER)
        auth = f"{user}:{quote_plus(cls.CHAT_POSTGRES_PASSWORD)}" if cls.CHAT_POSTGRES_PASSWORD else user
        db = quote_plus(cls.CHAT_POSTGRES_DB)
        dsn = f"postgresql://{auth}@{cls.CHAT_POSTGRES_HOST}:{cls.CHAT_POSTGRES_PORT}/{db}"
        if cls.CHAT_POSTGRES_SSLMODE:
            dsn += f"?sslmode={quote_plus(cls.CHAT_POSTGRES_SSLMODE)}"
        return dsn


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
            params["enable_nonstream"] = not settings.RTC_ASR_FAST_TURN
            if settings.RTC_ASR_FAST_TURN:
                return {
                    "Provider": "volcano",
                    "ProviderParams": params,
                    "VADConfig": {"SilenceTime": settings.RTC_ASR_SILENCE_MS, "ForceEnd": True},
                }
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
