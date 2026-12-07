"""Portable & installed-wheel acceptance tests for optional GitHub connectivity and offline resilience."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core import github_integration as integration
from auto_pm.application.core import release_ship
from auto_pm.application.core.agent_worktree_service import (
    AgentWorktreeError,
    AgentWorktreeService,
    StationRefusedError,
)
from auto_pm.application.core.gate_task_service import GateCandidate, GitHubGateExecutor
from auto_pm.infrastructure.gate_task_store import GateAttempt
from auto_pm.ui.cli.__main__ import cli


def _git(repo: Path, *args: str) -> None:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"}
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _init_git_repo(root: Path, *, origin: str | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Synthetic Owner")
    _git(root, "config", "user.email", "owner@example.invalid")
    (root / "README.md").write_bytes(b"# Synthetic\n")
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "init synthetic repo")
    if origin is not None:
        _git(root, "remote", "add", "origin", origin)
    return root


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "work"
    (root / ".git").mkdir(parents=True)
    config = tmp_path / "config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    return root


def test_explicit_setting_takes_precedence_without_touching_legacy(workspace: Path) -> None:
    assert not integration.github_enabled(workspace)
    legacy = workspace / integration.LEGACY
    legacy.parent.mkdir(parents=True)
    payload = '{"mode":"开"}'.encode()
    legacy.write_bytes(payload)
    assert integration.github_enabled(workspace)

    integration.save_github_enabled(workspace, False)
    assert not integration.github_enabled(workspace)
    assert legacy.read_bytes() == payload
    assert not integration.github_enabled(workspace.parent)


def test_legacy_off_and_malformed_json_fail_closed_read_only(workspace: Path) -> None:
    legacy = workspace / integration.LEGACY
    legacy.parent.mkdir(parents=True)

    off_payload = '{"mode":"关"}'.encode()
    legacy.write_bytes(off_payload)
    assert integration.github_preference(workspace) is False
    assert not integration.github_enabled(workspace)
    assert legacy.read_bytes() == off_payload

    bad_payload = b"{not-json"
    legacy.write_bytes(bad_payload)
    assert integration.github_preference(workspace) is False
    assert not integration.github_enabled(workspace)
    assert legacy.read_bytes() == bad_payload


@pytest.mark.parametrize(
    "remote",
    [
        "https://wrong.example/u/repo.git",
        "https://github.com.evil.example/u/repo.git",
        "https://user:secret@github.com/u/repo.git",
        "https://github.com/../repo",
    ],
    ids=["other-host", "wrong-domain", "credentials", "dot-path"],
)
def test_invalid_origin_never_reaches_github(
    workspace: Path, remote: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration.save_github_enabled(workspace, True)

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args[0] == "git"
        return subprocess.CompletedProcess(args, 0, remote, "")

    monkeypatch.setattr("auto_pm.application.core.github_integration.subprocess.run", fake_run)
    state, message = integration.probe_github(workspace)
    assert state == "unconfigured"
    assert "secret" not in message


def test_unconfigured_workspace_makes_no_github_probe_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))

    plain = tmp_path / "plain-folder"
    plain.mkdir()
    git_only = tmp_path / "git-no-origin"
    (git_only / ".git").mkdir(parents=True)

    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        assert args[0] == "git", f"Unexpected non-git probe: {args}"
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr("auto_pm.application.core.github_integration.subprocess.run", fake_run)
    assert not integration.github_enabled(plain)
    assert integration.probe_github(plain)[0] == "unconfigured"
    assert calls == []
    assert list(plain.iterdir()) == []

    assert not integration.github_enabled(git_only)
    assert integration.probe_github(git_only)[0] == "unconfigured"
    assert all(call[0] == "git" for call in calls)
    assert not config.parent.exists()


def test_default_checks_configured_origin_without_persisting(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "git":
            return subprocess.CompletedProcess(args, 0, "git@github.com:Owner/repo.git", "")
        assert args == ["gh", "api", "--hostname", "github.com", "repos/Owner/repo", "--jq", ".full_name"]
        return subprocess.CompletedProcess(args, 0, "owner/repo", "")

    monkeypatch.setattr("auto_pm.application.core.github_integration.subprocess.run", fake_run)
    assert integration.github_enabled(workspace)
    state, message = integration.probe_github(workspace)
    assert state == "connected"
    assert "未核验远端门禁" in message
    assert integration.github_preference(workspace) is None


def test_manual_offline_blocks_remote_cli_and_preserves_gate_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    repo = _init_git_repo(tmp_path / "repo", origin="https://github.com/example/synthetic.git")
    # Provide minimal registered project anchor so runtime-identity check passes and PR CLI reaches the offline guard.
    (repo / ".copier-answers.yml").write_text(
        json.dumps(
            {"project_id": "SW-2099-901", "project_name": "Synthetic", "stack": "python", "business_line": "SW"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    reg = repo / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": "SW-2099-901", "project_root": ".", "development_root": "."}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    integration.save_github_enabled(repo, False)

    # First verify probe_github itself spawns zero subprocesses of any kind.
    with monkeypatch.context() as strict_ctx:
        def forbid_any(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            pytest.fail(f"Unexpected subprocess while manual offline: {args}")

        strict_ctx.setattr("auto_pm.application.core.github_integration.subprocess.run", forbid_any)
        assert not integration.github_enabled(repo)
        state, message = integration.probe_github(repo)
        assert state == "disabled"
        assert "未核验远端门禁" in message

    # For CLI/service checks that read local git metadata, forbid any GitHub or remote-git subprocess.
    real_run = subprocess.run

    def forbid_remote(args: list[str], *pos: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd = [str(part) for part in args] if isinstance(args, (list, tuple)) else [str(args)]
        if cmd[:1] == ["gh"] or (
            cmd[:1] == ["git"] and any(op in cmd for op in ("fetch", "push", "pull", "ls-remote"))
        ):
            pytest.fail(f"Unexpected remote subprocess while manual offline: {cmd}")
        return real_run(args, *pos, **kwargs)

    monkeypatch.setattr(subprocess, "run", forbid_remote)
    assert AgentWorktreeService(repo, measure_size=False)._github_off() is True

    # GitHubGateExecutor must not call gh and must never fabricate passage when offline.
    attempt = GateAttempt(
        id="ATT-1",
        key="KEY-1",
        number=1,
        backend="github",
        state="queued",
        handle="42",
        detail="existing detail",
        approval="",
    )
    candidate = GateCandidate(
        commit="b" * 40,
        tree="c" * 40,
        base="a" * 40,
        manifest="d" * 64,
        policy="gate-full-v1",
        tier="L3",
    )
    gate_exec = GitHubGateExecutor(repo)
    launched = gate_exec.launch(attempt, candidate)
    assert launched.state == "unavailable"
    inspected = gate_exec.inspect(attempt, candidate)
    assert inspected.state == "queued"
    assert inspected.handle == "42"
    assert inspected.detail == "existing detail"

    # CLI commands (`release ship`, `pr ready`, `pr open`) refuse cleanly without touching GitHub.
    runner = CliRunner()
    shipped = runner.invoke(cli, ["-w", str(repo), "release", "ship", "HEAD", "--json"])
    assert shipped.exit_code == 2, shipped.output
    report = json.loads(shipped.output)
    assert report["gate"]["state"] == "disabled"
    assert report["can_switch"] is False
    assert report["deployed"] is False

    pr_ready = runner.invoke(cli, ["-w", str(repo), "pr", "ready", "1"])
    assert pr_ready.exit_code != 0
    assert integration.DISABLED in pr_ready.output

    pr_open = runner.invoke(cli, ["-w", str(repo), "pr", "open", "codex", "one", "--task-card", "card.md"])
    assert pr_open.exit_code != 0
    assert integration.DISABLED in pr_open.output


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _FailingGitHubPort:
    def __init__(self, error_text: str) -> None:
        self._error_text = error_text

    def gate_runs(self, commit: str) -> list[dict[str, Any]]:
        raise OSError(self._error_text)

    def download_verdict(self, run_id: int, commit: str, dest: Path) -> Path | None:
        raise OSError(self._error_text)


def test_fault_a_ordinary_network_reachable_while_github_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault (a): ordinary HTTP succeeds while GitHub fails; never misreport whole-machine offline."""
    config = tmp_path / "config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    repo = _init_git_repo(tmp_path / "fault-a", origin="https://github.com/example/synthetic.git")

    server = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
            assert resp.status == 200
            assert resp.read() == b"ok"

        for mode in ("timeout", "tls-reset"):
            def fake_run(
                args: list[str],
                *,
                failure_mode: str = mode,
                **kwargs: Any,
            ) -> subprocess.CompletedProcess[str]:
                if args[0] == "git":
                    return subprocess.CompletedProcess(args, 0, "https://github.com/example/synthetic.git", "")
                if failure_mode == "timeout":
                    raise subprocess.TimeoutExpired(args, kwargs["timeout"])
                return subprocess.CompletedProcess(
                    args, 1, "", "Get https://api.github.com/repos/example/synthetic: net/http: TLS handshake timeout"
                )

            monkeypatch.setattr("auto_pm.application.core.github_integration.subprocess.run", fake_run)
            state, message = integration.probe_github(repo)
            assert state == "unavailable"
            assert "GitHub" in message
            assert "本地功能照常" in message
            assert "未核验远端门禁" in message
            for misleading in ("整机断网", "电脑断网", "无网络"):
                assert misleading not in message

        failing_port = _FailingGitHubPort("Get https://api.github.com: TLS handshake timeout")
        gate_info, verdict_path = release_ship._gate(
            repo, "a" * 40, "1.3.4-20261207-aaaaaaaaaaaa", failing_port
        )
        assert gate_info["state"] == "error"
        assert verdict_path is None
        ship_report = release_ship.ship(repo, "HEAD", github=failing_port)
        assert ship_report.gate["state"] != "pass"
        assert ship_report.can_switch is False
        assert ship_report.deployed is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_fault_b_machine_completely_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault (b): complete network loss keeps local mode unblocked and never implies remote gates passed."""
    config = tmp_path / "config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    repo = _init_git_repo(tmp_path / "fault-b", origin="https://github.com/example/synthetic.git")

    for mode in ("dns-offline", "os-unreachable"):
        def fake_run(
            args: list[str],
            *,
            failure_mode: str = mode,
            **kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            if args[0] == "git":
                return subprocess.CompletedProcess(args, 0, "https://github.com/example/synthetic.git", "")
            if failure_mode == "os-unreachable":
                raise OSError("Network is unreachable")
            return subprocess.CompletedProcess(
                args, 1, "", "error connecting to api.github.com: dial tcp: lookup api.github.com: no such host"
            )

        monkeypatch.setattr("auto_pm.application.core.github_integration.subprocess.run", fake_run)
        state, message = integration.probe_github(repo)
        assert state == "unavailable"
        assert "本地功能照常" in message
        assert "未核验远端门禁" in message

    failing_port = _FailingGitHubPort("dial tcp: lookup api.github.com: no such host")
    gate_info, verdict_path = release_ship._gate(
        repo, "b" * 40, "1.3.4-20261207-bbbbbbbbbbbb", failing_port
    )
    assert gate_info["state"] == "error"
    assert verdict_path is None
    ship_report = release_ship.ship(repo, "HEAD", github=failing_port)
    assert ship_report.gate["state"] != "pass"
    assert ship_report.can_switch is False
    assert ship_report.deployed is False


def test_fault_a_default_worktree_open_degrades_to_local_baseline_without_manual_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 regression: in default auto mode (configured GitHub origin, NO manual offline, NO --no-fetch),
    an unreachable or timed-out GitHub fetch degrades boundedly to a verifiable local baseline while
    still refusing diverged or missing local baselines.
    """
    config = tmp_path / "config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    repo = _init_git_repo(tmp_path / "auto-worktree", origin="https://github.com/example/synthetic.git")
    (repo / ".copier-answers.yml").write_text(
        json.dumps(
            {"project_id": "SW-2099-904", "project_name": "Synthetic", "stack": "python", "business_line": "SW"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    reg = repo / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": "SW-2099-904", "project_root": ".", "development_root": "."}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "register project for worktree open")

    # Confirm default auto mode: no explicit preference file, GitHub origin enabled.
    assert integration.github_preference(repo) is None
    assert integration.github_enabled(repo) is True

    real_run = subprocess.run
    seen_timeouts: list[float] = []

    def fail_git_fetch(args: list[str], *pos: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd = [str(part) for part in args] if isinstance(args, (list, tuple)) else [str(args)]
        if cmd[:1] == ["git"] and "fetch" in cmd:
            seen_timeouts.append(float(kwargs.get("timeout", 999)))
            if len(seen_timeouts) == 1:
                return subprocess.CompletedProcess(
                    args, 128, "", "fatal: unable to access 'https://github.com/example/synthetic.git/': Failed to connect"
                )
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 10))
        return real_run(args, *pos, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_git_fetch)

    # 1. Service default open (fetch=True, no manual offline) degrades on unreachable GitHub error.
    service = AgentWorktreeService(repo, measure_size=False)
    station_a = service.open("codex", "42")
    assert station_a.path.is_dir()
    assert station_a.branch == "codex/42"
    assert "未同步远端" in station_a.fetch_warning and "未核验远端门禁" in station_a.fetch_warning
    assert seen_timeouts and seen_timeouts[0] <= 10.0

    # 2. Default CLI `worktree open` (without --no-fetch) degrades cleanly on bounded GitHub fetch timeout.
    runner = CliRunner()
    opened = runner.invoke(cli, ["-w", str(repo), "worktree", "open", "claude", "43"])
    assert opened.exit_code == 0, opened.output
    compact_out = "".join(opened.output.splitlines())
    assert "已开工位" in compact_out
    assert "未同步远端" in compact_out and "未核验远端门禁" in compact_out
    assert len(seen_timeouts) >= 2 and all(t <= 10.0 for t in seen_timeouts)

    # 3. Negative guard: when local main and origin/main diverge, offline degradation MUST still refuse.
    _git(repo, "checkout", "-q", "-b", "temp-remote")
    (repo / "remote_only.txt").write_text("remote\n", encoding="utf-8")
    _git(repo, "add", "remote_only.txt")
    _git(repo, "commit", "-qm", "remote commit")
    remote_sha = real_run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", remote_sha)
    _git(repo, "checkout", "-q", "main")
    (repo / "local_only.txt").write_text("local\n", encoding="utf-8")
    _git(repo, "add", "local_only.txt")
    _git(repo, "commit", "-qm", "local diverged commit")
    with pytest.raises(StationRefusedError, match="已分叉"):
        service.open("cursor", "44")

    # 4. Negative guard: when neither local main nor origin/main exists, offline fetch failure MUST still refuse.
    bare_head = _init_git_repo(tmp_path / "no-main-repo", origin="https://github.com/example/synthetic.git")
    _git(bare_head, "branch", "-m", "main", "feature-only")
    with pytest.raises(AgentWorktreeError, match="既没有 main 也没有 origin/main"):
        AgentWorktreeService(bare_head, measure_size=False).open("codex", "45")


def test_full_floor_make_room_skips_auto_cleanup_on_fetch_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the floor is full in default auto mode and remote refresh times out/fails,
    `_make_room` must not auto-remove any existing station; `open` must refuse via capacity limit.
    """
    from auto_pm.application.core.agent_worktree_service import MAX_STATIONS

    config = tmp_path / "config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    repo = _init_git_repo(tmp_path / "full-floor", origin="https://github.com/example/synthetic.git")
    assert integration.github_preference(repo) is None
    assert integration.github_enabled(repo) is True

    service = AgentWorktreeService(repo, measure_size=False)
    # Create one clean, merged session-alias station that provably satisfies every auto-make-room sweep rule.
    alias = "claude-a1b2c3"
    stale_station = service.open(alias, "90", fetch=False)
    (stale_station.path / "merged_work.txt").write_text("done\n", encoding="utf-8")
    _git(stale_station.path, "add", "merged_work.txt")
    _git(stale_station.path, "commit", "-qm", "merged alias work")
    _git(repo, "merge", "--ff-only", stale_station.branch)
    # Mark refs/remotes/origin/main at the same commit so `unpushed == 0` and `_sweep_verdict().remove` is True.
    merged_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", merged_sha)
    assert service._sweep_verdict(service.stations(only=alias)[0], None).remove is True
    # Fill the remaining slots up to MAX_STATIONS so `_make_room` triggers on the next `open`.
    for idx in range(MAX_STATIONS - 1):
        (service.stations_dir / f"filler-{idx}").mkdir(parents=True, exist_ok=True)
    assert service.count() == MAX_STATIONS

    monkeypatch.setattr(service, "stale_aliases", lambda: [(alias, "holder process exited")])

    real_run = subprocess.run
    seen_fetch_timeouts: list[float] = []

    def timeout_fetch(args: list[str], *pos: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd = [str(part) for part in args] if isinstance(args, (list, tuple)) else [str(args)]
        if cmd[:1] == ["git"] and "fetch" in cmd:
            seen_fetch_timeouts.append(float(kwargs.get("timeout", 999)))
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 10))
        return real_run(args, *pos, **kwargs)

    monkeypatch.setattr(subprocess, "run", timeout_fetch)
    with pytest.raises(StationRefusedError, match=f"上限 {MAX_STATIONS}"):
        service.open("codex", "91")

    assert seen_fetch_timeouts and all(t <= 10.0 for t in seen_fetch_timeouts)
    assert stale_station.path.is_dir(), "Full-floor fetch timeout must not auto-remove existing station"
    assert service.count() == MAX_STATIONS


_GUI_PROBE_SCRIPT = r"""
from __future__ import annotations

import importlib.metadata as md
import json
import os
import subprocess
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import qmlContext
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest

from auto_pm.application.core import github_integration
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.ui.qml.bridges.github_integration_bridge import GithubIntegrationBridge

mode = sys.argv[1]
workspace = Path(sys.argv[2])
report_path = Path(sys.argv[3])
PROJECT = "SW-2099-903"


def run_unconfigured() -> None:
    app = QGuiApplication(["gui-github-unconfigured"])
    entry = next(
        e for e in md.distribution("auto-pm").entry_points
        if e.group == "console_scripts" and e.name == "auto-pm"
    )
    gh_calls: list[list[str]] = []
    errors: list[BaseException] = []
    run_probe_process = github_integration.ProbeProcess.run

    def execute(proc, args, **kwargs):
        if args[:1] == ["gh"]:
            gh_calls.append(args)
            raise AssertionError(f"Unconfigured workspace must never invoke gh: {args}")
        return run_probe_process(proc, args, **kwargs)

    def exercise() -> None:
        try:
            (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
            bridge = qmlContext(window).contextProperty("pmCockpitBridge")
            github = bridge.githubIntegration
            for _ in range(200):
                if github.property("state") == "unconfigured":
                    break
                QTest.qWait(20)
            assert github.property("state") == "unconfigured", (github.property("state"), github.property("message"))
            assert not github._retry.isActive(), "Unconfigured workspace must not keep retry timer active"
            assert gh_calls == []
            assert window.close()
        except BaseException as exc:
            errors.append(exc)
            app.quit()

    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(lambda: (errors.append(AssertionError("Unconfigured GUI timed out")), app.quit()))
    try:
        with patch.object(github_integration.ProbeProcess, "run", new=execute):
            QTimer.singleShot(300, exercise)
            watchdog.start(25_000)
            result = entry.load().main(args=["--workspace", str(workspace), "gui", "--debug"], standalone_mode=False)
        assert result in (None, 0), result
        if errors:
            raise errors[0]
    finally:
        watchdog.stop()
    report_path.write_text(json.dumps({"mode": "unconfigured", "gh_calls": len(gh_calls)}), encoding="utf-8")


class _OkHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args) -> None:
        return


def run_configured() -> None:
    app = QGuiApplication(["gui-github-configured"])
    entry = next(
        e for e in md.distribution("auto-pm").entry_points
        if e.group == "console_scripts" and e.name == "auto-pm"
    )
    states: list[str] = []
    errors: list[BaseException] = []
    calls: list[list[str]] = []
    outcome = "connected"
    started, release = Event(), Event()
    real_popen = subprocess.Popen
    run_probe_process = github_integration.ProbeProcess.run
    children: list[subprocess.Popen[str]] = []
    retry_count_at_close = None
    closing_started = None

    server = ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    port = server.server_address[1]
    srv_thread = Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    def execute(proc, args, **kwargs):
        if args[:1] != ["gh"]:
            return run_probe_process(proc, args, **kwargs)
        if outcome == "close":
            return run_probe_process(proc, args, **kwargs)
        calls.append(args)
        assert args == ["gh", "api", "--hostname", "github.com", "repos/example/synthetic", "--jq", ".full_name"]
        assert kwargs["timeout"] <= 7 and kwargs["env"]["GH_PROMPT_DISABLED"] == "1"
        if outcome == "fault-a-timeout":
            started.set()
            release.wait(20)
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if outcome == "fault-b-offline":
            return subprocess.CompletedProcess(
                args, 1, "", "dial tcp: lookup api.github.com: no such host"
            )
        if outcome == "permission":
            return subprocess.CompletedProcess(args, 1, "", "HTTP 401")
        return subprocess.CompletedProcess(args, 0, "example/synthetic\n", "")

    marker = workspace.parent / "child-pid"

    def spawn(args, *positional, **kwargs):
        if args[:1] != ["gh"]:
            return real_popen(args, *positional, **kwargs)
        assert outcome == "close"
        code = (
            "import os, sys, time; from pathlib import Path; "
            "p=Path(sys.argv[1]); t=p.with_suffix('.tmp'); "
            "t.write_text(str(os.getpid()), encoding='ascii'); t.replace(p); "
            "time.sleep(25)"
        )
        interpreter = getattr(sys, "_base_executable", sys.executable) if sys.platform == "win32" else sys.executable
        child = real_popen([interpreter, "-I", "-c", code, str(marker)], *positional, **kwargs)
        children.append(child)
        return child

    def exercise() -> None:
        nonlocal outcome, retry_count_at_close, closing_started
        try:
            (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
            bridge = qmlContext(window).contextProperty("pmCockpitBridge")
            github = bridge.githubIntegration

            def wait_until(condition, timeout_s: float = 15.0):
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    if condition():
                        return
                    QTest.qWait(25)
                    time.sleep(0.01)
                raise AssertionError(
                    str((github.property("state"), github.property("message"), bridge.pending_tasks(), github.pending()))
                )

            def find_item(name: str) -> QQuickItem | None:
                found = window.findChild(QQuickItem, name)
                if found is not None:
                    return found
                def visit(item: QQuickItem) -> QQuickItem | None:
                    if item.objectName() == name:
                        return item
                    for child_item in item.childItems():
                        hit = visit(child_item)
                        if hit is not None:
                            return hit
                    return None
                return visit(window.contentItem())

            def expect_state(expected: str) -> str:
                wait_until(lambda: github.property("state") == expected)
                status = find_item("githubConnectionStatus")
                assert status is not None
                msg = str(github.property("message"))
                assert status.property("text") == msg
                states.append(expected)
                return msg

            def click(name: str) -> None:
                wait_until(
                    lambda: (b := find_item(name)) is not None
                    and b.isEnabled()
                    and b.isVisible()
                    and b.width() > 0
                    and b.height() > 0
                )
                button = find_item(name)
                assert button is not None
                pos = button.mapToScene(button.boundingRect().center())
                QTest.mouseClick(
                    window,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                    QPoint(round(pos.x()), round(pos.y())),
                )

            def assert_local_unblocked() -> None:
                # Optional GitHub probe must never appear in pending_tasks or block workspace switching!
                assert "GithubIntegration" not in bridge.pending_tasks(), bridge.pending_tasks()
                wait_until(lambda: bridge.pending_tasks() == ())
                data = bridge.loadSnapshot()["snapshot"]["projects"]
                assert [card["project_id"] for card in data] == [PROJECT], data

            # 1. Startup probes configured GitHub origin automatically without creating a preference file.
            msg = expect_state("connected")
            assert "未核验远端门禁" in msg
            assert len(calls) == 1 and not github_integration.preference_path(workspace).exists()
            assert_local_unblocked()

            # 2. Fault (a): ordinary HTTP works while GitHub hangs/times out -> local work unblocked, no whole-machine offline claim.
            outcome = "fault-a-timeout"
            click("githubGoOnlineButton")
            wait_until(started.is_set)
            expect_state("checking")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
                assert resp.status == 200
            assert github.pending()
            assert_local_unblocked()
            draft = bridge.createPlanningDraft(PROJECT, "输出状态", "正确显示状态", "ITERATION")
            assert draft["success"], draft
            release.set()
            fault_a_msg = expect_state("unavailable")
            assert "GitHub" in fault_a_msg and "连接超时" in fault_a_msg and "未核验远端门禁" in fault_a_msg
            for misleading in ("整机断网", "电脑断网", "无网络"):
                assert misleading not in fault_a_msg
            assert_local_unblocked()

            # 3. Fault (b): complete network loss -> unavailable, local unblocked, remote gate unverified.
            outcome = "fault-b-offline"
            calls_before_b = len(calls)
            github._retry.timeout.emit()
            wait_until(
                lambda: len(calls) > calls_before_b
                and not github.pending()
                and "未返回可核验仓库" in str(github.property("message"))
            )
            fault_b_msg = expect_state("unavailable")
            assert "未核验远端门禁" in fault_b_msg
            assert_local_unblocked()

            # 4. Permission error -> permission state, then recovery -> connected visibly.
            outcome = "permission"
            github._retry.timeout.emit()
            expect_state("permission")
            outcome = "connected"
            click("githubGoOnlineButton")
            expect_state("connected")

            # 5. Switching to manual offline during an in-flight probe must not resurrect stale results,
            #    and manual offline persists across restart with zero probes.
            outcome = "fault-a-timeout"
            started.clear()
            release.clear()
            click("githubGoOnlineButton")
            wait_until(started.is_set)
            click("githubGoOfflineButton")
            expect_state("disabled")
            count = len(calls)
            release.set()
            QTest.qWait(200)
            expect_state("disabled")
            assert len(calls) == count and not github_integration.github_enabled(workspace)
            assert_local_unblocked()

            reopened = GithubIntegrationBridge(str(workspace), bridge)
            assert reopened.property("state") == "disabled"
            reopened.refresh()
            assert len(calls) == count and not github._retry.isActive() and not reopened._retry.isActive()

            # 6. Re-enable online persists preference=True and recovers visibly.
            outcome = "connected"
            click("githubGoOnlineButton")
            expect_state("connected")
            assert github_integration.github_preference(workspace) is True

            # 7. Normal window close during a live child probe process must reap the child promptly.
            outcome = "close"
            click("githubGoOnlineButton")
            wait_until(lambda: bool(children and marker.is_file() and marker.stat().st_size))
            (child,) = children
            assert int(marker.read_text(encoding="ascii")) == child.pid
            assert child.poll() is None and github.pending()
            assert "GithubIntegration" not in bridge.pending_tasks()
            wait_until(lambda: bridge.pending_tasks() == ())
            retry_count_at_close = len(calls)
            closing_started = time.monotonic()
            assert window.close(), "Normal window close was refused"
            assert not github._retry.isActive() and not github._timer.isActive()
            assert not bridge._snapshot_refresh_timer.isActive()
            github.refresh()
            assert not bridge.startSnapshotRefresh()["accepted"]
        except BaseException as exc:
            errors.append(exc)
            release.set()
            app.quit()

    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(lambda: (errors.append(AssertionError("Configured GUI timed out")), app.quit()))
    try:
        with (
            patch.object(github_integration.ProbeProcess, "run", new=execute),
            patch.object(github_integration.subprocess, "Popen", new=spawn),
        ):
            QTimer.singleShot(350, exercise)
            watchdog.start(60_000)
            result = entry.load().main(args=["--workspace", str(workspace), "gui", "--debug"], standalone_mode=False)
        assert result in (None, 0), result
        if errors:
            raise errors[0]
        (child,) = children
        assert child.poll() is not None, "Probe child survived normal GUI exit"
        assert closing_started is not None and time.monotonic() - closing_started < 3.0
        assert len(calls) == retry_count_at_close
    finally:
        watchdog.stop()
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=3)
        for child in children:
            try:
                child.kill()
                child.wait(timeout=3)
            except OSError:
                pass
    report_path.write_text(
        json.dumps({"mode": "configured", "states": states, "calls": len(calls)}),
        encoding="utf-8",
    )


if mode == "unconfigured":
    run_unconfigured()
else:
    run_configured()
"""


def _child_env(tmp_path: Path) -> dict[str, str]:
    profile = tmp_path / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AUTO_PM_", "CODEX_", "PYTHONHOME"))
    }
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    env.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
    )
    # In uninstalled source checkouts, preserve the import root; in installed wheels, keep clean sys.prefix imports.
    pkg_path = Path(auto_pm.__file__).resolve()
    if not pkg_path.is_relative_to(Path(sys.prefix).resolve()):
        env["PYTHONPATH"] = str(pkg_path.parents[1])
    else:
        env.pop("PYTHONPATH", None)
    return env


def test_installed_gui_offline_online_fault_modes_and_child_reap(tmp_path: Path) -> None:
    """Exercise real default GUI (boss_main.qml) in isolated subprocesses for unconfigured, fault (a)/(b),
    manual offline persistence, online recovery, and child-process reaping on close.
    """
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    script = tmp_path / "gui_probe.py"
    script.write_text(_GUI_PROBE_SCRIPT, encoding="utf-8")
    env = _child_env(tmp_path)

    # Part 1: Unconfigured plain folder -> zero gh calls, stops retry timer.
    plain_ws = tmp_path / "plain-workspace"
    plain_ws.mkdir()
    plain_report = tmp_path / "plain-report.json"
    plain_proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), "unconfigured", str(plain_ws), str(plain_report)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    assert plain_proc.returncode == 0, f"STDOUT:\n{plain_proc.stdout}\nSTDERR:\n{plain_proc.stderr}"
    assert json.loads(plain_report.read_text(encoding="utf-8")) == {"mode": "unconfigured", "gh_calls": 0}

    # Part 2: Configured GitHub workspace -> startup probe, fault (a)/(b), recovery, manual offline, child reap.
    workspace = tmp_path / "项目 和 GitHub"
    _init_git_repo(workspace, origin="https://github.com/example/synthetic.git")
    folder = workspace / "项目"
    folder.mkdir()
    (folder / ".copier-answers.yml").write_text(
        json.dumps(
            {"project_id": "SW-2099-903", "project_name": "合成工程", "stack": "python", "business_line": "SW"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    registry = workspace / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [
                    {
                        "project_id": "SW-2099-903",
                        "project_root": folder.name,
                        "development_root": folder.name,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-qm", "register synthetic project")
    ContinuityStore(workspace).initialize("2026-12-07T00:00:00Z", "1.3.4")

    cfg_report = tmp_path / "configured-report.json"
    cfg_proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), "configured", str(workspace), str(cfg_report)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    assert cfg_proc.returncode == 0, f"STDOUT:\n{cfg_proc.stdout}\nSTDERR:\n{cfg_proc.stderr}"
    summary = json.loads(cfg_report.read_text(encoding="utf-8"))
    assert summary["mode"] == "configured"
    assert summary["states"] == [
        "connected",
        "checking",
        "unavailable",
        "unavailable",
        "permission",
        "connected",
        "disabled",
        "disabled",
        "connected",
    ], summary
