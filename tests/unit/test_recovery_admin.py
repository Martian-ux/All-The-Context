"""B-109 packaged recovery/admin surface (no Python checkout required for product path)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import allthecontext.windows_update_helper as helper_module
import pytest
from allthecontext.desktop import main as desktop_main
from allthecontext.models import CandidateInput, ClientCreate
from allthecontext.recovery_admin import (
    RecoveryError,
    RecoveryPaths,
    cutover_active_vault,
    doctor,
    export_active_vault,
    purge_target,
    recovery_console_helper_name,
    recovery_help_text,
    require_core_stopped,
    restore_isolated,
    rollback_active_vault,
    verify_vault_integrity,
)
from allthecontext.storage import CoreStore, NotFoundError
from filelock import FileLock


def _seed_vault(data_dir: Path, *, content: str = "Prefer fiction recovery short answers.") -> str:
    data_dir.mkdir(parents=True, exist_ok=True)
    store = CoreStore(data_dir / "core.sqlite3")
    store.initialize_vault("Fiction Recovery Vault")
    observation = store.add_candidate(
        CandidateInput(
            kind="interaction_preference",
            content=content,
            explicit_user_statement=True,
        )
    )
    assert observation.record_id is not None
    return observation.record_id


def _seed_schema19_vault(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[CoreStore, str, str, str]:
    """Build the real predecessor schema forwards, never downgrade a current DB."""

    store = CoreStore(data_dir / "core.sqlite3")
    migrations = (
        Path(__file__).parents[2] / "packages/allthecontext/src/allthecontext/migrations/core"
    )
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations "
            "(version INTEGER PRIMARY KEY,name TEXT NOT NULL,applied_at TEXT NOT NULL)"
        )
        for migration in sorted(migrations.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(migration.name.split("_", 1)[0])
            if version > 19:
                break
            connection.executescript(migration.read_text(encoding="utf-8"))
            connection.execute(
                "INSERT INTO schema_migrations VALUES(?,?,?)",
                (version, migration.name, "2026-01-01T00:00:00+00:00"),
            )
        # These derived/barrier tables also existed before migration 020.
        CoreStore._ensure_archive_identity_index_tx(connection)
        CoreStore._ensure_archive_purge_barriers_tx(connection)
        CoreStore._ensure_archive_source_less_purge_barriers_tx(connection)
        connection.commit()
    # Only fixture initialization skips the latest migration. Recovery and its
    # verifier run unpatched, including all migration and index repair code.
    with monkeypatch.context() as setup:
        setup.setattr(store, "migrate", lambda: 19)
        store.initialize_vault("Fiction predecessor vault")
    client, _token = store.create_client(
        ClientCreate(name="Fiction historical reader", scopes=["context:read"])
    )
    source = store.add_source(
        b"Fiction original source bytes.\r\n\x00",
        source_service="fiction",
        source_type="manual",
        filename="fiction.txt",
    )
    linked = store.add_candidate(
        CandidateInput(
            kind="goal",
            content="Fiction source-linked goal before export.",
            source_id=source.id,
            source_service="fiction",
            source_type="manual",
            source_reference="fiction:original",
            allowed_clients=[client.id],
            denied_clients=["fiction-denied-reader"],
            explicit_user_statement=True,
        )
    )
    editable = store.add_candidate(
        CandidateInput(
            kind="interaction_preference",
            content="Fiction preference before export.",
            explicit_user_statement=True,
        )
    )
    purged = store.add_candidate(
        CandidateInput(kind="goal", content="Fiction retired goal.", explicit_user_statement=True)
    )
    assert linked.record_id and editable.record_id and purged.record_id
    store.purge(
        "record", purged.record_id, confirmation=f"PURGE RECORD {purged.record_id}", compact=False
    )
    store.revoke_client(client.id)
    with store.transaction() as connection:
        connection.execute(
            "INSERT INTO capture_sources"
            "(id,vault_id,provider,account_label,created_at,updated_at) "
            "VALUES('fiction-capture',?,'fake','fiction-account',?,?)",
            (store.vault_id(), "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO capture_checkpoints(source_id,generation,cursor,updated_at) "
            "VALUES('fiction-capture',3,'fiction-cursor',?)",
            ("2026-01-01T00:00:00+00:00",),
        )
    _assert_schema19_reader(store.database_path)
    return store, linked.record_id, source.id, editable.record_id


def _assert_schema19_reader(database: Path) -> None:
    """A fresh reader requires the old migration ledger and actual old table key."""

    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 19
        assert connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall() == [(version,) for version in range(1, 20)]
        assert connection.execute("SELECT schema_version FROM vaults").fetchone()[0] == 19
        primary_key = [
            row[1] for row in connection.execute("PRAGMA table_info(purge_tombstones)") if row[5]
        ]
        assert primary_key == ["stable_id"]


def _complete_vault_fingerprint(database: Path) -> str:
    """Include schema, sources, ACLs, credentials, checkpoints, history and barriers."""

    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        return hashlib.sha256("\n".join(connection.iterdump()).encode("utf-8")).hexdigest()


def _export_snapshot(store: CoreStore, root: Path, passphrase: str) -> Path:
    # Current export itself migrates/repairs its input. Export a disposable copy
    # so the stopped predecessor active vault remains genuinely at schema 19.
    export_dir = root / "export-snapshot"
    export_dir.mkdir()
    with (
        closing(sqlite3.connect(store.database_path)) as source,
        closing(sqlite3.connect(export_dir / "core.sqlite3")) as destination,
    ):
        source.backup(destination)
    exported = root / "backup.atcexp"
    export_active_vault(exported, data_dir=export_dir, passphrase=passphrase)
    return exported


def _edit_historical_vault(store: CoreStore, record_id: str, *, wal_backed: bool = False) -> None:
    content = "Fiction preference edited after export."
    if not wal_backed:
        store.correct_record(record_id, content=content, reason="Fiction post-export edit.")
        return
    # A stopped writer with a committed, uncheckpointed WAL is a legitimate
    # rollback input. Keep no live connection that would block Windows replace.
    # The native gate owns this subprocess journey along with the crash tests.
    main_before = store.database_path.read_bytes()
    script = f"""
