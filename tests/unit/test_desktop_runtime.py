from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

import allthecontext
import allthecontext.desktop as desktop
import pytest
from allthecontext.build_identity import make_build_identity
from allthecontext.config import CoreConfig
from allthecontext.credentials import DevelopmentFileCredentialStore
from allthecontext.desktop import (
    WINDOWS_INSTALL_REMOVAL_ATTEMPTS,
    WINDOWS_INSTALL_REMOVAL_INTERVAL_MILLISECONDS,
    WINDOWS_INSTALL_REMOVAL_LIFECYCLE_ENV,
    WINDOWS_INSTALL_REMOVAL_TIMEOUT_SECONDS,
    _apply_packaged_update,
    _copy_macos_bundle_atomically,
    _packaged_update_failure_code,
    _run_silent_internal_mode,
    _schedule_windows_install_removal,
    _stop_installed_core_for_upgrade,
    _uninstall,
    main,
    prepare_installed_runtime,
)
from allthecontext.desktop_runtime import RuntimeCommand
from allthecontext.desktop_setup import (
    CLAUDE_CLIENT_NAME,
    CODEX_CLIENT_NAME,
    CoreProbe,
    SetupCoreStartupError,
)
from allthecontext.edge_connection import decommission_edge_connection
from allthecontext.instance_identity import ensure_instance_secret
from allthecontext.models import ClientCreate
from allthecontext.release_manifest import ManifestError
from allthecontext.storage import CoreStore
from allthecontext.windows_bootstrap_install import BootstrapInstallError

# Give launch/start its own bounded observation phase, capped by the former
# combined success window. After entry, keep the existing execution observation
# budgets (35 seconds for success, five for the one-attempt locked target).
# This separates phases; it does not establish the old hosted timeout's cause.
WINDOWS_UNINSTALL_START_OBSERVATION_SECONDS = WINDOWS_INSTALL_REMOVAL_TIMEOUT_SECONDS + 5.0


