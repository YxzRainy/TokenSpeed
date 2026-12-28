"""Bounded model-list discovery without generating content or retaining credentials."""

import json
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from tokenspeed.proxy import target_url

MAX_MODELS = 1000
MAX_PAGES = 5
MAX_PAGE_BYTES = 2 * 1024 * 1024


async def discover_models(connection: dict, key: str | None) -> dict:
    if key and any(not 32 <= ord(char) <= 126 for char in key):
        raise HTTPException(422, "API Key 格式无效，请检查是否包含中文或控制字符")
    anthropic = connection["protocol"] == "anthropic"
    headers = {"Accept": "application/json"}
    if anthropic:
        headers["anthropic-version"] = "2023-06-01"
    if key:
        headers["x-api-key" if anthropic else "Authorization"] = (
            key if anthropic else f"Bearer {key}"
        )
    url = target_url(connection["base_url"], "v1/models")
    models: dict[str, dict] = {}
    cursors: set[str] = set()
    params: dict[str, str | int] = {"limit": 200} if anthropic else {}
    truncated = False
    try:
        async with httpx.AsyncClient(
            timeout=10,
            verify=True,
            follow_redirects=False,
            trust_env=urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"},
        ) as client:
            for page in range(MAX_PAGES):
                async with client.stream("GET", url, headers=headers, params=params) as response:
                    if not response.is_success:
                        detail = (
                            "认证失败，请检查 API Key"
                            if response.status_code in {401, 403}
                            else "此渠道不提供模型列表，可手动填写模型 ID"
                            if response.status_code in {404, 405}
                            else "模型列表请求失败，请稍后重试"
                        )
                        raise HTTPException(502, f"{detail}（HTTP {response.status_code}）")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > MAX_PAGE_BYTES:
                            raise HTTPException(502, "模型列表响应过大，请手动填写模型 ID")
                        content.extend(chunk)
                try:
                    payload = json.loads(content)
                except (ValueError, UnicodeError):
                    raise HTTPException(502, "模型列表不是有效 JSON，可手动填写模型 ID") from None
                if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                    raise HTTPException(502, "模型列表格式不受支持，可手动填写模型 ID")
                for item in payload["data"]:
                    if not isinstance(item, dict):
                        continue
                    identifier = item.get("id")
                    if (
                        not isinstance(identifier, str)
                        or not identifier.strip()
                        or len(identifier) > 200
                        or any(ord(char) < 32 for char in identifier)
                        or (key and key in identifier)
                    ):
                        continue
                    identifier = identifier.strip()
                    if identifier in models:
                        continue
                    if len(models) >= MAX_MODELS:
                        truncated = True
                        break
                    model = {"id": identifier}
                    name = item.get("display_name") or item.get("name")
                    if isinstance(name, str) and name.strip() and not (key and key in name):
                        model["name"] = "".join(char for char in name if ord(char) >= 32)[:200]
                    models[identifier] = model
                if truncated:
                    break
                if not anthropic or payload.get("has_more") is not True:
                    break
                cursor = payload.get("last_id")
                if not isinstance(cursor, str) or not cursor or cursor in cursors:
                    truncated = True
                    break
                cursors.add(cursor)
                params["after_id"] = cursor
                if page == MAX_PAGES - 1:
                    truncated = True
    except httpx.TimeoutException:
        raise HTTPException(504, "获取模型列表超时，请检查网络或手动填写模型 ID") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise HTTPException(502, "无法获取模型列表，请检查地址和网络") from None
    return {"models": list(models.values()), "count": len(models), "truncated": truncated}