import os
import sqlite3
import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).parents[2] / "packages/allthecontext/src")!r})
from allthecontext.storage import CoreStore
database = Path({str(store.database_path)!r})
keeper = sqlite3.connect(database)
keeper.execute("PRAGMA journal_mode=WAL")
keeper.execute("PRAGMA wal_autocheckpoint=0")
keeper.execute("SELECT COUNT(*) FROM context_records").fetchone()
CoreStore(database).correct_record(
    {record_id!r}, content={content!r}, reason="Fiction post-export edit."
)
os._exit(0)
"""
    completed = subprocess.run(
        [sys.executable, "-c", script], check=False, capture_output=True, text=True, timeout=60
    )
    assert completed.returncode == 0, completed.stderr
    assert store.database_path.with_name("core.sqlite3-wal").stat().st_size > 32
    assert store.database_path.read_bytes() == main_before


def _assert_historical_state(
    database: Path, *, record_id: str, source_id: str, fingerprint: str
) -> None:
    _assert_schema19_reader(database)
    assert _complete_vault_fingerprint(database) == fingerprint
    # A fresh old-schema reader can consume the data without current migrations.
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        assert connection.execute(
            "SELECT content FROM context_records WHERE id=?", (record_id,)
        ).fetchone() == ("Fiction preference edited after export.",)
        assert connection.execute(
            "SELECT b.content FROM source_blobs b JOIN source_records s "
            "ON s.content_hash=b.content_hash WHERE s.id=?",
            (source_id,),
        ).fetchone() == (b"Fiction original source bytes.\r\n\x00",)
        assert connection.execute(
            "SELECT generation,cursor FROM capture_checkpoints WHERE source_id='fiction-capture'"
        ).fetchone() == (3, "fiction-cursor")


@pytest.mark.parametrize("wal_backed", [False, True])
def test_historical_cutover_and_rollback_preserve_schema_and_latest_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wal_backed: bool
) -> None:
    active = tmp_path / "active"
    store, linked_id, source_id, editable_id = _seed_schema19_vault(active, monkeypatch)
    passphrase = "fiction-historical-export-passphrase"
    exported = _export_snapshot(store, tmp_path, passphrase)
    _edit_historical_vault(store, editable_id, wal_backed=wal_backed)
    prior = _complete_vault_fingerprint(store.database_path)
    isolated = tmp_path / "isolated"
    rollback = tmp_path / "rollback"

    restored = restore_isolated(
        exported,
        data_dir=active,
        destination=isolated,
        passphrase=passphrase,
        cutover=True,
        rollback_path=rollback,
    )
    assert restored["cutover_result"]["status"] == "cutover_complete"
    assert restored["integrity_report"]["fts"]["rebuilt"] is True
    with closing(sqlite3.connect(store.database_path)) as connection:
        assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (20,)
        assert connection.execute("SELECT schema_version FROM vaults").fetchone() == (20,)
    forward = CoreStore(store.database_path)
    assert forward.get_record(editable_id).content == "Fiction preference before export."
    assert forward.get_record(linked_id).source_id == source_id
    assert forward.get_source_content(source_id) == b"Fiction original source bytes.\r\n\x00"
    _assert_historical_state(
        rollback / "core.sqlite3", record_id=editable_id, source_id=source_id, fingerprint=prior
    )

    result = rollback_active_vault(rollback, data_dir=active)
    assert result["status"] == "rollback_complete"
    assert result["integrity"]["verified_on_copy"] is True
    assert result["integrity"]["input_modified"] is False
    assert result["integrity"]["fts"]["rebuilt_on_copy"] is True
    assert result["integrity"]["integrity_groups"] == "rebuilt_on_copy"
    _assert_historical_state(
        store.database_path, record_id=editable_id, source_id=source_id, fingerprint=prior
    )
    _assert_historical_state(
        rollback / "core.sqlite3", record_id=editable_id, source_id=source_id, fingerprint=prior
    )


def test_historical_rollback_reads_committed_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollback = tmp_path / "rollback"
    store, _linked_id, source_id, editable_id = _seed_schema19_vault(rollback, monkeypatch)
    _edit_historical_vault(store, editable_id, wal_backed=True)
    prior = _complete_vault_fingerprint(store.database_path)
    active = tmp_path / "active"
    _seed_vault(active)

    rollback_active_vault(rollback, data_dir=active)

    for database in (store.database_path, active / "core.sqlite3"):
        _assert_historical_state(
            database, record_id=editable_id, source_id=source_id, fingerprint=prior
        )


@pytest.mark.parametrize("boundary", ["after_stage", "after_preserve", "after_replace"])
def test_historical_cutover_soft_failure_keeps_exact_prior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    active = tmp_path / "active"
    store, _linked_id, source_id, editable_id = _seed_schema19_vault(active, monkeypatch)
    passphrase = "fiction-historical-failure-passphrase"
    exported = _export_snapshot(store, tmp_path, passphrase)
    _edit_historical_vault(store, editable_id)
    prior = _complete_vault_fingerprint(store.database_path)
    rollback = tmp_path / "rollback"

    with pytest.raises(RecoveryError, match="prior active vault was restored"):
        restore_isolated(
            exported,
            data_dir=active,
            destination=tmp_path / "isolated",
            passphrase=passphrase,
            cutover=True,
            rollback_path=rollback,
            inject_cutover_failure=boundary,
        )

    _assert_historical_state(
        store.database_path, record_id=editable_id, source_id=source_id, fingerprint=prior
    )
    if boundary != "after_stage":
        _assert_historical_state(
            rollback / "core.sqlite3", record_id=editable_id, source_id=source_id, fingerprint=prior
        )


@pytest.mark.parametrize("boundary", ["after_stage", "after_preserve", "after_replace"])
def test_historical_rollback_soft_failure_keeps_displaced_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    # Both inputs are historical so even emergency compensation must avoid the
    # forward verifier. Different identities make an accidental replacement visible.
    active = tmp_path / "active"
    store, _linked_id, source_id, editable_id = _seed_schema19_vault(active, monkeypatch)
    _edit_historical_vault(store, editable_id)
    prior = _complete_vault_fingerprint(store.database_path)
    rollback = tmp_path / "rollback"
    other, _other_linked, _other_source, other_editable = _seed_schema19_vault(
        rollback, monkeypatch
    )
    _edit_historical_vault(other, other_editable)
    rollback_before = _complete_vault_fingerprint(other.database_path)

    with pytest.raises(RecoveryError, match="prior active vault was restored"):
        rollback_active_vault(rollback, data_dir=active, inject_failure=boundary)

    _assert_historical_state(
        store.database_path, record_id=editable_id, source_id=source_id, fingerprint=prior
    )
    assert _complete_vault_fingerprint(other.database_path) == rollback_before
    if boundary != "after_stage":
        failed = active.with_name("active-recovery") / f"failed-cutover-{os.getpid()}"
        _assert_historical_state(
            failed / "core.sqlite3", record_id=editable_id, source_id=source_id, fingerprint=prior
        )


@pytest.mark.parametrize("invalid", ["corrupt", "foreign_key", "source_blob"])
def test_historical_rollback_refuses_invalid_input_without_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    active = tmp_path / "active"
    _seed_vault(active)
    active_before = _complete_vault_fingerprint(active / "core.sqlite3")
    rollback = tmp_path / "rollback"
    store, linked_id, _source_id, _editable_id = _seed_schema19_vault(rollback, monkeypatch)
    if invalid == "corrupt":
        store.database_path.write_bytes(b"Fiction invalid SQLite input")
    else:
        with closing(sqlite3.connect(store.database_path)) as connection:
            if invalid == "foreign_key":
                connection.execute(
                    "UPDATE context_records SET source_id='fiction-missing-source' WHERE id=?",
                    (linked_id,),
                )
            else:
                connection.execute("UPDATE source_blobs SET content=x'00'")
            connection.commit()
    input_before = store.database_path.read_bytes()

    with pytest.raises(RecoveryError, match="Rollback vault failed integrity verification"):
        rollback_active_vault(rollback, data_dir=active)

    assert store.database_path.read_bytes() == input_before
    assert _complete_vault_fingerprint(active / "core.sqlite3") == active_before
    assert not (active / "core.sqlite3.atc-incoming").exists()


def test_historical_cutover_refuses_invalid_preserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = tmp_path / "active"
    store, _linked_id, _source_id, _editable_id = _seed_schema19_vault(active, monkeypatch)
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.execute("UPDATE source_blobs SET content=x'00'")
        connection.commit()
    before = _complete_vault_fingerprint(store.database_path)
    isolated = tmp_path / "isolated"
    _seed_vault(isolated)
    rollback = tmp_path / "rollback"

    with pytest.raises(RecoveryError, match=r"Rollback preserve.*failed integrity verification"):
        cutover_active_vault(isolated, data_dir=active, rollback_path=rollback)

    _assert_schema19_reader(store.database_path)
    assert _complete_vault_fingerprint(store.database_path) == before
    assert _complete_vault_fingerprint(rollback / "core.sqlite3") == before
    assert not (active / "core.sqlite3.atc-incoming").exists()


@pytest.mark.parametrize("wal_backed", [False, True])
def test_historical_doctor_verifies_only_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wal_backed: bool
) -> None:
    active = tmp_path / "active"
    store, _linked_id, _source_id, editable_id = _seed_schema19_vault(active, monkeypatch)
    # Derived state can be repaired on the verification copy, never on the input.
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.execute("DELETE FROM context_fts")
        connection.commit()
    _edit_historical_vault(store, editable_id, wal_backed=wal_backed)
    prior = _complete_vault_fingerprint(store.database_path)
    durable_paths = [store.database_path]
    if wal_backed:
        durable_paths.append(store.database_path.with_name("core.sqlite3-wal"))
    bytes_before = {path: path.read_bytes() for path in durable_paths}

    report = doctor(data_dir=active)

    assert report["integrity"]["ok"] is True
    assert report["integrity"]["verified_on_copy"] is True
    assert report["integrity"]["input_modified"] is False
    assert "rebuilt" not in report["integrity"]["fts"]
    assert report["integrity"]["fts"]["rebuilt_on_copy"] is True
    assert report["integrity"]["database"] == str(store.database_path)
    assert {path: path.read_bytes() for path in durable_paths} == bytes_before
    assert _complete_vault_fingerprint(store.database_path) == prior
    _assert_schema19_reader(store.database_path)


def test_doctor_does_not_create_missing_vault(tmp_path: Path) -> None:
    active = tmp_path / "missing"
    report = doctor(data_dir=active)
    assert report["database_present"] is False
    assert report["integrity"] is None
    assert not active.exists()


def test_historical_doctor_skips_locked_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = tmp_path / "active"
    store, _linked_id, _source_id, _editable_id = _seed_schema19_vault(active, monkeypatch)
    before = store.database_path.read_bytes()
    with FileLock(str(active / "core.lock"), timeout=0):
        report = doctor(data_dir=active)
    assert report["core_lock_held"] is True
    assert report["integrity"] is None
    assert store.database_path.read_bytes() == before


def test_historical_rollback_without_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _linked_id, source_id, editable_id = _seed_schema19_vault(
        tmp_path / "rollback", monkeypatch
    )
    _edit_historical_vault(store, editable_id)
    prior = _complete_vault_fingerprint(store.database_path)
    active = tmp_path / "missing-active"

    result = rollback_active_vault(store.database_path.parent, data_dir=active)

    assert result["status"] == "rollback_complete"
    assert result["displaced_failed_cutover"] == []
    _assert_historical_state(
        active / "core.sqlite3", record_id=editable_id, source_id=source_id, fingerprint=prior
    )


def test_cutover_without_active_keeps_forward_verifier(tmp_path: Path) -> None:
    isolated = tmp_path / "isolated"
    record_id = _seed_vault(isolated)
    active = tmp_path / "missing-active"
    rollback = tmp_path / "rollback"

    result = cutover_active_vault(isolated, data_dir=active, rollback_path=rollback)

    assert result["status"] == "cutover_complete"
    assert result["preserved_from_active"] == []
    assert result["integrity"]["fts"]["rebuilt"] is True
    assert not (rollback / "core.sqlite3").exists()
    assert CoreStore(active / "core.sqlite3").get_record(record_id).id == record_id


def _pathological_json(kind: str) -> bytes:
    if kind == "huge_integer":
        return b'{"value":' + b"9" * 5_000 + b"}"
    if kind == "deep_nesting":
        return b'{"value":' + b"[" * 30_000 + b"0" + b"]" * 30_000 + b"}"
    raise AssertionError(kind)


def _logical_vault_fingerprint(database: Path) -> str:
    """Content-derived fingerprint of vault identity + durable rows (no raw text)."""

    connection = sqlite3.connect(str(database), timeout=30)
    try:
        connection.row_factory = sqlite3.Row
        vault = connection.execute(
            "SELECT id,name,schema_version FROM vaults ORDER BY id LIMIT 1"
        ).fetchone()
        records = connection.execute(
            "SELECT id,kind,content,approval_status,deleted_at FROM context_records ORDER BY id"
        ).fetchall()
        tombs = connection.execute(
            "SELECT stable_id,target_type FROM purge_tombstones ORDER BY stable_id"
        ).fetchall()
        payload = {
            "vault": dict(vault) if vault is not None else None,
            "records": [dict(row) for row in records],
            "tombs": [dict(row) for row in tombs],
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
    finally:
        connection.close()


def _assert_active_intact(
    active: Path,
    *,
    record_id: str,
    content: str,
    pre_fingerprint: str | None = None,
) -> None:
    active_db = active / "core.sqlite3"
    assert active_db.is_file(), "active/core.sqlite3 must exist"
    if pre_fingerprint is not None:
        assert _logical_vault_fingerprint(active_db) == pre_fingerprint
    integrity = verify_vault_integrity(active_db)
    assert integrity["ok"] is True
    assert integrity["label"] == "verified"
    store = CoreStore(active_db)
    assert store.get_record(record_id).content == content


def test_recovery_help_is_installed_and_versioned() -> None:
    text = recovery_help_text()
    assert "recovery/admin helper" in text
    assert "no Python" in text.casefold() or "Python" in text
    assert "--recovery-restore" in text
    assert "--recovery-purge" in text
    assert "PURGE" in text
    helper = recovery_console_helper_name()
    assert helper
    # Help must name the operator-reachable surface for the current OS.
    assert helper in text or "all-the-context" in text


def test_preflight_refuses_when_core_lock_held(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    _seed_vault(data_dir)
    lock = FileLock(str(data_dir / "core.lock"), timeout=0)
    lock.acquire()
    try:
        with pytest.raises(RecoveryError, match="running"):
            require_core_stopped(
                __import__("allthecontext.config", fromlist=["CoreConfig"]).CoreConfig.in_directory(
                    data_dir
                )
            )
    finally:
        lock.release()


def test_isolated_restore_cutover_preserves_purge_non_resurrection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Export before purge, purge live, isolated-restore pre-purge export, cutover, prove gone."""

    data_dir = tmp_path / "active"
    store = CoreStore(data_dir / "core.sqlite3")
    store.initialize_vault("Fiction non-resurrection vault")
    record = store.add_candidate(
        CandidateInput(
            kind="goal",
            content="Fiction purge target goal must not resurrect.",
            explicit_user_statement=True,
        )
    )
    assert record.record_id is not None
    source = store.add_source(
        b"fiction-source-body-for-purge-non-resurrection",
        source_service="fiction-provider",
        source_type="provider_archive",
        filename="fiction.txt",
    )
    source_id = source.id
    passphrase = "fiction-recovery-passphrase"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)

    export_path = tmp_path / "pre-purge.atcexp"
    export_active_vault(export_path, data_dir=data_dir, passphrase=passphrase)
    assert export_path.is_file()

    purge_target(
        "record",
        record.record_id,
        confirmation=f"PURGE RECORD {record.record_id}",
        data_dir=data_dir,
        compact=False,
    )
    purge_target(
        "source",
        source_id,
        confirmation=f"PURGE SOURCE {source_id}",
        data_dir=data_dir,
        compact=False,
    )
    live = CoreStore(data_dir / "core.sqlite3")
    with pytest.raises(NotFoundError):
        live.get_record(record.record_id)

    isolated = tmp_path / "isolated"
    restored = restore_isolated(
        export_path,
        data_dir=data_dir,
        destination=isolated,
        passphrase=passphrase,
        dry_run=False,
        cutover=True,
        rollback_path=tmp_path / "rollback",
    )
    assert restored["integrity"] == "verified"
    assert restored["purge_carry_forward"]["carried_purge_tombstones"] >= 2
    assert restored["cutover"] is True
    assert restored["cutover_result"]["status"] == "cutover_complete"
    assert restored["cutover_result"]["integrity"]["ok"] is True

    after = CoreStore(data_dir / "core.sqlite3")
    with pytest.raises(NotFoundError):
        after.get_record(record.record_id)
    with pytest.raises(NotFoundError):
        after.get_source(source_id)
    # Source body must not reappear via status/source list either.
    listed, _total = after.list_sources()
    assert all(item["id"] != source_id for item in listed)


