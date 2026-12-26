from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from allthecontext.models import SearchRequest
from allthecontext.retrieval import RetrievalEngine, V1CandidateRanker
from allthecontext.security import ClientPrincipal

from bench.retrieval_benchmark import (
    DEFAULT_BASELINE,
    FIXTURES,
    _profiles,
    _query_metrics,
    build_database,
    compare,
    main,
    run_profile,
)


class PolicyBoundarySpy:
    def __init__(self, forbidden: set[str]) -> None:
        self.forbidden = forbidden
        self.seen: list[str] = []
        self.delegate = V1CandidateRanker()

    def rank(
        self,
        connection: sqlite3.Connection,
        candidates: Sequence[sqlite3.Row],
        query: str,
    ) -> list[sqlite3.Row]:
        ids = [str(row["id"]) for row in candidates]
        leaked = self.forbidden & set(ids)
        if leaked:
            raise AssertionError(f"policy-rejected records reached ranking: {sorted(leaked)}")
        self.seen.extend(ids)
        return self.delegate.rank(connection, candidates, query)


def _fixture() -> dict[str, object]:
    loaded = json.loads(FIXTURES.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_policy_rejected_records_never_reach_relevance_scoring(tmp_path: Path) -> None:
    fixture = _fixture()
    records = fixture["records"]
    assert isinstance(records, list)
    store, _elapsed = build_database(tmp_path / "policy.sqlite3", len(records), fixture)
    permissions = next(
        query
        for query in fixture["queries"]
        if isinstance(query, dict) and query["id"] == "permissions"
    )
    forbidden = set(permissions["forbidden"])
    spy = PolicyBoundarySpy(forbidden)
    principal = ClientPrincipal(
        "benchmark-reader", "Synthetic benchmark reader", frozenset({"context:read"})
    )

    response = RetrievalEngine(store, ranker=spy).search(
        SearchRequest(query="Sentinel", limit=100), principal
    )

    returned = {item.id for item in response.items}
    assert returned.isdisjoint(forbidden)
    assert set(spy.seen).isdisjoint(forbidden)
    assert {"allowed-sentinel", "retention-current"} <= returned


def test_benchmark_covers_frozen_scenarios_and_metrics(tmp_path: Path) -> None:
    fixture = _fixture()
    categories = {str(query["category"]) for query in fixture["queries"] if isinstance(query, dict)}
    assert {
        "exact",
        "multi_term",
        "multi_term_partial",
        "paraphrase",
        "typo",
        "relation",
        "temporal",
        "permissions",
        "near_duplicate",
        "empty",
    } <= categories

    profile = run_profile(100, tmp_path, fixture)
    metrics = profile["metrics"]
    for name in (
        "recall_at_1",
        "recall_at_3",
        "recall_at_5",
        "mrr",
        "ndcg_at_5",
        "empty_result_rate",
        "unauthorized_result_count",
        "temporal_precision_at_5",
        "context_coverage",
        "context_redundancy",
        "cold_latency",
        "warm_latency",
        "index_size_bytes",
        "mutation_indexing",
    ):
        assert name in metrics
    assert metrics["unauthorized_result_count"] == 0


def test_50k_scale_is_bounded_and_explicitly_opt_in() -> None:
    assert _profiles([], False) == (1_000, 10_000)
    with pytest.raises(ValueError, match="requires --include-50k"):
        _profiles([50_000], False)
    assert _profiles([50_000], True) == (50_000,)
    with pytest.raises(ValueError, match="above 50k"):
        _profiles([50_001], True)


def test_v2_acceptance_gates_are_enforced_without_claiming_v1_passes() -> None:
    metrics = {
        "unauthorized_result_count": 0,
        "exact_recall_at_5": 1.0,
        "mrr": 0.5,
        "multi_term_empty_rate": 0.5,
        "warm_latency": {"p95_ms": 10.0},
    }
    report = {"profiles": {"10000": {"metrics": metrics}}}

    passed, messages = compare(report, report)

    assert passed is False
    assert any("FAIL" in message and "MRR" in message for message in messages)
    assert any("FAIL" in message and "empty rate" in message for message in messages)


@pytest.mark.parametrize(
    ("field", "value", "failure_text"),
    [
        ("unauthorized_result_count", 1, "policy violations"),
        ("exact_recall_at_5", 0.9, "exact Recall@5"),
        ("warm_latency", {"p95_ms": 151.0}, "10k warm p95"),
    ],
)
def test_each_non_improvement_v2_gate_can_fail(
    field: str, value: object, failure_text: str
) -> None:
    baseline_metrics = {
        "unauthorized_result_count": 0,
        "exact_recall_at_5": 1.0,
        "mrr": 0.5,
        "multi_term_empty_rate": 0.5,
        "warm_latency": {"p95_ms": 10.0},
    }
    candidate_metrics = deepcopy(baseline_metrics)
    candidate_metrics.update({"mrr": 0.6, "multi_term_empty_rate": 0.2, field: value})
    baseline = {"profiles": {"10000": {"metrics": baseline_metrics}}}
    candidate = {"profiles": {"10000": {"metrics": candidate_metrics}}}

    passed, messages = compare(candidate, baseline)

    assert passed is False
    assert any("FAIL" in message and failure_text in message for message in messages)


def test_checked_in_v1_baseline_matches_frozen_fixture() -> None:
    baseline = json.loads(DEFAULT_BASELINE.read_text(encoding="utf-8"))

    assert baseline["schema_version"] == 1
    assert baseline["engine"] == "retrieval_v1_sqlite_fts5"
    assert baseline["fixture_sha256"] == hashlib.sha256(FIXTURES.read_bytes()).hexdigest()
    assert set(baseline["profiles"]) == {"1000", "10000"}
    for profile in baseline["profiles"].values():
        assert profile["metrics"]["unauthorized_result_count"] == 0


def _reports() -> tuple[dict[str, Any], dict[str, Any]]:
    baseline = json.loads(DEFAULT_BASELINE.read_text(encoding="utf-8"))
    candidate = deepcopy(baseline)
    candidate["engine"] = "synthetic"
    for profile in candidate["profiles"].values():
        for row in profile["queries"]:
            row["ids"] = list(row["gold"])
        profile["metrics"].update(_query_metrics(profile["queries"]))
        profile["metrics"]["temporal_precision_at_5"] = 1.0
    return candidate, baseline


def _compare_cli(
    directory: Path, candidate: dict[str, Any], baseline: dict[str, Any] | None = None
) -> int:
    path = directory / "candidate.json"
    path.write_text(json.dumps(candidate), encoding="utf-8")
    args = ["compare", str(path)]
    if baseline is not None:
        reference = directory / "baseline.json"
        reference.write_text(json.dumps(baseline), encoding="utf-8")
        args.extend(["--baseline", str(reference)])
    return main(args)


@pytest.mark.parametrize(("p95", "exit_code"), [(150, 0), (150.001, 1)])
def test_complete_cli_comparison_at_latency_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], p95: float, exit_code: int
) -> None:
    candidate, _ = _reports()
    candidate["profiles"]["10000"]["metrics"]["warm_latency"]["p95_ms"] = p95
    assert _compare_cli(tmp_path, candidate) == exit_code
    output = capsys.readouterr().out
    assert output.count("[1000]") == 4
    assert output.count("[10000]") == 5
    assert ("FAIL [10000] 10k warm p95" in output) == bool(exit_code)