def _retain_windows_uninstall_assertion_evidence(lifecycle_path: Path) -> None:
    """Leave one empty, narrowly scoped marker when a native assertion fails."""
    try:
        lifecycle_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(
            f"could not retain Windows uninstall assertion evidence at {lifecycle_path}: {error}",
            file=sys.stderr,
        )
        return
    marker_path = lifecycle_path.with_name(f"{lifecycle_path.name}.assertion-failed")
    try:
        descriptor = os.open(marker_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    except OSError as error:
        print(
            f"could not retain Windows uninstall assertion evidence at {marker_path}: {error}",
            file=sys.stderr,
        )
        return
    try:
        os.close(descriptor)
    except OSError as error:
        print(
            f"could not finalize Windows uninstall assertion evidence at {marker_path}: {error}",
            file=sys.stderr,
        )


def _wait_for_windows_uninstall_terminal(
    diagnostics_path: Path,
    lifecycle_path: Path,
    *,
    launched_at: float,
    start_timeout: float,
    execution_timeout: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Bound start observation, then require joint terminal evidence in time.

    These are observer budgets, not measurements of the helper's actual start
    time. Its content-free receipt durations provide complementary phase data.
    """

    entry_path = lifecycle_path.with_name(f"{lifecycle_path.name}.entry")
    terminal_path = lifecycle_path.with_name(f"{lifecycle_path.name}.terminal")
    observation_started_at = clock()
    entry_observed_at: float | None = None

    def record(outcome: str, observed_at: float) -> None:
        try:
            observation = {
                "schema_version": 1,
                "outcome": outcome,
                "elapsed_seconds": round(observed_at - launched_at, 6),
                "observation_started_seconds": round(observation_started_at - launched_at, 6),
                "entry_observed_seconds": (
                    None if entry_observed_at is None else round(entry_observed_at - launched_at, 6)
                ),
                "start_budget_seconds": start_timeout,
                "execution_budget_seconds": execution_timeout,
                "entry_present": entry_path.exists(),
                "terminal_present": terminal_path.exists(),
                "receipt_present": diagnostics_path.exists(),
            }
            lifecycle_path.with_name(f"{lifecycle_path.name}.observation.json").write_text(
                json.dumps(observation, sort_keys=True) + "\n", encoding="utf-8"
            )
        except OSError:
            print("could not retain Windows uninstall phase observation", file=sys.stderr)

    while True:
        now = clock()
        # Check the deadline before accepting files. A delayed poll which sees
        # eventual success must still fail its original observation budget.
        deadline = (
            launched_at + start_timeout
            if entry_observed_at is None
            else entry_observed_at + execution_timeout
        )
        remaining = deadline - now
        if remaining <= 0:
            phase = "start" if entry_observed_at is None else "terminal"
            record(f"{phase}_timeout", now)
            raise AssertionError(
                f"bounded {phase} completion criterion was not met: "
                "expected helper entry, then terminal marker and receipt"
            )
        if entry_observed_at is None:
            if not entry_path.exists():
                sleep(min(0.1, remaining))
                continue
            now = clock()
            if now >= deadline:
                continue
            entry_observed_at = now
            deadline = entry_observed_at + execution_timeout
        if terminal_path.exists() and diagnostics_path.exists():
            now = clock()
            if now >= deadline:
                continue
            record("terminal_observed", now)
            return
        remaining = deadline - clock()
        if remaining <= 0:
            continue
        sleep(min(0.1, remaining))


@pytest.mark.parametrize("entry_delay", [0.0, 0.4])
def test_windows_uninstall_terminal_observation_waits_for_delayed_completion(
    tmp_path: Path, entry_delay: float
) -> None:
    diagnostics_path = tmp_path / "terminal.json"
    lifecycle_path = tmp_path / "helper-lifecycle"
    elapsed = 0.0

    def clock() -> float:
        return elapsed

    def delayed_sleep(interval: float) -> None:
        nonlocal elapsed
        elapsed += interval
        if elapsed >= entry_delay:
            lifecycle_path.with_name(f"{lifecycle_path.name}.entry").write_bytes(b"")
        if elapsed >= entry_delay + 0.1:
            diagnostics_path.write_text("{}\n", encoding="utf-8")
        if elapsed >= entry_delay + 0.2:
            lifecycle_path.with_name(f"{lifecycle_path.name}.terminal").write_bytes(b"")

    if entry_delay == 0:
        lifecycle_path.with_name(f"{lifecycle_path.name}.entry").write_bytes(b"")
    _wait_for_windows_uninstall_terminal(
        diagnostics_path,
        lifecycle_path,
        launched_at=0.0,
        start_timeout=0.5,
        execution_timeout=0.35,
        clock=clock,
        sleep=delayed_sleep,
    )

    assert elapsed >= entry_delay + 0.2
    observation = json.loads((tmp_path / "helper-lifecycle.observation.json").read_text())
    assert observation["outcome"] == "terminal_observed"
    assert observation["entry_observed_seconds"] == entry_delay
    assert set(observation) == {
        "schema_version",
        "outcome",
        "elapsed_seconds",
        "observation_started_seconds",
        "entry_observed_seconds",
        "start_budget_seconds",
        "execution_budget_seconds",
        "entry_present",
        "terminal_present",
        "receipt_present",
    }


@pytest.mark.parametrize("missing", ["receipt", "terminal"])
def test_windows_uninstall_terminal_observation_requires_both_publications(
    tmp_path: Path, missing: str
) -> None:
    diagnostics_path = tmp_path / "terminal.json"
    lifecycle_path = tmp_path / "helper-lifecycle"
    lifecycle_path.with_name(f"{lifecycle_path.name}.entry").write_bytes(b"")
    if missing == "terminal":
        diagnostics_path.write_text("{}\n", encoding="utf-8")
    else:
        lifecycle_path.with_name(f"{lifecycle_path.name}.terminal").write_bytes(b"")
    elapsed = 0.0

    def clock() -> float:
        return elapsed

    def bounded_sleep(interval: float) -> None:
        nonlocal elapsed
        elapsed += interval

    with pytest.raises(AssertionError, match="terminal completion criterion"):
        _wait_for_windows_uninstall_terminal(
            diagnostics_path,
            lifecycle_path,
            launched_at=0.0,
            start_timeout=0.5,
            execution_timeout=0.25,
            clock=clock,
            sleep=bounded_sleep,
        )

    observation = json.loads((tmp_path / "helper-lifecycle.observation.json").read_text())
    assert observation["outcome"] == "terminal_timeout"
    assert observation[f"{missing}_present"] is False


@pytest.mark.parametrize("phase", ["start", "terminal"])
@pytest.mark.parametrize("eventually_published", [False, True])
def test_windows_uninstall_observation_rejects_late_or_missing_phase(
    tmp_path: Path, phase: str, eventually_published: bool
) -> None:
    diagnostics_path = tmp_path / "terminal.json"
    lifecycle_path = tmp_path / "helper-lifecycle"
    elapsed = 0.0
    if phase == "terminal":
        lifecycle_path.with_name(f"{lifecycle_path.name}.entry").write_bytes(b"")

    def late_sleep(_interval: float) -> None:
        nonlocal elapsed
        elapsed = 0.3
        if eventually_published:
            # The poll resumes after the deadline with all evidence present.
            # This models the old hosted artifact's eventual success, not an
            # observation within the promised window.
            lifecycle_path.with_name(f"{lifecycle_path.name}.entry").write_bytes(b"")
            lifecycle_path.with_name(f"{lifecycle_path.name}.terminal").write_bytes(b"")
            diagnostics_path.write_text("{}\n", encoding="utf-8")

    with pytest.raises(AssertionError, match=f"bounded {phase} completion"):
        _wait_for_windows_uninstall_terminal(
            diagnostics_path,
            lifecycle_path,
            launched_at=0.0,
            start_timeout=0.25,
            execution_timeout=0.25,
            clock=lambda: elapsed,
            sleep=late_sleep,
        )
    observation = json.loads((tmp_path / "helper-lifecycle.observation.json").read_text())
    assert observation["outcome"] == f"{phase}_timeout"
    assert observation["elapsed_seconds"] == 0.3
    assert observation["terminal_present"] is eventually_published


def test_windows_uninstall_observation_rejects_publication_seen_after_slow_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    diagnostics_path = tmp_path / "terminal.json"
    lifecycle_path = tmp_path / "helper-lifecycle"
    diagnostics_path.write_text("{}\n", encoding="utf-8")
    for phase in ("entry", "terminal"):
        lifecycle_path.with_name(f"{lifecycle_path.name}.{phase}").write_bytes(b"")
    elapsed = 0.0
    real_exists = Path.exists

    def delayed_exists(path: Path) -> bool:
        nonlocal elapsed
        if path == diagnostics_path:
            elapsed = 0.3
        return real_exists(path)

    monkeypatch.setattr(Path, "exists", delayed_exists)
    with pytest.raises(AssertionError, match="bounded terminal completion"):
        _wait_for_windows_uninstall_terminal(
            diagnostics_path,
            lifecycle_path,
            launched_at=0.0,
            start_timeout=0.25,
            execution_timeout=0.25,
            clock=lambda: elapsed,
            sleep=lambda _interval: pytest.fail("must reject late evidence without sleeping"),
        )


def _assert_windows_uninstall_phase_timing(receipt: dict[str, object]) -> None:
    timing = receipt["timing_ms"]
    assert isinstance(timing, dict)
    assert set(timing) == {"caller_wait", "removal", "helper_before_receipt"}
    assert all(type(value) is int and value >= 0 for value in timing.values())
    assert timing["helper_before_receipt"] >= timing["caller_wait"]
    assert timing["helper_before_receipt"] >= timing["removal"]


def test_bundled_dashboard_contains_direct_core_mobile_boundary() -> None:
    package_root = Path(allthecontext.__file__).resolve().parent
    web_root = package_root / "web"
    javascript = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted((web_root / "assets").glob("*.js"))
    )

    assert "Phone and tablet" in javascript
    assert "Core must be online and securely reachable" in javascript
    assert "Use your context everywhere" not in javascript
    assert "Set up Edge" not in javascript
    assert "Always available via Edge" not in javascript
    assert "/admin/edge" not in javascript
    assert "Download encrypted backup" in javascript
    assert "/admin/export" in javascript
    assert "Restore remains a deliberate CLI operation" in javascript
    assert "Cloud setup unavailable" not in javascript
    assert "custom MCP apps are currently web-only" not in javascript


def test_windows_frozen_app_self_installs_with_mcp_helper(tmp_path: Path, monkeypatch) -> None:
    source_app = tmp_path / "download" / "AllTheContextSetup.exe"
    source_helper = tmp_path / "bundle" / "AllTheContextMCP.exe"
    source_recovery = tmp_path / "bundle" / "AllTheContextRecovery.exe"
    source_updater = tmp_path / "bundle" / "AllTheContextUpdater.exe"
    source_app.parent.mkdir()
    source_helper.parent.mkdir()
    source_app.write_bytes(b"desktop")
    source_helper.write_bytes(b"mcp")
    source_recovery.write_bytes(b"recovery")
    source_updater.write_bytes(b"updater")
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    (install_dir / "AllTheContext.exe").write_bytes(b"older desktop")
    monkeypatch.setenv("ATC_INSTALL_DIR", str(install_dir))
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    launched: list[tuple[str, ...]] = []
    launch_environments: list[dict[str, str]] = []
    stopped: list[bool] = []
    registered: list[Path] = []
    subphases: list[str] = []

    class Process:
        pass

    def fake_popen(command: tuple[str, ...], **kwargs: object) -> Process:
        launched.append(command)
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        launch_environments.append(environment)
        return Process()

    monkeypatch.setattr("allthecontext.desktop.subprocess.Popen", fake_popen)
    monkeypatch.setattr(
        "allthecontext.desktop._stop_installed_core_for_upgrade",
        lambda: stopped.append(True),
    )
    monkeypatch.setattr(
        "allthecontext.desktop.install_application_entrypoints",
        lambda target: registered.append(target),
    )

    installed, relaunched = prepare_installed_runtime(
        RuntimeCommand(
            source_app,
            mcp_executable=source_helper,
            update_executable=source_updater,
            recovery_executable=source_recovery,
        ),
        relaunch_args=(),
        progress=subphases.append,
    )

    assert relaunched is True
    assert installed.executable == install_dir / "AllTheContext.exe"
    assert installed.executable.read_bytes() == b"desktop"
    assert installed.mcp_executable == install_dir / "AllTheContextMCP.exe"
    assert installed.mcp_executable.read_bytes() == b"mcp"
    assert installed.recovery_executable == install_dir / "AllTheContextRecovery.exe"
    assert installed.recovery_executable.read_bytes() == b"recovery"
    assert installed.update_executable == install_dir / "AllTheContextUpdater.exe"
    assert installed.update_executable.read_bytes() == b"updater"
    assert launched == [(str(installed.executable),)]
    assert launch_environments[0]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert stopped == [True]
    assert registered == [installed.executable]
    assert subphases == [
        "packaged_component_source_validation",
        "bootstrap_install_recovery",
        "core_probe",
        "entrypoint_refresh_probe",
        "entrypoint_registration",
        "installed_runtime_assembly",
    ]


def test_windows_reopen_reuses_complete_installed_components_without_touching_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    component_paths = {
        "main": install_dir / "AllTheContext.exe",
        "mcp": install_dir / "AllTheContextMCP.exe",
        "recovery": install_dir / "AllTheContextRecovery.exe",
        "updater": install_dir / "AllTheContextUpdater.exe",
    }
    for role, path in component_paths.items():
        path.write_bytes(role.encode("ascii"))

    monkeypatch.setenv("ATC_INSTALL_DIR", str(install_dir))
    monkeypatch.setattr(desktop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(desktop.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        desktop,
        "probe_core",
        lambda _config: (_ for _ in ()).throw(AssertionError("reopen probed Core")),
    )
    monkeypatch.setattr(
        desktop,
        "install_application_entrypoints",
        lambda _target: (_ for _ in ()).throw(AssertionError("reopen rewrote registration")),
    )
    monkeypatch.setattr(desktop, "application_entrypoints_need_refresh", lambda: False)

    subphases: list[str] = []
    installed, relaunched = prepare_installed_runtime(
        RuntimeCommand(
            component_paths["main"],
            mcp_executable=component_paths["mcp"],
            update_executable=component_paths["updater"],
            recovery_executable=component_paths["recovery"],
        ),
        relaunch_args=None,
        progress=subphases.append,
    )

    assert relaunched is False
    assert installed.executable == component_paths["main"]
    assert installed.mcp_executable == component_paths["mcp"]
    assert installed.update_executable == component_paths["updater"]
    assert installed.recovery_executable == component_paths["recovery"]
    assert subphases == [
        "packaged_component_source_validation",
        "bootstrap_install_recovery",
        "entrypoint_refresh_probe",
        "installed_runtime_assembly",
    ]


def test_headless_setup_reports_core_failure_without_stale_prepare_subphase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = tmp_path / "setup-report.json"
    runtime = RuntimeCommand(tmp_path / "AllTheContextSetup.exe")
    path_canary = str(tmp_path / "private" / "vault.sqlite3")
    token_canary = "atc-core-start-canary-never-log"

    monkeypatch.setattr(desktop.RuntimeCommand, "current", lambda: runtime)

    def report_prepare_progress(
        _runtime: RuntimeCommand,
        *,
        relaunch_args: tuple[str, ...] | None,
        progress,
    ) -> tuple[RuntimeCommand, bool]:
        assert relaunch_args is None
        progress("installed_runtime_assembly")
        return runtime, False

    monkeypatch.setattr(desktop, "prepare_installed_runtime", report_prepare_progress)

    def fail_setup(*_args: object, **kwargs: object) -> object:
        progress = kwargs["progress"]
        assert callable(progress)
        progress("core", "Starting Core on this device")
        raise SetupCoreStartupError()

    monkeypatch.setattr(desktop, "perform_setup", fail_setup)
    monkeypatch.setattr(
        desktop,
        "_write_failure_diagnostics",
        lambda _error: (_ for _ in ()).throw(RuntimeError(f"{path_canary}; token={token_canary}")),
    )

    assert desktop.main(["--headless-setup", str(report_path), "--no-claude"]) == 1

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload == {
        "setup": "failed",
        "error_type": "RuntimeError",
        "error_code": "core_startup_failed",
        "setup_stage": "perform_setup",
        "setup_subphase": "core_startup",
        "diagnostics_written": False,
        "diagnostics_name": None,
    }
    captured = capsys.readouterr()
    serialized = json.dumps(payload)
    assert path_canary not in serialized
    assert token_canary not in serialized
    assert path_canary not in captured.err
    assert token_canary not in captured.err


def test_macos_bundle_copy_replaces_existing_copy_atomically(tmp_path: Path) -> None:
    source = tmp_path / "download" / "AllTheContext.app"
    source_app = source / "Contents" / "MacOS" / "AllTheContext"
    source_helper = source / "Contents" / "Frameworks" / "all-the-context-mcp"
    source_app.parent.mkdir(parents=True)
    source_helper.parent.mkdir(parents=True)
    source_app.write_bytes(b"new app")
    source_helper.write_bytes(b"new helper")
    target = tmp_path / "Applications" / "All The Context.app"
    target_app = target / "Contents" / "MacOS" / "AllTheContext"
    target_app.parent.mkdir(parents=True)
    target_app.write_bytes(b"old app")

    _copy_macos_bundle_atomically(source, target, trusted_base=tmp_path.resolve())

    assert target_app.read_bytes() == b"new app"
    assert (target / "Contents" / "Frameworks" / "all-the-context-mcp").read_bytes() == (
        b"new helper"
    )
    assert not list(target.parent.glob("*.atc-new"))
    assert not list(target.parent.glob("*.atc-old"))


def test_macos_bundle_copy_restores_prior_copy_when_cutover_fails(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "download" / "AllTheContext.app"
    source_app = source / "Contents" / "MacOS" / "AllTheContext"
    source_app.parent.mkdir(parents=True)
    source_app.write_bytes(b"new app")
    target = tmp_path / "Applications" / "All The Context.app"
    target_app = target / "Contents" / "MacOS" / "AllTheContext"
    target_app.parent.mkdir(parents=True)
    target_app.write_bytes(b"old app")
    original_replace = Path.replace

    def fail_staged_cutover(path: Path, destination: Path) -> Path:
        if path.name.endswith(".atc-new") and destination == target:
            raise OSError("injected bundle cutover failure")
        return original_replace(path, destination)

    monkeypatch.setattr(Path, "replace", fail_staged_cutover)

    with pytest.raises(OSError, match="injected bundle cutover failure"):
        _copy_macos_bundle_atomically(source, target, trusted_base=tmp_path.resolve())

    assert target_app.read_bytes() == b"old app"
    assert not list(target.parent.glob("*.atc-new"))
    assert not list(target.parent.glob("*.atc-old"))


def test_macos_bundle_copy_refuses_unvalidated_source(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "download" / "AllTheContext.app"
    source_app = source / "Contents" / "MacOS" / "AllTheContext"
    source_app.parent.mkdir(parents=True)
    source_app.write_bytes(b"desktop")
    target = tmp_path / "Applications" / "All The Context.app"
    monkeypatch.setattr(
        "allthecontext.desktop.validate_macos_bundle_links",
        lambda _bundle: (_ for _ in ()).throw(RuntimeError("unsafe app link")),
    )

    with pytest.raises(RuntimeError, match="unsafe app link"):
        _copy_macos_bundle_atomically(source, target, trusted_base=tmp_path.resolve())

    assert not target.exists()


@pytest.mark.parametrize("link_target_itself", [True, False])
def test_macos_bundle_copy_refuses_symlinked_install_path_without_touching_external_data(
    tmp_path: Path, link_target_itself: bool
) -> None:
    source = tmp_path / "download" / "AllTheContext.app"
    source_app = source / "Contents" / "MacOS" / "AllTheContext"
    source_app.parent.mkdir(parents=True)
    source_app.write_bytes(b"desktop")
    external = tmp_path / "external"
    external.mkdir()
    sentinel = external / "keep.txt"
    sentinel.write_text("do not touch", encoding="utf-8")
    applications = tmp_path / "Applications"
    target = applications / "All The Context.app"
    try:
        if link_target_itself:
            applications.mkdir()
            target.symlink_to(external, target_is_directory=True)
        else:
            applications.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("this test account cannot create a directory symlink")

    with pytest.raises(RuntimeError, match="symbolic link"):
        _copy_macos_bundle_atomically(source, target, trusted_base=tmp_path.resolve())

    assert sentinel.read_text(encoding="utf-8") == "do not touch"
    assert sorted(path.name for path in external.iterdir()) == ["keep.txt"]


def test_macos_bundle_copy_refuses_existing_non_directory_target(tmp_path: Path) -> None:
    source = tmp_path / "download" / "AllTheContext.app"
    source_app = source / "Contents" / "MacOS" / "AllTheContext"
    source_app.parent.mkdir(parents=True)
    source_app.write_bytes(b"desktop")
    target = tmp_path / "Applications" / "All The Context.app"
    target.parent.mkdir()
    target.write_text("unrelated user file", encoding="utf-8")

    with pytest.raises(RuntimeError, match="non-directory"):
        _copy_macos_bundle_atomically(source, target, trusted_base=tmp_path.resolve())

    assert target.read_text(encoding="utf-8") == "unrelated user file"


def test_macos_bundle_copy_trusts_resolved_base_without_rechecking_alias_ancestors(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "download" / "AllTheContext.app"
    source_app = source / "Contents" / "MacOS" / "AllTheContext"
    source_app.parent.mkdir(parents=True)
    source_app.write_bytes(b"desktop")
    trusted_base = tmp_path / "resolved-prefix" / "user-install-root"
    target = trusted_base / "All The Context.app"
    original_is_symlink = Path.is_symlink

    def simulated_var_alias(path: Path) -> bool:
        if path == trusted_base.parent:
            return True
        return original_is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", simulated_var_alias)

    _copy_macos_bundle_atomically(source, target, trusted_base=trusted_base)

    assert (target / "Contents" / "MacOS" / "AllTheContext").read_bytes() == b"desktop"


def test_macos_runtime_discovers_frameworks_helpers(tmp_path: Path) -> None:
    from allthecontext.desktop_runtime import _macos_bundle_helper

    app = tmp_path / "AllTheContext.app" / "Contents" / "MacOS" / "AllTheContext"
    recovery = (
        tmp_path / "AllTheContext.app" / "Contents" / "Frameworks" / "all-the-context-recovery"
    )
    mcp = tmp_path / "AllTheContext.app" / "Contents" / "Frameworks" / "all-the-context-mcp"
    app.parent.mkdir(parents=True)
    recovery.parent.mkdir(parents=True)
    app.write_bytes(b"app")
    recovery.write_bytes(b"recovery")
    mcp.write_bytes(b"mcp")

    assert _macos_bundle_helper(app, "all-the-context-recovery") == recovery
    assert _macos_bundle_helper(app, "all-the-context-mcp") == mcp
    assert _macos_bundle_helper(app, "missing-helper") is None


def test_macos_frozen_app_installs_per_user_and_relaunches(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "download" / "AllTheContext.app"
    source_app = source / "Contents" / "MacOS" / "AllTheContext"
    source_helper = source / "Contents" / "Frameworks" / "all-the-context-mcp"
    source_recovery = source / "Contents" / "Frameworks" / "all-the-context-recovery"
    source_app.parent.mkdir(parents=True)
    source_helper.parent.mkdir(parents=True)
    source_app.write_bytes(b"desktop")
    source_helper.write_bytes(b"mcp")
    source_recovery.write_bytes(b"recovery")
    install_root = tmp_path / "Applications"
    monkeypatch.setenv("ATC_INSTALL_DIR", str(install_root))
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Darwin")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    launched: list[tuple[tuple[str, ...], dict[str, object]]] = []

    class Process:
        pass

    def fake_popen(command: tuple[str, ...], **kwargs: object) -> Process:
        launched.append((command, kwargs))
        return Process()

    monkeypatch.setattr("allthecontext.desktop.subprocess.Popen", fake_popen)

    installed, relaunched = prepare_installed_runtime(
        RuntimeCommand(
            source_app,
            mcp_executable=source_helper,
            recovery_executable=source_recovery,
        ),
        relaunch_args=("--setup",),
    )

    expected_bundle = install_root / "All The Context.app"
    assert installed.executable == expected_bundle / "Contents" / "MacOS" / "AllTheContext"
    assert installed.executable.read_bytes() == b"desktop"
    assert installed.mcp_executable == (
        expected_bundle / "Contents" / "Frameworks" / "all-the-context-mcp"
    )
    assert installed.mcp_executable.read_bytes() == b"mcp"
    assert installed.recovery_executable == (
        expected_bundle / "Contents" / "Frameworks" / "all-the-context-recovery"
    )
    assert installed.recovery_executable.read_bytes() == b"recovery"
    assert relaunched is True
    assert launched[0][0] == (str(installed.executable), "--setup")
    assert launched[0][1]["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"  # type: ignore[index]


def test_current_installed_runtime_does_not_reinstall_or_relaunch(
    tmp_path: Path, monkeypatch
) -> None:
    install_dir = tmp_path / "installed"
    app = install_dir / "AllTheContext.exe"
    helper = install_dir / "AllTheContextMCP.exe"
    recovery = install_dir / "AllTheContextRecovery.exe"
    updater = install_dir / "AllTheContextUpdater.exe"
    install_dir.mkdir()
    app.write_bytes(b"desktop")
    helper.write_bytes(b"mcp")
    recovery.write_bytes(b"recovery")
    updater.write_bytes(b"updater")
    monkeypatch.setenv("ATC_INSTALL_DIR", str(install_dir))
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    stopped: list[bool] = []
    registered: list[Path] = []
    launched: list[object] = []
    monkeypatch.setattr(
        "allthecontext.desktop._stop_installed_core_for_upgrade", lambda: stopped.append(True)
    )
    monkeypatch.setattr(
        "allthecontext.desktop.install_application_entrypoints",
        lambda target: registered.append(target),
    )
    monkeypatch.setattr(
        "allthecontext.desktop.subprocess.Popen",
        lambda *_args, **_kwargs: launched.append(object()),
    )

    installed, relaunched = prepare_installed_runtime(
        RuntimeCommand(
            app,
            mcp_executable=helper,
            update_executable=updater,
            recovery_executable=recovery,
        ),
        relaunch_args=("--setup",),
    )

    assert installed == RuntimeCommand(
        app,
        mcp_executable=helper,
        update_executable=updater,
        recovery_executable=recovery,
    )
    assert relaunched is False
    assert not stopped
    assert not registered
    assert not launched


def test_windows_uninstall_retries_self_removal_after_bootloader_exits(
    tmp_path: Path, monkeypatch
) -> None:
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    launched: list[tuple[list[str], dict[str, object]]] = []

    requested_flags: list[tuple[str, ...]] = []

    class Process:
        pass

    def fake_popen(command: list[str], **kwargs: object) -> Process:
        launched.append((command, kwargs))
        return Process()

    monkeypatch.setattr("allthecontext.desktop.windows_install_directory", lambda: install_dir)
    monkeypatch.setattr("allthecontext.desktop.subprocess.Popen", fake_popen)
    monkeypatch.setattr(
        "allthecontext.desktop.windows_creation_flags",
        lambda *names: requested_flags.append(names) or 0xA5,
    )

    _schedule_windows_install_removal(install_dir)

    assert len(launched) == 1
    command, kwargs = launched[0]
    script = command[-1]
    assert WINDOWS_INSTALL_REMOVAL_ATTEMPTS == 300
    assert WINDOWS_INSTALL_REMOVAL_INTERVAL_MILLISECONDS == 100
    assert WINDOWS_INSTALL_REMOVAL_TIMEOUT_SECONDS == 30.0
    assert "Get-Process -Id $atcProcessId" in script
    assert "$atcProcess.WaitForExit()" in script
    assert script.index("Get-Process") < script.index("Remove-Item")
    assert "helper_process='started'" in script
    assert "$atcResult.removal='present'" in script
    assert "$atcResult.error_code='removal_timeout'" in script
    assert "Write-AtcRemovalResult;" in script
    assert "if($atcResult.outcome -eq 'success' -and $atcReceiptWritten){$atcExitCode=0}" in script
    assert "Write-AtcRemovalMarker 'entry'" in script
    assert "Write-AtcRemovalMarker 'terminal'" in script
    assert "Write-AtcRemovalMarker 'exit'" in script
    assert "$atcHelperTimer=[System.Diagnostics.Stopwatch]::StartNew()" in script
    assert "$atcResult.timing_ms.caller_wait=" in script
    assert "$atcResult.timing_ms.removal=" in script
    assert script.index("$atcResult.timing_ms.helper_before_receipt=") < script.index(
        "Write-AtcRemovalResult;"
    )
    assert (
        f"for($atcAttempt=0;$atcAttempt -lt {WINDOWS_INSTALL_REMOVAL_ATTEMPTS};$atcAttempt++){{"
    ) in script
    assert "Remove-Item" in script
    assert "-ErrorAction Stop" in script
    assert f"Start-Sleep -Milliseconds {WINDOWS_INSTALL_REMOVAL_INTERVAL_MILLISECONDS}" in script
    assert requested_flags == [("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP")]
    assert kwargs["creationflags"] == 0xA5
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["close_fds"] is True
    assert kwargs["env"]["ATC_UNINSTALL_DIR"] == str(install_dir.resolve())  # type: ignore[index]
    assert kwargs["env"]["ATC_UNINSTALL_PID"] == str(desktop.os.getpid())  # type: ignore[index]
    lifecycle_path = Path(kwargs["env"][WINDOWS_INSTALL_REMOVAL_LIFECYCLE_ENV])  # type: ignore[index]
    assert lifecycle_path.is_absolute()
    assert install_dir not in lifecycle_path.parents
    diagnostics_path = Path(  # type: ignore[index]
        kwargs["env"][desktop.WINDOWS_INSTALL_REMOVAL_DIAGNOSTICS_ENV]
    )
    assert diagnostics_path.is_absolute()
    assert install_dir not in diagnostics_path.parents
    assert kwargs["cwd"] == install_dir.resolve().parent


def test_windows_uninstall_helper_records_spawn_failure_without_success(
    tmp_path: Path, monkeypatch
) -> None:
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    diagnostics_path = tmp_path / "terminal.json"
    lifecycle_path = tmp_path / "helper-lifecycle"
    launches: list[list[str]] = []

    def rejected_popen(command: list[str], **_kwargs: object) -> object:
        launches.append(command)
        raise OSError("deterministic launch boundary")

    monkeypatch.setattr("allthecontext.desktop.windows_install_directory", lambda: install_dir)
    monkeypatch.setattr("allthecontext.desktop.subprocess.Popen", rejected_popen)
    monkeypatch.setenv("ATC_UNINSTALL_DIAGNOSTICS_PATH", str(diagnostics_path))
    monkeypatch.setenv(WINDOWS_INSTALL_REMOVAL_LIFECYCLE_ENV, str(lifecycle_path))

    with pytest.raises(OSError, match="deterministic launch boundary"):
        _schedule_windows_install_removal(install_dir)

    assert len(launches) == 1
    assert install_dir.exists()
    assert not diagnostics_path.exists()
    assert (tmp_path / "helper-lifecycle.launch_requested").read_bytes() == b""
    assert (tmp_path / "helper-lifecycle.launch_failed").read_bytes() == b""
    assert not (tmp_path / "helper-lifecycle.launch_returned").exists()
    assert not (tmp_path / "helper-lifecycle.entry").exists()
    assert not (tmp_path / "helper-lifecycle.terminal").exists()
    assert not (tmp_path / "helper-lifecycle.exit").exists()


def test_windows_uninstall_helper_is_live_after_caller_returns(tmp_path: Path, monkeypatch) -> None:
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    launched: list[tuple[list[str], dict[str, object]]] = []

    class LiveProcess:
        waited = False

        def wait(self) -> None:
            self.waited = True
            raise AssertionError("the uninstall caller must not wait for its detached helper")

        def poll(self) -> None:
            return None

    helper = LiveProcess()

    def fake_popen(command: list[str], **kwargs: object) -> LiveProcess:
        launched.append((command, kwargs))
        return helper

    monkeypatch.setattr("allthecontext.desktop.windows_install_directory", lambda: install_dir)
    monkeypatch.setattr("allthecontext.desktop.subprocess.Popen", fake_popen)

    _schedule_windows_install_removal(install_dir)

    assert len(launched) == 1
    assert helper.poll() is None
    assert helper.waited is False
    script = launched[0][0][-1]
    assert script.index("Get-Process -Id $atcProcessId") < script.index("Remove-Item")


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows PowerShell")
def test_windows_uninstall_helper_executes_from_short_lived_python_child() -> None:
    checkout_root = Path(__file__).resolve().parents[2]
    install_dir = checkout_root / ".test-runs" / f"windows-install-removal-{uuid.uuid4().hex}"
    diagnostics_path = (
        checkout_root / ".test-runs" / f"windows-install-removal-{uuid.uuid4().hex}.json"
    )
    lifecycle_path = (
        checkout_root / ".test-runs" / f"windows-install-removal-{uuid.uuid4().hex}.lifecycle"
    )
    completed_successfully = False
    try:
        try:
            install_dir.mkdir(parents=True)
            (install_dir / "removal-sentinel.txt").write_text("sentinel\n", encoding="utf-8")
        except PermissionError as exc:
            pytest.skip(f"checkout-owned native test directory is not writable: {exc}")

        environment = os.environ.copy()
        environment["ATC_INSTALL_DIR"] = str(install_dir)
        environment[desktop.WINDOWS_INSTALL_REMOVAL_DIAGNOSTICS_ENV] = str(diagnostics_path)
        environment[WINDOWS_INSTALL_REMOVAL_LIFECYCLE_ENV] = str(lifecycle_path)
        source_root = checkout_root / "packages" / "allthecontext" / "src"
        environment["PYTHONPATH"] = os.pathsep.join(
            filter(None, (str(source_root), environment.get("PYTHONPATH")))
        )
        child_code = (
            "from allthecontext.desktop import _schedule_windows_install_removal;"
            "from pathlib import Path;"
            "import os;"
            "_schedule_windows_install_removal(Path(os.environ['ATC_INSTALL_DIR']))"
        )
        launched_at = time.monotonic()
        completed = subprocess.run(
            [sys.executable, "-c", child_code],
            cwd=install_dir,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=WINDOWS_UNINSTALL_START_OBSERVATION_SECONDS,
        )
        assert completed.returncode == 0, completed.stderr

        _wait_for_windows_uninstall_terminal(
            diagnostics_path,
            lifecycle_path,
            launched_at=launched_at,
            start_timeout=WINDOWS_UNINSTALL_START_OBSERVATION_SECONDS,
            execution_timeout=WINDOWS_INSTALL_REMOVAL_TIMEOUT_SECONDS + 5.0,
        )
        assert not install_dir.exists(), "terminal completion reported before target removal"
        receipt_bytes = diagnostics_path.read_bytes()
        assert receipt_bytes.startswith(b"{")
        assert not receipt_bytes.startswith(b"\xef\xbb\xbf")
        receipt = json.loads(diagnostics_path.read_text(encoding="utf-8"))
        assert receipt["schema_version"] == 1
        assert receipt["outcome"] == "success"
        assert receipt["helper_process"] == "started"
        assert receipt["caller_process"] in {"captured", "not_found"}
        assert receipt["caller_wait"] in {"completed", "not_required"}
        assert receipt["removal"] in {"removed", "already_absent"}
        assert receipt["error_code"] == "none"
        _assert_windows_uninstall_phase_timing(receipt)
        assert 1 <= receipt["attempt_count"] <= WINDOWS_INSTALL_REMOVAL_ATTEMPTS
        for phase in ("launch_requested", "launch_returned", "entry", "terminal", "exit"):
            assert lifecycle_path.with_name(f"{lifecycle_path.name}.{phase}").read_bytes() == b""
        assert not lifecycle_path.with_name(f"{lifecycle_path.name}.launch_failed").exists()
        completed_successfully = True
    finally:
        if completed_successfully:
            shutil.rmtree(install_dir, ignore_errors=True)
            diagnostics_path.unlink(missing_ok=True)
            for phase in (
                "launch_requested",
                "launch_returned",
                "launch_failed",
                "entry",
                "terminal",
                "exit",
                "observation.json",
            ):
                lifecycle_path.with_name(f"{lifecycle_path.name}.{phase}").unlink(missing_ok=True)
        else:
            _retain_windows_uninstall_assertion_evidence(lifecycle_path)
            shutil.rmtree(install_dir, ignore_errors=True)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows PowerShell")
def test_windows_uninstall_helper_writes_bounded_failure_receipt_for_locked_target() -> None:
    """A real locked file exercises the helper's terminal failure boundary."""

    checkout_root = Path(__file__).resolve().parents[2]
    install_dir = checkout_root / ".test-runs" / f"windows-install-failure-{uuid.uuid4().hex}"
    diagnostics_path = (
        checkout_root / ".test-runs" / f"windows-install-failure-{uuid.uuid4().hex}.json"
    )
    lifecycle_path = (
        checkout_root / ".test-runs" / f"windows-install-failure-{uuid.uuid4().hex}.lifecycle"
    )
    completed_successfully = False
    handle = None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    try:
        try:
            install_dir.mkdir(parents=True)
            lock_path = install_dir / "removal-lock.txt"
            lock_path.write_text("held\n", encoding="utf-8")
        except PermissionError as exc:
            pytest.skip(f"checkout-owned native test directory is not writable: {exc}")

        handle = kernel32.CreateFileW(
            str(lock_path),
            0x80000000,  # GENERIC_READ
            0,  # deny all sharing, including delete
            None,
            3,  # OPEN_EXISTING
            0x80,  # FILE_ATTRIBUTE_NORMAL
            None,
        )
        if handle == wintypes.HANDLE(-1).value:
            pytest.skip(
                f"could not establish the test-only Windows file lock: {ctypes.get_last_error()}"
            )

        environment = os.environ.copy()
        environment["ATC_INSTALL_DIR"] = str(install_dir)
        environment[desktop.WINDOWS_INSTALL_REMOVAL_DIAGNOSTICS_ENV] = str(diagnostics_path)
        environment[WINDOWS_INSTALL_REMOVAL_LIFECYCLE_ENV] = str(lifecycle_path)
        source_root = checkout_root / "packages" / "allthecontext" / "src"
        environment["PYTHONPATH"] = os.pathsep.join(
            filter(None, (str(source_root), environment.get("PYTHONPATH")))
        )
        child_code = (
            "from allthecontext import desktop;"
            "from pathlib import Path;"
            "import os;"
            "desktop.WINDOWS_INSTALL_REMOVAL_ATTEMPTS=1;"
            "desktop._schedule_windows_install_removal(Path(os.environ['ATC_INSTALL_DIR']))"
        )
        launched_at = time.monotonic()
        completed = subprocess.run(
            [sys.executable, "-c", child_code],
            cwd=install_dir,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=WINDOWS_UNINSTALL_START_OBSERVATION_SECONDS,
        )
        assert completed.returncode == 0, completed.stderr

        _wait_for_windows_uninstall_terminal(
            diagnostics_path,
            lifecycle_path,
            launched_at=launched_at,
            start_timeout=WINDOWS_UNINSTALL_START_OBSERVATION_SECONDS,
            execution_timeout=5.0,
        )
        receipt_bytes = diagnostics_path.read_bytes()
        assert receipt_bytes.startswith(b"{")
        assert not receipt_bytes.startswith(b"\xef\xbb\xbf")
        receipt = json.loads(diagnostics_path.read_text(encoding="utf-8"))
        assert receipt == {
            "schema_version": 1,
            "outcome": "failure",
            "helper_process": "started",
            "caller_process": receipt["caller_process"],
            "caller_wait": receipt["caller_wait"],
            "removal": "present",
            "attempt_count": 1,
            "error_code": "remove_failed",
            "timing_ms": receipt["timing_ms"],
        }
        _assert_windows_uninstall_phase_timing(receipt)
        assert receipt["caller_process"] in {"captured", "not_found"}
        assert receipt["caller_wait"] in {"completed", "not_required"}
        assert install_dir.exists()
        for phase in ("launch_requested", "launch_returned", "entry", "terminal", "exit"):
            assert lifecycle_path.with_name(f"{lifecycle_path.name}.{phase}").read_bytes() == b""
        assert not lifecycle_path.with_name(f"{lifecycle_path.name}.launch_failed").exists()
        completed_successfully = True
    finally:
        if handle is not None and handle != wintypes.HANDLE(-1).value:
            kernel32.CloseHandle(handle)
        if completed_successfully:
            shutil.rmtree(install_dir, ignore_errors=True)
            diagnostics_path.unlink(missing_ok=True)
            for phase in (
                "launch_requested",
                "launch_returned",
                "launch_failed",
                "entry",
                "terminal",
                "exit",
                "observation.json",
            ):
                lifecycle_path.with_name(f"{lifecycle_path.name}.{phase}").unlink(missing_ok=True)
        else:
            _retain_windows_uninstall_assertion_evidence(lifecycle_path)
            shutil.rmtree(install_dir, ignore_errors=True)


def test_windows_uninstall_assertion_evidence_is_content_free_and_idempotent(
    tmp_path: Path,
) -> None:
    lifecycle_path = tmp_path / "windows-install-failure-123.lifecycle"

    _retain_windows_uninstall_assertion_evidence(lifecycle_path)
    _retain_windows_uninstall_assertion_evidence(lifecycle_path)

    marker_path = lifecycle_path.with_name(f"{lifecycle_path.name}.assertion-failed")
    assert marker_path.read_bytes() == b""


def test_windows_uninstall_assertion_evidence_reports_write_failure_without_masking_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lifecycle_path = tmp_path / "windows-install-failure-456.lifecycle"

    def fail_marker_open(*_args: object, **_kwargs: object) -> int:
        raise OSError("injected marker write failure")

    monkeypatch.setattr(os, "open", fail_marker_open)
    with pytest.raises(AssertionError, match="primary assertion"):
        try:
            raise AssertionError("primary assertion")
        finally:
            _retain_windows_uninstall_assertion_evidence(lifecycle_path)

    assert "injected marker write failure" in capsys.readouterr().err


def test_windows_uninstall_failure_artifacts_include_hidden_lifecycle_paths() -> None:
    workflow = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8"
    )
    marker = "      - name: Upload detached uninstall lifecycle evidence"
    assert marker in workflow
    upload_step = workflow.split(marker, 1)[1].split("      - name:", 1)[0]
    assert "include-hidden-files: true" in upload_step
    assert "if-no-files-found: ignore" in upload_step
    assert ".test-runs/windows-install-removal-*.lifecycle.*" in upload_step
    assert ".test-runs/windows-install-failure-*.lifecycle.*" in upload_step


def test_headless_setup_failure_writes_redacted_report_and_exits_nonzero(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Windowed packages hide stderr; headless setup must leave a redacted report."""

    report_path = tmp_path / "setup-report.json"
    diagnostics_path = tmp_path / "desktop-error.json"
    token_canary = "atc-canary-token-NEVER-LOG-9f3c2b1a"
    ticket_canary = "ticket=live-browser-ticket-canary-deadbeef"
    path_canary = "C:" + r"\Users\canary\secret\vault"
    client_canary = "11111111-2222-4333-a444-555555555555"
    runtime = RuntimeCommand(tmp_path / "AllTheContextSetup.exe")
    monkeypatch.setattr("allthecontext.desktop.RuntimeCommand.current", lambda: runtime)
    monkeypatch.setattr(
        "allthecontext.desktop.prepare_installed_runtime",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError(
                "the operating-system credential store is unavailable; "
                "plaintext credential storage is disabled "
                f"(development only: set ATC_ENABLE_INSECURE_DEVELOPMENT_CREDENTIAL_FILE=1); "
                f"token={token_canary}; "
                f"http://127.0.0.1:9/v1/browser/connect?{ticket_canary}; "
                f"client_id={client_canary}; path={path_canary}"
            )
        ),
    )
    monkeypatch.setattr(
        "allthecontext.desktop._write_failure_diagnostics",
        lambda _error: diagnostics_path,
    )

    assert main(["--headless-setup", str(report_path), "--no-claude"]) == 1
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["setup"] == "failed"
    assert payload["error_type"] == "RuntimeError"
    assert payload["error_code"] == "credential_store_unavailable"
    assert payload["setup_stage"] == "prepare_installed_runtime"
    assert payload["setup_subphase"] == "unknown"
    assert payload["diagnostics_written"] is True
    assert payload["diagnostics_name"] == diagnostics_path.name
    assert "diagnostics_path" not in payload
    captured = capsys.readouterr()
    evidence_values = (
        token_canary,
        ticket_canary,
        path_canary,
        client_canary,
        str(diagnostics_path),
    )
    for evidence in evidence_values:
        assert evidence not in json.dumps(payload)
        assert evidence not in captured.err
        assert evidence not in captured.out


def test_headless_setup_failure_reports_perform_setup_stage_without_error_text(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = tmp_path / "setup-report.json"
    runtime = RuntimeCommand(tmp_path / "AllTheContextSetup.exe")
    token_canary = "atc-stage-canary-token-never-log"
    monkeypatch.setattr("allthecontext.desktop.RuntimeCommand.current", lambda: runtime)
    monkeypatch.setattr(
        "allthecontext.desktop.prepare_installed_runtime",
        lambda *_args, **_kwargs: (runtime, False),
    )
    monkeypatch.setattr(
        "allthecontext.desktop.perform_setup",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError(f"setup failed with token={token_canary}")
        ),
    )

    assert main(["--headless-setup", str(report_path), "--no-claude"]) == 1
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["error_code"] == "setup_io_error"
    assert payload["setup_stage"] == "perform_setup"
    assert payload["setup_subphase"] == "unknown"
    captured = capsys.readouterr()
    assert token_canary not in json.dumps(payload)
    assert token_canary not in captured.out
    assert token_canary not in captured.err


@pytest.mark.parametrize(
    "subphase",
    [
        "packaged_component_source_validation",
        "core_probe",
        "bootstrap_install_recovery",
        "entrypoint_refresh_probe",
        "entrypoint_registration",
        "installed_runtime_assembly",
    ],
)
def test_headless_setup_failure_reports_bounded_prepare_subphase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subphase: str,
) -> None:
    report_path = tmp_path / "setup-report.json"
    runtime = RuntimeCommand(tmp_path / "AllTheContextSetup.exe")
    path_canary = str(tmp_path / "private" / "vault.sqlite3")
    token_canary = "atc-setup-subphase-token-never-log"

    monkeypatch.setattr("allthecontext.desktop.RuntimeCommand.current", lambda: runtime)

    def fail_prepare(
        supplied_runtime: RuntimeCommand,
        *,
        relaunch_args: tuple[str, ...] | None,
        progress,
    ) -> tuple[RuntimeCommand, bool]:
        assert supplied_runtime is runtime
        assert relaunch_args is None
        progress(subphase)
        raise OSError(f"injected {path_canary}; token={token_canary}")

    monkeypatch.setattr("allthecontext.desktop.prepare_installed_runtime", fail_prepare)
    monkeypatch.setattr("allthecontext.desktop._write_failure_diagnostics", lambda _error: None)

    assert main(["--headless-setup", str(report_path)]) == 1

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert set(payload) == {
        "setup",
        "error_type",
        "error_code",
        "setup_stage",
        "setup_subphase",
        "diagnostics_written",
        "diagnostics_name",
    }
    assert payload["setup"] == "failed"
    assert payload["error_type"] == "OSError"
    assert payload["error_code"] == "setup_io_error"
    assert payload["setup_stage"] == "prepare_installed_runtime"
    assert payload["setup_subphase"] == subphase
    serialized = json.dumps(payload)
    assert path_canary not in serialized
    assert token_canary not in serialized


@pytest.mark.parametrize(
    "failure_subphase",
    [
        "packaged_component_source_validation",
        "core_probe",
        "bootstrap_install_recovery",
        "entrypoint_refresh_probe",
        "entrypoint_registration",
        "installed_runtime_assembly",
    ],
)
def test_headless_setup_injected_prepare_oserror_reports_exact_subphase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_subphase: str,
) -> None:
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    component_paths = {
        "main": install_dir / "AllTheContext.exe",
        "mcp": install_dir / "AllTheContextMCP.exe",
        "recovery": install_dir / "AllTheContextRecovery.exe",
        "updater": install_dir / "AllTheContextUpdater.exe",
    }
    for role, path in component_paths.items():
        path.write_bytes(role.encode("ascii"))
    source_paths = component_paths
    if failure_subphase == "core_probe":
        source_dir = tmp_path / "replacement"
        source_dir.mkdir()
        source_paths = {role: source_dir / path.name for role, path in component_paths.items()}
        for role, path in source_paths.items():
            path.write_bytes(role.encode("ascii") + b"-replacement")
    runtime = RuntimeCommand(
        source_paths["main"],
        mcp_executable=source_paths["mcp"],
        update_executable=source_paths["updater"],
        recovery_executable=source_paths["recovery"],
    )
    report_path = tmp_path / "setup-report.json"
    path_canary = str(tmp_path / "private" / "context.sqlite3")
    token_canary = "atc-setup-subphase-token-never-log"
    monkeypatch.setenv("ATC_INSTALL_DIR", str(install_dir))
    monkeypatch.setattr(desktop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(desktop.sys, "frozen", True, raising=False)
    monkeypatch.setattr(desktop.RuntimeCommand, "current", lambda: runtime)
    monkeypatch.setattr(desktop, "_write_failure_diagnostics", lambda _error: None)

    def injected_failure() -> OSError:
        return OSError(f"injected {path_canary}; token={token_canary}")

    if failure_subphase == "packaged_component_source_validation":
        original_is_file = Path.is_file

        def fail_source_validation(path: Path) -> bool:
            if path == component_paths["mcp"]:
                raise injected_failure()
            return original_is_file(path)

        monkeypatch.setattr(Path, "is_file", fail_source_validation)
    elif failure_subphase == "core_probe":

        def fail_core_probe(_config: object) -> object:
            raise injected_failure()

        monkeypatch.setattr(desktop, "probe_core", fail_core_probe)
    else:
        from allthecontext import windows_bootstrap_install as bootstrap

        targets = bootstrap.canonical_targets(install_dir)
        monkeypatch.setattr(
            bootstrap,
            "install_windows_components",
            lambda *_args, **_kwargs: (
                (_ for _ in ()).throw(injected_failure())
                if failure_subphase == "bootstrap_install_recovery"
                else SimpleNamespace(targets=targets)
            ),
        )
        if failure_subphase == "entrypoint_refresh_probe":
            monkeypatch.setattr(
                desktop,
                "application_entrypoints_need_refresh",
                lambda: (_ for _ in ()).throw(injected_failure()),
            )
        elif failure_subphase == "entrypoint_registration":
            monkeypatch.setattr(desktop, "application_entrypoints_need_refresh", lambda: True)
            monkeypatch.setattr(
                desktop,
                "install_application_entrypoints",
                lambda _target: (_ for _ in ()).throw(injected_failure()),
            )
        else:
            monkeypatch.setattr(desktop, "application_entrypoints_need_refresh", lambda: False)
            original_runtime_command = desktop.RuntimeCommand

            class RaisingRuntimeCommand:
                @classmethod
                def current(cls) -> RuntimeCommand:
                    return runtime

                def __new__(cls, *_args: object, **_kwargs: object) -> RuntimeCommand:
                    raise injected_failure()

            assert original_runtime_command is RuntimeCommand
            monkeypatch.setattr(desktop, "RuntimeCommand", RaisingRuntimeCommand)

    assert main(["--headless-setup", str(report_path)]) == 1

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload == {
        "setup": "failed",
        "error_type": "OSError",
        "error_code": "setup_io_error",
        "setup_stage": "prepare_installed_runtime",
        "setup_subphase": failure_subphase,
        "diagnostics_written": False,
        "diagnostics_name": None,
    }
    captured = capsys.readouterr()
    serialized = json.dumps(payload)
    assert path_canary not in serialized
    assert token_canary not in serialized
    assert path_canary not in captured.err
    assert token_canary not in captured.err


def test_headless_setup_progress_callback_failure_is_contained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_app = tmp_path / "download" / "AllTheContextSetup.exe"
    source_helper = tmp_path / "bundle" / "AllTheContextMCP.exe"
    source_recovery = tmp_path / "bundle" / "AllTheContextRecovery.exe"
    source_updater = tmp_path / "bundle" / "AllTheContextUpdater.exe"
    source_app.parent.mkdir()
    source_helper.parent.mkdir()
    source_app.write_bytes(b"desktop")
    source_helper.write_bytes(b"mcp")
    source_recovery.write_bytes(b"recovery")
    source_updater.write_bytes(b"updater")
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    monkeypatch.setenv("ATC_INSTALL_DIR", str(install_dir))
    monkeypatch.setattr(desktop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(desktop.sys, "frozen", True, raising=False)
    monkeypatch.setattr(desktop, "_stop_installed_core_for_upgrade", lambda: None)
    monkeypatch.setattr(desktop, "install_application_entrypoints", lambda _target: None)
    monkeypatch.setattr(
        desktop,
        "_relaunch_installed_runtime",
        lambda *_args, **_kwargs: None,
    )

    def fail_progress(_subphase: str) -> None:
        raise RuntimeError("diagnostic callback failed")

    installed, relaunched = prepare_installed_runtime(
        RuntimeCommand(
            source_app,
            mcp_executable=source_helper,
            update_executable=source_updater,
            recovery_executable=source_recovery,
        ),
        relaunch_args=(),
        progress=fail_progress,
    )

    assert installed.executable == install_dir / "AllTheContext.exe"
    assert relaunched is True


@pytest.mark.parametrize("unexpected_bootstrap_failure", [False, True])
def test_packaged_update_child_writes_atomic_content_free_failure_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unexpected_bootstrap_failure: bool,
) -> None:
    config = CoreConfig.in_directory(tmp_path / "data")
    operation = "a" * 24
    attempt = "b" * 32
    report_path = config.data_dir / "updates" / "transactions" / operation / "apply-report.json"
    path_canary = str(tmp_path / "private" / "context.sqlite3")
    token_canary = "atc-child-failure-token-never-log"
    runtime = RuntimeCommand(tmp_path / "AllTheContextSetup.exe")
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    monkeypatch.setenv("ATC_UPDATE_OPERATION", operation)
    monkeypatch.setenv("ATC_UPDATE_ATTEMPT", attempt)
    monkeypatch.setattr("allthecontext.desktop.RuntimeCommand.current", lambda: runtime)
    monkeypatch.setattr(
        "allthecontext.desktop.runtime_build_identity",
        lambda **_: make_build_identity(
            version=allthecontext.__version__,
            platform_name="windows",
            architecture="x86_64",
            source_commit="c" * 40,
        ),
    )
    failure = (
        RuntimeError(f"{token_canary} at {path_canary}")
        if unexpected_bootstrap_failure
        else BootstrapInstallError(
            "bootstrap_journal_invalid",
            f"{token_canary} at {path_canary}",
        )
    )

    def fail_prepare(*_args: object, **kwargs: object) -> tuple[RuntimeCommand, bool]:
        progress = kwargs["progress"]
        assert callable(progress)
        progress("packaged_component_source_validation")
        raise failure

    monkeypatch.setattr("allthecontext.desktop.prepare_installed_runtime", fail_prepare)

    assert _apply_packaged_update(str(report_path)) == 1

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload == {
        "attempt": attempt,
        "code": (
            "component_bootstrap_source_invalid"
            if unexpected_bootstrap_failure
            else "bootstrap_journal_invalid"
        ),
        "phase": "component_bootstrap",
        "status": "failed",
    }
    assert not list(report_path.parent.glob("*.atc-new"))
    serialized = json.dumps(payload)
    assert token_canary not in serialized
    assert path_canary not in serialized


@pytest.mark.parametrize(
    ("failure_kind", "expected_code"),
    [
        ("os_error", "component_bootstrap_os_error"),
        ("runtime_error", "component_bootstrap_runtime_error"),
    ],
)
def test_packaged_update_projects_bootstrap_exception_category_without_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
    expected_code: str,
) -> None:
    config = CoreConfig.in_directory(tmp_path / "data")
    operation = "a" * 24
    attempt = "b" * 32
    report_path = config.data_dir / "updates" / "transactions" / operation / "apply-report.json"
    path_canary = str(tmp_path / "private" / "context.sqlite3")
    token_canary = "atc-bootstrap-exception-canary-never-log"
    runtime = RuntimeCommand(tmp_path / "AllTheContextSetup.exe")
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    monkeypatch.setenv("ATC_UPDATE_OPERATION", operation)
    monkeypatch.setenv("ATC_UPDATE_ATTEMPT", attempt)
    monkeypatch.setattr("allthecontext.desktop.RuntimeCommand.current", lambda: runtime)
    monkeypatch.setattr(
        "allthecontext.desktop.runtime_build_identity",
        lambda **_: make_build_identity(
            version=allthecontext.__version__,
            platform_name="windows",
            architecture="x86_64",
            source_commit="c" * 40,
        ),
    )

    failure = (
        OSError(f"{token_canary} at {path_canary}")
        if failure_kind == "os_error"
        else RuntimeError(f"{token_canary} at {path_canary}")
    )

    def fail_prepare(*_args: object, **kwargs: object) -> tuple[RuntimeCommand, bool]:
        progress = kwargs["progress"]
        assert callable(progress)
        progress("bootstrap_install_recovery")
        raise failure

    monkeypatch.setattr("allthecontext.desktop.prepare_installed_runtime", fail_prepare)

    assert _apply_packaged_update(str(report_path)) == 1
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload == {
        "attempt": attempt,
        "code": expected_code,
        "phase": "component_bootstrap",
        "status": "failed",
    }
    assert not list(report_path.parent.glob("*.atc-new"))
    serialized = json.dumps(payload)
    assert token_canary not in serialized
    assert path_canary not in serialized


def test_packaged_update_keeps_other_bootstrap_exception_generic() -> None:
    assert (
        _packaged_update_failure_code(
            KeyError("private detail"),
            "component_bootstrap",
            bootstrap_subphase="bootstrap_install_recovery",
        )
        == "component_bootstrap_transaction_failed"
    )


def test_packaged_update_maps_unallowlisted_bootstrap_code_to_fixed_category() -> None:
    error = BootstrapInstallError(
        "token_exfiltration",
        "token=atc-child-token at C:\\Users\\canary\\private",
    )

    assert _packaged_update_failure_code(error, "component_bootstrap") == (
        "component_bootstrap_failed"
    )


def test_packaged_update_preserves_allowlisted_bootstrap_code() -> None:
    error = BootstrapInstallError("bootstrap_journal_invalid", "private detail")

    assert _packaged_update_failure_code(error, "component_bootstrap") == (
        "bootstrap_journal_invalid"
    )


@pytest.mark.parametrize("code", [[], {}, True, 7, 1.5, None])
def test_packaged_update_maps_non_string_bootstrap_code_to_fixed_category(code: object) -> None:
    error = BootstrapInstallError(code, "private detail")  # type: ignore[arg-type]

    assert _packaged_update_failure_code(error, "component_bootstrap") == (
        "component_bootstrap_failed"
    )


@pytest.mark.parametrize(
    ("subphase", "expected"),
    [
        (
            "packaged_component_source_validation",
            "component_bootstrap_source_invalid",
        ),
        ("core_probe", "component_bootstrap_core_probe_failed"),
        (
            "bootstrap_install_recovery",
            "component_bootstrap_runtime_error",
        ),
    ],
)
def test_packaged_update_classifies_unexpected_bootstrap_failures_by_closed_subphase(
    subphase: str, expected: str
) -> None:
    assert (
        _packaged_update_failure_code(
            RuntimeError("private failure detail must not be inspected"),
            "component_bootstrap",
            bootstrap_subphase=subphase,  # type: ignore[arg-type]
        )
        == expected
    )


@pytest.mark.parametrize("subphase", [[], {}, True, 7, 1.5, None])
def test_packaged_update_maps_non_string_bootstrap_subphase_to_fixed_category(
    subphase: object,
) -> None:
    assert (
        _packaged_update_failure_code(
            RuntimeError("private failure detail must not be inspected"),
            "component_bootstrap",
            bootstrap_subphase=subphase,  # type: ignore[arg-type]
        )
        == "component_bootstrap_failed"
    )


def test_packaged_update_maps_unknown_bootstrap_subphase_to_fixed_category() -> None:
    assert (
        _packaged_update_failure_code(
            RuntimeError("private failure detail must not be inspected"),
            "component_bootstrap",
            bootstrap_subphase="untrusted_bootstrap_subphase",  # type: ignore[arg-type]
        )
        == "component_bootstrap_failed"
    )


def test_packaged_update_keeps_unallowlisted_bootstrap_error_generic_even_with_subphase() -> None:
    error = BootstrapInstallError("unallowlisted_bootstrap_code", "private detail")

    assert (
        _packaged_update_failure_code(
            error,
            "component_bootstrap",
            bootstrap_subphase="bootstrap_install_recovery",
        )
        == "component_bootstrap_failed"
    )


def test_packaged_update_keeps_unclassified_unexpected_bootstrap_failure_generic() -> None:
    assert (
        _packaged_update_failure_code(
            RuntimeError("private detail"),
            "component_bootstrap",
        )
        == "component_bootstrap_failed"
    )


def test_packaged_update_does_not_write_when_report_path_is_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = CoreConfig.in_directory(tmp_path / "data")
    operation = "a" * 24
    report_path = tmp_path / "outside-apply-report.json"
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    monkeypatch.setenv("ATC_UPDATE_OPERATION", operation)
    monkeypatch.setenv("ATC_UPDATE_ATTEMPT", "b" * 32)

    with pytest.raises(RuntimeError, match="report path is invalid"):
        _apply_packaged_update(str(report_path))

    assert not report_path.exists()


@pytest.mark.parametrize(
    ("arguments", "target"),
    [
        (["--diagnostics", "diagnostics.json"], "write_diagnostics"),
        (["--apply-update", "apply-report.json"], "_apply_packaged_update"),
        (["--update-health-check", "health.json"], "_run_packaged_update_health_check"),
    ],
)
def test_internal_update_child_failure_returns_nonzero_without_escaping(
    arguments: list[str], target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windowed updater children must never block rollback on a traceback dialog."""

    monkeypatch.setattr(
        f"allthecontext.desktop.{target}",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("injected failure")),
    )

    assert main(arguments) == 1


def test_internal_update_child_preserves_deliberate_process_exit() -> None:
    """Crash injection must remain visible to the recovery transaction."""

    with pytest.raises(SystemExit) as exc_info:
        _run_silent_internal_mode(lambda: (_ for _ in ()).throw(SystemExit(86)))

    assert exc_info.value.code == 86


def test_packaged_uninstall_failure_boundary_writes_typed_safe_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_path = tmp_path / "uninstall-report.json"
    status = desktop.WindowsRegistrationRestoreStatus(
        False,
        True,
        0,
        ("uninstall",),
        ("registration_restore_target_changed",),
    )
    failure = desktop.WindowsRegistrationCompensationError(
        "registration_uninstall_required",
        status=status,
    )
    monkeypatch.setenv("ATC_PACKAGED_SMOKE", "1")
    monkeypatch.setattr(
        desktop,
        "_uninstall",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(failure),
    )
    calls: list[bool] = []

    def record_boundary(operation):
        calls.append(True)
        return operation()

    monkeypatch.setattr(desktop, "_run_silent_internal_mode", record_boundary)

    assert desktop.main(["--packaged-smoke-uninstall", str(report_path)]) == 1
    assert calls == [True]
    assert json.loads(report_path.read_text(encoding="utf-8")) == {
        "uninstalled": False,
        "vault_preserved": True,
        "stage": "windows_registration",
        "code": "registration_uninstall_required",
        "registration_status": {
            "available": True,
            "complete": False,
            "retryable": True,
            "pending": ["uninstall"],
            "errors": ["registration_restore_target_changed"],
        },
    }


def test_packaged_uninstall_failure_without_typed_status_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_path = tmp_path / "uninstall-report.json"
    failure = desktop.WindowsRegistrationError("registration_target_changed")
    monkeypatch.setenv("ATC_PACKAGED_SMOKE", "1")
    monkeypatch.setattr(
        desktop,
        "_uninstall",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(failure),
    )

    assert desktop.main(["--packaged-smoke-uninstall", str(report_path)]) == 1
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["code"] == "registration_target_changed"
    assert payload["registration_status"] == {
        "available": False,
        "complete": False,
        "retryable": False,
        "pending": [],
        "errors": [],
    }


def test_packaged_uninstall_report_never_serializes_arbitrary_exception_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_path = tmp_path / "uninstall-report.json"
    secret = "C:\\Users\\private\\credential.txt"
    failure = desktop.WindowsRegistrationError(
        "not-a-closed-code",
        status=desktop.WindowsRegistrationRestoreStatus(
            False,
            True,
            0,
            (secret,),
            ("arbitrary-error",),
        ),
    )
    failure.__cause__ = RuntimeError(f"raw failure at {secret}")
    monkeypatch.setenv("ATC_PACKAGED_SMOKE", "1")
    monkeypatch.setattr(
        desktop,
        "_uninstall",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(failure),
    )

    assert desktop.main(["--packaged-smoke-uninstall", str(report_path)]) == 1
    raw = report_path.read_text(encoding="utf-8")
    assert secret not in raw
    assert "raw failure" not in raw
    payload = json.loads(raw)
    assert payload["code"] == "registration_failed"
    assert payload["registration_status"]["available"] is False


def test_packaged_uninstall_atomic_report_failure_stays_silent_and_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_path = tmp_path / "uninstall-report.json"
    monkeypatch.setenv("ATC_PACKAGED_SMOKE", "1")
    monkeypatch.setattr(
        desktop,
        "_uninstall",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("raw failure")),
    )
    monkeypatch.setattr(
        desktop,
        "_write_packaged_uninstall_report",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("report destination")),
    )

    assert desktop.main(["--packaged-smoke-uninstall", str(report_path)]) == 1
    assert not report_path.exists()


