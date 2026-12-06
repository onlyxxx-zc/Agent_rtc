import logging
import os

import httpx

log = logging.getLogger(__name__)


def _enabled() -> tuple[str, str]:
    base = os.getenv("SHOP_PLATFORM_URL", "").strip().rstrip("/")
    mode = os.getenv("SHOP_READ_MODE", "").strip()
    return base, mode


async def shop_context(query: str) -> str | None:
    """返回 None 表示没配置共享库。超时或失败时返回空字符串，让原有接待继续。"""
    base, _mode = _enabled()
    if not base:
        return None
    headers = {
        "Authorization": f"Bearer {os.getenv('SHOP_SERVICE_TOKEN', '')}",
        "X-Shop-Caller": "service",
    }
    try:
        async with httpx.AsyncClient(timeout=0.3) as client:
            response = await client.post(f"{base}/api/desk/advise", json={"query": query}, headers=headers)
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        log.warning("共享知识没有在 300 毫秒内返回: %s", type(exc).__name__)
        return ""
    return payload.get("reply") or ""


async def mirror_memory(owner_id: str, path: str, content: str) -> None:
    base, mode = _enabled()
    if not base or mode != "shared" or not owner_id or not path:
        return
    headers = {
        "Authorization": f"Bearer {os.getenv('SHOP_SERVICE_TOKEN', '')}",
        "X-Shop-Caller": "service",
    }
    try:
        async with httpx.AsyncClient(timeout=1.0) as client:
            await client.put(
                f"{base}/api/desk/memories",
                json={"scope": "customer", "external_ref": owner_id, "path": path, "body": content},
                headers=headers,
            )
    except Exception as exc:
        log.warning("顾客记忆没有写入共享库: %s", type(exc).__name__)
