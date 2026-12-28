"""Read-only desktop database adapters; only allowlisted metadata leaves SQLite.

OpenCode 2.2 stores visible output/reasoning and uncached/cache input separately.
ZCode 3.16 stores attempts and user turns separately; zero defaults without native
usage evidence are unknown, particularly on failed attempts.
"""

import hashlib
import io
import json
import math
import plistlib
import re
import sqlite3
from collections import OrderedDict
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from threading import RLock

MAX_ROWS = 8192
MAX_SESSIONS = 512
MAX_JSON = 16 * 1024 * 1024


def digest(*values):
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:32]


def stamp(value):
    if type(value) not in {int, float} or not math.isfinite(value):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC).isoformat() if value > 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def count(value):
    return value if type(value) is int and 0 <= value <= 2**53 else None


def text_id(value):
    return value if isinstance(value, str) and 0 < len(value) <= 200 else None


@contextmanager
def readonly(path):
    if any(p.is_symlink() for p in [path, *path.parents]) or path.stat().st_size > 4 * 1024**3:
        raise OSError("unsupported database")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        ticks = 0

        def bounded():
            nonlocal ticks
            ticks += 1
            return ticks > 20000

        connection.set_progress_handler(bounded, 1000)
        yield connection
    finally:
        connection.close()


