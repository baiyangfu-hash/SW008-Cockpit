"""One real manual order, using disposable local Git, private credentials and CLI/SDK sessions."""

import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.api import CockpitClient
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.desk_access import DeskAccessError, DeskCredentialStore
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.worktree_policy_service import (
    WorktreePolicyError,
    WorktreePolicyService,
)
from auto_pm.contracts.execution_adapter import ExecutionAdapterKind
from auto_pm.contracts.pm_facade import PlanningExecutionGrant
from auto_pm.infrastructure.continuity_store import AGENT_REGISTRY_DDL, ContinuityStore
from auto_pm.ui.cli.__main__ import cli

PID = "SW-2099-086"
PROJECT = PID + "_Fixture"
PIN = "desk-synthetic-owner-2099"


def test_deep_tracked_path_is_visible_to_git_facts_and_verification(tmp_path, monkeypatch):
    """The same tracked file must be seen by every check after checkout on Windows."""
    from auto_pm.application.core.acceptance_runner import execution_environment
    from auto_pm.application.core.evidence_collection_service import EvidenceCollectionService
    from auto_pm.application.core.gate_run_service import child_environment
    from auto_pm.application.core.project_fact_service import ProjectFactService
    from auto_pm.infrastructure.control_root_guard import governed_worktree_snapshot
    from auto_pm.infrastructure.git_timeout import run_git_bounded

    # A green run should not depend on setup-python or the runner enabling long paths.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.longpaths")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    root = tmp_path / "长目录"
    root.mkdir()
    def git(*args):
        return run_git_bounded(["git", "-C", str(root), *args], default_timeout=15, error_cls=RuntimeError,
                               where=root, check=True, capture_output=True).stdout
    git("init", "--quiet")
    config = root / ".git/config"
    initial_config = config.read_bytes()
    part = "synthetic-folder-" + "X" * 28
    path = root.joinpath(*([part] * 6), "工程记录.txt")
    assert len(str(path)) > 260
    path.parent.mkdir(parents=True)
    # This fixture compares a tracked file's exact bytes on every platform.
    (root / ".gitattributes").write_bytes(b"*.txt -text\n")
    path.write_bytes(b"baseline\n")
    git("add", "--", ".gitattributes", path.relative_to(root).as_posix())
    git("-c", "user.name=Synthetic", "-c", "user.email=example@example.invalid", "commit", "-qm", "Fixture")
    path.write_bytes(b"candidate\n")
    relative = path.relative_to(root).as_posix()
    assert tuple(governed_worktree_snapshot(root, root)[2]) == (relative,)
    assert EvidenceCollectionService._git_output(root, "diff", "--name-only", "-z").rstrip("\0") == relative
    project = ProjectFactService(str(root))
    assert len(project._collect_git_fact().status) == 1
    for env in (execution_environment(), child_environment()):
        result = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "-z"], env=env, capture_output=True)
        assert result.returncode == 0 and not result.stderr.strip(), result.stderr
        assert result.stdout == relative.encode() + b"\0"
        if os.name == "nt":
            assert subprocess.check_output(["git", "-C", str(root), "config", "--bool", "--get", "core.longpaths"],
                                           env=env).strip() == b"true"
    assert config.read_bytes() == initial_config
    assert os.environ["GIT_CONFIG_VALUE_0"] == "false"


def test_git_status_with_diagnostics_is_not_a_clean_fact(tmp_path, monkeypatch):
    from auto_pm.application.core import project_fact_service

    def incomplete_status(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"tracked.txt: Filename too long\n")
    reader = project_fact_service.ProjectFactService(str(tmp_path))
    monkeypatch.setattr(project_fact_service.subprocess, "run", incomplete_status)
    with pytest.raises(project_fact_service.ProjectFactError, match="Filename too long"):
        reader._run_git("status", "--porcelain")


def test_old_single_model_card_keeps_original_hash_payload():
    grant = PlanningExecutionGrant(adapter=ExecutionAdapterKind.CODEX, approved_model="model-previous")
    assert grant.model_dump(mode="json") == {"adapter": "codex", "approved_model": "model-previous",
                                             "required_worktree_mode": "ISOLATED", "declared_dirty_paths": []}
    with pytest.raises(ValueError):
        PlanningExecutionGrant(adapter="codex", approved_model="model-previous", allowed_providers=("gemini",))