def test_packaged_uninstall_success_keeps_minimal_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_path = tmp_path / "uninstall-report.json"
    monkeypatch.setenv("ATC_PACKAGED_SMOKE", "1")
    monkeypatch.setattr(desktop, "_uninstall", lambda *_args, **_kwargs: 0)

    assert desktop.main(["--packaged-smoke-uninstall", str(report_path)]) == 0
    assert json.loads(report_path.read_text(encoding="utf-8")) == {
        "uninstalled": True,
        "vault_preserved": True,
    }


def test_frozen_core_startup_contains_manifest_parser_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[bool] = []

    def fail_closed() -> bool:
        raise ManifestError("invalid release version")

    monkeypatch.setattr(
        "allthecontext.windows_update_helper.ensure_recovery_before_core",
        fail_closed,
    )
    monkeypatch.setattr(
        "allthecontext.windows_update_helper.record_startup_recovery_parser_failure",
        lambda: recorded.append(True),
    )

    assert main(["--core"]) == 0
    assert recorded == [True]


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("programming failure"), SystemExit(86), KeyboardInterrupt("interrupted")],
)
def test_frozen_core_startup_does_not_swallow_unexpected_failures(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    def fail_closed() -> bool:
        raise failure

    monkeypatch.setattr(
        "allthecontext.windows_update_helper.ensure_recovery_before_core",
        fail_closed,
    )

    with pytest.raises(type(failure), match=str(failure)):
        main(["--core"])


def test_graphical_install_failure_is_reported_with_retry_and_diagnostics(
    tmp_path: Path, monkeypatch
) -> None:
    runtime = RuntimeCommand(tmp_path / "AllTheContextSetup.exe")
    diagnostics_path = tmp_path / "desktop-error.json"
    prompts: list[tuple[str, str]] = []
    monkeypatch.setattr("allthecontext.desktop.RuntimeCommand.current", lambda: runtime)
    monkeypatch.setattr(
        "allthecontext.desktop.prepare_installed_runtime",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("shortcut registration failed")),
    )
    monkeypatch.setattr(
        "allthecontext.desktop._write_failure_diagnostics",
        lambda _error: diagnostics_path,
    )
    monkeypatch.setattr(
        "allthecontext.desktop.messagebox.askretrycancel",
        lambda title, detail: prompts.append((title, detail)) or False,
    )

    assert main([]) == 1
    assert prompts
    assert "shortcut registration failed" in prompts[0][1]
    assert str(diagnostics_path) in prompts[0][1]
    assert "no local context was deleted" in prompts[0][1]