def test_default_recovery_paths_are_outside_active_and_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operators may omit --recovery-destination and --recovery-rollback-path."""

    passphrase = "fiction-default-path-passphrase"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)
    active = tmp_path / "active"
    content = "Default-path fiction vault content."
    record_id = _seed_vault(active, content=content)
    export_path = tmp_path / "backup.atcexp"
    export_active_vault(export_path, data_dir=active, passphrase=passphrase)

    paths = RecoveryPaths.for_data_dir(active)
    assert not paths.recovery_root.is_relative_to(paths.config.data_dir)
    assert paths.recovery_root.parent == paths.config.data_dir.parent
    assert paths.recovery_root.name == f"{paths.config.data_dir.name}-recovery"

    restored = restore_isolated(
        export_path,
        data_dir=active,
        passphrase=passphrase,
        dry_run=False,
        cutover=True,
        # deliberately omit destination and rollback_path
    )
    assert restored["cutover"] is True
    assert restored["cutover_result"]["status"] == "cutover_complete"
    isolated = Path(str(restored["isolated_destination"]))
    rollback = Path(str(restored["cutover_result"]["rollback_directory"]))
    assert isolated.is_relative_to(paths.recovery_root)
    assert rollback.is_relative_to(paths.recovery_root)
    assert not isolated.is_relative_to(paths.config.data_dir)
    assert not rollback.is_relative_to(paths.config.data_dir)
    assert (active / "core.sqlite3").is_file()
    assert verify_vault_integrity(active / "core.sqlite3")["ok"] is True
    assert CoreStore(active / "core.sqlite3").get_record(record_id).content == content


@pytest.mark.parametrize("boundary", ["after_stage", "after_preserve", "after_replace"])
def test_cutover_soft_failures_preserve_active_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    passphrase = "fiction-cutover-boundary-pass"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)
    active = tmp_path / "active"
    content = f"Active fiction vault content for cutover {boundary}."
    record_id = _seed_vault(active, content=content)
    pre_fingerprint = _logical_vault_fingerprint(active / "core.sqlite3")
    export_path = tmp_path / "backup.atcexp"
    export_active_vault(export_path, data_dir=active, passphrase=passphrase)
    isolated = tmp_path / "isolated"
    restore_isolated(
        export_path,
        data_dir=active,
        destination=isolated,
        passphrase=passphrase,
        dry_run=False,
        cutover=False,
    )
    # Mutate isolated so a successful cutover would change active content identity.
    other = CoreStore(isolated / "core.sqlite3")
    other.add_candidate(
        CandidateInput(
            kind="goal",
            content=f"Isolated-only fiction goal for {boundary}.",
            explicit_user_statement=True,
        )
    )

    with pytest.raises(RecoveryError, match="prior active vault was restored"):
        cutover_active_vault(
            isolated,
            data_dir=active,
            rollback_path=tmp_path / f"rollback-{boundary}",
            inject_failure=boundary,
        )
    _assert_active_intact(
        active,
        record_id=record_id,
        content=content,
        pre_fingerprint=pre_fingerprint,
    )


@pytest.mark.parametrize("boundary", ["after_stage", "after_preserve", "after_replace"])
def test_rollback_soft_failures_preserve_active_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    passphrase = "fiction-rollback-boundary-pass"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)
    active = tmp_path / "active"
    content = f"Active fiction vault content for rollback {boundary}."
    record_id = _seed_vault(active, content=content)
    export_path = tmp_path / "backup.atcexp"
    export_active_vault(export_path, data_dir=active, passphrase=passphrase)
    isolated = tmp_path / "isolated"
    restore_isolated(
        export_path,
        data_dir=active,
        destination=isolated,
        passphrase=passphrase,
        dry_run=False,
        cutover=False,
    )
    rollback_ok = tmp_path / "rollback-ok"
    cutover_active_vault(isolated, data_dir=active, rollback_path=rollback_ok)
    current_content = CoreStore(active / "core.sqlite3").get_record(record_id).content
    pre_fingerprint = _logical_vault_fingerprint(active / "core.sqlite3")

    with pytest.raises(RecoveryError, match="prior active vault was restored"):
        rollback_active_vault(
            rollback_ok,
            data_dir=active,
            inject_failure=boundary,
        )
    _assert_active_intact(
        active,
        record_id=record_id,
        content=current_content,
        pre_fingerprint=pre_fingerprint,
    )


@pytest.mark.parametrize(
    ("operation", "boundary"),
    [
        ("cutover", "after_stage"),
        ("cutover", "after_preserve"),
        ("cutover", "after_replace"),
        ("rollback", "after_stage"),
        ("rollback", "after_preserve"),
        ("rollback", "after_replace"),
    ],
)
def test_subprocess_crash_keeps_complete_active_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, boundary: str
) -> None:
    """Hard process exit must leave a complete verified old or new vault, never missing."""

    passphrase = "fiction-crash-boundary-pass"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)
    active = tmp_path / "active"
    content = f"Crash-boundary fiction vault {operation} {boundary}."
    record_id = _seed_vault(active, content=content)
    pre_fingerprint = _logical_vault_fingerprint(active / "core.sqlite3")
    export_path = tmp_path / "backup.atcexp"
    export_active_vault(export_path, data_dir=active, passphrase=passphrase)
    isolated = tmp_path / "isolated"
    restore_isolated(
        export_path,
        data_dir=active,
        destination=isolated,
        passphrase=passphrase,
        dry_run=False,
        cutover=False,
    )
    rollback_path = tmp_path / "rollback-crash"
    if operation == "rollback":
        cutover_active_vault(isolated, data_dir=active, rollback_path=rollback_path)
        pre_fingerprint = _logical_vault_fingerprint(active / "core.sqlite3")
        expected_content = CoreStore(active / "core.sqlite3").get_record(record_id).content
    else:
        expected_content = content

    script = f"""
