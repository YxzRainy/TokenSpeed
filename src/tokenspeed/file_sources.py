"""Bounded local history readers. Only projected identities and metrics leave a reader."""

import io
import json
import math
import re
from collections import OrderedDict
from datetime import UTC, datetime
from itertools import islice

import zstandard

from tokenspeed.desktop_sources import DesktopMonitor, count, digest, stamp, text_id

MAX_BYTES = 16 * 1024 * 1024
MAX_FILES = 512
MAX_EVENTS = 8192


def obj(value):
    return value if isinstance(value, dict) else {}


def timestamp(value):
    if isinstance(value, str) and len(value) <= 64:
        try:
            when = datetime.fromisoformat(value)
            if when.tzinfo:
                return when.astimezone(UTC).isoformat()
        except (ValueError, OverflowError):
            pass
    return None


def model_id(value):
    if text_id(value) and re.fullmatch(r"[\w./:+@-]+", value):
        return value
    return None


class FileMonitor(DesktopMonitor):
    pattern = ""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.files = OrderedDict()

    def detect(self):
        super().detect()
        self.installed |= self.database.is_dir()

    def session_key(self, path):
        return path.stem

    def scan(self):
        with self.lock:
            self.source_available = False
            if not self.enabled:
                return []
            self.detect()
            self.last_scan_at = datetime.now(UTC).isoformat()
            self.read_error = False
            root = self.database
            if not root.is_dir():
                return []
            if any(p.is_symlink() for p in [root, *root.parents]):
                self.read_error = True
                return []
            candidates = []
            for path in islice(root.glob(self.pattern), MAX_FILES):
                if path.name.endswith(".checkpoints.jsonl"):
                    continue
                if any(p.is_symlink() for p in [path, *path.parents] if p.is_relative_to(root)):
                    continue
                try:
                    stat = path.stat()
                    if path.is_file():
                        candidates.append((stat.st_mtime_ns, stat.st_ino, stat.st_size, path))
                except OSError:
                    continue
            events = []
            budget = MAX_BYTES
            for modified, inode, size, path in sorted(candidates, reverse=True):
                signature = modified, inode, size
                if self.files.get(path) == signature:
                    self.source_available = True
                    continue
                if not size or size > MAX_BYTES:
                    self.read_error |= size > MAX_BYTES
                    continue
                if size > budget or len(events) >= MAX_EVENTS:
                    break
                budget -= size
                try:
                    with path.open("rb") as stream:
                        raw = stream.read(size)
                    if len(raw) != size:
                        continue
                    projected = list(self.project(self.session_key(path), raw))
                except (ValueError, TypeError, KeyError, OverflowError, OSError, RecursionError):
                    self.read_error = True
                    continue
                self.files[path] = signature
                self.files.move_to_end(path)
                while len(self.files) > MAX_FILES:
                    self.files.popitem(last=False)
                self.source_available = True
                events.extend(projected)
            self.read_error &= not self.source_available
            return self.changes(events)

    def observed(self, session, turn, when, model=None, status=None):
        event = self.boundary(session, turn, None, status=status)
        event.update(timestamp=when, model=model_id(model))
        return event

    def response(self, session, turn, identifier, when, model, inp, out, **extra):
        return dict(
            self.base(session, turn),
            kind="request",
            id=self.agent + "-request:" + digest(session, identifier),
            timestamp=when,
            end_time=when,
            model=model_id(model),
            status="success",
            input_tokens=inp,
            output_tokens=out,
            token_source="usage" if out is not None else None,
            **extra,
        )


class KimiCodeMonitor(FileMonitor):
    agent, name, app_name, bundle = "kimicode", "Kimi Code", "Kimi Code", ""
    relative_database = ".kimi-code/sessions"
    pattern = "*/*/agents/main/wire.jsonl"

    def session_key(self, path):
        return digest(*path.relative_to(self.database).parts[:2])

    def project(self, session, raw):
        # Only main-agent user inputs, never child agents, scheduled activity
        # or tool results. An interrupted final write is retried on change.
        ordinals = {}
        for line in islice(raw.splitlines(keepends=True), MAX_EVENTS):
            if not line.endswith(b"\n") or b"turn.prompt" not in line:
                continue
            item = obj(json.loads(line))
            if item.get("type") != "turn.prompt" or obj(item.get("origin")).get("kind") != "user":
                continue
            when = stamp(item.get("time"))
            if when:
                index = ordinals.get(when, 0)
                ordinals[when] = index + 1
                yield self.observed(session, digest(when, index), when)


