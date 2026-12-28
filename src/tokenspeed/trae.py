"""Observe TRAE CN native user turns, never infer model calls from UI streams.

TRAE CN 3.4.11 renderer diagnostics identify canonical session/user-message
pairs. Stream starts can use provisional message IDs, so they remain pending
until a canonical metadata/done record confirms that exact identity. The local
agent database is not plaintext SQLite and no verified usage source is exposed.
"""

import hashlib
import json
import plistlib
import re
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

MAX_FILES = 64
MAX_ENTRIES = 8192
MAX_READ_BYTES = 2 * 1024 * 1024
MAX_LINE_BYTES = 128 * 1024
INITIAL_TAIL_BYTES = 2 * 1024 * 1024
MAX_PENDING = 2048
MAX_SEEN = 4000
_RUN = re.compile(r"\d{8}T\d{6}")
_WINDOW = re.compile(r"window\d+")
_LOG = re.compile(r"renderer(?:\.\d+)?\.log")
_PREFIX = re.compile(
    r"^(\S{20,40}) \[info\] \[trae-chat-core\] "
    r"(\[StreamDomainService\] Stream started |"
    r"\[stream-diagnostics\]\[metadata\] metadata applied |"
    r"\[stream-diagnostics\]\[done\] done finalized stream )"
)


def _digest(*values: str) -> str:
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:32]


def _identifier(value: object) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        return None
    return value if all(c.isalnum() or c in "-_:." for c in value) else None


