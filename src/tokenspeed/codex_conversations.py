"""Read native Codex turn boundaries and response usage without retaining content.

Only the first session_meta in a rollout identifies its real thread. Forked
rollouts can contain their parent's metadata and task events as inherited
history; those must never become new user conversations. token_count snapshots
and cumulative turn/thread usage are deliberately ignored.
"""

import hashlib
import json
import re
import sqlite3
from collections import OrderedDict
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import RLock

from tokenspeed.codex_settings import REASONING_EFFORTS, SERVICE_TIERS, CodexTurnSettings

MAX_FILES = 64
MAX_LINE_BYTES = 512 * 1024
MAX_READ_BYTES = 4 * 1024 * 1024
INITIAL_TAIL_BYTES = 2 * 1024 * 1024
# Keep the per-scan budget bounded, but continue to the header on later scans.
MAX_HISTORY_BYTES: int | None = None
HISTORY_CHUNK_BYTES = 1024 * 1024
MAX_SEEN = 16000
MAX_TURNS = 1024
MAX_CATALOG_BYTES = 4 * 1024 * 1024
MODEL_CATALOGS = ("models_cache.codex_work_desktop.json", "models_cache.json")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_ROLLOUT = re.compile(rf"rollout-\d{{4}}-\d{{2}}-\d{{2}}T[^/]+-({_UUID})(?:_{_UUID})?\.jsonl")
_YEAR = re.compile(r"\d{4}")
_MONTH_DAY = re.compile(r"\d{2}")


def _identifier(value: object) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        return None
    return value if all(c.isalnum() or c in "-_:./" for c in value) else None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 else None