def test_microtask_discovery_budget_preserves_existing_operation(tmp_path, monkeypatch):
    from pathlib import PureWindowsPath

    from auto_pm.application.core.execution_microtask_service import ExecutionMicrotaskService
    from auto_pm.infrastructure import personal_planning

    base = tmp_path / "Private"
    # Reproduce the recorded focus job's 198-unit private ledger root, including its structural depth.
    padding = 198 - len(str(base).encode("utf-16-le")) // 2 - 1
    if padding > 0:
        base /= "p" * padding
    base.mkdir(parents=True)
    root = tmp_path / "工程"
    root.mkdir()
    monkeypatch.setattr(personal_planning, "personal_state_root", lambda _root: base)
    fits = personal_planning._fits_microtask_discovery
    monkeypatch.setattr(personal_planning, "_fits_microtask_discovery", lambda p: fits(PureWindowsPath(p)))
    operation = "synthetic-microtask"
    original = base / ".auto-pm/microtasks" / hashlib.sha256(operation.encode()).hexdigest()[:24]
    compact = personal_planning.microtask_repository_path(root, operation)
    assert not fits(PureWindowsPath(original)) and fits(PureWindowsPath(compact))
    assert compact.parent == base / "m"
    assert personal_planning.microtask_repository_path(root, operation, recorded=str(original)) == original
    assert personal_planning.microtask_repository_path(root, operation, recorded=str(compact)) == compact
    with pytest.raises(ValueError, match="原操作号"):
        personal_planning.microtask_repository_path(root, "another-operation", recorded=str(compact))
    compact.mkdir(parents=True)
    git = ExecutionMicrotaskService._git_text
    git(compact, "init", "--initial-branch=main")
    git(compact, "config", "core.autocrlf", "false")
    assert git(compact, "config", "--local", "--get", "core.autocrlf") == "false"
    assert not original.exists()


def test_quality_child_git_environment_and_credential_isolation(tmp_path, monkeypatch):
    import sys

    from auto_pm.application.core.evidence_collection_service import EvidenceCollectionService

    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", "synthetic-key-location")
    monkeypatch.setenv("AUTO_PM_EXECUTION_LEASE_TOKEN", "synthetic-token")
    script = (
        "import os, subprocess;"
        "assert 'AUTO_PM_DESK_CREDENTIAL_FILE' not in os.environ and 'AUTO_PM_EXECUTION_LEASE_TOKEN' not in os.environ;"
        "assert os.name != 'nt' or subprocess.check_output(['git','config','--bool','--get','core.longpaths']).strip() == b'true'"
    )
    result = EvidenceCollectionService._run_quality_gate("environment", (sys.executable, "-I", "-c", script), tmp_path, None)
    assert result.exit_code == 0, result.output_summary


