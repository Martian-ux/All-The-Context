from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict

import pytest
from allthecontext.lexical_v3 import (
    MAX_ELIGIBLE_CANDIDATES,
    MAX_PREFIX_TOKENS,
    MAX_QUERY_TOKENS,
    MAX_RESULTS,
    DiagnosticReason,
    LexicalV3,
    SecureDeleteStatus,
    _attempt_fts5_secure_delete,
    _prefix_query,
)


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA temp_store = MEMORY")
    connection.execute(
        "CREATE VIRTUAL TABLE context_fts USING fts5("
        "record_id UNINDEXED, content, kind, tags, scopes, "
        "tokenize='unicode61 remove_diacritics 2')"
    )
    return connection


def _insert(
    connection: sqlite3.Connection,
    record_id: str,
    *,
    content: str = "",
    kind: str = "fact",
    tags: str = "",
    scopes: str = "",
) -> None:
    connection.execute(
        "INSERT INTO context_fts(record_id, content, kind, tags, scopes) VALUES(?,?,?,?,?)",
        (record_id, content, kind, tags, scopes),
    )


def _ids(result: object) -> list[str]:
    assert hasattr(result, "hits")
    return [hit.record_id for hit in result.hits]


@pytest.mark.parametrize(
    ("count", "variable_limit", "expected_inserts"),
    [(0, 128, 0), (1, 128, 1), (128, 128, 1), (129, 128, 2), (995, 999, 8), (35, 17, 3)],
)
def test_catalog_stages_unique_eligible_ids_in_bounded_batches(
    count: int, variable_limit: int, expected_inserts: int
) -> None:
    connection = _connection()
    eligible = [f"record'{index:04d}" for index in range(count)]
    for record_id in eligible:
        _insert(connection, record_id, content="cobalt")
    _insert(connection, "excluded", content="cobalt")
    ranker = LexicalV3()
    ordinary = ranker.search_catalog(connection, eligible, "cobalt")
    connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, variable_limit)
    assert connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) == variable_limit
    inserts = 0

    def trace(statement: str) -> None:
        nonlocal inserts
        if statement.startswith('INSERT INTO temp."lexical_v3_eligible"'):
            inserts += 1

    connection.set_trace_callback(trace)
    result = ranker.search_catalog(connection, eligible[::-1] + eligible[:1], "cobalt")

    assert inserts == expected_inserts
    assert result == ordinary
    assert _ids(result) == eligible
    assert result.diagnostics.eligible_candidate_count == count
    assert result.diagnostics.indexed_candidate_count == count
    connection.close()


def test_zero_variable_limit_allows_empty_scope_but_rejects_staging() -> None:
    connection = _connection()
    connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 0)
    ranker = LexicalV3()

    assert ranker.search(connection, [], "cobalt").hits == ()
    with pytest.raises(sqlite3.OperationalError, match="variable limit"):
        ranker.search(connection, ["eligible"], "cobalt")
    connection.close()


def test_failed_later_batch_drops_scope_before_next_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection()
    eligible = [f"record-{index}" for index in range(128)]
    _insert(connection, eligible[0], content="cobalt")
    _insert(connection, "next", content="cobalt")
    ranker = LexicalV3()
    staged: list[str] = []

    def observe_then_drop(db: sqlite3.Connection) -> None:
        # FTS5 also writes on this connection. Inspect just the request's eligible IDs.
        try:
            rows = db.execute("SELECT record_id FROM temp.lexical_v3_eligible ORDER BY record_id")
            staged.extend(row[0] for row in rows)
        finally:
            LexicalV3._drop_candidate_scope(db)

    # The lone surrogate sorts last and fails during SQLite parameter binding.
    with monkeypatch.context() as patch:
        patch.setattr(ranker, "_drop_candidate_scope", observe_then_drop)
        with pytest.raises(UnicodeEncodeError):
            ranker.search(connection, [*eligible, "\ud800"], "cobalt")

    assert staged == sorted(eligible)
    assert not connection.execute(
        "SELECT name FROM sqlite_temp_master WHERE name GLOB 'lexical_v3_*'"
    ).fetchall()
    assert _ids(ranker.search(connection, ["next"], "cobalt")) == ["next"]
    connection.close()


def test_structural_only_matches_cannot_satisfy_content_retrieval() -> None:
    connection = _connection()
    _insert(connection, "content-hit", content="quartz")
    _insert(connection, "kind-hit", kind="quartz")

    result = LexicalV3().search(connection, ["kind-hit", "content-hit"], "quartz")

    assert _ids(result) == ["content-hit"]
    connection.close()


def test_bm25_ties_break_by_record_id_independent_of_input_order() -> None:
    connection = _connection()
    _insert(connection, "b-record", content="identical cobalt text")
    _insert(connection, "a-record", content="identical cobalt text")
    ranker = LexicalV3()

    first = ranker.search(connection, ["b-record", "a-record"], "cobalt")
    second = ranker.search(connection, ["a-record", "b-record"], "cobalt")

    assert _ids(first) == ["a-record", "b-record"]
    assert first == second
    connection.close()


