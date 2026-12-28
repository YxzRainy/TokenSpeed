"""One user turn per summary, with independent, idempotent response accounting."""

import hashlib
import json
import math
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta

from tokenspeed.codex_settings import REASONING_EFFORTS, SERVICE_TIERS, speed_tier
from tokenspeed.local_sources import LOCAL_SOURCES, REQUEST_AGENTS, TURN_AGENTS
from tokenspeed.storage import Store

CONVERSATION_PAGE_SIZE = 200
CODEX_TOKEN_WINDOW = 100_000_000
CHART_TURNS = 32
COMPARISON_TURNS = 10


def _stamp(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.tzinfo else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**53 else None


def _text(value):
    return value[:200] if isinstance(value, str) and value and len(value) <= 200 else None


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()[:32]


def _number(value):
    return (
        float(value)
        if type(value) in {int, float} and math.isfinite(value) and value >= 0
        else None
    )


def _union_ms(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return sum((end - start).total_seconds() * 1000 for start, end in merged)


def _turn_tier(turn: dict) -> str:
    return "mixed" if turn.get("service_tier_mixed") else speed_tier(turn["service_tier"])


def _speed_group(turn):
    """Compare within one client, one identifiable model and one timing method."""
    if turn["agent"] == "codex":
        models = turn["primary_models"]
        tier = _turn_tier(turn)
        if len(models) != 1 or tier in ("unknown", "mixed") or models[0] == "codex-auto-review":
            return None
        if any(model not in (models[0], "codex-auto-review") for model in turn["models"]):
            return None
        return models[0], tier, turn["duration_scope"]

    # Most clients do not expose a service tier. WorkBuddy can additionally
    # distinguish request effort, but the last call alone cannot label a turn.
    if not turn["single_model"] or turn["duration_scope"] == "unknown":
        return None
    if turn["agent"] == "workbuddy":
        efforts = {call.get("request_effort") for call in turn["_calls"]}
        if len(efforts) > 1:
            return None
    return turn["single_model"], turn["request_effort"], turn["duration_scope"]


def _speed_end(turn):
    # WorkBuddy and LM Studio can prove finished calls without a task end.
    # Use the last response, never later session activity or an inferred duration.
    if turn["status"] == "completed" and turn["end_time"]:
        return turn["end_time"]
    if (
        turn["duration_scope"] == "observed_calls"
        and turn["status"] in ("completed", "incomplete")
        and turn["_calls"]
    ):
        return turn["_calls"][0]["end_time"]
    return None


def _speed_baseline(turn, history):
    start = turn["started_at"] or turn["observed_at"]
    end = _speed_end(turn)
    if not start or (turn["status"] != "running" and not end):
        return None
    samples = history.get(turn["agent"], {}).get(_speed_group(turn))
    if not samples:
        return None
    # A generation-only record may have just a single timestamp. In that
    # case exclude ties too, so the selected response cannot count itself.
    cut = bisect_left if end and end <= start else bisect_right
    stop = cut(samples, start, key=lambda row: row[0])
    if not stop:
        return None
    recent = samples[max(0, stop - COMPARISON_TURNS) : stop]
    return {
        "turn_count": len(recent),
        "avg_tps": math.fsum(rate for _, _, rate in recent) / len(recent),
    }


def _codex_token_window(conversations: list[dict]) -> dict:
    completed = sorted(
        (
            turn
            for turn in conversations
            if turn["agent"] == "codex" and turn["status"] == "completed" and turn["end_time"]
        ),
        key=lambda turn: (turn["end_time"], turn["id"]),
        reverse=True,
    )
    total_tokens = 0
    output_tokens = 0.0
    duration_ms = 0.0
    turn_count = skipped_turns = 0
    session_ids = set()
    tiers = Counter()
    chart = []
    start_time = end_time = None
    estimated = False
    for turn in completed:
        turn_tokens = turn["total_tokens"]
        if turn_tokens is None or turn["avg_tps"] is None:
            skipped_turns += 1
            continue
        if not turn_tokens:
            continue

        # Codex has timing for the whole turn. The oldest included turn may
        # have to be prorated to fit the remaining token budget.
        included = min(turn_tokens, CODEX_TOKEN_WINDOW - total_tokens)
        share = included / turn_tokens
        total_tokens += included
        output_tokens += turn["output_tokens"] * share
        duration_ms += turn["duration_ms"] * share
        turn_count += 1
        tiers[_turn_tier(turn)] += 1
        # Select chart points in the same pass as the aggregate. A sparse
        # tier may have no entries on the first page of recent conversations.
        if len(chart) < CHART_TURNS:
            chart.append(
                {
                    "end_time": turn["end_time"],
                    "avg_tps": turn["avg_tps"],
                    "models": turn["primary_models"],
                }
            )
        session_ids.add(turn["session_id"])
        start_time = min(start_time or turn["started_at"], turn["started_at"])
        end_time = end_time or turn["end_time"]
        if total_tokens == CODEX_TOKEN_WINDOW:
            estimated = included < turn_tokens
            break

    return {
        "target_tokens": CODEX_TOKEN_WINDOW,
        "total_tokens": total_tokens,
        "output_tokens": round(output_tokens) if turn_count else None,
        "duration_ms": round(duration_ms, 3) if turn_count else None,
        "avg_tps": round(output_tokens * 1000 / duration_ms, 3) if duration_ms else None,
        "turn_count": turn_count,
        "tier_counts": dict(tiers),
        "chart": chart[::-1],
        "session_count": len(session_ids),
        "skipped_turns": skipped_turns,
        "start_time": start_time,
        "end_time": end_time,
        "estimated": estimated,
    }


class ConversationRegistry:
    def __init__(self, store: Store):
        self.store = store
        self.calls = self._load_local_records("conversation_call")
        self.boundaries = self._load_local_records("conversation_boundary")

        # A child thread's cumulative checkpoints can affect several turns of
        # the same root session. Invalidate at that boundary, not globally.
        self._records = defaultdict(lambda: {"calls": {}, "boundaries": {}})
        self._summaries = {}
        self._speed_index = {}
        self._sessions = {}
        self._model_rows = {}
        self._day_rows = {}
        self._day_bounds = None
        for bucket, records in (("calls", self.calls), ("boundaries", self.boundaries)):
            for record in records.values():
                self._index(bucket, record)

    def _load_local_records(self, kind):
        # Leave retired sources on disk, outside the active session indexes.
        return {
            item["id"]: item
            for item in self.store.list(kind)
            if item.get("agent") in LOCAL_SOURCES and item.get("kind") != "session_title"
        }

    def _index(self, bucket, record, remove=False):
        key = record["agent"], record["session_id"]
        group = self._records[key]
        if remove:
            group[bucket].pop(record["id"])
            if not group["calls"] and not group["boundaries"]:
                del self._records[key]
        else:
            group[bucket][record["id"]] = record
        self._speed_index.pop(key[0], None)
        self._summaries.pop(key, None)
        self._sessions.pop(key, None)
        self._model_rows.pop(key, None)
        self._day_rows.pop(key, None)

    def ingest(self, events: list[dict]) -> int:
        changed = 0
        pending = {}
        with self.store.lock:
            for event in events:
                agent, source, kind = event.get("agent"), event.get("source"), event.get("kind")
                if agent not in LOCAL_SOURCES or source != agent + "_local":
                    continue
                session = _text(event.get("session_id"))
                turn = _text(
                    event.get("root_turn_id") if agent == "codex" else event.get("turn_id")
                )
                timestamp = _stamp(event.get("timestamp") or event.get("end_time"))
                if not session or not turn or timestamp is None:
                    continue
                group = "conversation:" + _digest(agent, session, turn)
                record = {
                    "id": _text(event.get("id")),
                    "conversation_id": group,
                    "agent": agent,
                    "source": source,
                    "session_id": session,
                    "root_turn_id": turn,
                    "turn_id": _text(event.get("turn_id")) or turn,
                    "thread_id": _text(event.get("thread_id")) or session,
                    "timestamp": timestamp.isoformat(),
                    "last_activity": (_stamp(event.get("last_seen")) or timestamp).isoformat(),
                    "kind": kind,
                    "model": _text(event.get("model")),
                    "client_version": _text(event.get("client_version")),
                }
                if not record["id"]:
                    continue
                if kind == "session_title" and agent == "zcode":
                    # Retain the original measurement on disk, but remove the
                    # title from all user totals, including old imports.
                    key = "conversation_call", record["id"]
                    old = pending.get(key) or self.calls.get(record["id"])
                    if old and old["conversation_id"] == group and old["kind"] == "request":
                        pending[key] = dict(old, kind=kind)
                        changed += 1
                    continue
                if kind in {
                    "conversation_boundary",
                    "conversation_coverage",
                    "conversation_dependency",
                }:
                    if agent != "codex" and not (
                        agent in TURN_AGENTS and kind == "conversation_boundary"
                    ):
                        continue
                    if kind == "conversation_dependency" and event.get("child_thread_id") in {
                        session,
                        record["thread_id"],
                    }:
                        continue
                    record.update(
                        event=event.get("event")
                        if event.get("event") in {"started", "completed"}
                        else None,
                        is_root=bool(event.get("is_root"))
                        and record["thread_id"] == session
                        and record["turn_id"] == turn,
                        history_complete=kind == "conversation_coverage"
                        and event.get("history_complete") is True,
                        child_thread_id=_text(event.get("child_thread_id"))
                        if kind == "conversation_dependency"
                        else None,
                        status=event.get("status")
                        if event.get("status") in {"running", "completed", "error", "cancelled"}
                        else None,
                    )
                    if agent == "codex" and kind == "conversation_boundary" and record["is_root"]:
                        if event.get("reasoning_effort") in REASONING_EFFORTS:
                            record["reasoning_effort"] = event["reasoning_effort"]
                        if event.get("request_effort") in REASONING_EFFORTS:
                            record["request_effort"] = event["request_effort"]
                            if stamp := _stamp(event.get("request_effort_at")):
                                record["request_effort_at"] = stamp.isoformat(
                                    timespec="microseconds"
                                )
                        if event.get("service_tier") in SERVICE_TIERS:
                            record["service_tier"] = event["service_tier"]
                            if event.get("service_tier_mixed") is True:
                                record["service_tier_mixed"] = True
                            if event.get("service_tier_source") in (
                                "turn_context",
                                "feedback_tags",
                            ):
                                record["service_tier_source"] = event["service_tier_source"]
                            if stamp := _stamp(event.get("service_tier_at")):
                                record["service_tier_at"] = stamp.isoformat(timespec="microseconds")
                    target, storage_kind = self.boundaries, "conversation_boundary"
                elif (
                    kind == "response_usage"
                    and agent == "codex"
                    or kind == "request"
                    and agent in REQUEST_AGENTS
                ):
                    record.update(
                        status=event.get("status", "success"),
                        connection_id=source,
                        connection_name="本机对话记录",
                        protocol="local",
                        response_id=_text(event.get("response_id")),
                        started_at=None
                        if agent in {"codex", "minimax", "lmstudio", "claude", "antigravity"}
                        or agent == "qoder"
                        and event.get("duration_ms") is None
                        else record["timestamp"],
                        end_time=(_stamp(event.get("end_time")) or timestamp).isoformat(),
                        duration_ms=_number(event.get("duration_ms")),
                        duration_scope=event.get("duration_scope")
                        if agent in REQUEST_AGENTS
                        else None,
                        timing_source=source if agent in REQUEST_AGENTS else "unavailable",
                        transport="local_log",
                        token_source="usage"
                        if _count(event.get("input_tokens")) is not None
                        or _count(event.get("output_tokens")) is not None
                        else None,
                        avg_tps=None,
                        history_partial=bool(event.get("history_partial")),
                        is_subagent=record["thread_id"] != session,
                    )
                    for field in (
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "cache_creation_tokens",
                        "reasoning_tokens",
                        "total_tokens",
                        "turn_input_tokens",
                        "turn_output_tokens",
                        "thread_input_tokens",
                        "thread_output_tokens",
                    ):
                        record[field] = _count(event.get(field))
                    if record["input_tokens"] is not None and record["output_tokens"] is not None:
                        record["total_tokens"] = _count(
                            record["input_tokens"] + record["output_tokens"]
                        )
                    if (
                        record["input_tokens"] is not None
                        and record["cache_read_tokens"] is not None
                        and record["cache_read_tokens"] > record["input_tokens"]
                    ):
                        record["cache_read_tokens"] = None
                    duration = record["duration_ms"]
                    if agent in REQUEST_AGENTS:
                        record["last_activity"] = record["end_time"]
                        ttft = _number(event.get("ttft_ms"))
                        if ttft is not None and duration is not None and ttft <= duration:
                            record["ttft_ms"] = ttft
                    if agent == "cursor" and event.get("match_method") == "cursor_attempt_window":
                        record["match_method"] = "cursor_attempt_window"
                        record["turn_ttft_ms"] = _number(event.get("turn_ttft_ms"))
                    if agent == "workbuddy":
                        sent = _stamp(event.get("request_effort_at"))
                        if event.get("request_effort") in REASONING_EFFORTS and sent:
                            record["request_effort"] = event["request_effort"]
                            record["request_effort_at"] = sent.isoformat()
                    if (
                        agent in REQUEST_AGENTS
                        and record["status"] == "success"
                        and duration
                        and record["output_tokens"] is not None
                    ):
                        record["avg_tps"] = round(record["output_tokens"] * 1000 / duration, 3)
                    target, storage_kind = self.calls, "conversation_call"
                else:
                    continue
                key = storage_kind, record["id"]
                previous = pending.get(key) or target.get(record["id"])
                if previous:
                    # Richer replay can fill missing metadata, but cannot count
                    # a response again or erase previously proven coverage.
                    if (
                        record.get("service_tier")
                        and previous.get("service_tier")
                        and speed_tier(record["service_tier"])
                        != speed_tier(previous["service_tier"])
                    ):
                        record["service_tier_mixed"] = True
                    record = {**previous, **{k: v for k, v in record.items() if v is not None}}
                    if previous.get("history_partial") is False:
                        record["history_partial"] = False
                    if previous == record:
                        continue
                pending[key] = record
                changed += 1
            # A failed batch must leave both the database and the index
            # unchanged so the scanner can safely retry the same events.
            if pending:
                self.store.put_many([(key[0], row) for key, row in pending.items()])
            for (storage_kind, identifier), record in pending.items():
                bucket = "calls" if storage_kind == "conversation_call" else "boundaries"
                target = self.calls if bucket == "calls" else self.boundaries
                previous = target.get(identifier)
                if record["kind"] == "session_title":
                    if previous:
                        self._index(bucket, previous, remove=True)
                        del target[identifier]
                    continue
                if previous and (previous["agent"], previous["session_id"]) != (
                    record["agent"],
                    record["session_id"],
                ):
                    self._index(bucket, previous, remove=True)
                target[identifier] = record
                self._index(bucket, record)
        return changed

    def _session_turns(self, key):
        if key not in self._summaries:
            groups = defaultdict(lambda: {"calls": [], "boundaries": []})
            child_threads = defaultdict(list)
            for record in self._records[key]["calls"].values():
                groups[record["conversation_id"]]["calls"].append(record)
                if record["is_subagent"]:
                    child_threads[record["thread_id"]].append(record)
            for record in self._records[key]["boundaries"].values():
                groups[record["conversation_id"]]["boundaries"].append(record)
            incomplete_children = set()
            for thread, records in child_threads.items():
                for field in ("input_tokens", "output_tokens"):
                    checkpoints = [
                        c["thread_" + field]
                        for c in records
                        if c.get("thread_" + field) is not None
                    ]
                    if checkpoints and sum(c.get(field) or 0 for c in records) != max(checkpoints):
                        incomplete_children.add(thread)
            self._summaries[key] = [
                self._summary(identifier, group, incomplete_children)
                for identifier, group in groups.items()
            ]
        return self._summaries[key]

    def _speed_history(self, agent=None):
        # Build before pagination. Replacing only the changed client's index
        # keeps frequent live updates from rebuilding all other applications.
        missing = ({agent} if agent else set(LOCAL_SOURCES)) - self._speed_index.keys()
        if missing:
            histories = {name: defaultdict(list) for name in missing}
            for key in self._records:
                if key[0] not in missing:
                    continue
                for turn in self._session_turns(key):
                    if turn["avg_tps"] is None or not turn["duration_ms"]:
                        continue
                    end = _speed_end(turn)
                    group = _speed_group(turn)
                    if end and group:
                        rate = turn["output_tokens"] * 1000 / turn["duration_ms"]
                        histories[key[0]][group].append((end, turn["id"], rate))
            for name, groups in histories.items():
                for samples in groups.values():
                    samples.sort()
                self._speed_index[name] = dict(groups)
        # Readers project outside the lock while new calls can invalidate a client.
        return self._speed_index.copy()

    @staticmethod
    def _project(summary, compact, now, history):
        result = {**summary, "calls": []}
        result["speed_baseline"] = _speed_baseline(summary, history)
        calls = result.pop("_calls")
        contexts = result.pop("_contexts")
        if result["status"] == "running" and result["duration_scope"] == "conversation":
            duration = max(0, (now - _stamp(result["started_at"])).total_seconds() * 1000)
            result["duration_ms"] = round(duration, 3)
            if result["avg_tps"] is not None:
                result["avg_tps"] = (
                    round(result["output_tokens"] * 1000 / duration, 3) if duration else None
                )
        if compact:
            return result
        for call in calls[:1000]:
            projected = {
                k: v for k, v in call.items() if k not in {"kind", "conversation_id", "timestamp"}
            }
            candidates = contexts.get((call["thread_id"], call["turn_id"]))
            if not projected.get("model") and candidates and len(candidates) == 1:
                projected["model"] = next(iter(candidates))
            result["calls"].append(projected)
        return result

    def _sorted_turns(self, agent=None, session_id=None):
        results = [
            summary
            for key in self._records
            if (agent is None or key[0] == agent) and (session_id is None or key[1] == session_id)
            for summary in self._session_turns(key)
        ]
        results.sort(
            key=lambda item: (item["started_at"] or item["observed_at"], item["id"]), reverse=True
        )
        return results

    def snapshot(
        self,
        agent: str | None = None,
        session_id: str | None = None,
        limit: int | None = CONVERSATION_PAGE_SIZE,
        before: str | None = None,
        model: str | None = None,
        compact: bool = False,
        turn_id: str | None = None,
    ) -> list[dict]:
        with self.store.lock:
            results = self._sorted_turns(agent, session_id)
            history = self._speed_history(agent)
        if before:
            position = next((i for i, item in enumerate(results) if item["id"] == before), None)
            results = results[position + 1 :] if position is not None else []
        if model is not None:
            results = [item for item in results if item["single_model"] == model]
        if turn_id is not None:
            results = [item for item in results if item["id"] == turn_id]
        now = datetime.now(UTC)
        return [self._project(item, compact, now, history) for item in results[:limit]]

    def _codex_responses(self, records, start=None, stop=None):
        # Older clients put the model only on the turn context. Never borrow
        # the current thread selection or a different agent's model.
        contexts = defaultdict(set)
        for edge in records["boundaries"].values():
            if edge["agent"] == "codex" and edge.get("model"):
                contexts[edge["thread_id"], edge["turn_id"]].add(edge["model"])
        for call in records["calls"].values():
            if start is not None and not start <= call["end_time"] < stop:
                continue
            model = call.get("model")
            if not model:
                candidates = contexts[call["thread_id"], call["turn_id"]]
                if len(candidates) == 1:
                    model = next(iter(candidates))
            yield model, call

    def _codex_model_sessions(self) -> list[dict]:
        """Include attributable responses even if the turn mixes models or lacks timing."""
        rows = []
        for key, records in self._records.items():
            if key[0] != "codex":
                continue
            if key not in self._model_rows:
                self._model_rows[key] = self._session_models(records)
            rows.extend(self._model_rows[key])
        return sorted(rows, key=lambda row: row["last_seen"], reverse=True)

    def _session_models(self, records):
        grouped = defaultdict(list)
        for model, call in self._codex_responses(records):
            if model and call.get("total_tokens") is not None:
                grouped[model, call["session_id"]].append(call)
        results = []
        for (model, session), calls in grouped.items():
            results.append(
                {
                    "model": model,
                    "session_id": session,
                    "turn_count": len({c["conversation_id"] for c in calls}),
                    "response_count": len(calls),
                    "total_tokens": sum(c["total_tokens"] for c in calls),
                    "last_seen": max(c["end_time"] for c in calls),
                }
            )
        return results

    def codex_daily_usage(self, day: date) -> dict:
        """Bucket deduplicated native responses by local receipt date, even mid-turn."""
        start = datetime.combine(day, time.min).astimezone(UTC).isoformat()
        stop = datetime.combine(day + timedelta(days=1), time.min).astimezone(UTC).isoformat()
        fields = ("total_tokens", "input_tokens", "output_tokens", "cache_read_tokens")

        def empty():
            return {"response_count": 0, "missing_totals": 0, **dict.fromkeys(fields)}

        def add(target, source):
            for field, value in source.items():
                if value is not None:
                    target[field] = (target[field] or 0) + value

        groups = defaultdict(empty)
        total = empty()
        turn_count = 0
        with self.store.lock:
            if self._day_bounds != (start, stop):
                self._day_rows.clear()
                self._day_bounds = start, stop
            for key, records in self._records.items():
                if key[0] != "codex":
                    continue
                if key not in self._day_rows:
                    turns = set()
                    rows = defaultdict(empty)
                    for model, call in self._codex_responses(records, start, stop):
                        turns.add(call["conversation_id"])
                        row = rows[model]
                        row["response_count"] += 1
                        row["missing_totals"] += int(call.get("total_tokens") is None)
                        for field in fields:
                            if call.get(field) is not None:
                                row[field] = (row[field] or 0) + call[field]
                    self._day_rows[key] = len(turns), rows
                count, rows = self._day_rows[key]
                turn_count += count
                for model, row in rows.items():
                    add(groups[model], row)
                    add(total, row)
        models = [{"model": model, **row} for model, row in groups.items()]
        return {
            "date": day.isoformat(),
            "turn_count": turn_count,
            **total,
            "models": sorted(models, key=lambda item: item["total_tokens"] or 0, reverse=True),
        }

    def dashboard_snapshot(self, compact: bool = False) -> dict:
        with self.store.lock:
            conversations = self._sorted_turns()
            history = self._speed_history()
            today = self.codex_daily_usage(date.today())
            model_sessions = self._codex_model_sessions()
        model_activity = {}
        model_turns = defaultdict(list)
        tier_turns = defaultdict(list)
        codex_last_response_at = None
        newest = {}
        latest_speeds = {}
        for turn in conversations:
            agent = turn["agent"]
            if agent != "codex":
                # The first page can be entirely occupied by other clients.
                if agent not in latest_speeds and turn["avg_tps"] is not None and _speed_end(turn):
                    latest_speeds[agent] = turn
                continue
            newest.setdefault(turn["session_id"], turn)
            if turn["_calls"]:
                response_at = turn["_calls"][0]["end_time"]
                codex_last_response_at = max(codex_last_response_at or response_at, response_at)
            for model in turn["models"]:
                model_activity[model] = max(model_activity.get(model, ""), turn["last_seen"])
            if turn["single_model"]:
                model_turns[turn["single_model"]].append(turn)
            tier_turns[_turn_tier(turn)].append(turn)
        now = datetime.now(UTC)
        page = conversations[:CONVERSATION_PAGE_SIZE]
        visible_ids = {turn["id"] for turn in page}

        def tier_view(tier):
            turns = tier_turns[tier]
            by_model = defaultdict(list)
            recent = []
            recent_models = set()
            for turn in turns:
                model = turn["single_model"]
                if model:
                    by_model[model].append(turn)
                if turn["status"] == "completed" and turn["avg_tps"] is not None:
                    if len(recent) < CHART_TURNS or model not in recent_models:
                        recent.append(turn)
                        recent_models.add(model)
            return {
                "token_window": _codex_token_window(turns),
                "models": [
                    {"id": model, "token_window": _codex_token_window(items)}
                    for model, items in by_model.items()
                ],
                "older": [
                    self._project(turn, True, now, history)
                    for turn in recent
                    if turn["id"] not in visible_ids
                ],
            }

        return {
            "conversations": [
                self._project(turn, compact and turn["agent"] == "codex", now, history)
                for turn in page
            ],
            "latest_speeds": {
                agent: self._project(turn, True, now, history)
                for agent, turn in latest_speeds.items()
            },
            # A long-running session can start before the recent history page.
            "codex_live": [
                self._project(turn, True, now, history)
                for turn in newest.values()
                if turn["status"] == "running"
                and now - _stamp(turn["last_seen"]) < timedelta(minutes=15)
            ],
            "codex_today": today,
            "codex_model_sessions": model_sessions,
            "codex_last_response_at": codex_last_response_at,
            "codex_token_window": _codex_token_window(conversations),
            # Filter before applying the token budget, independently per tier.
            "codex_fast": tier_view("fast"),
            "codex_standard": tier_view("standard"),
            "codex_ultrafast": tier_view("ultrafast"),
            "codex_models": [
                {"id": model, "token_window": _codex_token_window(model_turns[model])}
                for model in sorted(model_activity, key=model_activity.__getitem__, reverse=True)
            ],
        }

    def sessions(self) -> list[dict]:
        """Return every observed session without the recent-turn page limit."""
        with self.store.lock:
            for key, records in self._records.items():
                if key in self._sessions:
                    continue
                items = [*records["calls"].values(), *records["boundaries"].values()]

                def seen(item):
                    return item.get("end_time") or item.get("last_activity") or item["timestamp"]

                latest = max(items, key=seen)
                models = [r for r in items if r.get("model")]
                if key[0] == "codex":
                    models = [r for r in models if r["thread_id"] == key[1]]
                versions = [r for r in items if r.get("client_version")]
                self._sessions[key] = {
                    "id": key[1],
                    "agent": key[0],
                    "source": latest["source"],
                    "capabilities": ["独立回合记录"],
                    "calls": [],
                    "tools": [],
                    "turns": [],
                    "request_count": 0,
                    "started_at": min(r["timestamp"] for r in items),
                    "last_seen": seen(latest),
                    "turn_count": len({r["root_turn_id"] for r in items}),
                    "model": max(reversed(models), key=seen)["model"] if models else None,
                    "client_version": max(versions, key=seen)["client_version"]
                    if versions
                    else None,
                }
            return sorted(
                (dict(row) for row in self._sessions.values()),
                key=lambda row: row["last_seen"],
                reverse=True,
            )

    @staticmethod
    def _summary(identifier, group, incomplete_children):
        calls, boundaries = group["calls"], group["boundaries"]
        example = (calls or boundaries)[0]
        agent = example["agent"]
        roots = [b for b in boundaries if b.get("is_root") and b["kind"] == "conversation_boundary"]
        efforts = {b["reasoning_effort"] for b in roots if b.get("reasoning_effort")}

        def latest(field):
            return max(
                (b for b in roots if b.get(field)),
                key=lambda b: b.get(field + "_at") or "",
                default={},
            )

        request = latest("request_effort")
        tier = latest("service_tier")
        tier_mixed = (
            any(b.get("service_tier_mixed") for b in roots)
            or len({speed_tier(b["service_tier"]) for b in roots if b.get("service_tier")}) > 1
        )
        starts = {_stamp(b["timestamp"]) for b in roots if b["event"] == "started"}
        ends = {_stamp(b["timestamp"]) for b in roots if b["event"] == "completed"}
        start = next(iter(starts)) if len(starts) == 1 else None
        end = next(iter(ends)) if len(ends) == 1 else None
        complete = bool(start and end and start <= end)
        coverage = {(b["thread_id"], b["turn_id"]) for b in boundaries if b.get("history_complete")}
        usage_complete = bool(calls) and all(
            c.get("input_tokens") is not None and c.get("output_tokens") is not None for c in calls
        )
        expected_children = {b["child_thread_id"] for b in boundaries if b.get("child_thread_id")}
        observed_children = {c["thread_id"] for c in calls if c["is_subagent"]}
        usage_complete = usage_complete and expected_children.issubset(observed_children)
        usage_complete = usage_complete and not observed_children.intersection(incomplete_children)
        if agent == "codex":
            usage_complete = (
                usage_complete
                and start is not None
                and any(
                    c["thread_id"] == example["session_id"]
                    and c["turn_id"] == example["root_turn_id"]
                    for c in calls
                )
            )
        local_turns = defaultdict(list)
        for call in calls:
            local_turns[(call["thread_id"], call["turn_id"])].append(call)
        for key, records in local_turns.items():
            # A restart can read new calls before backfill reaches the saved
            # start. Only trust this running root's partial tail if both native
            # cumulative counters independently agree with the deduplicated calls.
            partial = key not in coverage and any(c.get("history_partial") for c in records)
            verified = (
                agent == "codex"
                and start is not None
                and not ends
                and key == (example["session_id"], example["root_turn_id"])
            )
            for field in ("input_tokens", "output_tokens"):
                checkpoints = [
                    c["turn_" + field] for c in records if c.get("turn_" + field) is not None
                ]
                if not checkpoints:
                    verified = False
                elif sum(c.get(field) or 0 for c in records) != max(checkpoints):
                    usage_complete = False
            if partial and not verified:
                usage_complete = False

        def total(field):
            known = [c[field] for c in calls if c.get(field) is not None]
            return sum(known) if known else None

        output = total("output_tokens")
        duration, scope = None, "unknown"
        status = "completed" if complete else "running" if start and not end else "incomplete"
        terminal_boundary = any(b.get("event") == "completed" for b in roots)
        terminal_state = agent in TURN_AGENTS and any(
            b.get("status") in {"completed", "cancelled", "error"} for b in roots
        )
        if (
            (agent == "codex" or agent in TURN_AGENTS)
            and start
            and (complete or end is None and not terminal_boundary and not terminal_state)
        ):
            duration = max(0, ((end or datetime.now(UTC)) - start).total_seconds() * 1000)
            scope = "conversation"
        elif agent == "lmstudio" and len(calls) == 1:
            # genInfo.stats contains a duration, not an absolute start time.
            if calls[0].get("duration_scope") == "request" and calls[0].get("duration_ms"):
                duration, scope = calls[0]["duration_ms"], "observed_calls"
        elif agent in {"workbuddy", "qoder", "kimi"}:
            intervals = []
            for call in calls:
                a, b = _stamp(call.get("started_at")), _stamp(call.get("end_time"))
                reported = call.get("duration_ms")
                if (
                    a
                    and b
                    and a <= b
                    and call.get("duration_scope") == "request"
                    and reported is not None
                    and abs((b - a).total_seconds() * 1000 - reported) <= 1
                ):
                    intervals.append((a, b))
            if calls and len(intervals) == len(calls):
                duration, scope = _union_ms(intervals), "observed_calls"
            # Final model calls prove observed usage, not that WorkBuddy's
            # entire user task has finished. SDK execution state is separate.
            status = "completed" if usage_complete and agent != "workbuddy" else "incomplete"
        successful = all(c.get("status") == "success" for c in calls)
        if agent in TURN_AGENTS and roots:
            terminal = [b for b in roots if b.get("event") == "completed"]
            statuses = {b.get("status") for b in terminal or roots}
            status = (
                "error"
                if "error" in statuses
                else "cancelled"
                if "cancelled" in statuses
                else "completed"
                if terminal or "completed" in statuses
                else "running"
                if "running" in statuses or start
                else "incomplete"
            )
        if calls and any(c.get("status") in {"error", "cancelled"} for c in calls):
            status = "error"
        elif calls and any(c.get("status") == "running" for c in calls):
            status = "running"
        if agent == "codex" and any(b.get("status") == "cancelled" for b in roots):
            status = "cancelled"
        if status in {"cancelled", "error"}:
            successful = False
        speed = (
            round(output * 1000 / duration, 3)
            if usage_complete and successful and output is not None and duration and duration > 0
            else None
        )
        reason = (
            None
            if speed is not None
            else "未提供模型调用及 token 用量"
            if agent in TURN_AGENTS and not calls
            else "仅有部分用量"
            if not usage_complete
            else "调用含失败或未完成响应"
            if not successful
            else "缺少可靠对话计时"
        )
        all_times = [_stamp(r.get("last_activity") or r["timestamp"]) for r in calls + boundaries]
        last = max(t for t in all_times if t is not None)
        observed = min(_stamp(r["timestamp"]) for r in calls + boundaries)
        ordered = sorted(calls, key=lambda c: (c["end_time"], c["id"]), reverse=True)
        if agent == "workbuddy" and ordered:
            # Match the most recently observed response, even if its effort
            # is unavailable. Do not borrow an earlier call's setting.
            request = ordered[0]
        turn_models = defaultdict(set)
        for item in boundaries:
            if item.get("model"):
                turn_models[(item["thread_id"], item["turn_id"])].add(item["model"])
        models = sorted({item["model"] for item in calls + boundaries if item.get("model")})
        if agent == "qoder" and calls:
            # Newer log boundaries carry a provider alias, while message.usage
            # identifies the actual response on the same turn.
            models = sorted({c["model"] for c in calls if c.get("model")}) or models
        # Keep mixed-turn accounting intact. A child (notably the automatic
        # approval reviewer) must never become the headline model by sorting first.
        primary_models = models
        review_calls = 0
        if agent == "codex":
            primary_models = sorted(
                {
                    call["model"]
                    for call in calls
                    if call["thread_id"] == example["session_id"]
                    and call["turn_id"] == example["root_turn_id"]
                    and call.get("model")
                }
                or {b["model"] for b in roots if b.get("model")}
            )
            review_calls = sum(
                1
                for call in calls
                if call["is_subagent"]
                and (
                    call.get("model") == "codex-auto-review"
                    or not call.get("model")
                    and turn_models.get((call["thread_id"], call["turn_id"]))
                    == {"codex-auto-review"}
                )
            )
        single_model = (
            models[0]
            if len(models) == 1
            and all(
                call.get("model") or turn_models.get((call["thread_id"], call["turn_id"]))
                for call in calls
            )
            else None
        )
        input_tokens, cache = total("input_tokens"), total("cache_read_tokens")
        cache_complete = all(c.get("cache_read_tokens") is not None for c in calls)
        return {
            "id": identifier,
            "agent": agent,
            "source": example["source"],
            "session_id": example["session_id"],
            "root_turn_id": example["root_turn_id"],
            "started_at": start.isoformat() if start else None,
            "observed_at": observed.isoformat(),
            "end_time": end.isoformat() if complete else None,
            "last_seen": last.isoformat(),
            "status": status,
            "duration_ms": round(duration, 3) if duration is not None else None,
            "duration_scope": scope,
            "avg_tps": speed,
            "input_tokens": input_tokens,
            "cache_read_tokens": cache,
            "output_tokens": output,
            "reasoning_tokens": total("reasoning_tokens"),
            "reasoning_effort": next(iter(efforts)) if len(efforts) == 1 else None,
            "request_effort": request.get("request_effort"),
            "request_effort_at": request.get("request_effort_at"),
            "service_tier": tier.get("service_tier"),
            "service_tier_mixed": tier_mixed,
            "service_tier_at": tier.get("service_tier_at"),
            "service_tier_source": tier.get("service_tier_source"),
            "total_tokens": total("total_tokens"),
            "uncached_input_tokens": input_tokens - cache
            if input_tokens is not None and cache is not None and cache_complete
            else None,
            "call_count": len(calls),
            "subagent_count": len({c["thread_id"] for c in calls if c["is_subagent"]}),
            "usage_complete": usage_complete,
            "boundary_complete": complete,
            "models": models,
            "primary_models": primary_models,
            "auto_review_call_count": review_calls,
            "single_model": single_model,
            "_calls": ordered,
            "_contexts": turn_models,
            "speed_unavailable_reason": reason,
        }
