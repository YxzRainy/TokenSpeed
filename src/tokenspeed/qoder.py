"""Read Qoder CN's structured session metrics without retaining log contents.

Qoder CN 0.4.11 emits matching model.request.started/model.response.completed
events. Their timestamps measure the same complete request with the client's
wall clock. The bundled provider currently emits placeholder all-zero usage;
those values are unknown, never evidence of zero tokens or zero tok/s.
"""

import hashlib
import json
import plistlib
from collections import OrderedDict
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from threading import RLock

from tokenspeed.file_sources import MAX_EVENTS, FileMonitor, obj

MAX_FILES = 64
MAX_DIRS = 2048
MAX_FILE_ENTRIES = 8192
MAX_LINE_BYTES = 128 * 1024
MAX_READ_BYTES = 2 * 1024 * 1024
# A single 0.6 turn can span multiple MiB of tool events. The per-scan budget
# still applies while replaying the recent part of each segment.
INITIAL_TAIL_BYTES = 16 * 1024 * 1024
MAX_SEEN = 4000
MAX_PENDING = 2048
MAX_MODEL_LABEL_BYTES = 1024 * 1024


def _identifier(value: object) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        return None
    return value if all(c.isalnum() or c in "-_:./" for c in value) else None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 else None


def _digest(*values: str) -> str:
    encoded = json.dumps(values, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:32]


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def parse_qoder_line(line: bytes, session_id: str) -> dict | None:
    """Project request events or native user boundaries onto a metadata allowlist."""
    if not 0 < len(line) <= MAX_LINE_BYTES or not _identifier(session_id):
        return None
    try:
        event = json.loads(line)
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        if kind not in {
            "turn.started",
            "turn.finished",
            "model.request.started",
            "model.response.completed",
            "model.request.attempt_failed",
        }:
            return None
        data = event.get("data")
        if not isinstance(data, dict):
            return None
        request = _identifier(event.get("request_id"))
        turn = _identifier(event.get("turn_id"))
        loop = _identifier(event.get("loop_id"))
        time = _timestamp(event.get("ts"))
        if kind in {"turn.started", "turn.finished"}:
            if not turn or time is None:
                return None
            if kind == "turn.started" and data.get("is_subagent") is not False:
                return None
            status = {"end_turn": "completed", "abort": "cancelled", "error": "error"}.get(
                data.get("reason")
            )
            if kind == "turn.finished" and not status:
                return None
            return {
                "type": kind,
                "time": time,
                "status": status,
                "model": _identifier(data.get("model")),
                "session_id": "qoder:local:" + _digest(session_id),
                "turn_id": "qoder:turn:" + _digest(session_id, turn),
            }
        if request is None or time is None:
            return None
        if kind == "model.request.attempt_failed" and data.get("will_retry") is not False:
            return None
        return {
            "type": kind,
            "id": "qoder-local:" + _digest(session_id, request),
            "session_id": "qoder:local:" + _digest(session_id),
            "turn_id": "qoder:turn:" + _digest(session_id, turn) if turn else None,
            "loop_id": _digest(session_id, loop) if loop else None,
            "request_index": _count(data.get("request_index")),
            "time": time,
            "model": _identifier(data.get("model")),
            "input_tokens": _count(data.get("input_tokens")),
            "output_tokens": _count(data.get("output_tokens")),
            "cache_read_tokens": _count(data.get("cache_read_input_tokens")),
            "cache_creation_tokens": _count(data.get("cache_creation_input_tokens")),
            "cancelled": data.get("aborted") is True,
        }
    except (ValueError, TypeError, UnicodeDecodeError, OverflowError):
        return None