@pytest.mark.parametrize("side", ["candidate", "baseline"])
@pytest.mark.parametrize("field", ["cold_latency", "warm_latency", "mutation_indexing"])
def test_cli_requires_ordered_percentiles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], side: str, field: str
) -> None:
    candidate, baseline = _reports()
    report = candidate if side == "candidate" else baseline
    timing = report["profiles"]["10000"]["metrics"][field]
    timing.update(p50_ms=149, p95_ms=149)
    assert _compare_cli(tmp_path, candidate, baseline) == 0

    timing["p50_ms"] = 200
    assert _compare_cli(tmp_path, candidate, baseline) == 2
    assert f"invalid {side}: [10000] {field}.p50_ms" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("p95", "exit_code"), [(150.087499, 0), (150.087500, 0), (150.087501, 1)]
)
def test_cli_custom_latency_limit_uses_reported_decimals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], p95: float, exit_code: int
) -> None:
    candidate, baseline = _reports()
    baseline["profiles"]["10000"]["metrics"]["warm_latency"]["p95_ms"] = 120.07
    candidate["profiles"]["10000"]["metrics"]["warm_latency"]["p95_ms"] = p95
    assert compare(candidate, baseline)[0] == (exit_code == 0)
    assert _compare_cli(tmp_path, candidate, baseline) == exit_code
    assert "10k warm p95 <= 150.0875 ms" in capsys.readouterr().out


def test_cli_does_not_round_a_small_latency_regression_down_to_equality(tmp_path: Path) -> None:
    candidate, _ = _reports()
    candidate["profiles"]["10000"]["metrics"]["warm_latency"]["p95_ms"] = "p95"
    # Supply a JSON number between adjacent floats at the 150 ms limit.
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(candidate).replace('"p95"', "150.00000000000001"), encoding="utf-8")
    assert main(["compare", str(path)]) == 1


def _set_first_hit_ranks(report: dict[str, Any], ranks: Sequence[int]) -> None:
    profile = report["profiles"]["10000"]
    judged = [row for row in profile["queries"] if row["gold"]]
    for row, rank in zip(judged, ranks, strict=True):
        misses = [f"scale-{i:06d}" for i in range(rank - 1)]
        row["ids"] = [*misses, next(iter(row["gold"]))]
    profile["metrics"].update(_query_metrics(profile["queries"]))
    profile["metrics"]["temporal_precision_at_5"] = 1.0