def test_ineligible_rows_cannot_change_scores_results_or_diagnostics() -> None:
    connection = _connection()
    _insert(connection, "eligible-a", content="alpha common")
    _insert(connection, "eligible-b", content="alpha uncommon")
    ranker = LexicalV3()

    before = ranker.search(connection, ["eligible-b", "eligible-a"], "alpha")
    for index in range(200):
        _insert(
            connection,
            f"denied-{index}",
            content="alpha alpha alpha forbidden-vocabulary credential-material",
        )
    after = ranker.search(connection, ["eligible-b", "eligible-a"], "alpha")

    assert before == after
    assert _ids(after) == ["eligible-a", "eligible-b"]
    assert after.diagnostics.eligible_candidate_count == 2
    assert after.diagnostics.indexed_candidate_count == 2
    connection.close()


def test_ineligible_terms_and_ids_never_appear_in_safe_vocabulary_diagnostics() -> None:
    connection = _connection()
    _insert(connection, "authorized-id", content="ordinary allowed material")
    _insert(
        connection,
        "unauthorized-personal-id",
        content="private credential forbidden secretphrase",
    )

    result = LexicalV3().search(
        connection,
        ["authorized-id"],
        'secretphrase" OR credential*',
    )
    rendered = json.dumps(asdict(result.diagnostics), sort_keys=True)

    assert result.hits == ()
    assert DiagnosticReason.NO_MATCHES in result.diagnostics.reason_codes
    for forbidden in (
        "secretphrase",
        "credential",
        "private",
        "unauthorized-personal-id",
        "authorized-id",
    ):
        assert forbidden not in rendered
    connection.close()


def test_prefix_fallback_runs_only_when_exact_channels_are_insufficient() -> None:
    connection = _connection()
    _insert(connection, "exact", content="alpha")
    _insert(connection, "prefix-only", content="alphabet")

    sufficient = LexicalV3(prefix_fallback_min_results=1).search(
        connection, ["prefix-only", "exact"], "alpha"
    )
    insufficient = LexicalV3(prefix_fallback_min_results=2).search(
        connection, ["prefix-only", "exact"], "alpha"
    )

    assert _ids(sufficient) == ["exact"]
    assert DiagnosticReason.HIGH_PRECISION_SUFFICIENT in sufficient.diagnostics.reason_codes
    assert DiagnosticReason.PREFIX_USED not in sufficient.diagnostics.reason_codes
    assert _ids(insufficient) == ["exact", "prefix-only"]
    assert insufficient.hits[0].best_channel == "all_terms"
    assert insufficient.hits[1].best_channel == "prefix"
    assert DiagnosticReason.PREFIX_USED in insufficient.diagnostics.reason_codes
    connection.close()


def test_prefix_fallback_has_minimum_length_token_cap_and_literal_quoting() -> None:
    connection = _connection()
    _insert(connection, "short-prefix", content="editors")

    too_short = LexicalV3().search(connection, ["short-prefix"], "edi")
    rendered = _prefix_query(["abc", "abcd", 'ef"gh', "ijk*", "lmno", "pqrst"])

    assert too_short.hits == ()
    assert DiagnosticReason.PREFIX_UNAVAILABLE in too_short.diagnostics.reason_codes
    assert rendered == '"abcd"* OR "ef""gh"* OR "ijk*"* OR "lmno"*'
    assert rendered.count(" OR ") == MAX_PREFIX_TOKENS - 1
    connection.close()


@pytest.mark.parametrize(
    ("query", "strong_content", "weak_content"),
    [
        (
            "project phrase",
            "Project Phrase is the exact multiword marker.",
            "Generic context noise mentions project only.",
        ),
        (
            "Windows Linux platform support",
            "Windows Linux platform support is documented.",
            "A generic Linux preference is recorded.",
        ),
        (
            "local Core Relay architecture",
            "Local Core Relay architecture uses ordered replication.",
            "Unrelated core prose describes a different topic.",
        ),
        (
            "mCp PROVIDER ingestion",
            "MCP provider ingestion is bounded by Core policy.",
            "Generic preserve-context guidance is unrelated.",
        ),
    ],
    ids=("project_phrase", "platform_support", "core_relay", "mcp_ingestion"),
)
def test_multi_term_fallback_rejects_weak_one_token_candidates(
    query: str, strong_content: str, weak_content: str
) -> None:
    connection = _connection()
    _insert(connection, "strong", content=strong_content)
    _insert(connection, "weak", content=weak_content)

    result = LexicalV3(prefix_fallback_min_results=2).search(
        connection, ["weak", "strong"], query, limit=5
    )

    assert _ids(result) == ["strong"]
    assert result.hits[0].best_channel == "phrase"
    connection.close()


def test_multi_term_fallback_orders_admitted_candidates_by_term_coverage() -> None:
    connection = _connection()
    _insert(connection, "three-terms", content="Windows Linux platform notes.")
    _insert(connection, "two-terms", content="Windows Linux preference.")

    result = LexicalV3(prefix_fallback_min_results=2).search(
        connection, ["two-terms", "three-terms"], "Windows Linux platform support", limit=5
    )

    assert _ids(result) == ["three-terms", "two-terms"]
    assert all(hit.best_channel == "exact_any" for hit in result.hits)
    connection.close()


