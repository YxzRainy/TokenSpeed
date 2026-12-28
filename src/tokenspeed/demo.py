"""Explicit local synthetic streams for trying the app without API credentials."""

import asyncio
import json
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

router = APIRouter(prefix="/mock")


def demo_connections(origin: str) -> list[dict]:
    return [
        {
            "id": f"demo-{protocol}",
            "name": f"本地模拟 · {label}",
            "base_url": f"{origin}/mock/v1",
            "model": "tokenspeed-demo",
            "protocol": protocol,
            "api_key_env": "",
            "secret_storage": "session",
            "max_tokens_parameter": "max_tokens",
            "send_temperature": True,
            "is_demo": True,
        }
        for protocol, label in [
            ("chat_completions", "Chat"),
            ("responses", "Responses"),
            ("anthropic", "Anthropic"),
        ]
    ]


def sse(payload: dict, event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event else ""
    return (prefix + "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode()


@router.get("/v1/models")
async def models():
    return {
        "object": "list",
        "data": [
            {"id": identifier, "object": "model", "display_name": name}
            for identifier, name in (
                ("tokenspeed-demo", "本地模拟 · 标准"),
                ("tokenspeed-demo-fast", "本地模拟 · 快速"),
                ("tokenspeed-demo-slow", "本地模拟 · 慢速"),
            )
        ],
        "has_more": False,
    }


@router.post("/v1/{endpoint:path}")
async def completion(endpoint: str, request: Request):
    body = await request.json()
    protocol = (
        "responses"
        if endpoint == "responses"
        else "anthropic"
        if endpoint == "messages"
        else "chat_completions"
    )
    model = body.get("model", "tokenspeed-demo")
    # These synthetic profiles differ only in their known local delay.
    delay_scale = {"tokenspeed-demo-fast": 0.4, "tokenspeed-demo-slow": 1.8}.get(model, 1)
    request_id = "demo-" + uuid.uuid4().hex
    chunks = [
        "这是一个明确标注的本地模拟输出。",
        "用于检查界面、流式转发与计时。",
        "这些数字不代表任何真实模型的性能。",
        "一次流式事件可能包含许多个 token。",
        "最终用量来自模拟服务的固定统计。",
        "连接真实渠道后即可进行实际测速。",
    ]
    usage = {"input_tokens": 48, "output_tokens": 120}
    if not body.get("stream", False):
        if protocol == "anthropic":
            return {
                "id": request_id,
                "type": "message",
                "content": [{"type": "text", "text": "".join(chunks)}],
                "usage": usage,
                "stop_reason": "end_turn",
            }
        if protocol == "responses":
            return {
                "id": request_id,
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "".join(chunks)}],
                    }
                ],
                "usage": usage,
            }
        return {
            "id": request_id,
            "choices": [{"message": {"content": "".join(chunks)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 48, "completion_tokens": 120, "total_tokens": 168},
        }

    async def generate():
        yield b": synthetic local demo\n\n"
        await asyncio.sleep(0.18 * delay_scale)
        if protocol == "anthropic":
            yield sse(
                {
                    "type": "message_start",
                    "message": {
                        "id": request_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "usage": {"input_tokens": 48, "output_tokens": 0},
                    },
                },
                "message_start",
            )
            yield sse(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                "content_block_start",
            )
        elif protocol == "responses":
            yield sse(
                {
                    "type": "response.created",
                    "response": {"id": request_id, "status": "in_progress"},
                },
                "response.created",
            )
        else:
            yield sse({"id": request_id, "choices": [{"delta": {"role": "assistant"}, "index": 0}]})
        for text in chunks:
            await asyncio.sleep(0.12 * delay_scale)
            if protocol == "anthropic":
                yield sse(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": text},
                    },
                    "content_block_delta",
                )
            elif protocol == "responses":
                yield sse(
                    {"type": "response.output_text.delta", "delta": text},
                    "response.output_text.delta",
                )
            else:
                yield sse({"id": request_id, "choices": [{"index": 0, "delta": {"content": text}}]})
        if protocol == "anthropic":
            yield sse({"type": "content_block_stop", "index": 0}, "content_block_stop")
            yield sse(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 120},
                },
                "message_delta",
            )
            yield sse({"type": "message_stop"}, "message_stop")
        elif protocol == "responses":
            yield sse(
                {
                    "type": "response.completed",
                    "response": {"id": request_id, "status": "completed", "usage": usage},
                },
                "response.completed",
            )
        else:
            yield sse(
                {"id": request_id, "choices": [{"delta": {}, "index": 0, "finish_reason": "stop"}]}
            )
            yield sse(
                {
                    "id": request_id,
                    "choices": [],
                    "usage": {"prompt_tokens": 48, "completion_tokens": 120, "total_tokens": 168},
                }
            )
            yield b"data: [DONE]\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"x-request-id": request_id, "cache-control": "no-cache"},
    )