def test_locked_session_observes_registration_and_rotation_in_same_transaction(tmp_path, monkeypatch):
    """A writer sees its own uncommitted revocations; it never snapshots the live WAL sidecars."""
    for name in list(os.environ):
        if name.startswith("CODEX_") or name in {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT"}:
            monkeypatch.delenv(name)
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL", "synthetic-key")
    owner = make_key("Owner", PIN, n=1024)
    monkeypatch.setattr(ApprovalProofService, "committed_studio_owner", lambda self: owner)
    def forbid_snapshot(*args):
        raise AssertionError("attempted to snapshot the ledger during a writer transaction")
    monkeypatch.setattr(ContinuityStore, "_read_connection", forbid_snapshot)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(AGENT_REGISTRY_DDL)
        conn.execute("CREATE TABLE desk_provider_credentials(provider TEXT, digest TEXT, owner_key TEXT)")
        conn.execute("INSERT INTO agent_registry VALUES ('gemini','gemini/','active','owner','now','test','','')")
        conn.execute("INSERT INTO desk_provider_credentials VALUES ('gemini',?,?)",
                     (hashlib.sha256(b"synthetic-key").hexdigest(), owner.key_id))
        def authenticate():
            return DeskCredentialStore._session_in_connection(tmp_path, conn, expected_provider="gemini")
        assert conn.in_transaction and authenticate()[0] == "gemini"
        conn.execute("UPDATE agent_registry SET status='retired'")
        with pytest.raises(DeskAccessError, match="会话身份"):
            authenticate()
        conn.execute("UPDATE agent_registry SET status='active'")
        conn.execute("UPDATE desk_provider_credentials SET digest='rotated'")
        with pytest.raises(DeskAccessError, match="访问凭据"):
            authenticate()


def test_approved_manual_order_two_providers_original_run_and_real_checks(tmp_path, monkeypatch):
    # The hosted runner and the managed Linux verification use independent temp volumes.
    root = tmp_path / "shop"
    root.mkdir()
    for k in list(os.environ):
        if k.startswith("CODEX_") or k in {"AUTO_PM_AGENT", "AI_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
                                            "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"}:
            monkeypatch.delenv(k, raising=False)
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    def put(name, value):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")

    git("init", "-q")
    git("config", "user.name", "Synthetic")
    git("config", "user.email", "synthetic@example.invalid")
    put(".gitignore", ".auto-pm/\n__pycache__/\n.pytest_cache/\n")
    put(f"{PROJECT}/.copier-answers.yml", {"project_id": PID, "project_name": "Desk fixture",
                                          "stack": "python", "business_line": "SW"})
    put(f"{PROJECT}/pyproject.toml", '[project]\nname="fixture"\nversion="0.0.1"\n')
    put(f"{PROJECT}/a.py", "VALUE = 0\n")
    put(f"{PROJECT}/b.py", "VALUE = 0\n")
    put(f"{PROJECT}/c.py", "VALUE = 0\n")
    put(f"{PROJECT}/d.py", "VALUE = 0\n")
    put(f"{PROJECT}/test_value.py", 'from b import VALUE\n\n\ndef test_value():\n    assert VALUE == 1\n')
    put("SYS-2026-001_WorkspaceGovernance/workspace_registry.json", {"schema_version": "workspace-registry.v1",
        "projects": [{"project_id": PID, "project_root": PROJECT, "development_root": PROJECT}]})
    vault = "00_Obsidian_Base全局规范文件仓库/"
    put(vault + "S.md", "# Synthetic Python Spec\n")
    put(vault + "spec_registry.json", {"specs": {"TEST-001": {"domain": "python", "lifecycle": "stable",
                                   "version": "1.0.0", "canonical_path": vault + "S.md"}}})
    ApprovalProofService(root).write_working_keys([make_key("Owner", PIN, n=1024)])
    git("add", ".")
    git("commit", "-qm", "Synthetic desk governance")
    store = ContinuityStore(root)
    store.initialize("2026-01-01T00:00:00Z", "fixture")
    # Windows disallows raw SHM snapshot reads while this same process holds a SQLite writer lock.
    original_transaction = ContinuityStore._sqlite_transaction
    original_snapshot = ContinuityStore._acquire_read_snapshot
    desk_writers = set()
    @contextmanager
    def observe_transaction(store, caller, *, initializing):
        with original_transaction(store, caller, initializing=initializing) as connection:
            if caller not in {"reserve_execution_intent", "create_run", "receive_manual_action"}:
                yield connection
                return
            desk_writers.add(store.workspace_root)
            try:
                yield connection
            finally:
                desk_writers.remove(store.workspace_root)
    def check_snapshot(store, path):
        assert store.workspace_root not in desk_writers, "writer tried to snapshot its own ledger"
        return original_snapshot(store, path)
    monkeypatch.setattr(ContinuityStore, "_sqlite_transaction", observe_transaction)
    monkeypatch.setattr(ContinuityStore, "_acquire_read_snapshot", check_snapshot)
    AgentRegistryService(root).register("gemini")
    credentials = {}
    for provider in ("gemini", "claude"):
        credentials[provider] = tmp_path / f"{provider}.key"
        DeskCredentialStore(root).issue_to_file(provider, pin=PIN, destination=credentials[provider])

    runner = CliRunner()
    def cmd(*args, ok=True):
        r = runner.invoke(cli, ["-w", str(root), *args], catch_exceptions=False)
        assert (r.exit_code == 0) == ok, r.output
        return json.loads(r.output)
    def sign(request, name, *extra):
        path = f"{PROJECT}/{name}.py"
        if name == "b":
            extra = ("--scope", f"{PROJECT}/test_value.py", *extra)
        draft = cmd("pm", "plan", "--project-id", PID, "--request-id", request, "--objective", "Record fixture value",
                    "--acceptance", "review fixture value", "--kind", "iteration", "--scope", path, "--declared-dirty", path,
                    "--risk", "wrong synthetic value", "--non-goal", "external hardware", "--allowed-provider", "gemini",
                    "--original-request", "Record fixture value", "--safety-circuit", "否", "--check",
                    "git -C {worktree} diff --check => 0", "--rollback", "restore baseline fixture", *extra)
        return PmFacadeService(root).approve_pending_planning_scope_card(
            request, expected_plan_hash=draft["plan_hash"], approver="", approval_evidence_ref="", approval_pin=PIN)
    def login(actor=None, key=None):
        if not actor:
            monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
            monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)
            return
        monkeypatch.setenv("AUTO_PM_AGENT", actor)
        monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(credentials[key or actor]))
    def desk(request, action, ok=True):
        return cmd("agent", "desk", action, "--project-id", PID, "--request-id", request, ok=ok)
    def focus(mission):
        return MissionSwitchService(root).switch(
            project_id=PID, to_mission_id=mission, reason="Owner chose this order", summary="Save active progress",
            as_owner="", approval_evidence_ref="", approval_pin=PIN)

    req_a, req_b = "REQ-M2B-ALPHA", "REQ-M2B-BETA"
    first = sign(req_a, "a")
    focus(first.mission_id)
    login("gemini")
    start_a = desk(req_a, "claim")
    assert start_a["run_id"]
    login()
    second = sign(req_b, "b")
    assert not store.list_runs(second.work_id, include_terminal=True)
    assert store.get_mission(first.mission_id).state.value == "ACTIVE"
    dependent = sign("REQ-M2B-DEPENDENT", "c", "--requires-work", first.work_id)
    with pytest.raises(RuntimeError, match="前置 Work"):
        focus(dependent.mission_id)
    assert store.get_mission(first.mission_id).state.value == "ACTIVE"
    login("gemini")
    blocked = desk("REQ-M2B-DEPENDENT", "orient")
    assert blocked["next_action"] == "WAIT_FOR_DEPENDENCIES"
    assert blocked["pending_dependencies"][0]["work_id"] == first.work_id
    assert not desk("REQ-M2B-DEPENDENT", "claim", ok=False)["ok"]
    assert not desk(req_b, "claim", ok=False)["ok"]
    login()
    focus(second.mission_id)
    assert store.get_mission(first.mission_id).state.value == "PARKED"
    assert store.get_open_park(first.mission_id).run_id == start_a["run_id"]
    unused = sign("REQ-M2B-UNUSED", "d")
    focus(unused.mission_id)
    assert store.get_mission(second.mission_id).state.value == "AWAITING_APPROVAL"
    assert not store.list_runs(second.work_id, include_terminal=True)
    focus(second.mission_id)
    login("claude")
    assert not desk(req_b, "claim", ok=False)["ok"]
    login("gemini", "claude")
    assert not desk(req_b, "claim", ok=False)["ok"]
    assert not store.list_runs(second.work_id, include_terminal=True)
    login("gemini")
    # Interrupt after the intent is durable, before the workstation and Run exist.
    with monkeypatch.context() as interrupted:
        def stop_allocation(self, plan):
            raise WorktreePolicyError("模拟工位建立前中断")
        interrupted.setattr(WorktreePolicyService, "materialize", stop_allocation)
        assert "模拟工位建立前中断" in desk(req_b, "claim", ok=False)["reason"]
    initial = store.get_execution_intent("desk:" + second.mission_id)
    assert initial and not store.list_runs(second.work_id, include_terminal=True)
    assert not Path(initial.receipt.worktree_path).exists()
    item = desk(req_b, "claim")
    assert (item["run_id"], item["workstation"]) == (initial.receipt.run_id, initial.receipt.worktree_path)
    expected_spec = (root / vault / "S.md").read_bytes().decode("utf-8")
    assert item["specifications"][0]["text"] == expected_spec
    assert expected_spec.splitlines() == ["# Synthetic Python Spec"]
    station = Path(item["workstation"])
    assert station != root and station.is_dir()
    (station / PROJECT / "b.py").write_text("VALUE = 1\n", encoding="utf-8")
    (station / PROJECT / "outside.md").write_text("outside declared manifest", encoding="utf-8")
    assert not desk(req_b, "submit", ok=False)["ok"]
    (station / PROJECT / "outside.md").unlink()
    replay = CockpitClient(root, PID).agent_desk("orient", request_id=req_b)
    assert (replay["run_id"], replay["work_id"], replay["mission_id"]) == (item["run_id"], second.work_id, second.mission_id)
    assert desk(req_b, "claim")["workstation"] == str(station)
    assert len(store.list_runs(second.work_id, include_terminal=True)) == 1
    (station / PROJECT / "b.py").write_text("VALUE = 2\n", encoding="utf-8")
    denied = desk(req_b, "submit", ok=False)
    assert "独立品控拒绝" in denied["reason"]
    retry = desk(req_b, "orient")
    assert retry["run_state"] == "VERIFYING" and retry["next_action"] == "SUBMIT"
    assert (retry["mission_id"], retry["work_id"], retry["run_id"], retry["workstation"]) == (
        second.mission_id, second.work_id, item["run_id"], str(station),
    )
    assert store.latest_checkpoint(item["run_id"]) is None
    (station / PROJECT / "b.py").write_text("VALUE = 1\n", encoding="utf-8")
    receipt = desk(req_b, retry["next_action"].lower())
    assert receipt["mission_state"] == "ACCEPTANCE_PENDING" and receipt["checkpoint_id"]
    assert desk(req_b, "submit")["checkpoint_id"] == receipt["checkpoint_id"]
    accepted = desk(req_b, "orient")
    assert accepted["next_action"] == "AWAIT_HUMAN_ACCEPTANCE" and accepted["checkpoint_id"] == receipt["checkpoint_id"]
    assert len(store.list_runs(second.work_id, include_terminal=True)) == 1 and accepted["run_id"] == item["run_id"]
    assert (root / PROJECT / "b.py").read_text() == "VALUE = 0\n"
    assert "lease_token" not in json.dumps(receipt)