from pathlib import Path
from allthecontext.recovery_admin import cutover_active_vault, rollback_active_vault
if {operation!r} == "cutover":
    cutover_active_vault(
        Path({str(isolated)!r}),
        data_dir=Path({str(active)!r}),
        rollback_path=Path({str(rollback_path)!r}),
        inject_failure="crash_{boundary}",
    )
else:
    rollback_active_vault(
        Path({str(rollback_path)!r}),
        data_dir=Path({str(active)!r}),
        inject_failure="crash_{boundary}",
    )
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 87, completed.stderr
    active_db = active / "core.sqlite3"
    assert active_db.is_file(), "process crash must not leave active missing"
    if boundary in {"after_stage", "after_preserve"}:
        # Replace never happened: logical pre-operation content remains.
        assert _logical_vault_fingerprint(active_db) == pre_fingerprint
    integrity = verify_vault_integrity(active_db)
    assert integrity["ok"] is True
    store = CoreStore(active_db)
    if boundary in {"after_stage", "after_preserve"}:
        assert store.get_record(record_id).content == expected_content
    else:
        # after_replace crash: complete candidate vault, never missing/partial.
        recovered = store.get_record(record_id)
        assert recovered is not None
        assert recovered.content


def test_cutover_and_rollback_success_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    passphrase = "fiction-cutover-passphrase"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)

    active = tmp_path / "active"
    record_id = _seed_vault(active, content="Active fiction vault content A.")
    export_path = tmp_path / "backup.atcexp"
    export_active_vault(export_path, data_dir=active, passphrase=passphrase)

    isolated = tmp_path / "isolated"
    restore_isolated(
        export_path,
        data_dir=active,
        destination=isolated,
        passphrase=passphrase,
        dry_run=False,
        cutover=False,
    )
    integrity = verify_vault_integrity(isolated / "core.sqlite3")
    assert integrity["ok"] is True
    assert integrity["label"] == "verified"

    cutover_active_vault(
        isolated,
        data_dir=active,
        rollback_path=tmp_path / "rollback-ok",
    )
    assert verify_vault_integrity(active / "core.sqlite3")["ok"] is True

    rollback_active_vault(tmp_path / "rollback-ok", data_dir=active)
    assert verify_vault_integrity(active / "core.sqlite3")["ok"] is True
    assert CoreStore(active / "core.sqlite3").get_record(record_id).content == (
        "Active fiction vault content A."
    )

    with pytest.raises(RecoveryError, match=r"not empty|overlap"):
        cutover_active_vault(isolated, data_dir=active, rollback_path=tmp_path / "rollback-ok")


