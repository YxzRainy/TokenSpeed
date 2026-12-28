"""Protocol contract tests for token counting, timing, and streaming failures."""

import asyncio
import json

import httpx
import pytest

from tokenspeed.engine import (
    MAX_EVENT_BYTES,
    StreamMeter,
    endpoint_url,
    perform_request,
    request_payload,
)


def sse(payload, event=None, crlf=False):
    sep = "\r\n" if crlf else "\n"
    prefix = f"event: {event}{sep}" if event else ""
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return (prefix + f"data: {text}{sep}{sep}").encode()


def test_chat_waits_for_meaningful_delta_and_uses_reported_tokens():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed(b": ping\n\n", now_ns=100_000_000)
    meter.feed(
        sse({"choices": [{"delta": {"role": "assistant", "content": ""}}]}), now_ns=200_000_000
    )
    events = meter.feed(
        sse({"id": "chat-1", "choices": [{"delta": {"reasoning_content": "先想"}}]}),
        now_ns=400_000_000,
    )
    meter.feed(sse({"choices": [{"delta": {"content": "你好世界"}}]}), now_ns=700_000_000)
    meter.feed(
        sse(
            {
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 9,
                    "completion_tokens": 100,
                    "completion_tokens_details": {"reasoning_tokens": 30},
                },
            }
        ),
        now_ns=1_900_000_000,
    )
    meter.feed(sse("[DONE]"), now_ns=2_000_000_000)
    result = meter.finish(now_ns=2_000_000_000)
    assert result["status"] == "success"
    assert result["ttft_ms"] == 400
    assert result["first_text_ms"] == 700
    assert result["duration_ms"] == 2000
    assert result["avg_tps"] == 50
    assert result["output_tokens"] == 100
    assert result["reasoning_tokens"] == 30
    assert result["text_chars"] == 4
    assert result["reasoning_chars"] == 2
    assert result["stream_events"] == 4
    assert result["streaming_tps"] is None
    assert events == [{"kind": "reasoning", "delta": "先想", "elapsed_ms": 400}]
    assert "你好" not in repr(vars(meter))


def test_unicode_split_every_byte_and_crlf():
    meter = StreamMeter("chat_completions", start_ns=0)
    payload = sse({"choices": [{"delta": {"content": "科学 🛰️"}}]}, crlf=True) + sse(
        "[DONE]", crlf=True
    )
    events = []
    for byte in payload:
        events.extend(meter.feed(bytes([byte]), now_ns=100_000_000))
    result = meter.finish(now_ns=1_000_000_000)
    assert result["status"] == "success"
    assert result["text_chars"] == len("科学 🛰️")
    assert events[0]["delta"] == "科学 🛰️"
    assert result["output_tokens"] is None
    assert result["avg_tps"] is None
    assert result["token_source"] == "missing"


def test_multiline_sse_and_terminal_without_final_newline():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed(
        b'data: {"choices":\ndata: [{"delta":{"content":"x"}}]}\n\ndata: [DONE]', now_ns=100_000_000
    )
    result = meter.finish(now_ns=1_000_000_000)
    assert result["status"] == "success"
    assert result["text_chars"] == 1


def test_finish_reason_is_a_valid_chat_terminal():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed(sse({"choices": [{"delta": {}, "finish_reason": "length"}]}), now_ns=1)
    result = meter.finish(now_ns=2)
    assert result["status"] == "success"
    assert result["finish_reason"] == "length"


def test_cut_off_stream_is_incomplete_even_when_some_text_arrived():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed(sse({"choices": [{"delta": {"content": "partial"}}]}), now_ns=10)
    result = meter.finish(now_ns=20)
    assert result["status"] == "incomplete"
    assert result["avg_tps"] is None


def test_tool_arguments_count_as_generation_but_not_visible_text():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed(
        sse(
            {
                "choices": [
                    {"delta": {"tool_calls": [{"function": {"name": "search", "arguments": "{"}}]}}
                ]
            }
        ),
        now_ns=200_000_000,
    )
    result = meter.finish(status="cancelled", now_ns=1_000_000_000)
    assert result["status"] == "cancelled"
    assert result["ttft_ms"] == 200
    assert result["first_text_ms"] is None
    assert result["text_chars"] == 0
    assert result["tool_chars"] == 7


