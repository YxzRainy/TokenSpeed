"""Private subprocess entrypoint for the optional, pinned GuideLLM runtime.

All inputs arrive on stdin.  Output contains numeric statistics only.  Importing
this module for contract tests does not import GuideLLM or its heavy dependencies.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import sys
import time
import uuid
from typing import Any
from urllib.parse import parse_qsl, urlsplit


def build_spec(payload: dict[str, Any]) -> dict[str, Any]:
    """Build a cloud-compatible public Backend/Profile specification."""
    connection, config = payload["connection"], payload["config"]
    protocol = connection["protocol"]
    if protocol not in {"chat_completions", "responses"}:
        raise ValueError("Unsupported protocol")
    url = urlsplit(connection["base_url"])
    if url.scheme not in {"http", "https"} or not url.netloc:
        raise ValueError("Invalid upstream URL")
    suffix = "/responses" if protocol == "responses" else "/chat/completions"
    path = url.path.rstrip("/") or "/v1"
    if not path.endswith(suffix):
        path += suffix
    request_format = "/v1" + suffix
    body: dict[str, Any] = {}
    if protocol == "chat_completions":
        parameter = connection.get("max_tokens_parameter", "max_tokens")
        if parameter not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("Invalid token parameter")
        body["max_completion_tokens"] = None
        body["max_tokens"] = None
        body[parameter] = int(config["max_tokens"])
        body["stream_options"] = {"include_usage": True, "continuous_usage_stats": None}
        if not connection.get("include_usage", True):
            body["stream_options"] = None
    else:
        body.update(max_output_tokens=int(config["max_tokens"]), store=False)
    if connection.get("send_temperature", True) and config.get("temperature") is not None:
        body["temperature"] = float(config["temperature"])
    repetitions = int(config.get("repetitions", 5))
    concurrency = int(config.get("concurrency", 1))
    seconds = float(config.get("duration_seconds", 30))
    if not (1 <= repetitions <= 1000 and 1 <= concurrency <= 32 and 1 <= seconds <= 3600):
        raise ValueError("Out-of-range run limits")
    return {
        "backend": {
            "kind": "openai_http",
            "target": f"{url.scheme}://{url.netloc}",
            "model": connection["model"],
            "request_format": request_format,
            "api_routes": {request_format: path.lstrip("/")},
            "api_key": payload.get("api_key"),
            "verify": True,
            "validate_backend": False,
            "stream": True,
            "follow_redirects": False,
            "http2": False,
            "timeout": float(config.get("timeout_seconds", 120)),
            "timeout_connect": 15,
            "extras": {"body": body, "params": dict(parse_qsl(url.query))},
        },
        "profile": {"kind": "concurrent", "streams": [concurrency]},
        "constraints": {
            "max_requests": {"count": repetitions},
            "max_duration": {"seconds": seconds},
        },
        "prompt": str(config["prompt"]),
        "repetitions": repetitions,
    }


class RequestSource:
    """Finite, serializable request graphs with a metadata-only info property."""

    def __init__(self, prompt: str, repetitions: int):
        self.prompt = prompt
        self.repetitions = repetitions

    @property
    def info(self) -> dict[str, Any]:
        return {
            "kind": "tokenspeed_in_memory",
            "count": self.repetitions,
            "input_characters": len(self.prompt),
        }

    def __iter__(self):
        from guidellm.scheduler.schemas import (
            GenerativeConversationGraph,
            GenerativeConversationNode,
        )
        from guidellm.schemas import GenerationRequest

        for _ in range(self.repetitions):
            request_id = str(uuid.uuid4())
            request = GenerationRequest(
                request_id=request_id, columns={"text_column": [self.prompt]}
            )
            yield GenerativeConversationGraph(
                graph_id=request_id,
                nodes={
                    request_id: GenerativeConversationNode(
                        node_id=request_id, agent_id="tokenspeed", request=request
                    )
                },
            )


def numeric_tree(value: Any) -> Any:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        return [numeric_tree(item) for item in value]
    if isinstance(value, dict):
        return {key: numeric_tree(item) for key, item in value.items()}
    return None


async def execute(payload: dict[str, Any], output) -> dict[str, Any]:
    """Reuse public GuideLLM scheduling and compilation without a tokenizer."""
    from guidellm import configure_logger
    from guidellm.backends import Backend
    from guidellm.benchmark.benchmarker import Benchmarker
    from guidellm.benchmark.profiles import ProfileFactory
    from guidellm.benchmark.progress import BenchmarkerProgress
    from guidellm.benchmark.schemas import GenerativeBenchmark, GenerativeBenchmarkAccumulator
    from guidellm.scheduler import ConstraintsInitializerFactory, NonDistributedEnvironment
    from guidellm.schemas.backends import OpenAIHTTPBackendArgs
    from guidellm.schemas.benchmark import TransientPhaseConfig
    from guidellm.schemas.benchmark.profiles import ConcurrentProfileArgs
    from guidellm.schemas.scheduler import MaxDurationConstraintArgs, MaxRequestsConstraintArgs
    from guidellm.settings import LoggingSettings

    configure_logger(LoggingSettings(console_log_level=None, log_file_level=None))
    spec = build_spec(payload)

    class Progress(BenchmarkerProgress):
        def __init__(self):
            super().__init__()
            self.last_update = 0.0

        async def on_initialize(self, profile):
            return None

        async def on_benchmark_start(self, strategy):
            return None

        async def on_benchmark_update(self, accumulator, scheduler_state):
            now = time.monotonic()
            if now - self.last_update >= 0.5:
                self.last_update = now
                output.write(
                    json.dumps(
                        {"type": "progress", "completed": scheduler_state.processed_requests}
                    )
                    + "\n"
                )
                output.flush()

        async def on_benchmark_complete(self, benchmark):
            return None

        async def on_finalize(self):
            return None

    backend = Backend.create(OpenAIHTTPBackendArgs.model_validate(spec["backend"]))
    profile = ProfileFactory.create(
        ConcurrentProfileArgs.model_validate(spec["profile"]),
        random_seed=42,
        constraints={
            "max_requests": ConstraintsInitializerFactory.create(
                MaxRequestsConstraintArgs(**spec["constraints"]["max_requests"])
            ),
            "max_duration": ConstraintsInitializerFactory.create(
                MaxDurationConstraintArgs(**spec["constraints"]["max_duration"])
            ),
        },
    )
    benchmarks = []
    successful = 0
    benchmarker = Benchmarker()
    async for benchmark in benchmarker.run(
        accumulator_class=GenerativeBenchmarkAccumulator,
        benchmark_class=GenerativeBenchmark,
        requests=RequestSource(spec["prompt"], spec["repetitions"]),
        backend=backend,
        profile=profile,
        environment=NonDistributedEnvironment(),
        warmup=TransientPhaseConfig(),
        cooldown=TransientPhaseConfig(),
        sample_size=0,
        prefer_response_metrics=True,
        progress=Progress(),
        warnings=[],
    ):
        raw = benchmark.model_dump(mode="json", include={"metrics", "scheduler_metrics"})
        benchmarks.append(numeric_tree(raw))
        successful += benchmark.scheduler_metrics.requests_made.successful
    return {
        "type": "result",
        "status": "success" if successful else "error",
        "error_code": None if successful else "requests_failed",
        "report": {"benchmarks": benchmarks},
    }


def main() -> int:
    output = sys.stdout
    try:
        line = sys.stdin.buffer.readline(1024 * 1024 + 1)
        if len(line) > 1024 * 1024:
            raise ValueError("Input too large")
        payload = json.loads(line)
        # Third-party console output must never enter the result channel.
        with contextlib.redirect_stdout(sys.stderr):
            result = asyncio.run(execute(payload, output))
    except ImportError:
        result = {"type": "result", "status": "error", "error_code": "dependencies_missing"}
    except (ValueError, TypeError, KeyError):
        result = {"type": "result", "status": "error", "error_code": "invalid_config"}
    except Exception:
        result = {"type": "result", "status": "error", "error_code": "execution_failed"}
    output.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
    output.flush()
    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