def test_uninstall_cleanup_failure_never_reports_false_success(tmp_path: Path, monkeypatch) -> None:
    config = CoreConfig.in_directory(tmp_path / "core")
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    monkeypatch.setattr("allthecontext.desktop.messagebox.askyesno", lambda *_args: True)
    successes: list[str] = []
    monkeypatch.setattr(
        "allthecontext.desktop.messagebox.showinfo",
        lambda title, _detail: successes.append(title),
    )

    class NoEdge:
        def __init__(self, _config: CoreConfig) -> None:
            pass

        def state(self) -> None:
            return None

        def material(self) -> None:
            return None

    monkeypatch.setattr("allthecontext.desktop.EdgeConnectionStore", NoEdge)
    monkeypatch.setattr(
        "allthecontext.desktop._stop_installed_core_for_upgrade",
        lambda: (_ for _ in ()).throw(OSError("running process could not stop")),
    )
    scheduled: list[Path] = []
    monkeypatch.setattr(
        "allthecontext.desktop._schedule_windows_install_removal",
        lambda path: scheduled.append(path),
    )

    with pytest.raises(RuntimeError, match="Local uninstall cleanup did not finish"):
        _uninstall(RuntimeCommand(tmp_path / "AllTheContext.exe"))

    assert not successes
    assert not scheduled