class ClaudeMonitor(FileMonitor):
    agent, name, app_name, bundle = (
        "claude",
        "Claude",
        "Claude",
        "com.anthropic.claudefordesktop",
    )
    relative_database = ".claude/projects"
    pattern = "*/*.jsonl"

    def project(self, session, raw):
        parents = {}
        for line in islice(raw.splitlines(), MAX_EVENTS):
            if not line.strip():
                continue
            row = obj(json.loads(line))
            uid = text_id(row.get("uuid"))
            if row.get("sessionId") != session or not uid or row.get("isSidechain"):
                continue
            when = timestamp(row.get("timestamp"))
            msg = obj(row.get("message"))
            turn = parents.get(text_id(row.get("parentUuid")))
            if row.get("type") == "user" and msg.get("role") == "user":
                blocks = msg.get("content")
                tool = isinstance(blocks, list) and any(
                    obj(item).get("type") == "tool_result" for item in blocks
                )
                if not tool and not row.get("isMeta") and not row.get("isCompactSummary"):
                    turn = uid
                    yield self.observed(session, turn, when)
            parents[uid] = turn
            if row.get("type") != "assistant" or not turn or not text_id(msg.get("id")):
                continue
            if msg.get("model") == "<synthetic>" or row.get("isApiErrorMessage"):
                continue
            usage = obj(msg.get("usage"))
            inp, read, write, out = [
                count(usage.get(key))
                for key in (
                    "input_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                    "output_tokens",
                )
            ]
            # Partial streaming rows can carry placeholder output=0.
            if not out and not msg.get("stop_reason"):
                continue
            total_in = inp + read + write if None not in (inp, read, write) else None
            yield self.response(
                session,
                turn,
                msg["id"],
                when,
                msg.get("model"),
                total_in,
                out,
                cache_read_tokens=read,
                cache_creation_tokens=write,
            )


class DeepSeekSteps(FileMonitor):
    """The v4 stream carries per-step usage. Never import title or delegated work."""

    agent, name = "deepseek", "DeepSeek Harness"
    relative_database = ".dsh/sessions"
    pattern = "*/*/session.v4.jsonl.zstd"

    def session_key(self, path):
        return path.parent.name

    def project(self, session, raw):
        try:
            decoder = zstandard.ZstdDecompressor(max_window_size=MAX_BYTES)
            with decoder.stream_reader(io.BytesIO(raw), read_across_frames=True) as stream:
                with io.BufferedReader(stream) as lines:
                    yield from self._read_steps(session, lines)
        except zstandard.ZstdError as exc:
            raise ValueError("invalid compressed session") from exc

    def _read_steps(self, session, lines):
        remaining = MAX_BYTES * 2
        turn = step = None
        for index in range(MAX_EVENTS):
            line = lines.readline(min(remaining, 2 * 1024**2))
            if not line.endswith(b"\n"):
                return
            remaining -= len(line)
            row = obj(json.loads(line))
            kind = row.get("type")
            if index == 0:
                if (
                    kind != "session"
                    or row.get("version") != 4
                    or row.get("id") != session
                    or row.get("isSeeded") is not False
                    or row.get("delegationDepth") != 0
                ):
                    return
                continue
            data, time = obj(row.get("data")), row.get("time")
            if not stamp(time):
                continue
            if kind == "turn/start":
                turn, start = count(data.get("turn")), time
                step = model = None
                user = False
                calls = {}
                continue
            if not turn:
                continue
            if kind == "user/message" and obj(data.get("source")).get("kind") == "user":
                user = True
            elif kind == "step/start" and data.get("turn") == turn:
                step, sent, model = count(data.get("step")), time, None
            elif kind == "request/context" and step:
                model = model_id(data.get("model"))
            elif (
                kind == "assistant/message"
                and step
                and data.get("turn") == turn
                and data.get("step") == step
                and sent <= time
            ):
                usage = obj(data.get("usage"))
                inp, out, read, write, total = (
                    count(usage.get(k))
                    for k in (
                        "inputTokens",
                        "outputTokens",
                        "cacheReadTokens",
                        "cacheWriteTokens",
                        "totalTokens",
                    )
                )
                known = (
                    None not in (inp, out, read, write, total)
                    and total
                    and inp + out + read + write == total
                )
                duration = time - sent
                first = next(
                    (
                        obj(part).get("time0")
                        for part in data.get("stream") or []
                        if obj(part).get("type") == "text-chunks"
                    ),
                    None,
                )
                calls[step] = dict(
                    self.base(session, turn),
                    kind="request",
                    id="deepseek-request:" + digest(session, turn, step),
                    timestamp=stamp(sent),
                    end_time=stamp(time),
                    status="success",
                    model=model,
                    input_tokens=inp + read + write if known else None,
                    output_tokens=out if known else None,
                    cache_read_tokens=read if known else None,
                    cache_creation_tokens=write if known else None,
                    token_source="usage" if known else None,
                    duration_ms=duration if duration > 0 else None,
                    duration_scope="request" if duration > 0 else None,
                    timing_source="deepseek_local",
                    ttft_ms=first - sent if stamp(first) and sent <= first <= time else None,
                )
            elif kind == "turn/end" and data.get("turn") == turn:
                if user and time >= start:
                    reason = obj(data.get("reason")).get("kind")
                    status = {"completed": "completed", "aborted": "cancelled"}.get(reason, "error")
                    yield self.boundary(session, turn, start, "started")
                    yield self.boundary(session, turn, time, "completed", status)
                    for call in calls.values():
                        call["history_partial"] = len(calls) != step
                        yield call
                turn = None