def _timestamp(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.astimezone(UTC).isoformat() if moment.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _decode(line: bytes) -> dict | None:
    if not 0 < len(line) <= MAX_LINE_BYTES:
        return None
    try:
        data = json.loads(line)
        return data if isinstance(data, dict) and isinstance(data.get("payload"), dict) else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


class CodexConversationMonitor:
    """Incrementally emit metadata events for a separate idempotent turn registry.

    Each scan reads at most MAX_READ_BYTES of rollouts, including their headers.
    The optional desktop settings lookup has its own row and record-size limits.
    Initial reads start at a recent tail, so a missing boundary remains missing
    rather than guessing a start time from the first observed response. Partial
    lines are re-read by offset; no raw fragments are saved between scans.
    """

    def __init__(self, home: Path | None = None, enabled: bool = True):
        self.home = Path(home) if home is not None else Path.home()
        self.root = self.home / ".codex" / "sessions"
        self.enabled = enabled
        self.lock = RLock()
        self.cursors: OrderedDict[Path, dict] = OrderedDict()
        self.settings = CodexTurnSettings(self.root.parent / "logs_2.sqlite")
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.received = 0
        self.last_received: str | None = None
        self.installed = enabled and self.root.is_dir()
        self.read_error = False
        self.usage_available = False
        self.timing_available = False
        self._next_file = 0
        self._next_history = 0
        self.backfilling = False

    def _files(self) -> list[Path]:
        if self.root.is_symlink():
            return []
        found = []
        try:
            for year in self.root.iterdir():
                if not _YEAR.fullmatch(year.name) or year.is_symlink() or not year.is_dir():
                    continue
                for month in year.iterdir():
                    if (
                        not _MONTH_DAY.fullmatch(month.name)
                        or month.is_symlink()
                        or not month.is_dir()
                    ):
                        continue
                    for day in month.iterdir():
                        if (
                            not _MONTH_DAY.fullmatch(day.name)
                            or day.is_symlink()
                            or not day.is_dir()
                        ):
                            continue
                        for path in day.glob("rollout-*.jsonl"):
                            if (
                                _ROLLOUT.fullmatch(path.name)
                                and not path.is_symlink()
                                and path.is_file()
                            ):
                                found.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            return []
        except OSError:
            self.read_error = True
        return [path for _, path in sorted(found, reverse=True)[:MAX_FILES]]

    def chatgpt_activity(self, day: date) -> dict | None:
        """Desktop catalog activity only. Do not read chat text, titles or account IDs."""
        path = self.root.parent / "sqlite" / "codex.db"
        if not self.enabled or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        midnight = datetime.combine(day, time.min)
        start, stop = midnight.timestamp(), (midnight + timedelta(days=1)).timestamp()
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                rows = db.execute(
                    """
                    SELECT c.thread_id, MAX(c.source_updated_at), MAX(c.conversation_origin = 'tpp')
                    FROM local_thread_catalog c JOIN local_thread_catalog_hosts h USING(host_id)
                    WHERE h.host_kind = 'chatgpt' AND c.source_kind = 'chatgpt'
                      AND c.missing_candidate = 0 AND c.source_updated_at >= ?
                      AND c.source_updated_at < ?
                    GROUP BY c.thread_id ORDER BY MAX(c.source_updated_at) DESC
                    """,
                    (start, stop),
                )
                sessions = [
                    {
                        "id": thread[:8],
                        "updated_at": datetime.fromtimestamp(updated, UTC).isoformat(),
                        "work": bool(work),
                    }
                    for thread, updated, work in rows
                    if isinstance(thread, str) and re.fullmatch(_UUID, thread)
                ]
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
            return None
        return {"count": len(sessions), "sessions": sessions[:100]}

    def session_titles(self, session_ids: set[str]) -> dict[str, str]:
        """Use the latest index entry for each monitored local thread, without storing titles."""
        if not self.enabled or not session_ids:
            return {}
        path = self.root.parent / "session_index.jsonl"
        try:
            if path.is_symlink() or not path.is_file():
                return {}
            with path.open("rb") as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - MAX_CATALOG_BYTES))
                raw = stream.read(MAX_CATALOG_BYTES)
                if size > MAX_CATALOG_BYTES:
                    raw = raw.partition(b"\n")[2]
        except OSError:
            return {}
        titles = {}
        for line in raw.splitlines():
            if len(line) > MAX_LINE_BYTES:
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            session, name = row.get("id"), row.get("thread_name")
            if (
                not isinstance(session, str)
                or session not in session_ids
                or not isinstance(name, str)
            ):
                continue
            title = " ".join(name.split())[:200]
            if title and not re.search(r"[\x00-\x1f\ud800-\udfff]", title):
                titles[session] = title
            else:
                titles.pop(session, None)
        return titles

    def model_catalog(self) -> list[dict[str, str]]:
        """Read the desktop model menu, falling back to the shared local cache."""
        if not self.enabled:
            return []
        for filename in MODEL_CATALOGS:
            path = self.root.parent / filename
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                with path.open("rb") as stream:
                    raw = stream.read(MAX_CATALOG_BYTES + 1)
                if len(raw) > MAX_CATALOG_BYTES:
                    continue
                data = json.loads(raw)
            except (OSError, ValueError, RecursionError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                continue
            models = {}
            for item in data["models"]:
                if not isinstance(item, dict) or item.get("visibility") != "list":
                    continue
                model = _identifier(item.get("slug"))
                if model is None:
                    continue
                name = item.get("display_name")
                label = name.strip() if isinstance(name, str) else ""
                models.setdefault(model, {"id": model, "label": label[:120] or model})
            return list(models.values())
        return []

    @staticmethod
    def _metadata(line: bytes, path: Path) -> dict | None:
        record = _decode(line)
        if not record or record.get("type") != "session_meta":
            return None
        data = record["payload"]
        thread = _identifier(data.get("id"))
        match = _ROLLOUT.fullmatch(path.name)
        if not match or thread != match[1]:
            return None
        source = data.get("source")
        subagent = source.get("subagent") if isinstance(source, dict) else None
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        parent = _identifier(data.get("parent_thread_id"))
        if parent is None and isinstance(spawn, dict):
            parent = _identifier(spawn.get("parent_thread_id"))
        session = _identifier(data.get("session_id")) or (None if parent else thread)
        if not session or (not parent and session != thread):
            return None
        return {
            "thread_id": thread,
            "session_id": session,
            "is_subagent": bool(parent or subagent),
            "forked": bool(data.get("forked_from_id")),
            "client_version": _identifier(data.get("cli_version")),
            "created_at": _timestamp(data.get("timestamp")),
        }

    def _lines(self, path: Path, budget: int) -> tuple[list[bytes], int, dict | None]:
        try:
            stat = path.stat()
            identity = (stat.st_dev, stat.st_ino)
            cursor = self.cursors.get(path)
            if (
                cursor
                and cursor["identity"] == identity
                and cursor["offset"] == stat.st_size
                and cursor["mtime_ns"] == stat.st_mtime_ns
            ):
                return [], 0, cursor
            consumed = 0
            with path.open("rb") as stream:
                if (
                    cursor is None
                    or cursor["identity"] != identity
                    or stat.st_size < cursor["offset"]
                    or (stat.st_size == cursor["offset"] and stat.st_mtime_ns != cursor["mtime_ns"])
                ):
                    header = stream.readline(min(budget, MAX_LINE_BYTES + 1))
                    consumed = len(header)
                    # An incomplete first line must be retried, not trusted as metadata.
                    if not header.endswith(b"\n"):
                        return [], consumed, None
                    metadata = self._metadata(header.rstrip(b"\r\n"), path)
                    tail = min(INITIAL_TAIL_BYTES, max(MAX_LINE_BYTES, budget - consumed))
                    start = max(len(header), stat.st_size - tail)
                    cursor = {
                        "identity": identity,
                        "mtime_ns": stat.st_mtime_ns,
                        "offset": start,
                        "discard": start > len(header),
                        "metadata": metadata,
                        "header_end": len(header),
                        "history_end": start,
                        "history_floor": max(len(header), stat.st_size - MAX_HISTORY_BYTES)
                        if MAX_HISTORY_BYTES is not None
                        else len(header),
                        "turns": OrderedDict(),
                        "pending": OrderedDict(),
                        "starts": OrderedDict(),
                        "boundaries": OrderedDict(),
                    }
                    self.cursors[path] = cursor
                self.cursors.move_to_end(path)
                cursor["mtime_ns"] = stat.st_mtime_ns
                while len(self.cursors) > MAX_FILES * 2:
                    self.cursors.popitem(last=False)
                if cursor["metadata"] is None or consumed >= budget:
                    return [], consumed, cursor
                stream.seek(cursor["offset"])
                chunk = stream.read(min(budget - consumed, MAX_READ_BYTES))
            consumed += len(chunk)
            if not chunk:
                return [], consumed, cursor
            complete = chunk.rfind(b"\n")
            if complete < 0:
                if len(chunk) >= MAX_LINE_BYTES:
                    cursor["offset"] += len(chunk)
                    cursor["discard"] = True
                return [], consumed, cursor
            cursor["offset"] += complete + 1
            lines = chunk[:complete].split(b"\n")
            if cursor["discard"]:
                lines = lines[1:]
                cursor["discard"] = False
            return [line for line in lines if 0 < len(line) <= MAX_LINE_BYTES], consumed, cursor
        except OSError:
            self.read_error = True
            return [], 0, None

    def _history(self, path: Path, budget: int) -> tuple[list[bytes], int, dict | None]:
        """Backfill a contiguous older interval with a bounded overlapping edge.

        The extra line-sized overlap reconstructs a JSON record split at the
        initial tail or a previous history boundary, without storing raw text.
        """
        cursor = self.cursors.get(path)
        if not cursor or not cursor["metadata"] or budget <= MAX_LINE_BYTES:
            return [], 0, cursor
        end, floor = cursor["history_end"], cursor["history_floor"]
        if end <= floor:
            return [], 0, cursor
        start = max(floor, end - min(HISTORY_CHUNK_BYTES, budget - MAX_LINE_BYTES))
        try:
            with path.open("rb") as stream:
                stream.seek(start)
                chunk = stream.read(end - start + MAX_LINE_BYTES)
            complete = chunk.rfind(b"\n")
            cursor["history_end"] = start
            if complete < 0:
                return [], len(chunk), cursor
            lines = chunk[:complete].split(b"\n")
            if start > cursor["header_end"]:
                lines = lines[1:]
            return [line for line in lines if 0 < len(line) <= MAX_LINE_BYTES], len(chunk), cursor
        except OSError:
            self.read_error = True
            return [], 0, cursor

    @staticmethod
    def _base(
        metadata: dict, turn: str, root_turn: str, timestamp: str, history_partial: bool
    ) -> dict:
        session = metadata["session_id"]
        return {
            "agent": "codex",
            "source": "codex_local",
            "transport": "local_log",
            "session_id": session,
            "root_session_id": session,
            "thread_id": metadata["thread_id"],
            "turn_id": turn,
            "root_turn_id": root_turn,
            "conversation_id": "codex-local:turn:" + _digest(session + ":" + root_turn),
            "is_subagent": metadata["is_subagent"],
            "is_root": not metadata["is_subagent"] and turn == root_turn,
            "timestamp": timestamp,
            "history_partial": history_partial,
            "client_version": metadata["client_version"],
        }

    @staticmethod
    def _remember_turn(
        cursor: dict,
        turn: str,
        root_turn: str,
        model: str | None,
        effort: str | None = None,
        tier: str | None = None,
    ) -> None:
        turns = cursor["turns"]
        turns[turn] = {
            "root_turn_id": root_turn,
            "model": model,
            "reasoning_effort": effort,
            "service_tier": tier,
        }
        turns.move_to_end(turn)
        while len(turns) > MAX_TURNS:
            turns.popitem(last=False)

    def _boundary(self, cursor: dict, pending: dict) -> dict | None:
        metadata = cursor["metadata"]
        turn, root_turn = pending["turn_id"], pending["root_turn_id"]
        context = cursor["turns"].get(turn)
        if not context or context["root_turn_id"] != root_turn:
            return None
        # A copied root turn inside a fork is inherited history, not a local task.
        if metadata["is_subagent"] == (turn == root_turn):
            return None
        created = metadata["created_at"]
        if created and pending["timestamp"] < created:
            return None
        record = self._base(
            metadata,
            turn,
            root_turn,
            pending["timestamp"],
            cursor["starts"].get(turn) != root_turn,
        )
        record.update(
            id="codex-local:boundary:"
            + _digest(metadata["thread_id"] + ":" + turn + ":" + pending["event"]),
            kind="conversation_boundary",
            event=pending["event"],
            model=context["model"],
            reasoning_effort=context["reasoning_effort"],
            service_tier=context["service_tier"],
        )
        if context["service_tier"]:
            record["service_tier_source"] = "turn_context"
            record["service_tier_at"] = context.get("service_tier_at")
        if pending.get("cancelled"):
            record["status"] = "cancelled"
        return record

    def _parse(self, line: bytes, cursor: dict) -> list[dict]:
        # Avoid decoding unrelated records containing prompts, tool output or config.
        if not any(
            marker in line
            for marker in (b'"turn_context"', b'"event_msg"', b'"token_usage_record"')
        ):
            return []
        record = _decode(line)
        if not record:
            return []
        kind, data = record.get("type"), record["payload"]
        metadata = cursor["metadata"]
        turn = _identifier(data.get("turn_id"))
        root_turn = _identifier(data.get("root_turn_id"))
        timestamp = _timestamp(record.get("timestamp"))
        if kind == "event_msg" and data.get("type") == "item_completed":
            item = data.get("item")
            if (
                not isinstance(item, dict)
                or item.get("type") != "SubAgentActivity"
                or data.get("thread_id") != metadata["thread_id"]
                or not turn
                or not timestamp
            ):
                return []
            child = _identifier(item.get("agent_thread_id"))
            root_turn = cursor["turns"].get(turn, {}).get("root_turn_id") or (
                turn if not metadata["is_subagent"] else None
            )
            if (
                not child
                or not root_turn
                or child in {metadata["thread_id"], metadata["session_id"]}
            ):
                return []
            event = self._base(metadata, turn, root_turn, timestamp, False)
            event.update(
                id="codex-local:dependency:"
                + _digest(metadata["thread_id"] + ":" + turn + ":" + child),
                kind="conversation_dependency",
                child_thread_id=child,
            )
            return [event]
        if not turn or not root_turn:
            return []
        events = []
        if kind == "turn_context":
            model = _identifier(data.get("model"))
            effort = data.get("effort")
            if effort not in REASONING_EFFORTS:
                effort = None
            tier = data.get("service_tier")
            if tier not in SERVICE_TIERS:
                tier = None
            self._remember_turn(cursor, turn, root_turn, model, effort, tier)
            if tier:
                cursor["turns"][turn]["service_tier_at"] = timestamp
            # The start or first usage can precede the turn's settings.
            pair = cursor["boundaries"].get(turn)
            if (
                pair
                and pair["root_turn_id"] == root_turn
                and any(
                    cursor["turns"][turn][key]
                    and (not pair.get(key) or key == "service_tier" and pair[key] != tier)
                    for key in ("model", "reasoning_effort", "service_tier")
                )
            ):
                edge = "started" if pair.get("started") else "completed"
                cursor["pending"][(turn, edge)] = {
                    "turn_id": turn,
                    "root_turn_id": root_turn,
                    "timestamp": pair[edge],
                    "event": edge,
                }
        elif kind == "event_msg" and data.get("type") in (
            "task_started",
            "task_complete",
            "turn_aborted",
        ):
            if not timestamp:
                return []
            event = "started" if data["type"] == "task_started" else "completed"
            if event == "started":
                # Recent desktop builds independently attest a direct user
                # turn before turn_context or the first response is flushed.
                attribution = data.get("turn_attribution")
                if (
                    isinstance(attribution, dict)
                    and attribution.get("turn_trigger") == "composer"
                    and attribution.get("turn_id")
                    == turn
                    == root_turn
                    == attribution.get("root_turn_id")
                    and not attribution.get("parent_turn_id")
                    and not metadata["is_subagent"]
                    and not metadata["forked"]
                    and metadata["created_at"]
                    and timestamp >= metadata["created_at"]
                    and turn not in cursor["turns"]
                ):
                    self._remember_turn(cursor, turn, root_turn, None)
                cursor["starts"][turn] = root_turn
                cursor["starts"].move_to_end(turn)
                while len(cursor["starts"]) > MAX_TURNS:
                    cursor["starts"].popitem(last=False)
            key = (turn, event)
            cursor["pending"][key] = {
                "turn_id": turn,
                "root_turn_id": root_turn,
                "timestamp": timestamp,
                "event": event,
                "cancelled": data["type"] == "turn_aborted",
            }
            while len(cursor["pending"]) > MAX_TURNS * 2:
                cursor["pending"].popitem(last=False)
        elif kind == "token_usage_record":
            response = _identifier(data.get("response_id"))
            usage = data.get("usage")
            if (
                not response
                or not timestamp
                or data.get("thread_id") != metadata["thread_id"]
                or data.get("session_id") != metadata["session_id"]
                or not isinstance(usage, dict)
            ):
                return []
            counts = {
                "input_tokens": _count(usage.get("input_tokens")),
                "output_tokens": _count(usage.get("output_tokens")),
                "cache_read_tokens": _count(usage.get("cached_input_tokens")),
                "reasoning_tokens": _count(usage.get("reasoning_output_tokens")),
                "total_tokens": _count(usage.get("total_tokens")),
            }
            if all(value is None for value in counts.values()):
                return []
            # Checkpoints prove that backfill has not omitted earlier responses;
            # they are never added to per-response token counters.
            for prefix in ("turn", "thread"):
                cumulative = data.get(prefix + "_token_usage")
                if isinstance(cumulative, dict):
                    for field in ("input_tokens", "output_tokens"):
                        counts[prefix + "_" + field] = _count(cumulative.get(field))
            # Native per-response identifiers also prove which local turn a late
            # boundary belongs to when its turn_context preceded the initial tail.
            if turn not in cursor["turns"]:
                self._remember_turn(cursor, turn, root_turn, None)
            event = self._base(
                metadata, turn, root_turn, timestamp, cursor["starts"].get(turn) != root_turn
            )
            identity = "codex-local:response:" + _digest(metadata["thread_id"] + ":" + response)
            event.update(
                id=identity,
                kind="response_usage",
                request_id=identity,
                response_id=response,
                # Desktop may write the first usage before turn_context. Keep
                # the model tied to this response, even if a later call switches.
                model=_identifier(data.get("model")) or cursor["turns"][turn]["model"],
                token_source="usage",
                duration_ms=None,
                duration_scope=None,
                timing_source="unavailable",
                clock_source="client_reported",
                avg_tps=None,
                **counts,
            )
            events.append(event)
        else:
            return []
        # Boundaries may precede their context, or arrive in a later scan.
        for key, pending in list(cursor["pending"].items()):
            if pending["turn_id"] != turn:
                continue
            event = self._boundary(cursor, pending)
            if event is not None:
                events.append(event)
                boundaries = cursor["boundaries"]
                pair = boundaries.setdefault(turn, {"root_turn_id": root_turn})
                pair[event["event"]] = event["timestamp"]
                pair["model"] = event["model"]
                pair["reasoning_effort"] = event["reasoning_effort"]
                pair["service_tier"] = event["service_tier"]
                boundaries.move_to_end(turn)
                while len(boundaries) > MAX_TURNS:
                    boundaries.popitem(last=False)
                del cursor["pending"][key]
        pair = cursor["boundaries"].get(turn, {})
        if pair.get("started") and pair.get("completed"):
            if pair["started"] <= pair["completed"] and pair["root_turn_id"] == root_turn:
                coverage = self._base(metadata, turn, root_turn, pair["completed"], False)
                coverage.update(
                    id="codex-local:coverage:" + _digest(metadata["thread_id"] + ":" + turn),
                    kind="conversation_coverage",
                    history_complete=True,
                )
                events.append(coverage)
        return events

    def scan(self) -> list[dict]:
        with self.lock:
            self.backfilling = False
            self.source_available = False
            if not self.enabled:
                return []
            self.installed = self.root.is_dir() and not self.root.is_symlink()
            if not self.installed:
                return []
            self.read_error = False
            files = self._files()
            self.source_available = bool(files)
            if not files:
                return []
            # Continue through all recent files even when a busy file consumes a
            # scan's budget. This avoids starving older root-thread rollouts.
            offset = self._next_file % len(files)
            ordered = files[offset:] + files[:offset]
            budget = MAX_READ_BYTES
            events = []

            def collect(lines: list[bytes], cursor: dict | None) -> None:
                if cursor is None:
                    return
                for line in lines:
                    for event in self._parse(line, cursor):
                        key = event["id"]
                        if event["kind"] == "conversation_boundary":
                            key += (
                                f":{bool(event['model'])}:{event['reasoning_effort']}"
                                f":{event['service_tier']}"
                            )
                        if key in self.seen:
                            continue
                        self.seen[key] = None
                        while len(self.seen) > MAX_SEEN:
                            self.seen.popitem(last=False)
                        self.usage_available |= event["kind"] == "response_usage"
                        self.timing_available |= event["kind"] == "conversation_boundary"
                        events.append(event)

            # On a cold scan, take a small tail from each newly seen file so
            # several concurrent starts fit in the same bounded read budget.
            visited = 0
            reserve = min(
                HISTORY_CHUNK_BYTES + MAX_LINE_BYTES, max(0, MAX_READ_BYTES - MAX_LINE_BYTES)
            )
            live_budget = MAX_READ_BYTES - reserve
            new_files = sum(path not in self.cursors for path in files)
            for path in ordered:
                if live_budget <= 0:
                    break
                visited += 1
                allowance = live_budget
                if path not in self.cursors and new_files > 1:
                    allowance = min(
                        allowance, max(MAX_LINE_BYTES + 64 * 1024, live_budget // new_files)
                    )
                    new_files -= 1
                lines, consumed, cursor = self._lines(path, allowance)
                budget -= consumed
                live_budget -= consumed
                collect(lines, cursor)
            self._next_file = (offset + visited) % len(files)
            history_offset = self._next_history % len(files)
            history_files = files[history_offset:] + files[:history_offset]
            # Finish the newest real root's recent turn promptly. Other older
            # files still share the remaining bounded budget in round-robin order.
            priority = next(
                (
                    path
                    for path in files
                    if self.cursors.get(path, {}).get("metadata")
                    and not self.cursors[path]["metadata"]["is_subagent"]
                    and self.cursors[path]["history_end"] > self.cursors[path]["history_floor"]
                ),
                None,
            )
            if priority is not None and budget > MAX_LINE_BYTES:
                lines, consumed, cursor = self._history(priority, budget)
                budget -= consumed
                collect(lines, cursor)
            history_visited = 0
            for path in history_files:
                if budget <= MAX_LINE_BYTES:
                    break
                history_visited += 1
                if path == priority:
                    continue
                lines, consumed, cursor = self._history(path, budget)
                budget -= consumed
                collect(lines, cursor)
            self._next_history = (history_offset + history_visited) % len(files)
            self.backfilling = any(
                cursor["metadata"] and cursor["history_end"] > cursor["history_floor"]
                for path in files
                if (cursor := self.cursors.get(path))
            )
            self.settings.enrich(events)
            if events:
                self.received += len(events)
                self.last_received = datetime.now(UTC).isoformat()
            return events

    def snapshot(self, observing: bool = True) -> dict:
        with self.lock:
            if not self.enabled:
                status, message = "unavailable", "当前运行环境未启用本地 ChatGPT 对话观察。"
            elif not self.installed:
                status, message = "not_installed", "未检测到本机 ChatGPT 会话记录。"
            elif not observing:
                status, message = "paused", "观察已暂停，ChatGPT 对话会继续运行。"
            elif self.read_error:
                status, message = "unavailable", "暂时无法读取本地 ChatGPT 会话记录。"
            elif self.received:
                status, message = "watching", "正在观察本机 ChatGPT 对话边界和响应实际用量。"
            else:
                status, message = "waiting", "已检测到 ChatGPT，等待本地对话记录。"
            return {
                "status": status,
                "installed": self.installed,
                "source": "codex_local",
                "received": self.received,
                "last_received": self.last_received,
                "usage_available": self.usage_available,
                "timing_available": self.timing_available,
                "message": message,
                "capabilities": [
                    name
                    for name, available in (
                        ("usage", self.usage_available),
                        ("turn_boundaries", self.timing_available),
                    )
                    if available
                ],
            }