@pytest.mark.parametrize(("rank", "exit_code"), [(2, 0), (3, 0), (4, 1)])
def test_cli_inclusive_mrr_limit_from_ranked_results(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rank: int, exit_code: int
) -> None:
    candidate, baseline = _reports()
    # At rank 3 the scorer reports exactly 0.629630 * 1.10 = 0.692593.
    _set_first_hit_ranks(baseline, [1, 1, 2, 2, 2, 2, 1, 3, 3])
    _set_first_hit_ranks(candidate, [1, 1, 1, 1, 2, rank, 1, 5, 5])
    assert compare(candidate, baseline)[0] == (exit_code == 0)
    assert _compare_cli(tmp_path, candidate, baseline) == exit_code
    output = capsys.readouterr().out
    assert ("FAIL [10000] overall MRR" in output) == bool(exit_code)
    if rank == 3:
        assert ">= 0.692593" in output
        assert candidate["profiles"]["10000"]["metrics"]["mrr"] == 0.692593


@pytest.mark.parametrize("side", ["candidate", "baseline"])
@pytest.mark.parametrize("missing", ["1000", "10000"])
def test_partial_cli_keeps_diagnostics_without_acceptance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], side: str, missing: str
) -> None:
    candidate, baseline = _reports()
    report = candidate if side == "candidate" else baseline
    del report["profiles"][missing]
    assert compare(candidate, baseline)[0]
    assert _compare_cli(tmp_path, candidate, baseline) == 1
    output = capsys.readouterr().out
    assert "Partial diagnostic" in output and missing in output
    assert f"PASS [{next(iter(report['profiles']))}]" in output


def test_exploratory_profile_is_gated_only_when_common(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    candidate, baseline = _reports()
    extra = deepcopy(candidate["profiles"]["10000"])
    extra["record_count"] = 50_000
    extra["queries"][0]["ids"].append("expired-sentinel")
    extra["metrics"].update(_query_metrics(extra["queries"]))
    candidate["profiles"]["50000"] = extra
    assert _compare_cli(tmp_path, candidate) == 0
    assert "Exploratory profile 50000: skipped" in capsys.readouterr().out

    baseline["profiles"]["50000"] = dict(baseline["profiles"]["10000"], record_count=50_000)
    assert _compare_cli(tmp_path, candidate, baseline) == 1
    assert "FAIL [50000] zero policy violations" in capsys.readouterr().out


def test_matching_reports_still_require_frozen_identity_and_canonical_profiles(
    tmp_path: Path,
) -> None:
    candidate, baseline = _reports()
    for report in (candidate, baseline):
        report["fixture_sha256"] = "a" * 64
    assert _compare_cli(tmp_path, candidate, baseline) == 2

    candidate, baseline = _reports()
    candidate["profiles"]["01000"] = candidate["profiles"]["1000"]
    assert _compare_cli(tmp_path, candidate, baseline) == 2
    del candidate["profiles"]["01000"]
    baseline["profiles"]["1000"]["record_count"] = 1000.0
    assert _compare_cli(tmp_path, candidate, baseline) == 2


@pytest.mark.parametrize("side", ["candidate", "baseline"])
@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("mrr", 0.95),
        ("judged_query_count", 9.0),
        ("unauthorized_result_count", False),
        ("warm_latency", {"p50_ms": 1, "p95_ms": float("nan")}),
        ("warm_latency", {"p50_ms": 1}),
        ("context_coverage", 1.01),
    ],
)
def test_cli_rejects_invalid_or_inconsistent_metrics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], side: str, field: str, invalid: object
) -> None:
    candidate, baseline = _reports()
    report = candidate if side == "candidate" else baseline
    report["profiles"]["10000"]["metrics"][field] = invalid
    assert _compare_cli(tmp_path, candidate, baseline) == 2
    assert f"invalid {side}: [10000]" in capsys.readouterr().err


@pytest.mark.parametrize("side", ["candidate", "baseline"])
@pytest.mark.parametrize(
    "change",
    [
        {"id": "permissions"},
        {"gold": {"exact-cobalt": 1}},
        {"forbidden": ["expired-sentinel"]},
        {"ids": ["scale-000985"]},  # Outside the 1k profile after the 15 frozen records.
        {"ids": ["exact-cobalt", "exact-cobalt"]},
        {"ids": ["exact-cobalt", "expired-sentinel"]},
        {"ids": []},
    ],
)
def test_cli_binds_scores_to_frozen_queries_and_returned_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], side: str, change: dict[str, Any]
) -> None:
    candidate, baseline = _reports()
    report = candidate if side == "candidate" else baseline
    report["profiles"]["1000"]["queries"][0].update(change)
    assert _compare_cli(tmp_path, candidate, baseline) == 2
    assert f"invalid {side}: [1000]" in capsys.readouterr().err


@pytest.mark.parametrize("contents", [None, "{", "[]"])
def test_unreadable_reports_give_cli_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], contents: str | None
) -> None:
    path = tmp_path / "bad.json"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    assert main(["compare", str(path)]) == 2
    assert "invalid candidate" in capsys.readouterr().err
    assert main(["compare", str(DEFAULT_BASELINE), "--baseline", str(path)]) == 2
    assert "invalid baseline" in capsys.readouterr().err