def test_uninstall_keeps_app_when_client_configuration_cannot_be_cleaned(
    tmp_path: Path, monkeypatch
) -> None:
    config = CoreConfig.in_directory(tmp_path / "core")
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    monkeypatch.setattr("allthecontext.desktop.messagebox.askyesno", lambda *_args: True)
    successes: list[str] = []
    monkeypatch.setattr(
        "allthecontext.desktop.messagebox.showinfo",
        lambda title, _detail: successes.append(title),
    )

    class NoEdge:
        def __init__(self, _config: CoreConfig) -> None:
            pass

        def state(self) -> None:
            return None

        def material(self) -> None:
            return None

    monkeypatch.setattr("allthecontext.desktop.EdgeConnectionStore", NoEdge)
    monkeypatch.setattr("allthecontext.desktop._stop_installed_core_for_upgrade", lambda: None)
    monkeypatch.setattr(
        "allthecontext.desktop.plan_managed_client_cleanup",
        lambda: (_ for _ in ()).throw(ValueError("Codex config.toml is malformed")),
    )
    later_cleanup: list[str] = []
    monkeypatch.setattr(
        "allthecontext.desktop.apply_managed_client_cleanup",
        lambda _plan: later_cleanup.append("client configs"),
    )
    monkeypatch.setattr(
        "allthecontext.desktop.remove_application_entrypoints",
        lambda: later_cleanup.append("entrypoints"),
    )
    monkeypatch.setattr(
        "allthecontext.desktop._schedule_windows_install_removal",
        lambda _path: later_cleanup.append("delete"),
    )

    with pytest.raises(RuntimeError, match=r"Codex config\.toml is malformed"):
        _uninstall(RuntimeCommand(tmp_path / "AllTheContext.exe"))

    assert not successes
    assert not later_cleanup