def test_restore_from_different_vault_with_purge_tombstones_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    passphrase = "fiction-cross-vault-passphrase"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)

    active = tmp_path / "active"
    store = CoreStore(active / "core.sqlite3")
    store.initialize_vault("Active fiction vault")
    record = store.add_candidate(
        CandidateInput(
            kind="goal",
            content="Active fiction purge target.",
            explicit_user_statement=True,
        )
    )
    assert record.record_id is not None
    active_vault_id = store.vault_id()
    purge_target(
        "record",
        record.record_id,
        confirmation=f"PURGE RECORD {record.record_id}",
        data_dir=active,
        compact=False,
    )
    tombs = (
        sqlite3.connect(active / "core.sqlite3")
        .execute("SELECT COUNT(*) FROM purge_tombstones")
        .fetchone()
    )
    assert tombs is not None and int(tombs[0]) >= 1

    other = tmp_path / "other"
    other_store = CoreStore(other / "core.sqlite3")
    other_store.initialize_vault("Other fiction vault")
    other_store.add_candidate(
        CandidateInput(
            kind="goal",
            content="Other vault fiction goal that must not blend.",
            explicit_user_statement=True,
        )
    )
    other_vault_id = other_store.vault_id()
    assert other_vault_id != active_vault_id
    export_path = tmp_path / "other.atcexp"
    export_active_vault(export_path, data_dir=other, passphrase=passphrase)

    with pytest.raises(RecoveryError, match="different vault"):
        restore_isolated(
            export_path,
            data_dir=active,
            destination=tmp_path / "isolated-cross",
            passphrase=passphrase,
            dry_run=False,
            cutover=False,
        )
    # Active identity and non-resurrection boundary remain intact.
    live = CoreStore(active / "core.sqlite3")
    assert live.vault_id() == active_vault_id
    with pytest.raises(NotFoundError):
        live.get_record(record.record_id)
    remaining = (
        sqlite3.connect(active / "core.sqlite3")
        .execute("SELECT COUNT(*) FROM purge_tombstones")
        .fetchone()
    )
    assert remaining is not None and int(remaining[0]) >= 1


