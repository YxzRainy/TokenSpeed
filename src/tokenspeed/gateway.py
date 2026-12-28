"""Local access tokens for configured upstreams; raw keys are shown exactly once."""

import asyncio
import hashlib
import hmac
import json
import math
import secrets
import time
import uuid
from collections import deque
from copy import deepcopy
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from tokenspeed.agents import utc_now
from tokenspeed.proxy import MAX_REQUEST_BYTES, _local_target, forward

router = APIRouter()
MAX_GATEWAY_TOKENS = 1000
ENDPOINTS = {
    "chat/completions": "chat_completions",
    "responses": "responses",
    "messages": "anthropic",
}


class GatewayTokenInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    connection_id: str = Field(min_length=1, max_length=200)
    allowed_models: list[str] = Field(default_factory=list, max_length=100)
    requests_per_minute: int = Field(default=60, ge=1, le=600)
    max_concurrency: int = Field(default=4, ge=1, le=32)
    expires_at: datetime | None = None

    @field_validator("name")
    @classmethod
    def nonempty_name(cls, value):
        if not value.strip():
            raise ValueError("Token 名称不能为空")
        return value.strip()

    @field_validator("allowed_models")
    @classmethod
    def valid_models(cls, value):
        models = []
        for model in value:
            model = model.strip()
            if not model or len(model) > 200 or any(ord(char) < 32 for char in model):
                raise ValueError("模型 ID 需要 1–200 个字符，不能包含控制字符")
            if model not in models:
                models.append(model)
        return models

    @field_validator("expires_at")
    @classmethod
    def future_expiry(cls, value):
        if value is not None:
            if value.tzinfo is None:
                raise ValueError("有效期必须包含时区")
            if value <= datetime.now(UTC):
                raise ValueError("有效期必须晚于当前时间")
        return value


class GatewayTokenUpdate(BaseModel):
    enabled: bool


class GatewayError(HTTPException):
    """An inference error that is rendered in the common OpenAI error shape."""


def _error_response(exc: HTTPException) -> JSONResponse:
    category = (
        "authentication_error"
        if exc.status_code == 401
        else "rate_limit_error"
        if exc.status_code == 429
        else "invalid_request_error"
        if exc.status_code < 500
        else "upstream_error"
    )
    return JSONResponse(
        {"error": {"message": str(exc.detail), "type": category, "code": exc.status_code}},
        status_code=exc.status_code,
        headers={"Cache-Control": "no-store", **(exc.headers or {})},
    )


