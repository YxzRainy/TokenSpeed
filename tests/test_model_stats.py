import json
import math

import pytest

from tokenspeed.stats import percentile, run_summary, summarize


def result(model="model-a", **values):
    return {
        "connection_id": "channel",
        "model": model,
        "status": "success",
        "avg_tps": 10,
        "ttft_ms": 100,
        "duration_ms": 1000,
        "output_tokens": 10,
        **values,
    }


def run(models, results):
    return {
        "connection_snapshots": [
            {"id": "channel", "name": "Shared channel", "model": model} for model in models
        ],
        "config": {"repetitions": 3},
        "results": results,
    }


def test_model_targets_have_independent_statistics_on_same_channel():
    data = run(
        ["model-a", "model-b"],
        [
            result(avg_tps=10),
            result(avg_tps=30),
            result("model-b", avg_tps=100, output_tokens=100),
            result("model-b", status="error", avg_tps=9999),
        ],
    )
    summary = run_summary(data)
    a, b = summary["by_connection"]
    assert a["connection_id"] == b["connection_id"] == "channel"
    assert a["target_id"] != b["target_id"]
    assert json.loads(a["target_id"]) == ["channel", "model-a"]
    assert a["avg_tps"] == 20
    assert a["completed"] == 2
    assert a["output_tokens"] == 20
    assert a["tps_stddev"] == 10
    assert b["avg_tps"] == 100
    assert b["completed"] == 2
    assert b["success"] == 1
    assert b["success_rate"] == 50
    assert b["output_tokens"] == 100
    assert b["tps_stddev"] is None
    assert a["total"] == b["total"] == 3
    assert summary["total"] == 6
    assert summary["success"] == 3


def test_distribution_uses_successful_known_samples_without_filling_missing():
    summary = summarize(
        [
            result(avg_tps=0, duration_ms=100, output_tokens=0),
            result(avg_tps=20, duration_ms=300),
            result(avg_tps=40, duration_ms=500),
            result(avg_tps=None, duration_ms=None, output_tokens=None),
            result(status="cancelled", avg_tps=9999, duration_ms=9999),
            result(status="error", avg_tps=9999, duration_ms=9999),
        ]
    )
    assert summary["avg_tps"] == 20
    assert summary["min_tps"] == 0
    assert summary["max_tps"] == 40
    assert summary["p50_tps"] == 20
    assert summary["p95_tps"] == 38
    assert summary["tps_stddev"] == pytest.approx(math.sqrt(800 / 3), abs=0.001)
    assert summary["known_speed_samples"] == 3
    assert summary["p50_duration_ms"] == 300
    assert summary["p95_duration_ms"] == 480
    assert summary["known_token_samples"] == 3
    assert summary["output_tokens"] == 20


def test_invalid_numbers_do_not_leak_nonfinite_values_into_json():
    invalid = [None, True, False, "25", -1, float("nan"), float("inf"), -float("inf")]
    rows = [
        result(avg_tps=v, ttft_ms=v, first_text_ms=v, duration_ms=v, output_tokens=v)
        for v in invalid
    ]
    summary = summarize(rows)
    json.dumps(summary, allow_nan=False)
    assert summary["known_speed_samples"] == 0
    assert summary["known_token_samples"] == 0
    for field in (
        "avg_tps",
        "min_tps",
        "max_tps",
        "p50_tps",
        "p95_tps",
        "tps_stddev",
        "ttft_ms",
        "first_text_ms",
        "duration_ms",
        "p50_ttft_ms",
        "p95_ttft_ms",
        "p50_duration_ms",
        "p95_duration_ms",
        "output_tokens",
    ):
        assert summary[field] is None
    assert percentile(invalid, 0.5) is None


def test_zero_is_known_and_single_speed_has_no_variance_estimate():
    summary = summarize([result(avg_tps=0, output_tokens=0, duration_ms=0, ttft_ms=0)])
    assert summary["avg_tps"] == summary["min_tps"] == summary["max_tps"] == 0
    assert summary["p50_tps"] == summary["p95_tps"] == 0
    assert summary["output_tokens"] == 0
    assert summary["known_token_samples"] == summary["known_speed_samples"] == 1
    assert summary["tps_stddev"] is None
    assert summary["p95_duration_ms"] == 0
    assert summarize([])["avg_tps"] is None
    assert summarize([result(), result()])["tps_stddev"] == 0


def test_legacy_missing_model_is_assigned_only_with_unambiguous_snapshot():
    legacy = result()
    del legacy["model"]
    single = run_summary(run(["model-a"], [legacy]))
    assert single["by_connection"][0]["success"] == 1
    multiple = run_summary(run(["model-a", "model-b"], [legacy]))
    assert multiple["success"] == 1
    assert all(row["success"] == 0 for row in multiple["by_connection"])


def test_saved_target_identifier_is_preserved_and_model_ids_cannot_collide():
    data = run(["model-a"], [result()])
    data["connection_snapshots"][0]["target_id"] = "saved-target"
    assert run_summary(data)["by_connection"][0]["target_id"] == "saved-target"
    data["connection_snapshots"] = [
        {"id": "a:b", "name": "one", "model": "c"},
        {"id": "a", "name": "two", "model": "b:c"},
    ]
    data["results"] = []
    rows = run_summary(data)["by_connection"]
    assert rows[0]["target_id"] != rows[1]["target_id"]