def test_export_restore_cutover_rollback_and_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "active"
    record_id = _seed_vault(data_dir)
    passphrase = "fiction-recovery-passphrase"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)

    export_path = tmp_path / "backup.atcexp"
    exported = export_active_vault(export_path, data_dir=data_dir, passphrase=passphrase)
    assert export_path.is_file()
    assert exported["action"] == "export"

    dry = restore_isolated(
        export_path,
        data_dir=data_dir,
        passphrase=passphrase,
        dry_run=True,
    )
    assert dry["valid"] is True

    cutover_dir = tmp_path / "cutover-active"
    _seed_vault(cutover_dir)
    export2 = tmp_path / "backup2.atcexp"
    export_active_vault(export2, data_dir=cutover_dir, passphrase=passphrase)
    isolated2 = tmp_path / "isolated2"
    restore_isolated(
        export2,
        data_dir=cutover_dir,
        destination=isolated2,
        passphrase=passphrase,
        dry_run=False,
        cutover=True,
        rollback_path=tmp_path / "rollback",
    )
    assert (cutover_dir / "core.sqlite3").is_file()
    assert (tmp_path / "rollback" / "core.sqlite3").is_file()
    assert verify_vault_integrity(cutover_dir / "core.sqlite3")["ok"] is True

    rollback_active_vault(tmp_path / "rollback", data_dir=cutover_dir)
    assert (cutover_dir / "core.sqlite3").is_file()

    report = doctor(data_dir=cutover_dir)
    assert report["python_checkout_required"] is False
    assert report["recovery_surface"] == "packaged-console-helper"
    assert report["core_lock_held"] is False
    assert report["integrity"] is not None
    assert report["integrity"]["ok"] is True

    # Keep purge path covered without conflating it with cutover resurrection.
    purged = purge_target(
        "record",
        record_id,
        confirmation=f"PURGE RECORD {record_id}",
        data_dir=data_dir,
        compact=False,
    )
    assert purged["action"] == "purge"