def test_uninstall_revokes_managed_ai_clients_and_deletes_their_credentials(
    tmp_path: Path, monkeypatch
) -> None:
    config = CoreConfig.in_directory(tmp_path / "core")
    store = CoreStore(config.database_path)
    store.initialize_vault()
    codex, _ = store.create_client(ClientCreate(name=CODEX_CLIENT_NAME, scopes=["context:read"]))
    claude, _ = store.create_client(ClientCreate(name=CLAUDE_CLIENT_NAME, scopes=["context:read"]))
    unrelated, _ = store.create_client(
        ClientCreate(name="User-managed integration", scopes=["context:read"])
    )
    fallback = DevelopmentFileCredentialStore(config.data_dir / "credentials.development.json")
    for client in (codex, claude, unrelated):
        fallback.set(f"client:{client.id}", f"token-for-{client.id}")

    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    monkeypatch.setattr("allthecontext.desktop.messagebox.askyesno", lambda *_args: True)
    monkeypatch.setattr("allthecontext.desktop.messagebox.showinfo", lambda *_args: None)
    monkeypatch.setattr("allthecontext.desktop._stop_installed_core_for_upgrade", lambda: None)
    monkeypatch.setattr("allthecontext.desktop.plan_managed_client_cleanup", lambda: ())
    monkeypatch.setattr("allthecontext.desktop.apply_managed_client_cleanup", lambda _plan: None)
    monkeypatch.setattr("allthecontext.desktop.remove_user_startup", lambda: None)
    monkeypatch.setattr("allthecontext.desktop.remove_application_entrypoints", lambda: None)
    scheduled: list[Path] = []
    monkeypatch.setattr(
        "allthecontext.desktop._schedule_windows_install_removal",
        lambda path: scheduled.append(path),
    )
    monkeypatch.setattr(
        "allthecontext.desktop_setup.KeyringCredentialStore.delete", lambda *_args: None
    )
    monkeypatch.setattr(
        "allthecontext.desktop_setup.KeyringCredentialStore.get", lambda *_args: None
    )

    class NoEdge:
        def __init__(self, _config: CoreConfig) -> None:
            pass

        def state(self) -> None:
            return None

        def material(self) -> None:
            return None

    monkeypatch.setattr("allthecontext.desktop.EdgeConnectionStore", NoEdge)

    assert _uninstall(RuntimeCommand(tmp_path / "AllTheContext.exe")) == 0

    clients = {str(item["id"]): item for item in store.list_clients()}
    assert clients[codex.id]["revoked"] is True
    assert clients[claude.id]["revoked"] is True
    assert clients[unrelated.id]["revoked"] is False
    assert fallback.get(f"client:{codex.id}") is None
    assert fallback.get(f"client:{claude.id}") is None
    assert fallback.get(f"client:{unrelated.id}") is not None
    assert scheduled == [tmp_path]