class DeepSeekMonitor(FileMonitor):
    agent, name, app_name, bundle = (
        "deepseek",
        "DeepSeek Harness",
        "DeepSeek Harness",
        "com.deepseek.dsh",
    )
    relative_database = ".dsh/storages/session_projcache/sessions"
    pattern = "session*.json"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.steps = DeepSeekSteps(home=self.home, app_paths=[], enabled=self.enabled)

    def scan(self):
        with self.lock:
            indexed = super().scan()
            detailed = self.steps.scan()
            self.source_available |= self.steps.source_available
            self.installed |= self.steps.installed
            self.read_error |= self.steps.read_error
            return indexed + self.changes(detailed)

    def detect(self):
        super().detect()
        self.installed |= self.steps.database.is_dir()

    def project(self, session, raw):
        record = obj(obj(json.loads(raw)).get("record"))
        if obj(record.get("identity")).get("isSeeded") is not False:
            return
        rows = obj(record.get("rows"))
        meta = obj(obj(rows.get("sessionListMetadata")).get("val"))
        boundary = obj(obj(rows.get("turnBoundary")).get("val"))
        turn = count(boundary.get("lastTurn"))
        if (
            meta.get("blank") is not False
            or not turn
            or boundary.get("openTurnStartSeq") is not None
        ):
            return
        model = obj(obj(obj(rows.get("modelSelection")).get("val")).get("lastUsed")).get("model")
        # Only lastPromptAt is anchored. Session-wide totals and last-step
        # usage must never be attributed to the latest user prompt.
        yield self.observed(session, turn, stamp(meta.get("lastPromptAt")), model)


class LMStudioMonitor(FileMonitor):
    agent, name, app_name, bundle = "lmstudio", "LM Studio", "LM Studio", "ai.elementlabs.lmstudio"
    relative_database = ".lmstudio/conversations"
    pattern = "*.conversation.json"

    def project(self, session, raw):
        data = obj(json.loads(raw))
        messages = data.get("messages")
        when = stamp(data.get("userLastMessagedAt"))
        if not when or not isinstance(messages, list) or not messages:
            return

        def selected(row):
            versions = obj(row).get("versions")
            index = count(obj(row).get("currentlySelected"))
            if isinstance(versions, list) and index is not None and index < len(versions):
                return obj(versions[index])
            return {}

        last = selected(messages[-1])
        if last.get("role") == "user":
            yield self.observed(session, when, when)
            return
        if (
            len(messages) < 2
            or selected(messages[-2]).get("role") != "user"
            or last.get("role") != "assistant"
        ):
            return
        # Historical steps lack a clock. Only the last selected answer has
        # corresponding native user and assistant timestamps.
        end = stamp(data.get("assistantLastMessagedAt"))
        steps = last.get("steps")
        if not end or end <= when or not isinstance(steps, list):
            return
        generated = [obj(s) for s in steps if obj(s).get("genInfo")]
        if len(generated) != 1:
            yield self.observed(session, when, when)
            return
        info = obj(generated[0]["genInfo"])
        stats = obj(info.get("stats"))
        model = info.get("identifier")
        yield self.observed(session, when, when, model)
        inp, out, total = [
            count(stats.get(k))
            for k in ("promptTokensCount", "predictedTokensCount", "totalTokensCount")
        ]
        if None in (inp, out, total) or not total or inp + out != total:
            return
        duration = stats.get("totalTimeSec")
        if (
            type(duration) not in (float, int)
            or not math.isfinite(duration)
            or not 0 < duration < 86400
        ):
            duration = None
        yield self.response(
            session,
            when,
            when,
            end,
            model,
            inp,
            out,
            duration_ms=duration * 1000 if duration else None,
            duration_scope="request" if duration else None,
            timing_source="lmstudio_local" if duration else "unavailable",
        )
