"""Bounded, read-only Cursor user-turn metadata reader.

Cursor 3.27.22 stores ordered human/AI headers in cursorDiskKV. Human bubble IDs
identify independent user turns; an AI bubble can be a tool/thinking/text fragment,
not a model request. Their fragment clocks and server stepDurationMs therefore
never become request timing or a whole-turn wall clock here. The client's local
bubble tokenCount is a placeholder (all 7,000 inspected records were zero), not
provider usage. No text, tool arguments, file paths, credentials or blobs are read
into Python: SQLite projects only the explicit header metadata below.
"""

import hashlib
import json
import math
import plistlib
import re
import sqlite3
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

from tokenspeed.desktop_sources import DesktopMonitor, stamp

MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_CANDIDATES = 256
MAX_SESSIONS = 32
MAX_HEADERS_PER_SESSION = 4096
MAX_TOTAL_HEADERS = 8192
MAX_CHUNKS = 16
MAX_SEEN = 8192
MAX_DB_BYTES = 4 * 1024**3
_BUNDLE = "com.todesktop.230313mzl4w4u92"


def _identifier(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        return None
    return value if all(c.isalnum() or c in "-_:./" for c in value) else None


def _digest(*values):
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:32]


def _stamp(value):
    try:
        if type(value) in {int, float} and math.isfinite(value) and 0 < value < 253402300799000:
            return datetime.fromtimestamp(value / 1000, UTC)
        if isinstance(value, str) and len(value) <= 80:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _count(value, maximum):
    return value if type(value) is int and 0 <= value <= maximum else None


# JSON is projected inside SQLite so headers' textPreview/toolDisplayPath and the
# composer draft, encrypted state and authentication storage never leave SQLite.
_HEADER_PROJECTION = """json_object(
    'bubbleId', json_extract(h.value, '$.bubbleId'),
    'type', json_extract(h.value, '$.type'),
    'createdAt', json_extract(h.value, '$.createdAt'),
    'startedAtMs', json_extract(h.value, '$.startedAtMs'),
    'completedAtMs', json_extract(h.value, '$.completedAtMs'),
    'isSimulatedMsg', json_extract(h.value, '$.grouping.isSimulatedMsg'),
    'routedModelLabel', json_extract(h.value, '$.grouping.routedModelLabel')
)"""


def project_cursor_turns(composer: dict, headers: list[dict], version=None) -> list[dict]:
    """Project native ordered human boundaries; never count AI fragments as calls."""
    composer_id = _identifier(composer.get("composerId"))
    if not composer_id:
        return []
    groups = OrderedDict()
    current = None
    for header in headers[:MAX_HEADERS_PER_SESSION]:
        bubble = _identifier(header.get("bubbleId"))
        if not bubble:
            continue
        if header.get("type") == 1:
            # A simulated human message is not a user's independent turn.
            current = None if header.get("isSimulatedMsg") else bubble
            if current is not None:
                groups.setdefault(current, []).append(header)
        elif header.get("type") == 2 and current is not None:
            groups[current].append(header)
    result = []
    latest = next(reversed(groups), None)
    for user_id, records in groups.items():
        human = records[0]
        started = _stamp(human.get("createdAt")) or _stamp(human.get("startedAtMs"))
        if started is None:
            continue
        activity = [started]
        for record in records:
            for field in ("createdAt", "startedAtMs", "completedAtMs"):
                if stamp := _stamp(record.get(field)):
                    activity.append(stamp)
        status = "incomplete"
        if user_id == latest:
            status = {
                "completed": "completed",
                "aborted": "cancelled",
                "error": "error",
                "generating": "running",
                "running": "running",
                "streaming": "running",
            }.get(composer.get("status"), "incomplete")
            if composer.get("generating") and status == "incomplete":
                status = "running"
        models = [_identifier(record.get("routedModelLabel")) for record in records]
        model = next((item for item in reversed(models) if item), None)
        if model is None:
            # Saved on this exact human input at submission time. The composer's
            # current modelConfig can change later and must not label old turns.
            requested = _identifier(human.get("requestedModelName"))
            model = "Auto（实际模型未提供）" if requested in {"default", "auto"} else requested
        turn_id = "cursor:turn:" + _digest(composer_id, user_id)
        session_id = "cursor:local:" + _digest(composer_id)
        result.append(
            {
                "id": "cursor-boundary:" + _digest(composer_id, user_id),
                "kind": "conversation_boundary",
                "agent": "cursor",
                "source": "cursor_local",
                "session_id": session_id,
                "thread_id": session_id,
                "turn_id": turn_id,
                "root_turn_id": turn_id,
                # Existence and a native user timestamp are proven, but no matching
                # whole-user-turn completion clock exists in these persisted headers.
                "event": None,
                "is_root": True,
                "status": status,
                "timestamp": started.isoformat(),
                "last_seen": max(activity).isoformat(),
                "duration_ms": None,
                "duration_scope": None,
                "timing_source": "unavailable",
                "input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
                "token_source": None,
                "avg_tps": None,
                "model": model,
                "client_version": version,
                "history_partial": False,
            }
        )
    return result