def test_desktop_recovery_help_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = desktop_main(["--recovery-help"])
    captured = capsys.readouterr()
    assert code == 0
    assert "--recovery-restore" in captured.out
    assert "All The Context recovery/admin helper" in captured.out


def test_desktop_recovery_doctor_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "vault"
    _seed_vault(data_dir)
    code = desktop_main(["--recovery-doctor", "--recovery-data-dir", str(data_dir)])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload["database_present"] is True
    assert payload["python_checkout_required"] is False


def test_desktop_recovery_doctor_reports_only_sanitized_startup_diagnostic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "vault"
    _seed_vault(data_dir)
    updates = data_dir / "updates"
    updates.mkdir()
    (updates / "startup-recovery.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "blocked",
                "code": "journal_invalid",
                "phase": "restart_required",
                "updated_at": "2026-09-01T12:00:00+00:00",
                "application_path": "C:/Users/private/never-report-this",
                "token": "never-report-this-secret",
            }
        ),
        encoding="utf-8",
    )

    assert desktop_main(["--recovery-doctor", "--recovery-data-dir", str(data_dir)]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["startup_recovery"] == {
        "status": "blocked",
        "code": "journal_invalid",
        "phase": "restart_required",
    }
    assert payload["data_dir"] == str(data_dir)
    assert "never-report-this" not in captured.out


def test_desktop_recovery_doctor_rejects_unallowlisted_startup_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "vault"
    updates = data_dir / "updates"
    updates.mkdir(parents=True)
    (updates / "startup-recovery.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "blocked",
                "code": "attacker_controlled_code",
                "phase": "error",
            }
        ),
        encoding="utf-8",
    )

    assert desktop_main(["--recovery-doctor", "--recovery-data-dir", str(data_dir)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["startup_recovery"] == {
        "status": "unreadable",
        "code": "diagnostic_invalid",
    }


@pytest.mark.parametrize(
    "marker_kind", ["malformed", "invalid_utf8", "huge_integer", "oversized", "non_regular"]
)
def test_recovery_doctor_contains_untrusted_startup_marker(
    tmp_path: Path, marker_kind: str
) -> None:
    data_dir = tmp_path / "vault"
    updates = data_dir / "updates"
    updates.mkdir(parents=True)
    marker = updates / "startup-recovery.json"
    if marker_kind == "malformed":
        marker.write_bytes(b"{ malformed")
    elif marker_kind == "invalid_utf8":
        marker.write_bytes(b"\xff")
    elif marker_kind == "huge_integer":
        marker.write_bytes(_pathological_json("huge_integer"))
    elif marker_kind == "oversized":
        marker.write_bytes(b"x" * (helper_module.MAX_STARTUP_RECOVERY_DIAGNOSTIC_BYTES + 1))
    else:
        marker.mkdir()

    report = doctor(data_dir=data_dir)

    assert report["startup_recovery"] == {
        "status": "unreadable",
        "code": "diagnostic_unreadable",
    }


@pytest.mark.parametrize("kind", ["huge_integer", "deep_nesting"])
def test_packaged_core_startup_contains_real_pathological_state_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    data_dir = tmp_path / "vault"
    _seed_vault(data_dir)
    updates = data_dir / "updates"
    updates.mkdir()
    state_path = updates / "state.json"
    raw = _pathological_json(kind)
    state_path.write_bytes(raw)
    database = data_dir / "core.sqlite3"
    monkeypatch.setenv("ATC_CORE_DATA_DIR", str(data_dir))
    monkeypatch.setattr(helper_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(helper_module.sys, "frozen", True, raising=False)

    assert desktop_main(["--core"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert state_path.read_bytes() == raw
    connection = sqlite3.connect(database)
    try:
        assert connection.execute("SELECT COUNT(*) FROM context_records").fetchone() == (1,)
    finally:
        connection.close()
    diagnostic = json.loads(
        (updates / helper_module.STARTUP_RECOVERY_DIAGNOSTIC_NAME).read_text(encoding="utf-8")
    )
    assert diagnostic["status"] == "blocked"
    assert diagnostic["code"] == "metadata_unreadable"
    assert "value" not in json.dumps(diagnostic)


def test_packaged_core_startup_contains_diagnostic_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "vault"
    updates = data_dir / "updates"
    updates.mkdir(parents=True)
    (updates / "state.json").write_bytes(b"{ malformed")
    (updates / "startup-recovery.json").mkdir()
    monkeypatch.setenv("ATC_CORE_DATA_DIR", str(data_dir))
    monkeypatch.setattr(helper_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(helper_module.sys, "frozen", True, raising=False)

    assert desktop_main(["--core"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_desktop_recovery_export_restore_purge_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "vault"
    record_id = _seed_vault(data_dir)
    passphrase = "fiction-packaged-mode-pass"
    monkeypatch.setenv("ATC_EXPORT_PASSPHRASE", passphrase)
    export_path = tmp_path / "packaged.atcexp"

    assert (
        desktop_main(
            [
                "--recovery-export",
                str(export_path),
                "--recovery-data-dir",
                str(data_dir),
            ]
        )
        == 0
    )
    assert export_path.is_file()
    capsys.readouterr()

    isolated = tmp_path / "iso"
    assert (
        desktop_main(
            [
                "--recovery-restore",
                str(export_path),
                "--recovery-data-dir",
                str(data_dir),
                "--recovery-destination",
                str(isolated),
            ]
        )
        == 0
    )
    assert (isolated / "core.sqlite3").is_file()
    payload = json.loads(capsys.readouterr().out)
    assert payload["integrity"] == "verified"
    assert payload["integrity_report"]["ok"] is True

    assert (
        desktop_main(
            [
                "--recovery-purge",
                "record",
                record_id,
                "--recovery-confirmation",
                f"PURGE RECORD {record_id}",
                "--recovery-data-dir",
                str(data_dir),
                "--recovery-no-compact",
            ]
        )
        == 0
    )
    # wrong confirmation fails closed
    assert (
        desktop_main(
            [
                "--recovery-purge",
                "record",
                record_id,
                "--recovery-confirmation",
                "wrong",
                "--recovery-data-dir",
                str(data_dir),
            ]
        )
        == 2
    )