class QoderProjects(FileMonitor):
    """Resolve main-chain responses to promptId through intervening attachments."""

    agent, name = "qoder", "Qoder CN"
    relative_database = ".qoder-cn/projects"
    pattern = "*/*.jsonl"

    def project(self, session, raw):
        if not _identifier(session):
            return
        parents = {}
        for line in islice(raw.splitlines(keepends=True), MAX_EVENTS):
            if not line.endswith(b"\n") or len(line) > 2 * 1024**2:
                continue
            try:
                row = obj(json.loads(line))
            except (ValueError, RecursionError):
                continue
            uid = _identifier(row.get("uuid"))
            if not uid or row.get("sessionId") != session or row.get("isSidechain") is not False:
                continue
            message = obj(row.get("message"))
            turn = parents.get(_identifier(row.get("parentUuid")))
            if row.get("type") == "user":
                prompt = _identifier(row.get("promptId"))
                if prompt:
                    turn = prompt if not row.get("isMeta") else None
                elif not isinstance(message.get("content"), list) or not any(
                    obj(block).get("type") == "tool_result" for block in message["content"]
                ):
                    turn = None
            parents[uid] = turn
            if (
                not turn
                or row.get("type") != "assistant"
                or message.get("role") != "assistant"
                or not message.get("stop_reason")
                or row.get("isApiErrorMessage")
            ):
                continue
            usage = obj(message.get("usage"))
            request = _identifier(usage.get("request_id"))
            when = _timestamp(row.get("timestamp"))
            inp, out, read, write = (
                _count(usage.get(k))
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                )
            )
            if (
                not request
                or not when
                or None in (inp, out, read, write)
                or not any((inp, out, read, write))
            ):
                continue
            # Accept nonzero caches only when the provider supplied a confirming total.
            if read or write:
                total = _count(usage.get("total_tokens"))
                if total == inp + out + read + write:
                    inp += read + write
                elif total != inp + out:
                    inp = None
            event = self.response(
                session,
                turn,
                request,
                when.isoformat(),
                message.get("model"),
                inp,
                out,
                cache_read_tokens=read,
                cache_creation_tokens=write,
            )
            identity = "qoder-local:" + _digest(session, request)
            event.update(
                id=identity,
                request_id=identity,
                total_tokens=inp + out if inp is not None else None,
                input_tokens_includes_cache=True if inp is not None else None,
            )
            yield event