class CursorBuildMonitor(DesktopMonitor):
    """Only link a daemon measurement to an unambiguous Cursor local-loop attempt."""

    agent, name = "cursor", "Grok Build"
    relative_database = "Library/Application Support/Cursor/molten/logs/molten.log"
    MAX_TAIL = 4 * 1024**2

    @staticmethod
    def _lines(path):
        with path.open("rb") as stream:
            start = max(0, path.stat().st_size - CursorBuildMonitor.MAX_TAIL)
            stream.seek(start)
            data = stream.read(CursorBuildMonitor.MAX_TAIL)
        for line in data.splitlines(keepends=True)[int(start > 0) :]:
            if len(line) > 128 * 1024 or not line.endswith(b"\n"):
                continue
            text = line.decode("utf-8", "replace")
            time = _stamp(text.partition(" ")[0])
            if time:
                yield time.timestamp() * 1000, text

    def _outcomes(self):
        for time, line in self._lines(self.database):
            _, marker, payload = line.partition("[composer] agent.turn.outcome ")
            if not marker:
                continue
            try:
                row = json.loads(payload)
                if not isinstance(row, dict):
                    continue
                duration = float(row.get("duration_ms"))
                ttft = float(row.get("ttft_ms") or 0)
                session = _identifier(row.get("conversation_id"))
                request = _identifier(row.get("request_id"))
                model = _identifier(row.get("model_intent"))
                if (
                    session
                    and request
                    and model
                    and 0 < duration <= 86400000
                    and row.get("outcome") == "success"
                    and row.get("served_runtime") == "agent_host_local_loop"
                    and int(row.get("retries_attempted", 0)) == 0
                ):
                    yield session, request, model, time, duration, ttft
            except (ValueError, TypeError, OverflowError, RecursionError):
                continue

    def _daemon(self, path):
        attempts, usage = [], []
        for time, line in self._lines(path):
            if "RunInference attempt opened " in line:
                request = re.search(r'\battemptRequestId: "([\w.-]{1,200})"', line)
                attempts.append((time, request[1] if request else None))
            if "Setting token details for client token ring " not in line:
                continue
            model = re.search(r'\bmodelName: "([\w./:-]{1,200})"', line)
            if (
                not model
                or 'action: "userMessageAction"' not in line
                or 'loop: "local_loop"' not in line
            ):
                continue
            counters = dict(re.findall(r"\b(\w+Tokens): (\d{1,15})(?=[,}])", line))
            keys = (
                "inputTokens",
                "outputTokens",
                "cacheReadTokens",
                "cacheWriteTokens",
                "usedTokens",
            )
            if not all(key in counters for key in keys):
                continue
            inp, out, read, write, total = (int(counters[key]) for key in keys)
            if total == inp + out and total > 0 and read + write <= inp:
                usage.append((time, model[1], inp, out, read, write))
        return attempts, usage

    def scan(self):
        self.source_available = False
        if not self.enabled:
            return []
        daemon = self.home / ".grok/agent-host-daemon/daemon.log"
        paths = (self.database, daemon)
        try:
            if any(
                any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file()
                for path in paths
            ):
                return []
            signature = tuple((s.st_ino, s.st_size, s.st_mtime_ns) for s in map(Path.stat, paths))
            if self.signature == signature:
                self.source_available = self.usage_available
                return []
            outcomes = list(self._outcomes())
            if not outcomes:
                return []
            attempts, usage = self._daemon(daemon)
        except OSError:
            return []
        self.signature = signature
        events = []
        for session, request, model, end, duration, ttft in outcomes:
            start = end - duration
            # Usage rows have no request ID. A matching model and proximity
            # alone cannot prove the association. Reject concurrent attempts.
            opened = [(t, rid) for t, rid in attempts if start <= t <= end]
            # A transport can reopen the same attempt. Distinct IDs or
            # multiple ring updates would make this attribution ambiguous.
            if {rid for _, rid in opened} != {request}:
                continue
            hits = [row for row in usage if start <= row[0] <= end]
            if len(hits) != 1 or hits[0][0] < opened[-1][0] or hits[0][1] != model:
                continue
            _, _, inp, out, read, write = hits[0]
            sid = "molten:" + session
            events.extend(
                [
                    self.boundary(sid, request, start, "started"),
                    self.boundary(sid, request, end, "completed", "completed"),
                    dict(
                        self.base(sid, request),
                        id="cursor-build:" + _digest(session, request),
                        kind="request",
                        timestamp=stamp(opened[0][0]),
                        end_time=stamp(end),
                        model=model,
                        status="success",
                        input_tokens=inp,
                        output_tokens=out,
                        cache_read_tokens=read,
                        cache_creation_tokens=write,
                        token_source="usage",
                        turn_ttft_ms=ttft if 0 < ttft <= duration else None,
                        match_method="cursor_attempt_window",
                    ),
                ]
            )
        self.source_available = bool(events)
        return self.changes(events)