def test_multi_term_fallback_abstains_when_only_one_term_matches() -> None:
    connection = _connection()
    _insert(connection, "weak", content="A generic Linux preference is recorded.")

    result = LexicalV3(prefix_fallback_min_results=2).search(
        connection, ["weak"], "Windows Linux support", limit=5
    )

    assert result.hits == ()
    assert DiagnosticReason.NO_MATCHES in result.diagnostics.reason_codes
    connection.close()


def test_alias_only_coverage_does_not_become_full_multi_term_coverage() -> None:
    connection = _connection()
    _insert(connection, "alias-content", content="A cache invalidation note.")

    result = LexicalV3(prefix_fallback_min_results=2).search(
        connection, ["alias-content"], "segmented eviction strategy", limit=5
    )

    assert _ids(result) == []
    connection.close()


def test_query_and_candidate_hard_bounds_are_enforced() -> None:
    connection = _connection()
    _insert(connection, "eligible", content="token")
    ranker = LexicalV3()

    with pytest.raises(ValueError, match="hard cap"):
        ranker.search(
            connection,
            [f"record-{index}" for index in range(MAX_ELIGIBLE_CANDIDATES + 1)],
            "token",
        )
    with pytest.raises(ValueError, match="limit"):
        ranker.search(connection, ["eligible"], "token", limit=MAX_RESULTS + 1)

    bounded_query = " ".join(f"token{index}" for index in range(MAX_QUERY_TOKENS + 5))
    result = ranker.search(connection, ["eligible"], bounded_query)
    assert result.diagnostics.normalized_token_count == MAX_QUERY_TOKENS
    assert result.diagnostics.query_truncated is True
    connection.close()


@pytest.mark.parametrize(
    ("content", "query"),
    [
        ("café planning", "\uff23\uff21\uff26\uff25"),
        ("Αθήνα σχέδιο", "ΑΘΉΝΑ"),
        ("Привет Москва", "ПРИВЕТ"),
        ("東京 会議", "東京"),
    ],
)
def test_nfkc_and_unicode61_case_behavior_for_representative_scripts(
    content: str, query: str
) -> None:
    connection = _connection()
    _insert(connection, "multiscript", content=content)

    result = LexicalV3().search(connection, ["multiscript"], query)

    assert _ids(result) == ["multiscript"]
    connection.close()


def test_diagnostics_use_normalized_token_categories_without_terms() -> None:
    connection = _connection()
    _insert(connection, "eligible", content="no matching vocabulary")

    result = LexicalV3().search(connection, ["eligible"], "CAFÉ Αθήνα 東京 123 abc123")

    assert dict(result.diagnostics.token_category_counts) == {
        "latin_non_ascii": 1,
        "mixed_alphanumeric": 1,
        "non_latin_or_multiscript": 2,
        "numeric": 1,
    }
    assert "CAFÉ" not in repr(result.diagnostics)
    assert "Αθήνα" not in repr(result.diagnostics)
    assert "東京" not in repr(result.diagnostics)
    connection.close()


def test_unicode61_limitations_are_not_misstated_as_stemming_or_word_segmentation() -> None:
    connection = _connection()
    _insert(connection, "german", content="Straße")
    _insert(connection, "irregular", content="mice")
    _insert(connection, "unsegmented", content="東京会議")
    ranker = LexicalV3()

    assert ranker.search(connection, ["german"], "STRASSE").hits == ()
    assert ranker.search(connection, ["irregular"], "mouse").hits == ()
    assert ranker.search(connection, ["unsegmented"], "東京").hits == ()
    connection.close()


def test_fts5_secure_delete_supported_and_unsupported_paths_are_host_independent() -> None:
    statements: list[str] = []

    def supported(statement: str) -> object:
        statements.append(statement)
        return object()

    def unsupported(_statement: str) -> object:
        raise sqlite3.OperationalError("simulated older SQLite")

    assert (
        _attempt_fts5_secure_delete(supported, "bounded_candidates") is SecureDeleteStatus.ENABLED
    )
    assert statements == [
        'INSERT INTO temp."bounded_candidates"("bounded_candidates", rank) '
        "VALUES('secure-delete', 1)"
    ]
    assert (
        _attempt_fts5_secure_delete(unsupported, "bounded_candidates")
        is SecureDeleteStatus.UNSUPPORTED
    )


def test_real_sqlite_secure_delete_detection_is_reported_without_version_assumption() -> None:
    connection = _connection()
    _insert(connection, "eligible", content="secure cleanup")

    result = LexicalV3().search(connection, ["eligible"], "secure")

    assert result.diagnostics.secure_delete_status in {
        SecureDeleteStatus.ENABLED,
        SecureDeleteStatus.UNSUPPORTED,
    }
    assert (
        connection.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master "
            "WHERE name LIKE 'lexical_v3_eligible%' OR name LIKE 'lexical_v3_candidates_fts%'"
        ).fetchone()[0]
        == 0
    )
    connection.close()