def _tokens(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class GatewayLease:
    def __init__(self, registry, item_id):
        self.registry = registry
        self.item_id = item_id
        self.released = False
        self.completed = False

    def release(self):
        if not self.released:
            self.released = True
            active = self.registry._active
            active[self.item_id] = max(0, active.get(self.item_id, 0) - 1)

    async def complete(self, measurement):
        if self.completed:
            return
        self.completed = True
        await self.registry.record(self.item_id, measurement)


class GatewayRegistry:
    def __init__(self, store, bus):
        self.store = store
        self.bus = bus
        self._tokens = {item["id"]: item for item in store.list("gateway_token")}
        self._active: dict[str, int] = {}
        self._starts: dict[str, deque] = {}
        self._writes: dict[str, asyncio.Lock] = {}

    def public(self, item):
        fields = (
            "id",
            "name",
            "connection_id",
            "connection_name",
            "protocol",
            "source_kind",
            "allowed_models",
            "requests_per_minute",
            "max_concurrency",
            "expires_at",
            "enabled",
            "created_at",
            "last_used_at",
            "stats",
        )
        result = {field: deepcopy(item.get(field)) for field in fields}
        result["active_requests"] = self._active.get(item["id"], 0)
        return result

    async def persist(self, item_id):
        lock = self._writes.setdefault(item_id, asyncio.Lock())
        async with lock:
            # Snapshot inside the serialized writer so an earlier queued write
            # cannot undo a revocation or overwrite newer counters.
            item = deepcopy(self._tokens[item_id])
            await asyncio.to_thread(self.store.put, "gateway_token", item)

    async def create(self, body, connection):
        if len(self._tokens) >= MAX_GATEWAY_TOKENS:
            raise HTTPException(409, "访问 Token 已达本机上限")
        if connection.get("source_kind") in {"codex_cli", "qoder_cli"} and (
            body.allowed_models and body.allowed_models != [connection["model"]]
        ):
            raise HTTPException(422, "订阅桥接的 Token 仅开放所选订阅模型")
        raw = "ts_" + secrets.token_urlsafe(32)
        item = {
            "id": uuid.uuid4().hex,
            "name": body.name,
            "connection_id": connection["id"],
            "connection_name": connection["name"],
            "protocol": connection["protocol"],
            "source_kind": connection.get("source_kind", "api"),
            "allowed_models": body.allowed_models or [connection["model"]],
            "requests_per_minute": body.requests_per_minute,
            "max_concurrency": body.max_concurrency,
            "expires_at": body.expires_at.isoformat() if body.expires_at else None,
            "enabled": True,
            "created_at": utc_now(),
            "last_used_at": None,
            "token_hash": hashlib.sha256(raw.encode("ascii")).hexdigest(),
            "stats": {
                "request_count": 0,
                "success_count": 0,
                "error_count": 0,
                "input_tokens": None,
                "output_tokens": None,
                "known_usage_samples": 0,
                "unknown_usage_samples": 0,
            },
        }
        self._tokens[item["id"]] = item
        try:
            await self.persist(item["id"])
        except Exception:
            self._tokens.pop(item["id"], None)
            raise
        return {**self.public(item), "token": raw}

    async def update(self, item_id, enabled):
        item = self._tokens.get(item_id)
        if not item:
            raise HTTPException(404, "访问 Token 不存在")
        item["enabled"] = enabled
        await self.persist(item_id)
        return self.public(item)

    def authenticate(self, request):
        authorization = request.headers.get("authorization", "")
        alternate = request.headers.get("x-api-key", "")
        scheme, _, credential = authorization.partition(" ")
        raw = credential.strip() if scheme.lower() == "bearer" else ""
        if not authorization:
            raw = alternate
        if authorization and alternate and alternate != raw:
            raw = ""
        if not raw or len(raw) > 512 or not raw.isascii():
            raise GatewayError(401, "访问 Token 无效", headers={"WWW-Authenticate": "Bearer"})
        digest = hashlib.sha256(raw.encode("ascii")).hexdigest()
        item = next(
            (
                item
                for item in self._tokens.values()
                if hmac.compare_digest(item["token_hash"], digest)
            ),
            None,
        )
        if not item or not item["enabled"]:
            raise GatewayError(
                401, "访问 Token 无效或已停用", headers={"WWW-Authenticate": "Bearer"}
            )
        expiry = item.get("expires_at")
        if expiry and datetime.fromisoformat(expiry) <= datetime.now(UTC):
            raise GatewayError(401, "访问 Token 已过期", headers={"WWW-Authenticate": "Bearer"})
        return item

    def reserve(self, item):
        item_id = item["id"]
        starts = self._starts.setdefault(item_id, deque())
        now = time.monotonic()
        while starts and starts[0] <= now - 60:
            starts.popleft()
        if len(starts) >= item["requests_per_minute"]:
            retry = max(1, math.ceil(60 - (now - starts[0])))
            raise GatewayError(
                429, "已达到此 Token 的每分钟请求上限", headers={"Retry-After": str(retry)}
            )
        if self._active.get(item_id, 0) >= item["max_concurrency"]:
            raise GatewayError(429, "已达到此 Token 的并发上限", headers={"Retry-After": "1"})
        starts.append(now)
        self._active[item_id] = self._active.get(item_id, 0) + 1
        item["last_used_at"] = utc_now()
        item["stats"]["request_count"] += 1
        return GatewayLease(self, item_id)

    async def record(self, item_id, measurement):
        item = self._tokens[item_id]
        stats = item["stats"]
        stats["success_count" if measurement.get("status") == "success" else "error_count"] += 1
        known_input = _tokens(measurement.get("input_tokens"))
        known_output = _tokens(measurement.get("output_tokens"))
        for field, value in (("input_tokens", known_input), ("output_tokens", known_output)):
            if value is not None:
                stats[field] = (stats[field] or 0) + value
        known = known_input is not None and known_output is not None
        stats["known_usage_samples" if known else "unknown_usage_samples"] += 1
        await self.persist(item_id)
        self.bus.publish({"type": "gateway.updated"})


@router.get("/api/gateway/tokens")
async def list_tokens(request: Request):
    registry = request.app.state.gateway
    return [registry.public(item) for item in reversed(list(registry._tokens.values()))]


@router.post("/api/gateway/tokens", status_code=201)
async def create_token(body: GatewayTokenInput, request: Request):
    state = request.app.state
    connection = await asyncio.to_thread(state.store.get, "connection", body.connection_id)
    if not connection:
        raise HTTPException(404, "请先保存渠道，再创建访问 Token")
    return await state.gateway.create(body, connection)


@router.patch("/api/gateway/tokens/{item_id}")
async def update_token(item_id: str, body: GatewayTokenUpdate, request: Request):
    return await request.app.state.gateway.update(item_id, body.enabled)


async def _connection(request, token):
    connection = await asyncio.to_thread(
        request.app.state.store.get, "connection", token["connection_id"]
    )
    if not connection:
        raise GatewayError(410, "此 Token 绑定的渠道已删除")
    return connection


@router.get("/gateway/v1/models")
async def gateway_models(request: Request):
    try:
        token = request.app.state.gateway.authenticate(request)
        await _connection(request, token)
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {"id": model, "object": "model", "owned_by": "tokenspeed"}
                    for model in token["allowed_models"]
                ],
            },
            headers={"Cache-Control": "no-store"},
        )
    except HTTPException as exc:
        return _error_response(exc)


