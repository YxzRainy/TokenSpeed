"""Bounded WorkBuddy terminal metadata reader; raw logs never leave this reader.

WorkBuddy emits final usage and whole attempt duration in one structured
agent.model_call.completed event. Request and stream-start metadata can
identify the selected effort but must never contribute usage or timing.

Its conversation_request_id associates calls in one user turn; it does not prove
the turn's start or completion. Normalized input_tokens includes cached tokens,
so cache details must not be added to input_tokens or total_tokens again.
"""

import hashlib
import json
import math
import plistlib
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock

from tokenspeed.codex_settings import REASONING_EFFORTS

MAX_FILES = 64
MAX_LINE_BYTES = 512 * 1024
MAX_READ_BYTES = 2 * 1024 * 1024
# 5.13 rotates the CLI log at about 2 MiB. A shorter tail skips whole calls.
INITIAL_TAIL_BYTES = MAX_READ_BYTES
MAX_SEEN = 4000
_LOG_TIME = re.compile(r"^\[(\d{1,2}/\d{1,2}/\d{4}, \d{1,2}:\d{2}:\d{2}) (AM|PM)\.(\d{1,3})\]")
_DATE_DIR = re.compile(r"\d{4}-\d{2}-\d{2}")
_PID = re.compile(r" \[Info\] \[pid=(\d+)\] ")
_SEND = re.compile(
    r"(?:\[cbc-kw=MODEL_REQUEST\] )?\[ModelProvider\] Sending request: agent=cli, "
    r"model=([\w./:-]{1,200}), requestId=([\w./:-]{1,200}), stream=(?:true|false), "
    r"reasoning_effort=([a-z]+)(?:,|$)"
)
_START = re.compile(r"\[SseMonitor#[0-9a-f]+\] qua\.start: ")


def _log_time(match: re.Match) -> datetime:
    stamp = datetime.strptime(match[1] + " " + match[2], "%m/%d/%Y, %I:%M:%S %p")
    return stamp.replace(microsecond=int(match[3].ljust(3, "0")) * 1000).astimezone(UTC)


def _turn_id(session_id: str, request_id: str) -> str:
    return "workbuddy:turn:" + _digest(json.dumps([session_id, request_id], separators=(",", ":")))


def _request_key(pid: str, model: str, message: str) -> str:
    return _digest(json.dumps([pid, model, message]))


@dataclass
class _Request:
    """Only allowlisted metadata, even if rotated logs arrive out of order."""

    effort: str | None = None
    sent_at: datetime | None = None
    stream: tuple[str, str, str] | None = None
    ended_at: datetime | None = None
    pending: dict | None = None

    def enrich(self, event: dict) -> bool:
        if not self.effort or not self.sent_at or not event["duration_ms"]:
            return False
        start = datetime.fromisoformat(event["timestamp"])
        end = datetime.fromisoformat(event["end_time"])
        if not start - timedelta(seconds=1) <= self.sent_at <= end:
            return False
        if self.stream and self.stream != (event["session_id"], event["turn_id"], event["model"]):
            return False
        event.update(request_effort=self.effort, request_effort_at=self.sent_at.isoformat())
        return True


def parse_workbuddy_activity(line: bytes) -> dict | None:
    """Read explicit SDK state, separately from final model usage and user turns."""
    if len(line) > MAX_LINE_BYTES or b" state-machine:transition " not in line:
        return None
    try:
        prefix, payload = line.decode("utf-8").split(" state-machine:transition ", 1)
        time = datetime.fromisoformat(prefix.replace("Z", "+00:00"))
        data = json.loads(payload)
        sid = _identifier(data.get("conversationId"))
        state = data.get("to")
        if not sid or not time.tzinfo or state not in {"working", "planning", "idle"}:
            return None
        activity = {
            "session_id": "workbuddy:local:" + _digest(sid),
            "state": state,
            "last_seen": time.astimezone(UTC).isoformat(),
        }
        if turn := _identifier(data.get("conversationRequestId")):
            activity["turn_id"] = _turn_id(sid, turn)
        return activity
    except (ValueError, TypeError, AttributeError, UnicodeDecodeError):
        return None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 else None


def _duration(value: object) -> float | None:
    if type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 86400000:
        return None
    return float(value)