class DesktopMonitor:
    agent = ""
    name = ""
    bundle = ""
    app_name = ""
    relative_database = ""

    def __init__(self, home=None, app_paths=None, enabled=True):
        self.home = Path(home) if home is not None else Path.home()
        self.database = self.home / self.relative_database
        self.app_paths = (
            app_paths
            if app_paths is not None
            else [
                Path("/Applications") / (self.app_name + ".app"),
                self.home / "Applications" / (self.app_name + ".app"),
            ]
        )
        self.enabled = enabled
        self.lock = RLock()
        self.seen = OrderedDict()
        self.installed = False
        self.version = None
        self.received = 0
        self.last_received = None
        self.last_scan_at = None
        self.read_error = False
        self.usage_available = False
        self.timing_available = False
        self.offset = 0
        self.signature = None
        self.settled = False

    def detect(self):
        self.installed = self.database.is_file()
        for app in self.app_paths:
            p = Path(app) / "Contents/Info.plist"
            try:
                if p.is_symlink() or p.stat().st_size > 256 * 1024:
                    continue
                info = plistlib.loads(p.read_bytes())
                if info.get("CFBundleIdentifier") == self.bundle:
                    self.installed = True
                    self.version = text_id(info.get("CFBundleShortVersionString"))
                    break
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue

    def select_sessions(self, rows):
        # Revisit recent sessions and rotate old sessions without starving them.
        recent, old = rows[:8], rows[8:]
        if not old:
            return recent
        start = self.offset % len(old)
        selected = (old[start:] + old[:start])[:8]
        self.offset = (start + len(selected)) % len(old)
        return recent + selected

    def base(self, session, turn):
        sid = f"{self.agent}:local:" + digest(session)
        tid = f"{self.agent}:turn:" + digest(session, turn)
        return dict(
            agent=self.agent,
            source=self.agent + "_local",
            session_id=sid,
            thread_id=sid,
            turn_id=tid,
            root_turn_id=tid,
            client_version=self.version,
            connection_id=self.agent + "_local",
            connection_name="本机 " + self.name,
            protocol="local",
            transport="local_log",
        )

    def boundary(self, session, turn, time, event=None, status=None):
        return dict(
            self.base(session, turn),
            id=self.agent + "-boundary:" + digest(session, turn, event),
            kind="conversation_boundary",
            is_root=True,
            timestamp=stamp(time),
            event=event,
            status=status,
        )

    def scan(self):
        with self.lock:
            self.source_available = False
            if not self.enabled:
                return []
            self.detect()
            self.last_scan_at = datetime.now(UTC).isoformat()
            self.read_error = False
            if not self.database.exists():
                return []
            self.source_available = True
            try:
                signature = tuple(
                    (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None
                    for p in (self.database, Path(str(self.database) + "-wal"))
                )
                if self.settled and signature == self.signature:
                    return []
                with readonly(self.database) as connection:
                    events = self.read(connection)
                self.signature = signature
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                self.read_error = True
                return []
            return self.changes(events)

    def changes(self, events):
        changed = []
        for event in events:
            if not event.get("timestamp"):
                continue
            fingerprint = digest(event)
            if self.seen.get(event["id"]) == fingerprint:
                continue
            self.seen[event["id"]] = fingerprint
            self.seen.move_to_end(event["id"])
            while len(self.seen) > 32768:
                self.seen.popitem(last=False)
            changed.append(event)
            self.usage_available |= event.get("input_tokens") is not None
            self.timing_available |= (
                event.get("duration_ms") is not None or event.get("event") == "completed"
            )
        if changed:
            self.received += len(changed)
            self.last_received = datetime.now(UTC).isoformat()
        return changed

    def snapshot(self, observing=True):
        with self.lock:
            if self.enabled:
                self.detect()
            if not self.enabled:
                status, message = "unavailable", f"当前环境未启用本机 {self.name} 观察。"
            elif not self.installed:
                status, message = "not_installed", f"未检测到本机 {self.name}。"
            elif not observing:
                status, message = "paused", "观察已暂停，客户端任务会继续运行。"
            elif self.read_error:
                status, message = "unavailable", "本地记录暂不可读或格式不受支持，正在等待重试。"
            elif self.received:
                status, message = "watching", f"正在按 {self.name} 原生会话与用户轮次分别观察。"
            else:
                status, message = "waiting", f"已检测到 {self.name}，等待本机可读取的对话记录。"
            return dict(
                status=status,
                message=message,
                installed=self.installed,
                version=self.version,
                source=self.agent + "_local",
                supported=bool(self.received),
                received=self.received,
                last_received=self.last_received,
                last_scan_at=self.last_scan_at,
                usage_available=self.usage_available,
                timing_available=self.timing_available,
                capabilities=["独立会话", "独立用户轮次", "只读本地记录"],
            )


class OpenCodeMonitor(DesktopMonitor):
    agent, name, app_name, bundle = "opencode", "OpenCode 2", "OpenCode 2", "ai.opencode.desktop"
    relative_database = ".local/share/opencode/opencode.db"

    def read(self, db):
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        events = []
        self.settled = True
        for version, sessions, messages in [
            (2, "session_v2", "session_message"),
            (1, "session", "message"),
        ]:
            if not {sessions, messages}.issubset(tables):
                continue
            rows = list(
                db.execute(
                    f"SELECT id FROM {sessions} "
                    + (
                        "WHERE id NOT IN (SELECT id FROM session_v2) "
                        if version == 1 and "session_v2" in tables
                        else ""
                    )
                    + "ORDER BY time_updated DESC LIMIT ?",
                    (MAX_SESSIONS,),
                )
            )
            self.settled &= len(rows) <= 8
            for session in self.select_sessions(rows):
                # v2 is an ordered event log; v1 has an explicit assistant.parentID.
                role = "type" if version == 2 else "json_extract(data,'$.role')"
                order = "seq DESC" if version == 2 else "time_created DESC, id DESC"
                native_type = "type" if version == 2 else "NULL AS type"
                records = list(
                    db.execute(
                        f"""WITH bounded AS (
                    SELECT id, time_created, {native_type},
                      CASE WHEN length(data)<=? AND json_valid(data) THEN data ELSE '{{}}' END AS data
                    FROM {messages} WHERE session_id=? ORDER BY {order} LIMIT ?
                    ) SELECT id, {role} AS role, time_created,
                    json_extract(data,'$.parentID') AS parent,
                    json_extract(data,'$.time.created') AS started,
                    json_extract(data,'$.time.completed') AS completed,
                    json_extract(data,'$.time.streamed') AS streamed,
                    json_extract(data,'$.model.id') AS model2,
                    json_extract(data,'$.modelID') AS model1,
                    json_extract(data,'$.tokens') AS tokens,
                    json_extract(data,'$.finish') AS finish,
                    json_extract(data,'$.status') AS status,
                    json_extract(data,'$.outcome') AS outcome,
                    json_type(data,'$.error') IN ('object','text') AS failed
                    FROM bounded""",
                        (MAX_JSON, session["id"], MAX_ROWS),
                    )
                )
                # Read the newest bounded window. A leading assistant without a
                # visible user/parent is omitted, never attached to another turn.
                # Native v2 type/time/id survive an oversized body; its metrics
                # remain unknown, so it cannot create a falsely complete usage sum.
                events.extend(self.project(session["id"], list(reversed(records)), version))
        return events

    def project(self, session, records, version=2, partial=False):
        users = {r["id"]: r for r in records if r["role"] == "user"}
        events, current = [], None
        for r in records:
            if r["role"] == "user":
                current = r["id"]
                events.append(self.boundary(session, current, r["started"] or r["time_created"]))
                continue
            turn = r["parent"] if version == 1 else current
            if turn not in users:
                continue
            if r["role"] == "idle" and version == 2:
                status = {
                    "succeeded": "completed",
                    "failed": "error",
                    "cancelled": "cancelled",
                }.get(r["outcome"])
                start = users[turn]["started"] or users[turn]["time_created"]
                end = r["started"] or r["time_created"]
                if status and stamp(start) and stamp(end) and end >= start:
                    events += [
                        self.boundary(session, turn, start, "started"),
                        self.boundary(session, turn, end, "completed", status),
                    ]
                current = None
                continue
            if r["role"] not in {"assistant", "compaction"}:
                continue
            start, end = r["started"] or r["time_created"], r["completed"]
            status = (
                "error"
                if r["failed"] or r["status"] == "failed"
                else "success"
                if end or r["status"] == "completed"
                else "running"
            )
            raw = json.loads(r["tokens"]) if isinstance(r["tokens"], str) else {}
            raw = raw if isinstance(raw, dict) else {}
            cache = raw.get("cache") if isinstance(raw.get("cache"), dict) else {}
            parts = [
                count(raw.get("input")),
                count(cache.get("read")),
                count(cache.get("write")),
                count(raw.get("output")),
                count(raw.get("reasoning")),
            ]
            known = all(p is not None for p in parts) and any(parts)
            inp = sum(parts[:3]) if known else None
            out = sum(parts[3:]) if known else None
            # v2 step.completed includes tool execution; only step.streamed ends
            # the model stream. Legacy records without it have unknown call timing.
            stream_end = r["streamed"] if version == 2 else None
            duration = (
                stream_end - start
                if stamp(start) and stamp(stream_end) and stream_end >= start
                else None
            )
            events.append(
                dict(
                    self.base(session, turn),
                    id=self.agent + "-request:" + digest(session, r["id"]),
                    kind="request",
                    timestamp=stamp(start),
                    end_time=stamp(stream_end) or stamp(end) or stamp(start),
                    status=status,
                    model=text_id(r["model2"] or r["model1"]),
                    input_tokens=inp,
                    output_tokens=out,
                    reasoning_tokens=parts[4] if known else None,
                    cache_read_tokens=parts[1] if known else None,
                    cache_creation_tokens=parts[2] if known else None,
                    duration_ms=duration,
                    duration_scope="request" if duration is not None else None,
                    timing_source=self.agent + "_local",
                    token_source="usage" if known else None,
                    history_partial=partial,
                )
            )
        return events


class AntigravityMonitor(DesktopMonitor):
    agent, name, app_name, bundle = (
        "antigravity",
        "Antigravity",
        "Antigravity",
        "com.google.antigravity",
    )
    relative_database = ".gemini/antigravity/conversation_summaries.db"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.files = OrderedDict()

    def read(self, db):
        # Transcript writes can follow the index update. Check file signatures
        # even when the SQLite index has not changed. Index -1 can mean step 0.
        rows = list(
            db.execute(
                """SELECT conversation_id,last_user_input_step_index,last_user_input_time
               FROM conversation_summaries
               WHERE nesting_depth=0 AND coalesce(parent_conversation_id, '')=''
               ORDER BY last_user_input_time DESC LIMIT ?""",
                (MAX_SESSIONS,),
            )
        )
        events = []
        budget = MAX_JSON
        for session, index, raw in self.select_sessions(rows):
            anchored = None
            if not text_id(session) or not re.fullmatch(r"[\w-]+", session):
                continue
            # Keep the exact native ID of an earlier summary-only import.
            if count(index) is not None and text_id(raw):
                try:
                    when = datetime.fromisoformat(raw)
                    if when.tzinfo and when.year >= 2000:
                        anchored = index
                        event = self.boundary(session, index, None)
                        event["timestamp"] = when.astimezone(UTC).isoformat()
                        events.append(event)
                except (ValueError, OverflowError):
                    pass
            path = (
                self.database.parent / "brain" / session / ".system_generated/logs/transcript.jsonl"
            )
            try:
                if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file():
                    continue
                stat = path.stat()
                signature = stat.st_ino, stat.st_mtime_ns, stat.st_size
                if self.files.get(session) == signature or stat.st_size > budget:
                    continue
                budget -= stat.st_size
                with path.open("rb") as stream:
                    data = stream.read(stat.st_size)
                if len(data) != stat.st_size:
                    continue
                events.extend(self._transcript(session, data, anchored))
                self.files[session] = signature
                self.files.move_to_end(session)
                if len(self.files) > MAX_SESSIONS:
                    self.files.popitem(last=False)
            except OSError:
                continue
        return events

    def _transcript(self, session, data, anchored):
        # Read one canonical transcript, not the nested mirrors or FTS copies.
        turn = None
        seen = set()
        for line in islice(io.BytesIO(data), MAX_ROWS):
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                index = count(row.get("step_index"))
                when = datetime.fromisoformat(row.get("created_at"))
                if index is None or not when.tzinfo or when.year < 2000:
                    turn = None
                    continue
                time = when.timestamp() * 1000
            except (TypeError, ValueError, OverflowError, RecursionError):
                turn = None
                continue
            if index in seen:
                continue
            seen.add(index)
            if row.get("type") == "USER_INPUT":
                turn = index if row.get("source") == "USER_EXPLICIT" else None
                if turn is not None and turn != anchored:
                    yield self.boundary(session, turn, time)
                continue
            if (
                turn is None
                or index <= turn
                or row.get("type") != "PLANNER_RESPONSE"
                or row.get("source") != "MODEL"
                or row.get("status") != "DONE"
            ):
                continue
            # The input counter excludes cache reads in the native transcript.
            inp, read, out = (
                count(row.get(k)) for k in ("input_tokens", "cache_read_tokens", "output_tokens")
            )
            known = None not in (inp, read, out) and any((inp, read, out))
            model = text_id(row.get("model"))
            yield dict(
                self.base(session, turn),
                id="antigravity-request:" + digest(session, index),
                kind="request",
                timestamp=stamp(time),
                end_time=stamp(time),
                status="success",
                model=model if model and re.fullmatch(r"[\w./:+@-]+", model) else None,
                input_tokens=inp + read if known else None,
                cache_read_tokens=read if known else None,
                output_tokens=out if known else None,
                token_source="usage" if known else None,
            )


class ZCodeMonitor(DesktopMonitor):
    agent, name, app_name, bundle = "zcode", "ZCode", "ZCode", "dev.zcode.app"
    relative_database = ".zcode/cli/db/db.sqlite"

    def read(self, db):
        sessions = list(
            db.execute("SELECT id FROM session ORDER BY time_updated DESC LIMIT ?", (MAX_SESSIONS,))
        )
        events = []
        columns = {row[1] for row in db.execute("PRAGMA table_info(model_usage)")}
        purpose = "query_source" if "query_source" in columns else "NULL"
        first_token = "time_to_first_token_ms" if "time_to_first_token_ms" in columns else "NULL"
        for session in self.select_sessions(sessions):
            sid = session["id"]
            turns = list(
                db.execute(
                    """SELECT turn_id,status,started_at,completed_at,model_request_count
                FROM turn_usage WHERE session_id=? ORDER BY started_at DESC LIMIT ?""",
                    (sid, MAX_ROWS),
                )
            )
            for turn in turns:
                tid, start, end = turn["turn_id"], turn["started_at"], turn["completed_at"]
                if not text_id(tid) or not stamp(start):
                    continue
                valid_end = stamp(end) and end >= start
                events.append(
                    self.boundary(sid, tid, start, "started" if valid_end else None, turn["status"])
                )
                if valid_end:
                    events.append(self.boundary(sid, tid, end, "completed", turn["status"]))
                records = list(
                    db.execute(
                        f"""SELECT id,status,model_id,started_at,completed_at,duration_ms,
                    input_tokens,output_tokens,reasoning_tokens,cache_read_input_tokens,cache_creation_input_tokens,
                    provider_total_tokens,{purpose} AS purpose, {first_token} AS ttft,
                    CASE WHEN json_valid(raw_usage_json) THEN
                      json_type(raw_usage_json,'$.inputTokens') IN ('integer','real') AND
                      json_type(raw_usage_json,'$.outputTokens') IN ('integer','real')
                    ELSE 0 END AS has_usage
                    FROM model_usage WHERE session_id=? AND turn_id=? ORDER BY started_at DESC LIMIT ?""",
                        (sid, tid, MAX_ROWS),
                    )
                )
                # The native turn counter excludes automatic titles. Reclassify
                # prior imports by exact request ID, including on a fresh replay.
                interactive = []
                for r in records:
                    if r["purpose"] == "session_title":
                        events.append(
                            dict(
                                self.base(sid, tid),
                                id="zcode-request:" + digest(sid, r["id"]),
                                kind="session_title",
                                timestamp=stamp(r["started_at"]),
                            )
                        )
                    else:
                        interactive.append(r)
                for r in interactive:
                    start, end = r["started_at"], r["completed_at"]
                    valid = (
                        stamp(start)
                        and stamp(end)
                        and end >= start
                        and r["duration_ms"] == end - start
                    )
                    known = (
                        bool(r["has_usage"])
                        and count(r["input_tokens"]) is not None
                        and count(r["output_tokens"]) is not None
                    )
                    inp = count(r["input_tokens"]) if known else None
                    cache = (count(r["cache_read_input_tokens"]) or 0) + (
                        count(r["cache_creation_input_tokens"]) or 0
                    )
                    if known and cache:
                        # ZCode accepts providers with both inclusive/exclusive
                        # cache conventions. Reconcile only exact provider totals.
                        total = count(r["provider_total_tokens"])
                        if total == inp + r["output_tokens"]:
                            pass
                        elif total == inp + cache + r["output_tokens"]:
                            inp += cache
                        else:
                            inp = None
                    events.append(
                        dict(
                            self.base(sid, tid),
                            id="zcode-request:" + digest(sid, r["id"]),
                            kind="request",
                            timestamp=stamp(start),
                            end_time=stamp(end) or stamp(start),
                            status="success" if r["status"] == "completed" else r["status"],
                            model=text_id(r["model_id"]),
                            input_tokens=inp,
                            output_tokens=count(r["output_tokens"]) if known else None,
                            reasoning_tokens=count(r["reasoning_tokens"]) if known else None,
                            cache_read_tokens=count(r["cache_read_input_tokens"])
                            if known
                            else None,
                            cache_creation_tokens=count(r["cache_creation_input_tokens"])
                            if known
                            else None,
                            duration_ms=r["duration_ms"] if valid else None,
                            duration_scope="request" if valid else None,
                            timing_source="zcode_local",
                            token_source="usage" if known else None,
                            ttft_ms=r["ttft"]
                            if valid
                            and count(r["ttft"]) is not None
                            and r["ttft"] <= r["duration_ms"]
                            else None,
                            history_partial=len(interactive) != turn["model_request_count"],
                        )
                    )
        return events