def test_anthropic_usage_is_cumulative_and_cached_fields_are_separate():
    meter = StreamMeter("anthropic", start_ns=0)
    meter.feed(
        sse(
            {
                "type": "message_start",
                "message": {
                    "id": "msg-1",
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 1,
                        "cache_read_input_tokens": 100,
                        "cache_creation_input_tokens": 30,
                    },
                },
            }
        ),
        now_ns=1,
    )
    meter.feed(
        sse(
            {
                "type": "content_block_delta",
                "delta": {"type": "thinking_delta", "thinking": "think"},
            }
        ),
        now_ns=100_000_000,
    )
    meter.feed(
        sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "正文"}}),
        now_ns=200_000_000,
    )
    for count in [8, 20]:
        meter.feed(
            sse(
                {
                    "type": "message_delta",
                    "usage": {"output_tokens": count},
                    "delta": {"stop_reason": "end_turn"},
                }
            ),
            now_ns=500_000_000,
        )
    meter.feed(sse({"type": "message_stop"}), now_ns=1_000_000_000)
    result = meter.finish(now_ns=1_000_000_000)
    assert result["status"] == "success"
    assert result["input_tokens"] == 10
    assert result["output_tokens"] == 20
    assert result["cache_read_tokens"] == 100
    assert result["cache_creation_tokens"] == 30
    assert result["avg_tps"] == 20
    assert result["ttft_ms"] == 100
    assert result["first_text_ms"] == 200


def test_anthropic_requires_message_stop():
    meter = StreamMeter("anthropic", start_ns=0)
    meter.feed(
        sse(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 20},
            }
        ),
        now_ns=1,
    )
    assert meter.finish(now_ns=2)["status"] == "incomplete"


def test_responses_usage_and_separate_reasoning_and_tool_channels():
    meter = StreamMeter("responses", start_ns=0)
    meter.feed(sse({"type": "response.created", "response": {"id": "resp-1"}}), now_ns=10)
    meter.feed(
        sse({"type": "response.reasoning_summary_text.delta", "delta": "先思考"}),
        now_ns=100_000_000,
    )
    meter.feed(
        sse({"type": "response.function_call_arguments.delta", "delta": '{"x":1}'}),
        now_ns=200_000_000,
    )
    meter.feed(sse({"type": "response.output_text.delta", "delta": "answer"}), now_ns=300_000_000)
    meter.feed(
        sse(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp-1",
                    "usage": {
                        "input_tokens": 17,
                        "output_tokens": 40,
                        "output_tokens_details": {"reasoning_tokens": 20},
                        "input_tokens_details": {"cached_tokens": 12},
                    },
                },
            }
        ),
        now_ns=1_000_000_000,
    )
    result = meter.finish(now_ns=1_000_000_000)
    assert result["status"] == "success"
    assert result["avg_tps"] == 40
    assert result["reasoning_tokens"] == 20
    assert result["cache_read_tokens"] == 12
    assert result["tool_chars"] == 7
    assert result["ttft_ms"] == 100
    assert result["first_text_ms"] == 300
    assert result["response_id"] == "resp-1"


@pytest.mark.parametrize(
    "kind,status", [("response.failed", "error"), ("response.incomplete", "incomplete")]
)
def test_responses_terminal_failure_is_not_success(kind, status):
    meter = StreamMeter("responses", start_ns=0)
    meter.feed(
        sse(
            {
                "type": kind,
                "response": {"error": {"message": "SECRET PROMPT"}, "usage": {"output_tokens": 12}},
            }
        ),
        now_ns=1,
    )
    result = meter.finish(now_ns=2)
    assert result["status"] == status
    assert "SECRET" not in json.dumps(result)


def test_error_payload_is_not_returned_or_stored():
    meter = StreamMeter("anthropic", start_ns=0)
    meter.feed(sse({"type": "error", "error": {"message": "api-key-secret prompt-text"}}), now_ns=1)
    result = meter.finish(now_ns=2)
    assert result["status"] == "error"
    assert "api-key-secret" not in repr(vars(meter))
    assert "prompt-text" not in json.dumps(result)


def test_parser_memory_is_bounded_for_unterminated_event():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed(b"data: " + b"x" * (MAX_EVENT_BYTES + 1), now_ns=1)
    assert len(meter._buffer) == 0
    assert meter.finish(now_ns=2)["status"] == "error"


def test_bad_shapes_and_oversized_identifiers_do_not_escape_parser():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed(sse({"id": "x" * 10000, "choices": [{"delta": {"tool_calls": 17}}]}), now_ns=1)
    result = meter.finish(now_ns=2)
    assert result["status"] == "error"
    assert len(result["response_id"]) == 256


def test_zero_usage_is_known_and_bad_usage_is_unknown():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed(sse({"choices": [], "usage": {"completion_tokens": 0}}) + sse("[DONE]"), now_ns=1)
    assert meter.finish(now_ns=1_000_000_000)["avg_tps"] == 0
    other = StreamMeter("chat_completions", start_ns=0)
    other.feed(sse({"choices": [], "usage": {"completion_tokens": True}}) + sse("[DONE]"), now_ns=1)
    assert other.finish(now_ns=2)["output_tokens"] is None