def _identifier(value: object) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        return None
    return value if all(c.isalnum() or c in "-_:./" for c in value) else None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def parse_workbuddy_line(line: bytes, version: str | None = None) -> dict | None:
    """Project a proven terminal event onto a strict metadata allowlist."""
    result = _completion(line, version)
    return result[0] if result else None


def _completion(line: bytes, version: str | None) -> tuple[dict, str | None] | None:
    if len(line) > MAX_LINE_BYTES or b'"agent.model_call.completed"' not in line:
        return None
    try:
        text = line.decode("utf-8")
        match = _LOG_TIME.match(text)
        position = text.find("{")
        if not match or position < 0:
            return None
        # 5.13 writes the same structured agent-cli event directly after the pid.
        prefix = text[match.end() : position]
        if "[ModelProvider]" not in prefix and not re.fullmatch(r" \[Info\] \[pid=\d+\] ", prefix):
            return None
        data = json.loads(text[position:])
        if (
            not isinstance(data, dict)
            or data.get("event_name") != "agent.model_call.completed"
            or data.get("service") != "agent-cli"
        ):
            return None
        event_id = _identifier(data.get("event_id"))
        session_id = _identifier(data.get("conversation_id"))
        turn_request_id = _identifier(data.get("conversation_request_id"))
        if not event_id or not session_id:
            return None
        ended = _log_time(match)
        duration = _duration(data.get("duration_ms"))
        started = ended - timedelta(milliseconds=duration) if duration is not None else None
        status = {"success": "success", "failed": "error", "cancelled": "cancelled"}.get(
            data.get("result"), "incomplete"
        )
        input_tokens = _count(data.get("input_tokens"))
        output = _count(data.get("output_tokens"))
        total = _count(data.get("total_tokens"))
        if total is None and input_tokens is not None and output is not None:
            total = _count(input_tokens + output)
        speed = (
            round(output * 1000 / duration, 3)
            if status == "success" and output is not None and duration and duration > 0
            else None
        )
        ttft = _duration(data.get("time_to_first_token_ms"))
        if ttft is not None and (duration is None or ttft > duration):
            ttft = None
        identity = _digest(session_id + ":" + event_id)
        model = _identifier(data.get("model"))
        message = _identifier(data.get("conversation_message_id"))
        pid = _PID.match(prefix)
        key = _request_key(pid[1], model, message) if pid and model and message else None
        return {
            "id": "workbuddy-local:" + identity,
            "kind": "request",
            "session_id": "workbuddy:local:" + _digest(session_id),
            "request_id": "workbuddy-local:" + identity,
            "turn_id": _turn_id(session_id, turn_request_id) if turn_request_id else None,
            "agent": "workbuddy",
            "source": "workbuddy_local",
            "transport": "local_log",
            "client_version": version,
            "model": model,
            "timestamp": (started or ended).isoformat(),
            "end_time": ended.isoformat(),
            "status": status,
            "duration_ms": duration,
            "duration_scope": "request" if duration is not None else None,
            "timing_source": "workbuddy_local" if duration is not None else "unavailable",
            "clock_source": "client_reported",
            "ttft_ms": ttft,
            "input_tokens": input_tokens,
            "input_tokens_includes_cache": True,
            "output_tokens": output,
            "total_tokens": total,
            "cache_read_tokens": _count(data.get("cached_read_tokens")),
            "cache_creation_tokens": _count(data.get("cached_write_tokens")),
            "token_source": "usage" if output is not None else None,
            "avg_tps": speed,
            "attempts": _count(data.get("attempt_no")),
        }, key
    except (ValueError, TypeError, UnicodeDecodeError, OverflowError):
        return None