def parse_trae_line(line: bytes) -> dict | None:
    """Keep only hashed turn identity and native diagnostic timestamps/status."""
    if not 0 < len(line) <= MAX_LINE_BYTES:
        return None
    try:
        text = line.decode("utf-8")
        match = _PREFIX.match(text)
        if not match:
            return None
        timestamp = datetime.fromisoformat(match[1].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            return None
        data = json.loads(text[match.end() :])
        if not isinstance(data, dict):
            return None
        session = _identifier(data.get("sessionId"))
        user = _identifier(data.get("userMessageId"))
        if not session or not user:
            return None
        kind = (
            "started"
            if "Stream started" in match[2]
            else ("observed" if "metadata applied" in match[2] else "completed")
        )
        # Context must agree; no joining adjacent events by session or wall time.
        if data.get("contextUserMessageId") is not None and data["contextUserMessageId"] != user:
            return None
        status = "running"
        if kind == "completed":
            status = {"completed": "completed", "error": "error", "cancelled": "cancelled"}.get(
                data.get("transformedStatus")
            )
            if status is None:
                return None
            if status == "completed" and data.get("stopType") != "complete":
                return None
        return {
            "type": kind,
            "session_id": "trae:local:" + _digest(session),
            "turn_id": "trae:turn:" + _digest(session, user),
            "time": timestamp.astimezone(UTC),
            "status": status,
        }
    except (ValueError, TypeError, UnicodeDecodeError, OverflowError):
        return None


class TraeMonitor:
    def __init__(
        self,
        home: Path | None = None,
        app_paths: tuple[Path, ...] | None = None,
        enabled: bool = True,
    ):
        self.home = Path(home) if home is not None else Path.home()
        self.root = self.home / "Library/Application Support/Trae CN"
        self.app_paths = (
            app_paths
            if app_paths is not None
            else (Path("/Applications/Trae CN.app"), self.home / "Applications/Trae CN.app")
        )
        self.enabled = enabled
        self.lock = RLock()
        self.cursors: OrderedDict[Path, dict] = OrderedDict()
        self.pending: OrderedDict[str, datetime | None] = OrderedDict()
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.installed = False
        self.version: str | None = None
        self.read_error = False
        self.received = 0
        self.last_received: str | None = None
        self.last_scan_at: str | None = None
        self.timing_available = False
        if enabled:
            self._detect()

    def _detect(self) -> None:
        for app in self.app_paths:
            path = Path(app) / "Contents/Info.plist"
            try:
                if path.is_symlink() or path.stat().st_size > 256 * 1024:
                    continue
                data = plistlib.loads(path.read_bytes())
                if data.get("CFBundleIdentifier") != "cn.trae.app":
                    continue
                self.installed = True
                version = data.get("CFBundleShortVersionString")
                self.version = version[:80] if isinstance(version, str) else None
                break
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue
        self.installed = self.installed or self.root.is_dir()

    def _files(self) -> list[Path]:
        root = self.root / "logs"
        if self.root.is_symlink() or root.is_symlink():
            return []
        found = []
        entries = 0
        try:
            for run in root.iterdir():
                entries += 1
                if entries > MAX_ENTRIES:
                    break
                if not _RUN.fullmatch(run.name) or run.is_symlink() or not run.is_dir():
                    continue
                for window in run.iterdir():
                    entries += 1
                    if entries > MAX_ENTRIES:
                        return [p for _, p in sorted(found, reverse=True)[:MAX_FILES]]
                    if (
                        not _WINDOW.fullmatch(window.name)
                        or window.is_symlink()
                        or not window.is_dir()
                    ):
                        continue
                    for path in window.iterdir():
                        entries += 1
                        if entries > MAX_ENTRIES:
                            return [p for _, p in sorted(found, reverse=True)[:MAX_FILES]]
                        if _LOG.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                            found.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            pass
        except OSError:
            self.read_error = True
        return [p for _, p in sorted(found, reverse=True)[:MAX_FILES]]

    def _lines(self, path: Path, budget: int) -> tuple[list[bytes], int]:
        try:
            stat = path.stat()
            identity = (stat.st_dev, stat.st_ino)
            cursor = self.cursors.get(path)
            if cursor is None or cursor["identity"] != identity or stat.st_size < cursor["offset"]:
                offset = max(0, stat.st_size - INITIAL_TAIL_BYTES)
                cursor = {"identity": identity, "offset": offset, "discard": offset > 0}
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

    def _boundaries(self, record: dict) -> list[dict]:
        turn = record["turn_id"]
        if record["type"] == "started":
            if turn not in self.pending:
                self.pending[turn] = record["time"]
            elif self.pending[turn] != record["time"]:
                self.pending[turn] = None
            self.pending.move_to_end(turn)
            while len(self.pending) > MAX_PENDING:
                self.pending.popitem(last=False)
            return []
        events = []
        start = self.pending.get(turn)
        if start is not None and 0 < (record["time"] - start).total_seconds() <= 86400:
            events.append(self._boundary(record, "started", start))
            if record["type"] == "completed":
                self.timing_available = True
        events.append(self._boundary(record, record["type"], record["time"]))
        if record["type"] == "completed":
            self.pending.pop(turn, None)
        result = []
        for event in events:
            if event["id"] in self.seen:
                continue
            self.seen[event["id"]] = None
            while len(self.seen) > MAX_SEEN:
                self.seen.popitem(last=False)
            result.append(event)
        return result

    def _boundary(self, record: dict, kind: str, time: datetime) -> dict:
        session, turn = record["session_id"], record["turn_id"]
        return {
            "id": turn + ":" + kind,
            "kind": "conversation_boundary",
            "event": kind if kind in {"started", "completed"} else None,
            "session_id": session,
            "thread_id": session,
            "turn_id": turn,
            "root_turn_id": turn,
            "is_root": True,
            "agent": "trae",
            "source": "trae_local",
            "transport": "local_log",
            "client_version": self.version,
            "timestamp": time.isoformat(),
            "status": record["status"] if kind == "completed" else "running",
        }

    def scan(self) -> list[dict]:
        with self.lock:
            self.source_available = False
            if not self.enabled:
                return []
            self._detect()
            if not self.installed:
                return []
            self.read_error = False
            self.last_scan_at = datetime.now(UTC).isoformat()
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
                    record = parse_trae_line(line)
                    if record is not None:
                        events.extend(self._boundaries(record))
            if events:
                self.received += len(events)
                self.last_received = datetime.now(UTC).isoformat()
            return events

    def snapshot(self, observing: bool = True) -> dict:
        with self.lock:
            if not self.enabled:
                status, message = "unavailable", "当前运行环境未启用本地 TRAE CN 观察。"
            elif not self.installed:
                status, message = "not_installed", "未检测到本机 TRAE CN。"
            elif not observing:
                status, message = "paused", "观察已暂停，TRAE CN 任务会继续运行。"
            elif self.read_error:
                status, message = "unavailable", "暂时无法读取 TRAE CN 原生回合记录。"
            elif self.received:
                status, message = (
                    "watching",
                    "正在按原生会话与用户回合观察 TRAE CN；仅匹配到完整边界的回合显示耗时。",
                )
            else:
                status, message = "waiting", "已检测到 TRAE CN，等待可确认身份的原生回合日志。"
            limitation = "本地核心数据库非明文 SQLite，尚无可核验的模型调用与 token 用量；tokens、tok/s 和调用次数不可用。"
            return {
                "status": status,
                "installed": self.installed,
                "version": self.version,
                "source": "trae_local",
                "supported": self.enabled,
                "received": self.received,
                "last_received": self.last_received,
                "last_scan_at": self.last_scan_at,
                "usage_available": False,
                "timing_available": self.timing_available,
                "message": message + (" " + limitation if self.installed else ""),
                "usage_unavailable_reason": limitation,
                "capabilities": (["native_turns"] if self.received else [])
                + (["turn_timing"] if self.timing_available else []),
            }
