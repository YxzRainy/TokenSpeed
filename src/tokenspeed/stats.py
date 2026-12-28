"""Summaries keep successful known counts separate from failed/unknown samples."""

import json
import math
from statistics import mean, pstdev


def _metric(value: object) -> bool:
    """Unknown, invalid and boolean values are not measurement samples."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def percentile(values: list[float], fraction: float) -> float | None:
    ordered = sorted(value for value in values if _metric(value))
    if not ordered:
        return None
    index = (len(ordered) - 1) * fraction
    low = int(index)
    high = min(low + 1, len(ordered) - 1)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (index - low), 3)


def summarize(results: list[dict], total: int | None = None) -> dict:
    successes = [r for r in results if r.get("status") == "success"]

    def samples(field: str) -> list[float]:
        return [r[field] for r in successes if _metric(r.get(field))]

    def average(field: str) -> float | None:
        values = samples(field)
        return round(mean(values), 3) if values else None

    ttfts = samples("ttft_ms")
    speeds = samples("avg_tps")
    durations = samples("duration_ms")
    tokens = [
        r["output_tokens"]
        for r in successes
        if isinstance(r.get("output_tokens"), int)
        and not isinstance(r["output_tokens"], bool)
        and r["output_tokens"] >= 0
    ]
    return {
        "total": total if total is not None else len(results),
        "completed": len(results),
        "success": len(successes),
        "error": sum(r.get("status") in {"error", "incomplete"} for r in results),
        "cancelled": sum(r.get("status") == "cancelled" for r in results),
        "success_rate": round(100 * len(successes) / len(results), 2) if results else 0,
        "avg_tps": average("avg_tps"),
        "ttft_ms": average("ttft_ms"),
        "first_text_ms": average("first_text_ms"),
        "duration_ms": average("duration_ms"),
        "output_tokens": sum(tokens) if tokens else None,
        "known_token_samples": len(tokens),
        "known_speed_samples": len(speeds),
        "min_tps": round(min(speeds), 3) if speeds else None,
        "max_tps": round(max(speeds), 3) if speeds else None,
        "p50_tps": percentile(speeds, 0.5),
        "p95_tps": percentile(speeds, 0.95),
        "tps_stddev": round(pstdev(speeds), 3) if len(speeds) >= 2 else None,
        "p50_ttft_ms": percentile(ttfts, 0.5),
        "p95_ttft_ms": percentile(ttfts, 0.95),
        "p50_duration_ms": percentile(durations, 0.5),
        "p95_duration_ms": percentile(durations, 0.95),
    }


def run_summary(run: dict) -> dict:
    total = len(run["connection_snapshots"]) * run["config"]["repetitions"]
    summary = summarize(run["results"], total)
    models_by_connection: dict[str, set[str]] = {}
    for connection in run["connection_snapshots"]:
        models_by_connection.setdefault(connection["id"], set()).add(connection["model"])

    def matches(result: dict, connection: dict) -> bool:
        if result.get("connection_id") != connection["id"]:
            return False
        model = result.get("model")
        if model is None or model == "":
            # Old saved runs can omit model. With several targets, guessing
            # would count a single result under multiple models.
            return len(models_by_connection[connection["id"]]) == 1
        return model == connection["model"]

    summary["by_connection"] = [
        {
            "connection_id": c["id"],
            "connection_name": c["name"],
            "model": c["model"],
            "target_id": c.get("target_id")
            or json.dumps([c["id"], c["model"]], ensure_ascii=False, separators=(",", ":")),
            **summarize(
                [r for r in run["results"] if matches(r, c)],
                run["config"]["repetitions"],
            ),
        }
        for c in run["connection_snapshots"]
    ]
    return summary