class WorkBuddyMonitor:
    def __init__(
        self,
        home: Path | None = None,
        app_paths: tuple[Path, ...] | None = None,
        enabled: bool = True,
    ):
        self.home = Path(home) if home is not None else Path.home()
        self.root = self.home / ".workbuddy"
        self.app_paths = (
            app_paths
            if app_paths is not None
            else (Path("/Applications/WorkBuddy.app"), self.home / "Applications/WorkBuddy.app")
        )
        self.enabled = enabled
        self.lock = RLock()
        self.cursors: OrderedDict[Path, dict] = OrderedDict()
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.requests: OrderedDict[str, _Request] = OrderedDict()
        self.backfilling = False
        self.received = 0
        self.last_received: str | None = None
        self.usage_available = False
        self.timing_available = False
        self.version: str | None = None
        self.installed = False
        self.read_error = False
        self.activity: dict[str, dict] = {}
        if enabled:
            self._detect()

    def _request(self, key: str) -> _Request:
        request = self.requests.setdefault(key, _Request())
        self.requests.move_to_end(key)
        while len(self.requests) > MAX_SEEN:
            self.requests.popitem(last=False)
        return request

    def _request_metadata(self, line: bytes) -> _Request | None:
        # A title/summary request can use a different model and effort in the
        # same millisecond. Never associate by adjacency or by model alone.
        if b"Sending request: agent=cli," not in line and b"] qua.start: " not in line:
            return None
        try:
            text = line.decode("utf-8")
            stamp = _LOG_TIME.match(text)
            if not stamp or not (pid := _PID.match(text, stamp.end())):
                return None
            if sent := _SEND.match(text, pid.end()):
                if sent[3] not in REASONING_EFFORTS:
                    return None
                when = _log_time(stamp)
                request = self._request(_request_key(pid[1], sent[1], sent[2]))
                request.effort, request.sent_at = sent[3], when
                return request
            if start := _START.match(text, pid.end()):
                data = json.loads(text[start.end() :])
                if data.get("agent_name") != "cli" or data.get("request_type") != "chat":
                    return None
                sid = _identifier(data.get("conversation_id"))
                turn = _identifier(data.get("conversation_request_id"))
                message = _identifier(data.get("message_id"))
                model = _identifier(data.get("model"))
                if sid and turn and message and model:
                    request = self._request(_request_key(pid[1], model, message))
                    request.stream = ("workbuddy:local:" + _digest(sid), _turn_id(sid, turn), model)
                    return request
        except (ValueError, TypeError, AttributeError, OverflowError):
            pass
        return None

    def _detect(self) -> None:
        for app in self.app_paths:
            path = Path(app) / "Contents/Info.plist"
            try:
                if path.is_symlink() or path.stat().st_size > 256 * 1024:
                    continue
                info = plistlib.loads(path.read_bytes())
                if info.get("CFBundleIdentifier") != "com.tencent.workbuddy.mac":
                    continue
                self.installed = True
                version = info.get("CFBundleShortVersionString")
                self.version = version[:80] if isinstance(version, str) else None
                break
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue
        self.installed = self.installed or self.root.is_dir()

    def _files(self) -> list[Path]:
        directory = self.root / "logs"
        if directory.is_symlink():
            return []
        found = []
        try:
            for date in directory.iterdir():
                if not _DATE_DIR.fullmatch(date.name) or date.is_symlink() or not date.is_dir():
                    continue
                for path in [*date.glob("*.log"), *date.glob("sdk/conversations/*.log")]:
                    if not path.is_symlink() and path.is_file():
                        found.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            return []
        except OSError:
            self.read_error = True
        return [path for _, path in sorted(found, reverse=True)[:MAX_FILES]]

    def _lines(self, path: Path, budget: int) -> tuple[list[bytes], int]:
        """Re-read partial lines next scan; never retain raw partial log text."""
        try:
            stat = path.stat()
            identity = (stat.st_dev, stat.st_ino)
            cursor = self.cursors.get(path)
            if cursor is None or cursor["identity"] != identity or stat.st_size < cursor["offset"]:
                start = max(0, stat.st_size - INITIAL_TAIL_BYTES)
                cursor = {"identity": identity, "offset": start, "discard": start > 0}
                self.cursors[path] = cursor
            self.cursors.move_to_end(path)
            while len(self.cursors) > MAX_FILES * 2:
                self.cursors.popitem(last=False)
            with path.open("rb") as stream:
                stream.seek(cursor["offset"])
                chunk = stream.read(min(budget, MAX_READ_BYTES))
            if not chunk:
                return [], 0
            complete = chunk.rfind(b"\n")
            if complete < 0:
                if len(chunk) >= MAX_LINE_BYTES:
                    cursor["offset"] += len(chunk)
                    cursor["discard"] = True
                return [], len(chunk)
            cursor["offset"] += complete + 1
            lines = chunk[:complete].split(b"\n")
            if cursor["discard"]:
                lines = lines[1:]
                cursor["discard"] = False
            return [line for line in lines if 0 < len(line) <= MAX_LINE_BYTES], len(chunk)
        except OSError:
            self.read_error = True
            return [], 0

    def scan(self) -> list[dict]:
        with self.lock:
            self.backfilling = False
            self.source_available = False
            if not self.enabled:
                return []
            self._detect()
            if not self.installed:
                return []
            self.read_error = False
            events = {}
            new_count = 0
            budget = MAX_READ_BYTES
            files = self._files()
            self.source_available = bool(files)
            for path in files:
                if budget <= 0:
                    break
                lines, consumed = self._lines(path, budget)
                budget -= consumed
                for line in lines:
                    activity = parse_workbuddy_activity(line)
                    if activity:
                        key = activity["session_id"]
                        previous = self.activity.get(key)
                        if previous is None or activity["last_seen"] >= previous["last_seen"]:
                            self.activity[key] = activity
                            self.activity = dict(
                                sorted(
                                    self.activity.items(),
                                    key=lambda item: item[1]["last_seen"],
                                    reverse=True,
                                )[:128]
                            )
                        continue
                    metadata = self._request_metadata(line)
                    if metadata:
                        # Newer files are scanned first. A send in an older
                        # file may complete a record already stored by ID.
                        if metadata.pending and metadata.enrich(metadata.pending):
                            events[metadata.pending["id"]] = metadata.pending
                            metadata.pending = None
                        continue
                    result = _completion(line, self.version)
                    if not result:
                        continue
                    event, key = result
                    if event["id"] in self.seen:
                        continue
                    if key:
                        request = self._request(key)
                        request.ended_at = datetime.fromisoformat(event["end_time"])
                        if not request.enrich(event):
                            request.pending = event.copy()
                    self.seen[event["id"]] = None
                    while len(self.seen) > MAX_SEEN:
                        self.seen.popitem(last=False)
                    self.usage_available |= event["output_tokens"] is not None
                    self.timing_available |= event["duration_ms"] is not None
                    events[event["id"]] = event
                    new_count += 1
            self.backfilling = budget <= 0
            if new_count:
                self.received += new_count
                self.last_received = datetime.now(UTC).isoformat()
            return sorted(events.values(), key=lambda event: event["end_time"])

    def snapshot(self, observing: bool = True) -> dict:
        with self.lock:
            now = datetime.now(UTC)
            # The SDK may stay in 'working' across a long sequence of calls.
            # Only fresh evidence from that exact turn can extend its lifetime.
            by_turn = {
                (item["session_id"], item.get("turn_id")): item.copy()
                for item in self.activity.values()
                if item["state"] in {"working", "planning"}
            }
            if by_turn:
                for request in self.requests.values():
                    if not request.stream or not request.sent_at:
                        continue
                    sid, turn, model = request.stream
                    current = by_turn.get((sid, turn))
                    seen = request.ended_at or request.sent_at
                    if not current or not 0 <= (now - seen).total_seconds() <= 600:
                        continue
                    current["last_seen"] = max(current["last_seen"], seen.isoformat())
                    when = request.sent_at.isoformat()
                    if not request.ended_at and when > current.get("request_effort_at", ""):
                        current.update(
                            model=model, request_effort=request.effort, request_effort_at=when
                        )
            active = sorted(
                (
                    item
                    for item in by_turn.values()
                    if 0 <= (now - datetime.fromisoformat(item["last_seen"])).total_seconds() <= 600
                ),
                key=lambda item: item["last_seen"],
                reverse=True,
            )
            if not self.enabled:
                status, message = "unavailable", "当前运行环境未启用本地 WorkBuddy 观察。"
            elif not self.installed:
                status, message = "not_installed", "未检测到本机 WorkBuddy。"
            elif not observing:
                status, message = "paused", "观察已暂停，WorkBuddy 任务会继续运行。"
            elif self.read_error:
                status, message = "unavailable", "暂时无法读取本地 WorkBuddy 记录。"
            elif self.received or active:
                status, message = (
                    "watching",
                    "正在观察 WorkBuddy；客户端运行状态持续更新，token 与速度在单次模型调用结束后更新。",
                )
            else:
                status, message = "waiting", "已检测到 WorkBuddy，等待本地调用记录。"
            return {
                "status": status,
                "installed": self.installed,
                "version": self.version,
                "source": "workbuddy_local",
                "received": self.received,
                "active_sessions": active if observing else [],
                "last_received": self.last_received,
                "usage_available": self.usage_available,
                "timing_available": self.timing_available,
                "message": message,
                "capabilities": [
                    name
                    for name, present in (
                        ("usage", self.usage_available),
                        ("request_timing", self.timing_available),
                    )
                    if present
                ],
            }