def test_long_job_keeps_credentials_out_of_spec_and_real_worker_child(tmp_path, monkeypatch):
    import sys

    from auto_pm.infrastructure import long_run_core as jobs
    from auto_pm.infrastructure import memory_preflight

    # A synthetic child reports only booleans and one ordinary setting, never any credential value.
    check = (
        "import json, os; "
        "keys = [k.upper() for k in os.environ]; "
        "print(json.dumps([any('LEASE' in k or k.startswith('AUTO_PM_DESK_CREDENTIAL') for k in keys), "
        "os.environ.get('SW008_CHECK_LABEL'), os.environ.get('PYTEST_ADDOPTS')]))"
    )
    for key in ("AUTO_PM_DESK_CREDENTIAL", "AUTO_PM_DESK_CREDENTIAL_FILE", "AUTO_PM_LEASE_TOKEN"):
        monkeypatch.setenv(key, "synthetic-parent-value")
    monkeypatch.setenv("SW008_CHECK_LABEL", "original")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "private-account"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "private-account"))
    overrides = {
        "auto_pm_desk_credential": "synthetic-override-value",
        "AUTO_PM_DESK_CREDENTIAL_FILE": "synthetic-override-location",
        "auto_pm_lease_token": "synthetic-override-lease",
        "SW008_CHECK_LABEL": "approved override",
        "PYTEST_ADDOPTS": "-k synthetic",
    }
    # Delay launching until we restore a pre-fix spec fixture. Exercise the actual worker below.
    monkeypatch.setattr(jobs, "launch_detached", lambda *_args: 1)
    monkeypatch.setattr(memory_preflight, "require_headroom", lambda: None)
    jobs.start(tmp_path, "fixture", [sys.executable, "-I", "-c", check], cwd=tmp_path, env=overrides)
    directory = jobs.run_directory(tmp_path, "fixture")
    spec_file = directory / "spec.json"
    spec = json.loads(spec_file.read_bytes())
    assert spec["env"] == {"SW008_CHECK_LABEL": "approved override", "PYTEST_ADDOPTS": "-k synthetic"}
    spec["env"] = overrides
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", "-B", jobs.__file__, "worker", str(directory)],
        cwd=tmp_path, capture_output=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads((directory / "run.log").read_bytes()) == [False, "approved override", None]
    assert json.loads((directory / "status.json").read_bytes())["state"] == "DONE"


def test_detached_worker_and_guard_environment_excludes_credentials(tmp_path, monkeypatch):
    import sys
    import time

    from auto_pm.infrastructure.long_run_core import launch_detached

    for key in ("AUTO_PM_DESK_CREDENTIAL", "AUTO_PM_DESK_CREDENTIAL_FILE", "AUTO_PM_LEASE_TOKEN"):
        monkeypatch.setenv(key, "synthetic marker")
    monkeypatch.setenv("SW008_CHECK_LABEL", "ordinary value")
    check = (
        "import json, os; print(json.dumps(["
        "'AUTO_PM_DESK_CREDENTIAL' in os.environ, 'AUTO_PM_DESK_CREDENTIAL_FILE' in os.environ, "
        "'AUTO_PM_LEASE_TOKEN' in os.environ, os.environ.get('SW008_CHECK_LABEL')]))"
    )
    log = tmp_path / "detached.log"
    launch_detached([sys.executable, "-I", "-c", check], log, tmp_path)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not log.read_bytes().endswith(b"\n"):
        time.sleep(0.05)
    assert json.loads(log.read_bytes()) == [False, False, False, "ordinary value"]