def test_nonstreaming_does_not_invent_ttft():
    meter = StreamMeter("chat_completions", start_ns=0)
    meter.feed_json(
        {
            "id": "x",
            "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
            "usage": {"completion_tokens": 10},
        },
        now_ns=500_000_000,
    )
    result = meter.finish(now_ns=1_000_000_000)
    assert result["status"] == "success"
    assert result["ttft_ms"] is None
    assert result["first_text_ms"] is None
    assert result["text_chars"] == 5
    assert result["avg_tps"] == 10


@pytest.mark.parametrize(
    "base,protocol,expected",
    [
        (
            "https://api.example.com",
            "chat_completions",
            "https://api.example.com/v1/chat/completions",
        ),
        ("https://api.example.com/v1/", "responses", "https://api.example.com/v1/responses"),
        (
            "https://api.example.com/prefix/v1",
            "anthropic",
            "https://api.example.com/prefix/v1/messages",
        ),
        ("https://api.example.com/v1/messages", "anthropic", "https://api.example.com/v1/messages"),
    ],
)
def test_endpoint_join(base, protocol, expected):
    assert endpoint_url(base, protocol) == expected


def test_request_builder_uses_portable_parameters():
    connection = {
        "protocol": "chat_completions",
        "model": "m",
        "max_tokens_parameter": "max_completion_tokens",
        "send_temperature": False,
    }
    body = request_payload(connection, {"prompt": "hello", "max_tokens": 200, "temperature": 0.2})
    assert body["max_completion_tokens"] == 200
    assert body["stream_options"] == {"include_usage": True}
    assert "temperature" not in body
    assert "ignore_eos" not in body
    assert "continuous_usage_stats" not in repr(body)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks, delay=0):
        self.chunks = chunks
        self.delay = delay

    async def __aiter__(self):
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield chunk


def connection(protocol="chat_completions"):
    return {
        "id": "channel-1",
        "name": "测试",
        "base_url": "https://provider.invalid/v1",
        "model": "test-model",
        "protocol": protocol,
    }


def config(client, **kwargs):
    return {
        "prompt": "PRIVATE PROMPT",
        "max_tokens": 100,
        "temperature": 0.2,
        "timeout_seconds": 10,
        "http_client": client,
        **kwargs,
    }


@pytest.mark.asyncio
async def test_http_request_reads_stream_and_final_usage_without_leaking_content():
    captured = []
    events = []

    def handler(request):
        captured.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "x-request-id": "upstream-1"},
            stream=Chunks(
                [
                    sse({"choices": [{"delta": {"content": "PRIVATE OUTPUT"}}]}),
                    sse({"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 40}}),
                    sse("[DONE]"),
                ]
            ),
        )

    async def emit(event):
        events.append(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await perform_request(connection(), "SECRET KEY", config(client), emit)
    assert result["status"] == "success"
    assert result["output_tokens"] == 40
    assert result["server_request_id"] == "upstream-1"
    assert result["source"] == "native"
    assert captured[0].headers["authorization"] == "Bearer SECRET KEY"
    assert str(captured[0].url).endswith("/v1/chat/completions")
    assert "PRIVATE" not in json.dumps(result)
    assert events[0]["type"] == "request.started"
    assert events[-1]["type"] == "request.completed"
    assert any(e.get("text_delta") == "PRIVATE OUTPUT" for e in events)


@pytest.mark.asyncio
async def test_429_is_one_attempt_and_does_not_expose_server_error_body():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(429, json={"error": "SECRET KEY PRIVATE PROMPT"})

    async def emit(event):
        return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await perform_request(connection(), "SECRET KEY", config(client), emit)
    assert calls == 1
    assert result["status"] == "error"
    assert result["http_status"] == 429
    assert result["error"] == "上游返回 HTTP 429"
    assert "SECRET" not in json.dumps(result)


@pytest.mark.asyncio
async def test_total_request_timeout_and_cancellation_return_measurements():
    def handler(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Chunks([sse("[DONE]")], delay=1),
        )

    async def emit(event):
        return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        timed = await perform_request(
            connection(), None, config(client, timeout_seconds=0.01), emit
        )
        assert timed["status"] == "error"
        assert timed["error"] == "请求超时"
        task = asyncio.create_task(perform_request(connection(), None, config(client), emit))
        await asyncio.sleep(0.01)
        task.cancel()
        cancelled = await task
        assert cancelled["status"] == "cancelled"


@pytest.mark.asyncio
async def test_nonstreaming_fallback_is_not_marked_as_streaming_ttft():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "type": "message",
                "content": [{"type": "text", "text": "你好"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 2},
            },
        )

    async def emit(event):
        return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await perform_request(connection("anthropic"), None, config(client), emit)
    assert result["status"] == "success"
    assert result["ttft_ms"] is None
    assert result["text_chars"] == 2