def test_legacy_upgrade_uses_and_revokes_a_one_time_credential(tmp_path: Path, monkeypatch) -> None:
    config = CoreConfig.in_directory(tmp_path / "core")
    store = CoreStore(config.database_path)
    store.initialize_vault()
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    states = iter((CoreProbe.UNVERIFIED, CoreProbe.UNREACHABLE))
    monkeypatch.setattr("allthecontext.desktop.probe_core", lambda _config: next(states))
    observed_tokens: list[str] = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_urlopen(request: urllib.request.Request, **_kwargs: object) -> Response:
        authorization = request.get_header("Authorization")
        assert authorization is not None
        token = authorization.removeprefix("Bearer ")
        principal = store.authenticate(token)
        assert principal is not None
        assert principal.name == "All The Context one-time upgrade"
        observed_tokens.append(token)
        return Response()

    monkeypatch.setattr("allthecontext.desktop.urllib.request.urlopen", fake_urlopen)

    _stop_installed_core_for_upgrade()

    assert len(observed_tokens) == 1
    assert store.authenticate(observed_tokens[0]) is None


def test_upgrade_refuses_an_invalid_proof_when_identity_exists(tmp_path: Path, monkeypatch) -> None:
    config = CoreConfig.in_directory(tmp_path / "core")
    store = CoreStore(config.database_path)
    store.initialize_vault()
    ensure_instance_secret(config)
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr(
        "allthecontext.desktop.probe_core",
        lambda _config: CoreProbe.UNVERIFIED,
    )
    called: list[bool] = []
    monkeypatch.setattr(
        "allthecontext.desktop.urllib.request.urlopen",
        lambda *_args, **_kwargs: called.append(True),
    )

    with pytest.raises(RuntimeError, match="did not send it a credential"):
        _stop_installed_core_for_upgrade()

    assert not called