@router.post("/gateway/v1/{path:path}")
async def gateway_forward(path: str, request: Request):
    lease = None
    try:
        registry = request.app.state.gateway
        token = registry.authenticate(request)
        connection = await _connection(request, token)
        if path not in ENDPOINTS:
            raise GatewayError(404, "网关只支持模型生成接口")
        if connection["protocol"] != ENDPOINTS[path]:
            raise GatewayError(422, "请求协议与 Token 绑定渠道不匹配，请使用对应接口")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_REQUEST_BYTES:
                raise GatewayError(413, "请求超过 32 MiB")
            data.extend(chunk)
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError):
            raise GatewayError(400, "请求不是有效 JSON") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
            raise GatewayError(422, "请提供模型 ID")
        if payload["model"] not in token["allowed_models"]:
            raise GatewayError(403, "此 Token 未开放该模型")
        key = await asyncio.to_thread(request.app.state.store.credential, connection)
        if not key and not _local_target(connection["base_url"]):
            raise GatewayError(422, "渠道没有可用的上游密钥，请在设置中保存 API Key")
        if key and (not key.isascii() or any(ord(char) < 32 or ord(char) == 127 for char in key)):
            raise GatewayError(422, "上游密钥格式无效，请检查渠道配置")
        # Management can revoke the token while a slow keychain lookup is in flight.
        token = registry.authenticate(request)
        lease = registry.reserve(token)
        request.state.gateway_context = {
            "body": bytes(data),
            "key": key,
            "connection": connection,
            "on_complete": lease.complete,
            "on_release": lease.release,
        }
        response = await forward(connection["id"], "v1/" + path, request)
        response.headers["Cache-Control"] = "no-store"
        return response
    except HTTPException as exc:
        if lease:
            lease.release()
            await lease.complete({"status": "error"})
        return _error_response(exc)
    except BaseException:
        if lease:
            lease.release()
            # Request cancellation must not leave capacity occupied or retain a body.
            completion = asyncio.create_task(lease.complete({"status": "error"}))
            request.app.state.observer_tasks.add(completion)
            completion.add_done_callback(request.app.state.observer_tasks.discard)
        raise