class CursorMonitor:
    def __init__(self, home=None, app_paths=None, enabled=True):
        self.home = Path(home) if home is not None else Path.home()
        self.root = self.home / "Library/Application Support/Cursor"
        self.database = self.root / "User/globalStorage/state.vscdb"
        self.build = CursorBuildMonitor(home=self.home, app_paths=[], enabled=enabled)
        self.app_paths = (
            app_paths
            if app_paths is not None
            else (
                Path("/Applications/Cursor.app"),
                self.home / "Applications/Cursor.app",
            )
        )
        self.enabled = enabled
        self.lock = RLock()
        self.seen = OrderedDict()
        self.received = 0
        self.last_received = None
        self.last_scan_at = None
        self.version = None
        self.installed = False
        self.read_error = False
        self.backfill_offset = 0
        self.signature = None
        self.remaining = 0
        if enabled:
            self._detect()

    def _detect(self):
        for app in self.app_paths:
            path = Path(app) / "Contents/Info.plist"
            try:
                if path.is_symlink() or path.stat().st_size > 256 * 1024:
                    continue
                info = plistlib.loads(path.read_bytes())
                if info.get("CFBundleIdentifier") != _BUNDLE:
                    continue
                self.installed = True
                version = info.get("CFBundleShortVersionString")
                self.version = version[:80] if isinstance(version, str) else None
                break
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue
        self.installed = self.installed or self.root.is_dir()

    def _composers(self, connection):
        rows = connection.execute(
            """
            SELECT json_object(
                'composerId', json_extract(value, '$.composerId'),
                'status', json_extract(value, '$.status'),
                'createdAt', json_extract(value, '$.createdAt'),
                'lastUpdatedAt', json_extract(value, '$.lastUpdatedAt'),
                'chunkCount', json_extract(value, '$.headerLog.chunkCount'),
                'headerCount', json_extract(value, '$.headerLog.count'),
                'generating', json_array_length(value, '$.generatingBubbleIds') > 0
            ) FROM cursorDiskKV
            WHERE key >= 'composerData:' AND key < 'composerData;'
              AND length(value) <= ? AND json_valid(value)
            ORDER BY rowid DESC LIMIT ?
        """,
            (MAX_JSON_BYTES, MAX_CANDIDATES),
        ).fetchall()
        candidates = [json.loads(row[0]) for row in rows]
        candidates.sort(
            key=lambda item: (
                _stamp(item.get("lastUpdatedAt"))
                or _stamp(item.get("createdAt"))
                or datetime.min.replace(tzinfo=UTC)
            ),
            reverse=True,
        )
        # Revisit active sessions every scan while walking older sessions too;
        # a busy recent session must not permanently hide another conversation.
        recent_count = max(1, MAX_SESSIONS // 2)
        recent, older = candidates[:recent_count], candidates[recent_count:]
        slots = MAX_SESSIONS - len(recent)
        if self.remaining == 0:
            self.remaining = len(older)
        if not older or slots <= 0:
            self.remaining = 0
            return recent
        start = self.backfill_offset % len(older)
        selected = (older[start:] + older[:start])[:slots]
        self.backfill_offset = (start + len(selected)) % len(older)
        self.remaining = max(0, self.remaining - len(selected))
        return recent + selected

    def _headers(self, connection, composer, budget):
        composer_id = _identifier(composer.get("composerId"))
        if not composer_id:
            return []
        chunks = _count(composer.get("chunkCount"), 100000)
        limit = min(budget, MAX_HEADERS_PER_SESSION)
        if chunks is None:
            keys = [("composerData:" + composer_id, "$.fullConversationHeadersOnly")]
        else:
            keys = [
                (f"composerConvHeaders:{composer_id}:{index:06d}", "$")
                for index in reversed(range(max(0, chunks - MAX_CHUNKS), chunks))
            ]
        rows = []
        for key, path in keys:
            remaining = limit - len(rows)
            if remaining <= 0:
                break
            query = f"""
                SELECT {_HEADER_PROJECTION}
                FROM cursorDiskKV d, json_each(d.value, ?) h
                WHERE d.key = ? AND length(d.value) <= ? AND json_valid(d.value)
                ORDER BY CAST(h.key AS INTEGER) DESC LIMIT ?
            """
            selected = [
                json.loads(row[0])
                for row in connection.execute(query, (path, key, MAX_JSON_BYTES, remaining))
            ]
            rows = list(reversed(selected)) + rows
        # Older inline headers omit their timestamp. Read only that human
        # bubble's timestamp, simulation flag and saved model option, not its body.
        for header in rows:
            if header.get("type") != 1:
                continue
            bubble = _identifier(header.get("bubbleId"))
            if not bubble:
                continue
            row = connection.execute(
                """
                SELECT json_extract(value, '$.createdAt'),
                       json_extract(value, '$.isSimulatedMsg'),
                       json_extract(value, '$.modelInfo.modelName')
                FROM cursorDiskKV WHERE key = ? AND length(value) <= ? AND json_valid(value)
            """,
                (f"bubbleId:{composer_id}:{bubble}", MAX_JSON_BYTES),
            ).fetchone()
            if row:
                if header.get("createdAt") is None:
                    header["createdAt"] = row[0]
                header["isSimulatedMsg"] = bool(header.get("isSimulatedMsg") or row[1])
                header["requestedModelName"] = _identifier(row[2])
        return rows

    def scan(self):
        with self.lock:
            events = self._scan_composers()
            self.build.version = self.version
            linked = self.build.scan()
            self.source_available |= self.build.source_available
            if self.build.source_available:
                self.read_error = False
            if linked:
                self.received += len(linked)
                self.last_received = self.build.last_received
            return events + linked

    def _scan_composers(self):
        with self.lock:
            self.source_available = False
            if not self.enabled:
                return []
            self._detect()
            self.last_scan_at = datetime.now(UTC).isoformat()
            self.read_error = False
            if not self.installed or not self.database.exists():
                return []
            self.source_available = True
            try:
                if (
                    any(
                        path.is_symlink()
                        for path in (
                            self.root,
                            self.root / "User",
                            self.database.parent,
                            self.database,
                        )
                    )
                    or self.database.stat().st_size > MAX_DB_BYTES
                ):
                    self.read_error = True
                    return []
                signature = tuple(
                    (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_size)
                    if p.exists()
                    else None
                    for p in (self.database, Path(str(self.database) + "-wal"))
                )
                if signature == self.signature and not self.remaining:
                    return []
                if signature != self.signature:
                    self.remaining = 0
                connection = sqlite3.connect(
                    self.database.as_uri() + "?mode=ro", uri=True, timeout=0.2
                )
                try:
                    connection.execute("PRAGMA query_only=ON")
                    instructions = 0

                    def bounded():
                        nonlocal instructions
                        instructions += 1000
                        return instructions > 10_000_000

                    connection.set_progress_handler(bounded, 1000)
                    composers = self._composers(connection)
                    budget = MAX_TOTAL_HEADERS
                    projected = []
                    for composer in composers:
                        if budget <= 0:
                            self.remaining = 0
                            break
                        headers = self._headers(connection, composer, budget)
                        budget -= len(headers)
                        projected.extend(project_cursor_turns(composer, headers, self.version))
                    self.signature = signature
                finally:
                    connection.close()
            except (OSError, sqlite3.Error, ValueError, TypeError):
                self.read_error = True
                return []
            changed = []
            for event in projected:
                fingerprint = _digest(json.dumps(event, sort_keys=True))
                if self.seen.get(event["id"]) == fingerprint:
                    continue
                self.seen[event["id"]] = fingerprint
                self.seen.move_to_end(event["id"])
                while len(self.seen) > MAX_SEEN:
                    self.seen.popitem(last=False)
                changed.append(event)
            if changed:
                self.received += len(changed)
                self.last_received = datetime.now(UTC).isoformat()
            return changed

    def snapshot(self, observing=True):
        with self.lock:
            if not self.enabled:
                status, message = "unavailable", "当前环境未启用本机 Grok Build 观察。"
            elif not self.installed:
                status, message = "not_installed", "未检测到本机 Grok Build。"
            elif not observing:
                status, message = "paused", "观察已暂停，Grok Build 任务会继续运行。"
            elif self.read_error:
                status, message = "unavailable", "暂时无法读取本机 Grok Build 对话元数据。"
            elif self.received:
                status, message = (
                    "watching",
                    "已匹配 Grok Build 的请求、时间窗口和模型用量。"
                    if self.build.usage_available
                    else "已读取 Grok Build 原生回合，等待可以核对的本地用量。",
                )
            else:
                status, message = "waiting", "已检测到 Grok Build，等待本机用户对话轮次。"
            return {
                "status": status,
                "message": message,
                "installed": self.installed,
                "version": self.version,
                "source": "cursor_local",
                "supported": bool(self.received),
                "received": self.received,
                "last_received": self.last_received,
                "last_scan_at": self.last_scan_at,
                "usage_available": self.build.usage_available,
                "timing_available": self.build.timing_available,
                "capabilities": ["独立会话", "原生用户轮次"] if self.received else [],
            }