@pytest.mark.parametrize("corrupt_database", [False, True])
def test_uninstall_decommissions_edge_before_optional_core_identity_cleanup(
    tmp_path: Path, monkeypatch, corrupt_database: bool
) -> None:
    config = CoreConfig.in_directory(tmp_path / "core")
    config.data_dir.mkdir(parents=True)
    if corrupt_database:
        config.database_path.write_bytes(b"not a sqlite database")
    managed_client_id = "configured-client-from-removed-mcp-block"
    fallback = DevelopmentFileCredentialStore(config.data_dir / "credentials.development.json")
    fallback.set(f"client:{managed_client_id}", "configured-client-token")
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    codex_config = codex_home / "config.toml"
    managed_config = (
        "# BEGIN All The Context managed MCP\n"
        "[mcp_servers.all_the_context]\n"
        'command = "AllTheContextMCP.exe"\n'
        f'env = {{ ATC_CLIENT_ID = "{managed_client_id}", '
        'ATC_CLIENT_TOKEN = "configured-client-token" }\n'
        "# END All The Context managed MCP\n"
    )
    codex_config.write_text(managed_config, encoding="utf-8")
    codex_backup = codex_home / "config.toml.atc-backup-existing"
    codex_backup.write_text(managed_config, encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("ATC_CLAUDE_CONFIG", str(tmp_path / "missing-claude.json"))
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    monkeypatch.setattr("allthecontext.desktop.messagebox.askyesno", lambda *_args: True)
    information: list[str] = []
    monkeypatch.setattr(
        "allthecontext.desktop.messagebox.showinfo",
        lambda _title, detail: information.append(detail),
    )
    monkeypatch.setattr("allthecontext.desktop._stop_installed_core_for_upgrade", lambda: None)
    monkeypatch.setattr("allthecontext.desktop.remove_user_startup", lambda: None)
    monkeypatch.setattr("allthecontext.desktop.remove_application_entrypoints", lambda: None)
    scheduled: list[Path] = []
    monkeypatch.setattr(
        "allthecontext.desktop._schedule_windows_install_removal",
        lambda path: scheduled.append(path),
    )
    monkeypatch.setattr(
        "allthecontext.desktop_setup.KeyringCredentialStore.delete", lambda *_args: None
    )
    monkeypatch.setattr(
        "allthecontext.desktop_setup.KeyringCredentialStore.get", lambda *_args: None
    )

    class FakeConnections:
        def __init__(self, actual_config: CoreConfig) -> None:
            assert actual_config == config

        def state(self) -> object:
            return object()

    decommissioned: list[object] = []
    monkeypatch.setattr("allthecontext.desktop.EdgeConnectionStore", FakeConnections)
    monkeypatch.setattr(
        "allthecontext.desktop.decommission_edge_connection",
        lambda connections: decommissioned.append(connections),
    )

    assert _uninstall(RuntimeCommand(tmp_path / "AllTheContext.exe")) == 0
    assert scheduled == [tmp_path]
    assert len(decommissioned) == 1
    assert information
    assert ("internal AI client rows could not be revoked" in information[0]) is corrupt_database
    assert fallback.get(f"client:{managed_client_id}") is None
    assert "all_the_context" not in codex_config.read_text(encoding="utf-8")
    assert "configured-client-token" not in codex_backup.read_text(encoding="utf-8")


def test_uninstall_blocks_when_remote_edge_cannot_be_verified(tmp_path: Path, monkeypatch) -> None:
    config = CoreConfig.in_directory(tmp_path / "core")
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    answers = iter([True, False])
    monkeypatch.setattr("allthecontext.desktop.messagebox.askyesno", lambda *_args: next(answers))
    errors: list[str] = []
    monkeypatch.setattr(
        "allthecontext.desktop.messagebox.showerror",
        lambda _title, detail: errors.append(detail),
    )

    class FakeConnections:
        def __init__(self, _config: CoreConfig) -> None:
            pass

        def state(self) -> object:
            return object()

    monkeypatch.setattr("allthecontext.desktop.EdgeConnectionStore", FakeConnections)
    monkeypatch.setattr(
        "allthecontext.desktop.decommission_edge_connection",
        lambda _connections: (_ for _ in ()).throw(RuntimeError("Edge is offline")),
    )
    cleanup_called: list[bool] = []
    monkeypatch.setattr(
        "allthecontext.desktop._stop_installed_core_for_upgrade",
        lambda: cleanup_called.append(True),
    )

    result = _uninstall(RuntimeCommand(tmp_path / "AllTheContext.exe"))

    assert result == 1
    assert not cleanup_called
    assert errors and "recovery information were kept" in errors[0]


def test_uninstall_can_forget_edge_only_after_manual_host_deletion(
    tmp_path: Path, monkeypatch
) -> None:
    config = CoreConfig.in_directory(tmp_path / "core")
    monkeypatch.setattr("allthecontext.desktop.CoreConfig.default", lambda: config)
    monkeypatch.setattr("allthecontext.desktop.platform.system", lambda: "Windows")
    monkeypatch.setattr("allthecontext.desktop.sys.frozen", True, raising=False)
    answers = iter([True, True])
    monkeypatch.setattr("allthecontext.desktop.messagebox.askyesno", lambda *_args: next(answers))
    monkeypatch.setattr("allthecontext.desktop.messagebox.showinfo", lambda *_args: None)
    monkeypatch.setattr("allthecontext.desktop._stop_installed_core_for_upgrade", lambda: None)
    monkeypatch.setattr("allthecontext.desktop.plan_managed_client_cleanup", lambda: ())
    monkeypatch.setattr("allthecontext.desktop.apply_managed_client_cleanup", lambda _plan: None)
    monkeypatch.setattr("allthecontext.desktop.remove_user_startup", lambda: None)
    monkeypatch.setattr("allthecontext.desktop.remove_application_entrypoints", lambda: None)
    monkeypatch.setattr("allthecontext.desktop._schedule_windows_install_removal", lambda _p: None)

    reset_called: list[bool] = []

    class FakeConnections:
        def __init__(self, _config: CoreConfig) -> None:
            pass

        def reset(self) -> None:
            reset_called.append(True)

    monkeypatch.setattr("allthecontext.desktop.EdgeConnectionStore", FakeConnections)
    monkeypatch.setattr(
        "allthecontext.desktop.decommission_edge_connection",
        lambda _connections: (_ for _ in ()).throw(RuntimeError("Edge is offline")),
    )

    result = _uninstall(RuntimeCommand(tmp_path / "AllTheContext.exe"))

    assert result == 0
    assert reset_called == [True]


def test_decommission_blocks_orphaned_edge_credential() -> None:
    reset_called: list[bool] = []

    class OrphanedMaterial:
        def state(self) -> None:
            return None

        def material(self) -> object:
            return object()

        def reset(self) -> None:
            reset_called.append(True)

    with pytest.raises(RuntimeError, match="connection state is missing"):
        decommission_edge_connection(OrphanedMaterial())  # type: ignore[arg-type]

    assert not reset_called


def test_decommission_blocks_connected_state_without_credential() -> None:
    reset_called: list[bool] = []

    class ConnectedState:
        edge_url = "https://edge.example.test"

    class OrphanedState:
        def state(self) -> ConnectedState:
            return ConnectedState()

        def material(self) -> None:
            return None

        def reset(self) -> None:
            reset_called.append(True)

    with pytest.raises(RuntimeError, match="credentials are unavailable"):
        decommission_edge_connection(OrphanedState())  # type: ignore[arg-type]

    assert not reset_called


def test_decommission_preserves_unpaired_state_until_host_deletion_is_confirmed() -> None:
    reset_called: list[bool] = []

    class PreparedState:
        edge_url = None

    class PreparedConnection:
        def state(self) -> PreparedState:
            return PreparedState()

        def material(self) -> object:
            return object()

        def reset(self) -> None:
            reset_called.append(True)

    with pytest.raises(RuntimeError, match="cannot verify whether a hosted service was deployed"):
        decommission_edge_connection(PreparedConnection())  # type: ignore[arg-type]

    assert not reset_called


@pytest.mark.parametrize("callback", ["refresh", "registration"])
@pytest.mark.parametrize(
    "error_kind", ["no_errno", "unmapped_errno", "registration_guard", "runtime"]
)
def test_packaged_update_entrypoint_failure_after_successful_bootstrap_is_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    callback: str,
    error_kind: str,
) -> None:
    """Exercise real prepare/install flow; inner bootstrap cannot see a later error."""
    from allthecontext import windows_bootstrap_install as bootstrap
    from allthecontext.application_install import WindowsRegistrationError

    config = CoreConfig.in_directory(tmp_path / "data")
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    targets = bootstrap.canonical_targets(install_dir)
    sources = dict(targets)
    if callback == "registration":
        source_dir = tmp_path / "replacement"
        source_dir.mkdir()
        sources = {role: source_dir / path.name for role, path in targets.items()}
    for role, path in sources.items():
        path.write_bytes(role.encode("ascii"))
    runtime = RuntimeCommand(
        sources["main"],
        mcp_executable=sources["mcp"],
        update_executable=sources["updater"],
        recovery_executable=sources["recovery"],
    )
    monkeypatch.setenv("ATC_INSTALL_DIR", str(install_dir))
    monkeypatch.setenv("ATC_UPDATE_OPERATION", "a" * 24)
    monkeypatch.setenv("ATC_UPDATE_ATTEMPT", "b" * 32)
    monkeypatch.setattr(desktop.CoreConfig, "default", lambda: config)
    monkeypatch.setattr(desktop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(desktop.sys, "frozen", True, raising=False)
    monkeypatch.setattr(desktop.RuntimeCommand, "current", lambda: runtime)
    monkeypatch.setattr(desktop, "probe_core", lambda _config: CoreProbe.UNREACHABLE)
    monkeypatch.setattr(desktop, "_stop_installed_core_for_upgrade", lambda: None)
    monkeypatch.setattr(
        desktop,
        "runtime_build_identity",
        lambda **_: make_build_identity(
            version=allthecontext.__version__,
            platform_name="windows",
            architecture="x86_64",
            source_commit="c" * 40,
        ),
    )
    canary = "private-path-and-token-must-not-escape"
    failure = {
        "registration_guard": WindowsRegistrationError("registration_target_changed"),
        "runtime": RuntimeError(canary),
        "unmapped_errno": OSError(9876, canary),
        "no_errno": OSError(canary),
    }[error_kind]
    events: list[str] = []
    original_install = bootstrap.install_windows_components

    def observed_install(*args, **kwargs):
        result = original_install(*args, **kwargs)
        events.append("bootstrap_returned")
        assert all(targets[role].read_bytes() == role.encode("ascii") for role in targets)
        return result

    def fail_entrypoint(*_args):
        assert events == ["bootstrap_returned"]
        events.append(callback)
        raise failure

    monkeypatch.setattr(bootstrap, "install_windows_components", observed_install)
    monkeypatch.setattr(desktop, "application_entrypoints_need_refresh", fail_entrypoint)
    monkeypatch.setattr(desktop, "install_application_entrypoints", fail_entrypoint)
    report = config.data_dir / "updates" / "transactions" / ("a" * 24) / "apply-report.json"
    assert _apply_packaged_update(str(report)) == 1
    assert events == ["bootstrap_returned", callback]
    assert json.loads(report.read_text(encoding="utf-8")) == {
        "attempt": "b" * 32,
        "code": "entrypoint_registration_failed",
        "phase": "entrypoint_registration",
        "status": "failed",
    }
    captured = capsys.readouterr()
    assert canary not in report.read_text(encoding="utf-8") + captured.out + captured.err
    assert not list(report.parent.glob("*.atc-new"))


def test_packaged_update_does_not_register_entrypoints_twice_after_bootstrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bootstrap owns the one post-commit registration call."""
    from allthecontext import windows_bootstrap_install as bootstrap
    from allthecontext.application_install import WindowsRegistrationError

    config = CoreConfig.in_directory(tmp_path / "data")
    install_dir = tmp_path / "installed"
    install_dir.mkdir()
    targets = bootstrap.canonical_targets(install_dir)
    source_dir = tmp_path / "replacement"
    source_dir.mkdir()
    sources = {role: source_dir / path.name for role, path in targets.items()}
    for role, path in sources.items():
        path.write_bytes(role.encode("ascii"))
    runtime = RuntimeCommand(
        sources["main"],
        mcp_executable=sources["mcp"],
        update_executable=sources["updater"],
        recovery_executable=sources["recovery"],
    )
    monkeypatch.setenv("ATC_INSTALL_DIR", str(install_dir))
    monkeypatch.setenv("ATC_UPDATE_OPERATION", "a" * 24)
    monkeypatch.setenv("ATC_UPDATE_ATTEMPT", "b" * 32)
    monkeypatch.setattr(desktop.CoreConfig, "default", lambda: config)
    monkeypatch.setattr(desktop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(desktop.sys, "frozen", True, raising=False)
    monkeypatch.setattr(desktop.RuntimeCommand, "current", lambda: runtime)
    monkeypatch.setattr(desktop, "probe_core", lambda _config: CoreProbe.UNREACHABLE)
    monkeypatch.setattr(desktop, "_stop_installed_core_for_upgrade", lambda: None)
    monkeypatch.setattr(
        desktop,
        "runtime_build_identity",
        lambda **_: make_build_identity(
            version=allthecontext.__version__,
            platform_name="windows",
            architecture="x86_64",
            source_commit="c" * 40,
        ),
    )

    registration_calls: list[Path] = []

    def register_once(target: Path) -> None:
        registration_calls.append(target)
        if len(registration_calls) == 2:
            raise WindowsRegistrationError("registration_target_changed")

    monkeypatch.setattr(desktop, "install_application_entrypoints", register_once)
    report = config.data_dir / "updates" / "transactions" / ("a" * 24) / "apply-report.json"

    assert _apply_packaged_update(str(report)) == 0
    assert registration_calls == [install_dir / "AllTheContext.exe"]
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["status"] == "installed"
    assert payload["version"] == allthecontext.__version__
    assert payload["application"] == str(install_dir / "AllTheContext.exe")
    assert payload["mcp"] == str(install_dir / "AllTheContextMCP.exe")
    assert payload["recovery"] == str(install_dir / "AllTheContextRecovery.exe")
    assert payload["update_helper"] == str(install_dir / "AllTheContextUpdater.exe")