class QoderMonitor:
    def __init__(
        self,
        home: Path | None = None,
        app_paths: tuple[Path, ...] | None = None,
        enabled: bool = True,
    ):
        self.home = Path(home) if home is not None else Path.home()
        self.root = self.home / ".qoder-cn"
        self.projects = QoderProjects(home=self.home, app_paths=[], enabled=enabled)
        self.app_paths = (
            app_paths
            if app_paths is not None
            else (Path("/Applications/Qoder CN.app"), self.home / "Applications/Qoder CN.app")
        )
        self.enabled = enabled
        self.lock = RLock()
        self.cursors: OrderedDict[Path, dict] = OrderedDict()
        self.pending: OrderedDict[str, dict] = OrderedDict()
        self.turn_starts = OrderedDict()
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.received = 0
        self.last_received: str | None = None
        self.usage_available = False
        self.timing_available = False
        self.turn_timing = False
        self.request_timing = False
        self.version: str | None = None
        self.installed = False
        self.read_error = False
        if enabled:
            self._detect()

    def _detect(self) -> None:
        for app in self.app_paths:
            path = Path(app) / "Contents/Info.plist"
            try:
                if path.is_symlink() or path.stat().st_size > 256 * 1024:
                    continue
                info = plistlib.loads(path.read_bytes())
                if info.get("CFBundleIdentifier") != "com.qodercn.app":
                    continue
                self.installed = True
                version = info.get("CFBundleShortVersionString")
                self.version = version[:80] if isinstance(version, str) else None
                break
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue
        self.installed = self.installed or self.root.is_dir()

    def _model_labels(self) -> dict[str, str]:
        """Read only Qoder's cached model-selector names, not authentication data."""
        if not self.enabled:
            return {}
        auth = self.root / ".auth"
        path = auth / "dynamic-texts.json"
        if any(part.is_symlink() for part in (self.root, auth, path)):
            return {}
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_MODEL_LABEL_BYTES + 1)
            if len(raw) > MAX_MODEL_LABEL_BYTES:
                return {}
            cache = json.loads(raw)
            locales = cache.get("locales") if isinstance(cache, dict) else None
            if not isinstance(locales, dict):
                return {}
            labels: dict[str, str] = {}
            prefix = "modelSelector.item."
            # Prefer Chinese labels while retaining English entries missing in Chinese.
            for locale in ("en", "zh-CN"):
                entries = locales.get(locale)
                if not isinstance(entries, dict):
                    continue
                for key, value in entries.items():
                    if not isinstance(key, str) or not key.startswith(prefix):
                        continue
                    alias = key[len(prefix) :]
                    if (
                        not _identifier(alias)
                        or alias.endswith((".description", ".markdownDescription"))
                        or not isinstance(value, str)
                    ):
                        continue
                    label = value.strip()
                    if 0 < len(label) <= 120 and label.isprintable():
                        labels[alias] = label
            return labels
        except (OSError, ValueError, TypeError, UnicodeDecodeError):
            return {}

    def _files(self) -> list[Path]:
        root = self.root / "logs/sessions"
        if any(p.is_symlink() for p in (self.root, self.root / "logs", root)):
            return []
        found = []
        directories = 0
        entries = 0
        try:
            for project in root.iterdir():
                directories += 1
                if directories > MAX_DIRS:
                    break
                if project.is_symlink() or not project.is_dir():
                    continue
                for session in project.iterdir():
                    directories += 1
                    if directories > MAX_DIRS:
                        break
                    if (
                        session.is_symlink()
                        or not session.is_dir()
                        or not _identifier(session.name)
                    ):
                        continue
                    segments = session / "segments"
                    if segments.is_symlink() or not segments.is_dir():
                        continue
                    for path in segments.iterdir():
                        entries += 1
                        if entries > MAX_FILE_ENTRIES:
                            return [path for _, path in sorted(found, reverse=True)[:MAX_FILES]]
                        if path.suffix == ".jsonl" and not path.is_symlink() and path.is_file():
                            found.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            pass
        except OSError:
            self.read_error = True
        return [path for _, path in sorted(found, reverse=True)[:MAX_FILES]]

    def _lines(self, path: Path, budget: int) -> tuple[list[bytes], int]:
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

    def _record(self, event: dict) -> dict | None:
        identity = event["id"]
        if identity in self.seen:
            return None
        if event["type"] == "model.request.started":
            previous = self.pending.get(identity)
            # Identical rotated copies are harmless; conflicting starts cannot prove timing.
            ambiguous = previous is not None and (
                previous.get("ambiguous")
                or any(
                    previous.get(key) != event.get(key)
                    for key in ("time", "turn_id", "loop_id", "request_index", "model")
                )
            )
            self.pending[identity] = {
                key: event[key] for key in ("time", "turn_id", "loop_id", "request_index", "model")
            }
            self.pending[identity]["ambiguous"] = ambiguous
            self.pending.move_to_end(identity)
            while len(self.pending) > MAX_PENDING:
                self.pending.popitem(last=False)
            return None
        start = self.pending.pop(identity, None)
        duration = None
        if (
            start
            and not start["ambiguous"]
            and all(
                event.get(key) is not None and event[key] == start.get(key)
                for key in ("turn_id", "loop_id", "request_index")
            )
            and (event["model"] is None or event["model"] == start["model"])
        ):
            elapsed = (event["time"] - start["time"]).total_seconds() * 1000
            if 0 < elapsed <= 86400000:
                duration = round(elapsed, 3)
        success = event["type"] == "model.response.completed"
        input_tokens, output = event["input_tokens"], event["output_tokens"]
        cache_read, cache_creation = event["cache_read_tokens"], event["cache_creation_tokens"]
        # This client/provider reports absent usage as all zeros, including for long replies.
        if not success or not any(
            value is not None and value > 0
            for value in (input_tokens, output, cache_read, cache_creation)
        ):
            input_tokens = output = cache_read = cache_creation = None
        # Cache inclusion in this provider's input has not been verified. Keep normalized
        # input unknown when cache is present or its counters are absent.
        if cache_read != 0 or cache_creation != 0:
            input_tokens = None
        total = (
            _count(input_tokens + output)
            if input_tokens is not None and output is not None
            else None
        )
        self.seen[identity] = None
        while len(self.seen) > MAX_SEEN:
            self.seen.popitem(last=False)
        return {
            "id": identity,
            "kind": "request",
            "request_id": identity,
            "session_id": event["session_id"],
            "turn_id": event["turn_id"],
            "agent": "qoder",
            "source": "qoder_local",
            "transport": "local_log",
            "client_version": self.version,
            "model": event["model"] or (start["model"] if start else None),
            "timestamp": (start["time"] if duration is not None else event["time"]).isoformat(),
            "end_time": event["time"].isoformat(),
            "status": "success" if success else "cancelled" if event["cancelled"] else "error",
            "duration_ms": duration,
            "duration_scope": "request" if duration is not None else None,
            "timing_source": "qoder_local" if duration is not None else "unavailable",
            "clock_source": "client_reported",
            "ttft_ms": None,
            "input_tokens": input_tokens,
            "input_tokens_includes_cache": True if input_tokens is not None else None,
            "output_tokens": output,
            "total_tokens": total,
            "cache_read_tokens": cache_read,
            "cache_creation_tokens": cache_creation,
            "token_source": "usage" if output is not None else None,
            "avg_tps": round(output * 1000 / duration, 3)
            if success and output is not None and duration is not None
            else None,
        }

    def _turn(self, event, path):
        # 0.6 logs user boundaries even when model request events are absent.
        # Subagents may reuse a turn id in another segment. Never join by time.
        key = (path, event["turn_id"])
        if event["type"] == "turn.started":
            self.turn_starts[key] = event
            self.turn_starts.move_to_end(key)
            while len(self.turn_starts) > MAX_PENDING:
                self.turn_starts.popitem(last=False)
            return []
        start = self.turn_starts.pop(key, None)
        if not start or not 0 <= (event["time"] - start["time"]).total_seconds() <= 86400:
            return []
        identity = "qoder-boundary:" + _digest(event["turn_id"])
        if identity in self.seen:
            return []
        self.seen[identity] = None
        while len(self.seen) > MAX_SEEN:
            self.seen.popitem(last=False)
        self.timing_available = True
        self.turn_timing = True
        return [
            dict(
                id=identity + ":" + phase,
                kind="conversation_boundary",
                session_id=event["session_id"],
                thread_id=event["session_id"],
                turn_id=event["turn_id"],
                agent="qoder",
                source="qoder_local",
                client_version=self.version,
                is_root=True,
                model=start["model"],
                timestamp=record["time"].isoformat(),
                event=phase,
                status=record["status"],
            )
            for phase, record in (("started", start), ("completed", event))
        ]

    def scan(self) -> list[dict]:
        with self.lock:
            self.source_available = False
            if not self.enabled:
                return []
            self._detect()
            if not self.installed:
                return []
            self.read_error = False
            events = []
            budget = MAX_READ_BYTES
            files = self._files()
            self.source_available = bool(files)
            for path in files:
                if budget <= 0:
                    break
                lines, consumed = self._lines(path, budget)
                budget -= consumed
                for line in lines:
                    event = parse_qoder_line(line, path.parent.parent.name)
                    if event and event["type"].startswith("turn."):
                        events.extend(self._turn(event, path))
                        continue
                    record = self._record(event) if event is not None else None
                    if record is None:
                        continue
                    self.usage_available |= record["output_tokens"] is not None
                    self.timing_available |= record["duration_ms"] is not None
                    self.request_timing |= record["duration_ms"] is not None
                    events.append(record)
            # Project files can finish writing after the log. The same stable
            # request ID enriches an existing placeholder on late arrival.
            self.projects.version = self.version
            project_events = self.projects.scan()
            self.source_available |= self.projects.source_available
            self.usage_available |= self.projects.usage_available
            by_id = {event["id"]: event for event in events}
            for event in project_events:
                other = by_id.get(event["id"])
                if other:
                    if other.get("turn_id") != event["turn_id"] or other.get("status") != "success":
                        continue
                    for key in (
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "cache_creation_tokens",
                        "token_source",
                        "total_tokens",
                        "input_tokens_includes_cache",
                    ):
                        if other.get(key) is None and event.get(key) is not None:
                            other[key] = event[key]
                    if other.get("duration_ms") and other.get("output_tokens") is not None:
                        other["avg_tps"] = round(
                            other["output_tokens"] * 1000 / other["duration_ms"], 3
                        )
                else:
                    events.append(event)
            if events:
                self.received += len(events)
                self.last_received = datetime.now(UTC).isoformat()
            return events

    def snapshot(self, observing: bool = True) -> dict:
        with self.lock:
            if not self.enabled:
                status, message = "unavailable", "当前运行环境未启用本地 Qoder CN 观察。"
            elif not self.installed:
                status, message = "not_installed", "未检测到本机 Qoder CN。"
            elif not observing:
                status, message = "paused", "观察已暂停，Qoder CN 任务会继续运行。"
            elif self.read_error:
                status, message = "unavailable", "暂时无法读取本地 Qoder CN 记录。"
            elif self.received:
                status = "watching"
                message = "已读取 Qoder CN 项目记录和会话日志。"
                if not self.usage_available:
                    message += "客户端未提供有效 token 用量，tokens 与 tok/s 暂不可用。"
            else:
                status, message = "waiting", "已检测到 Qoder CN，等待本地调用记录。"
            return {
                "status": status,
                "installed": self.installed,
                "version": self.version,
                "source": "qoder_local",
                "received": self.received,
                "last_received": self.last_received,
                "usage_available": self.usage_available,
                "timing_available": self.timing_available,
                "model_labels": self._model_labels(),
                "message": message,
                "capabilities": [
                    name
                    for name, present in (
                        ("usage", self.usage_available),
                        ("request_timing", self.request_timing),
                        ("turn_timing", self.turn_timing),
                    )
                    if present
                ],
            }
