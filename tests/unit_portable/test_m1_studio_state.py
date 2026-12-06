"""Synthetic owner keys, disposable Git checkouts, and independent private studio journals."""

import json
import os
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.studio_state_service import (
    StudioStateError,
    attach_window,
    business_operation,
    draft_operation,
    pause_on_close,
    studio_history,
    studio_mode,
    transition,
)
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.infrastructure.continuity_backup import ContinuityBackupService
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace, runtime_data_root
from auto_pm.infrastructure.studio_window import StudioWindowSession

PIN = "isolated-fixture-2099"


def git(root, *arguments):
    return subprocess.run(["git", "-C", str(root), *arguments], check=True, capture_output=True)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    for setting in ("XDG_DATA_HOME", "LOCALAPPDATA", "HOME", "USERPROFILE"):
        monkeypatch.setenv(setting, str(profile))
    for key in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "Synthetic Studio"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Synthetic")
    git(root, "config", "user.email", "fixture@example.invalid")
    proof = ApprovalProofService(root)
    proof.write_working_keys([make_key("Fixture owner", PIN, n=1024)])
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic governance root")
    register_personal_workspace(root)
    identifier = WorkspaceContextService(str(root)).registered_project_ids()[0]
    return root, identifier


def action(workspace, name, **options):
    root, identifier = workspace
    return transition(root, project_id=identifier, action=name, pin=PIN, **options)


def enter(workspace, target):
    return action(
        workspace,
        "enter-maintenance",
        target=target,
        reason="synthetic damaged studio",
        condition="ledger readable, existing hooks accounted for",
    )


def test_corrupt_business_ledger_stays_frozen_until_owner_verifies_repair(workspace, tmp_path):
    root, _ = workspace
    store = ContinuityStore(root)
    store.initialize("2099-01-01T00:00:00+00:00", "synthetic")
    backup_service = ContinuityBackupService(root)
    backup, _ = backup_service.backup()
    backup_service.close_read_snapshot()
    store.db_path.write_bytes(b"synthetic unreadable ledger")
    assert enter(workspace, "ledger")["mode"] == "MAINTENANCE"
    with pytest.raises(StudioStateError):
        action(workspace, "end-maintenance")
    assert studio_mode(root) == "MAINTENANCE"
    assert studio_history(root)[-1]["action"] == "end-maintenance-refused"
    with pytest.raises(StudioStateError), draft_operation(root, "capture private draft"):
        pytest.fail("business ledger changed in maintenance")
    # Simulate a human restoring the original immutable fixture, outside all business paths.
    other = tmp_path / "independent checkout"
    other.mkdir()
    git(other, "init", "-q")
    git(
        other,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "Independent owner",
    )
    register_personal_workspace(other)
    independent = ContinuityBackupService(other)
    independent.initialize("2099-02-03T00:00:00+00:00", "other synthetic workspace")
    unrelated, report = independent.backup()
    independent.close_read_snapshot()
    assert report.ok
    shutil.copyfile(unrelated, store.db_path)
    with pytest.raises(StudioStateError, match="故障前"):
        action(workspace, "end-maintenance")
    shutil.copyfile(backup, store.db_path)
    assert action(workspace, "end-maintenance")["mode"] == "PAUSED"
    entry = studio_history(root)[-1]
    assert entry["health"]["ledger"] == "verified"
    original = next(item for item in studio_history(root) if item["action"] == "enter-maintenance")
    assert original["state"]["maintenance"]["before"]["ledger"] != entry["after"]["ledger"]
    assert not (root / ".auto-pm" / "studio-state.sqlite").exists()
    assert "isolated-fixture" not in json.dumps(studio_history(root))
    assert action(workspace, "resume")["mode"] == "ACTIVE"


def test_unknown_hooks_and_committed_owner_constraints(workspace, monkeypatch):
    root, identifier = workspace
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\n# team-owned\nexit 0\n")
    hook.chmod(0o755)
    assert enter(workspace, "hooks")["mode"] == "MAINTENANCE"
    with pytest.raises(StudioStateError, match="第三方"):
        action(workspace, "repair-hook")
    assert hook.read_bytes().startswith(b"#!/bin/sh\n# team-owned")
    with pytest.raises(StudioStateError):
        transition(root, project_id=identifier + "-B", action="end-maintenance", pin=PIN)
    monkeypatch.setenv("AUTO_PM_AGENT", "synthetic-agent")
    with pytest.raises(StudioStateError, match="Agent"):
        action(workspace, "end-maintenance")
    monkeypatch.delenv("AUTO_PM_AGENT")
    with pytest.raises(StudioStateError):
        transition(root, project_id=identifier, action="end-maintenance", pin="")
    proof = ApprovalProofService(root)
    proof.write_working_keys(
        [*proof.working_keys(), make_key("Other approver", "other-synthetic-pin", n=1024)]
    )
    assert action(workspace, "end-maintenance")["mode"] == "PAUSED"
    git(root, "add", proof.registry_path)
    git(root, "commit", "-qm", "Synthetic ambiguous roster")
    with pytest.raises(StudioStateError, match="唯一"):
        action(workspace, "resume")
    policy = json.loads(proof.registry_path.read_text(encoding="utf-8"))
    policy["studio_owner_key_id"] = proof.working_keys()[0].key_id
    proof.registry_path.write_text(json.dumps(policy), encoding="utf-8")
    with pytest.raises(StudioStateError, match="唯一"):
        action(workspace, "resume")
    git(root, "add", proof.registry_path)
    git(root, "commit", "-qm", "Designated synthetic owner")
    with pytest.raises(StudioStateError):
        transition(root, project_id=identifier, action="resume", pin="other-synthetic-pin")
    assert action(workspace, "resume")["mode"] == "ACTIVE"


def test_verified_hook_repair_is_project_scoped_and_leaves_other_files_intact(workspace):
    root, _ = workspace
    other = root / ".git" / "hooks" / "commit-msg"
    other.write_bytes(b"third party, keep exactly")
    enter(workspace, "hooks")
    assert action(workspace, "repair-hook")["mode"] == "MAINTENANCE"
    assert other.read_bytes() == b"third party, keep exactly"
    assert action(workspace, "end-maintenance")["mode"] == "PAUSED"
    assert studio_history(root)[-1]["health"]["ledger"] == "unused"
    assert studio_history(root)[-2]["after"]["professional"]


def test_last_window_crash_pause_shared_windows_and_reopen(workspace):
    root, _ = workspace
    slot = runtime_data_root(root)
    first = StudioWindowSession(slot)
    second = StudioWindowSession(slot)
    try:
        assert attach_window(root, first.token) == "ACTIVE"
        assert attach_window(root, second.token) == "ACTIVE"
        assert pause_on_close(root, first.token) == "ACTIVE"
    finally:
        first.close()
        second.close()  # crash: never sent pause_on_close()
    assert studio_mode(root) == "PAUSED"
    with pytest.raises(StudioStateError, match="重新打开"):
        action(workspace, "resume")
    with draft_operation(root, "capture private draft"):
        with pytest.raises(StudioStateError), business_operation(root, "regular write"):
            pytest.fail("business code ran")
    new = StudioWindowSession(slot)
    try:
        assert attach_window(root, new.token) == "PAUSED"
        assert action(workspace, "resume")["mode"] == "ACTIVE"
        assert pause_on_close(root, new.token) == "PAUSED"
    finally:
        new.close()


@pytest.mark.parametrize("missing", ["studio-state-established", "studio-state.sqlite"])
def test_missing_or_corrupt_operating_state_never_restarts(workspace, missing):
    root, _ = workspace
    action(workspace, "pause")
    (runtime_data_root(root) / missing).unlink()
    with pytest.raises(StudioStateError), business_operation(root, "dispatch"):
        pytest.fail("state loss unpaused a workspace")


def test_pause_waits_for_prior_business_operation(workspace):
    root, _ = workspace
    entered, release = threading.Event(), threading.Event()

    def worker():
        with business_operation(root, "short business transaction"):
            entered.set()
            assert release.wait(10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(worker)
        assert entered.wait(10)
        paused = pool.submit(action, workspace, "pause")
        try:
            with pytest.raises(TimeoutError):
                paused.result(timeout=0.1)
        finally:
            release.set()
        pending.result(timeout=10)
        assert paused.result(timeout=10)["mode"] == "PAUSED"
    with pytest.raises(StudioStateError), business_operation(root, "dispatch"):
        pytest.fail("late dispatch ran")


def test_nested_path_and_bound_slot_share_the_parent_pause(workspace):
    root, _ = workspace
    nested = root / "nested"
    nested.mkdir()
    action(workspace, "pause")
    for path in [nested, register_personal_workspace(root)]:
        assert studio_mode(path) == "PAUSED"
        with pytest.raises(StudioStateError), business_operation(path, "dispatch"):
            pytest.fail("nested directory escaped the same operating state")


def test_later_draft_retires_an_otherwise_valid_verified_backup(workspace):
    from auto_pm.contracts.intake import IntakeKind
    from auto_pm.infrastructure.intake_store import IntakeStore

    root, identifier = workspace
    service = ContinuityBackupService(root)
    service.initialize("2099-01-01T00:00:00+00:00", "synthetic")
    backup, report = service.backup()
    assert report.ok
    service.close_read_snapshot()
    IntakeStore(root).add_note(
        request_id="studio-newer",
        project_id=identifier,
        title="example",
        original_words="preserve this newer private note",
        kind_hint=IntakeKind.ITERATION,
        recorded_by="synthetic person",
    )
    original = service.db_path.read_bytes()
    service.db_path.write_bytes(b"synthetic damaged db")
    enter(workspace, "ledger")
    shutil.copyfile(backup, service.db_path)
    with pytest.raises(StudioStateError, match="旧备份"):
        action(workspace, "end-maintenance")
    assert studio_mode(root) == "MAINTENANCE"
    # Keep the newer fixture available for independent investigation.
    assert original != backup.read_bytes()


def test_owner_can_disable_only_the_declared_product_hook_and_commits_stay_frozen(workspace, monkeypatch):
    from auto_pm.application.core.project_service import ProjectService
    from auto_pm.application.core.studio_state_service import professional_hook_paused

    root, _ = workspace
    team = root / ".git/hooks/commit-msg"
    team.write_bytes(b"#!/bin/sh\n# managed by fixture team\nexit 0\n")
    team.chmod(0o755)
    service = ProjectService(str(root))
    assert service.install_git_hooks(str(root))["success"]
    enter(workspace, "hooks")
    expected_team = team.read_bytes()
    # A normal staged change must never turn off its pre-commit guard merely because the owner entered repair.
    (root / "sample.md").write_text("synthetic", encoding="utf-8")
    git(root, "add", "sample.md")
    with pytest.raises(StudioStateError, match="暂停普通提交"):
        professional_hook_paused(root, root)
    attempted = subprocess.run(["git", "-C", str(root), "commit", "-m", "Synthetic daily work"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    assert attempted.returncode != 0 and "暂停普通提交" in attempted.stderr
    monkeypatch.setenv("AUTO_PM_AGENT", "fixture-agent")
    with pytest.raises(StudioStateError, match="Agent"):
        action(workspace, "disable-hook")
    monkeypatch.delenv("AUTO_PM_AGENT")
    assert service.is_git_hooks_installed(str(root))
    action(workspace, "disable-hook")
    assert not (root / ".git/hooks/pre-commit").exists()
    assert team.read_bytes() == expected_team
    assert action(workspace, "end-maintenance")["mode"] == "PAUSED"
    assert studio_history(root)[-2]["action"] == "disable-hook"


def test_unapproved_hook_removal_cannot_complete_repair(workspace):
    from auto_pm.application.core.project_service import ProjectService

    root, _ = workspace
    service = ProjectService(str(root))
    assert service.install_git_hooks(str(root))["success"]
    enter(workspace, "hooks")
    (root / ".git/hooks/pre-commit").unlink()
    with pytest.raises(StudioStateError, match="钩子"):
        action(workspace, "end-maintenance")


def test_abandoned_repair_preserves_original_baseline_and_refuses_healthy_empty_replacement(workspace, tmp_path):
    from auto_pm.application.core.studio_state_service import professional_hook_paused, studio_status

    root, identifier = workspace
    store = ContinuityStore(root)
    store.initialize("2099-01-01T00:00:00+00:00", "synthetic initial business")
    store.db_path.write_bytes(b"broken original ledger, no known backup")
    enter(workspace, "ledger")
    original = studio_history(root)[-1]["state"]["maintenance"]
    other = tmp_path / "independent"
    other.mkdir()
    git(other, "init", "-q")
    git(other, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-qm", "Independent synthetic ledger root")
    register_personal_workspace(other)
    foreign = ContinuityStore(other)
    foreign.initialize("2099-02-02T00:00:00+00:00", "synthetic replacement")
    shutil.copyfile(foreign.db_path, store.db_path)
    hold_bytes = store.db_path.read_bytes()
    assert action(workspace, "abandon-maintenance")["mode"] == "PAUSED"
    status = studio_status(root)
    assert status["recovery_pending"] and identifier in status["next_action"]
    assert studio_history(root)[-1]["state"]["mode"] == "MAINTENANCE"  # older clients remain safely frozen
    with pytest.raises(StudioStateError), business_operation(root, "start ordinary work"):
        pytest.fail("ordinary work escaped the hold")
    with pytest.raises(StudioStateError), draft_operation(root, "write private draft"):
        pytest.fail("new work touched the preserved ledger")
    with pytest.raises(StudioStateError, match="维修"):
        professional_hook_paused(root, root)
    with pytest.raises(StudioStateError, match="复核"):
        action(workspace, "resume")
    with pytest.raises(StudioStateError, match="目标"):
        enter(workspace, "hooks")
    with pytest.raises(StudioStateError, match="故障前"):
        action(workspace, "end-maintenance")
    enter(workspace, "ledger")
    assert studio_history(root)[-1]["state"]["maintenance"]["before"] == original["before"]
    with pytest.raises(StudioStateError, match="故障前"):
        action(workspace, "end-maintenance")
    assert store.db_path.read_bytes() == hold_bytes


def test_dirty_team_roster_uses_original_project_only_for_owner_restrictions(workspace):
    from auto_pm.application.core.personal_project import REGISTRY
    from auto_pm.application.core.studio_state_service import professional_hook_paused
    root, _ = workspace
    member, new = "SW-2099-501", "SW-2099-502"
    shared_rows = []
    for pid in (member, new):
        folder = root / (pid + "_Synthetic")
        folder.mkdir()
        (folder / ".copier-answers.yml").write_text(
            json.dumps({"project_id": pid, "project_name": "Synthetic", "business_line": "SW", "stack": "python"}),
            encoding="utf-8",
        )
        shared_rows.append({"project_id": pid, "project_root": folder.name, "development_root": folder.name})
    registry = root / REGISTRY
    registry.parent.mkdir(parents=True, exist_ok=True)
    def roster(rows):
        return json.dumps({"schema_version": "workspace-registry.v1", "projects": rows})
    registry.write_text(roster(shared_rows[:1]), encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic committed membership")
    registry.write_text(roster(shared_rows[1:]), encoding="utf-8")
    git(root, "add", REGISTRY.as_posix())
    for op in ("pause", "enter-maintenance"):
        with pytest.raises(StudioStateError, match="未登记"):
            if op == "pause":
                action((root, new), op)
            else:
                enter((root, new), "ledger")
    assert action((root, member), "pause")["mode"] == "PAUSED"
    assert professional_hook_paused(root, root / shared_rows[0]["project_root"])
    assert not professional_hook_paused(root, root / shared_rows[1]["project_root"])
    assert enter((root, member), "ledger")["mode"] == "MAINTENANCE"
    assert studio_history(root)[-1]["project_path"] == str(root / shared_rows[0]["project_root"])
    assert action((root, member), "end-maintenance")["mode"] == "PAUSED"
    with pytest.raises(StudioStateError, match="HEAD"):
        action((root, member), "resume")
    registry.write_text(roster(shared_rows[:1]), encoding="utf-8")
    with pytest.raises(StudioStateError, match="暂存"):
        action((root, member), "resume")
    git(root, "add", REGISTRY.as_posix())
    assert action((root, member), "resume")["mode"] == "ACTIVE"


def _hold_journal_publication(slot, linked, proceed):
    import os
    from auto_pm.infrastructure.studio_journal import append, initial, journal

    operation = "rename" if os.name == "nt" else "link"
    publish = getattr(os, operation)

    def held_publication(source, destination, **kwargs):
        publish(source, destination, **kwargs)
        if destination.name == "studio-state.sqlite":
            linked.set()
            assert proceed.wait(45)

    setattr(os, operation, held_publication)
    with journal(slot, write=True) as conn:
        append(conn, {"action": "creator", "state": initial()})


def _open_during_publication(slot, started, result):
    from auto_pm.infrastructure.studio_journal import StudioStateError, journal

    started.set()
    try:
        with journal(slot, create=False) as conn:
            assert conn is not None
            result.send(conn.execute("SELECT workspace FROM identity").fetchone()[0] == os.path.normcase(str(slot)))
    except StudioStateError as error:
        result.send(str(error))
    finally:
        result.close()


def test_reader_observes_only_completed_native_journal_publication(tmp_path, monkeypatch):
    import importlib
    import multiprocessing
    from pathlib import Path

    # The installed harness flattens this suite into its own directory and uses pytest's
    # importlib mode. A spawned Windows child must get an independently importable module name.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    workers = importlib.import_module("test_m1_studio_state")
    context = multiprocessing.get_context("spawn")
    linked, proceed, started = (context.Event() for _ in range(3))
    receive, send = context.Pipe(duplex=False)
    slot = tmp_path / "private state"
    creator = context.Process(target=workers._hold_journal_publication, args=(slot, linked, proceed))
    reader = context.Process(target=workers._open_during_publication, args=(slot, started, send))
    creator.start()
    try:
        assert linked.wait(30)
        assert (slot / "studio-state.sqlite").stat().st_nlink == (1 if os.name == "nt" else 2)
        reader.start()
        assert started.wait(30)
        if os.name == "nt":
            assert receive.poll(15), "Windows atomic rename should expose a complete SQLite journal"
        else:
            assert not receive.poll(0.2), "Reader returned before the publisher removed its staging link"
    finally:
        proceed.set()
        creator.join(20)
        if reader.pid is not None:
            reader.join(20)
        send.close()
    assert creator.exitcode == reader.exitcode == 0
    assert receive.poll(1) and receive.recv() is True
    receive.close()
    assert (slot / "studio-state.sqlite").stat().st_nlink == 1


def _concurrent_studio_writer(root, number, rounds, start):
    from auto_pm.infrastructure.studio_journal import append, initial, journal

    for index in range(rounds):
        start.wait(30)
        with journal(root / str(index), write=True) as conn:
            append(conn, {"action": f"writer-{number}", "state": initial()})


def test_concurrent_first_journal_writes_preserve_all_receipts(tmp_path, monkeypatch):
    import importlib
    import multiprocessing
    from pathlib import Path
    from auto_pm.infrastructure.studio_journal import journal, records

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    worker_module = importlib.import_module("test_m1_studio_state")
    context = multiprocessing.get_context("spawn")
    count, rounds = 4, 10
    start = context.Barrier(count)
    workers = [context.Process(target=worker_module._concurrent_studio_writer, args=(tmp_path, number, rounds, start))
               for number in range(count)]
    for worker in workers:
        worker.start()
    try:
        for worker in workers:
            worker.join(60)
        assert all(worker.exitcode == 0 for worker in workers)
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(5)
    for index in range(rounds):
        with journal(tmp_path / str(index), create=False) as conn:
            assert sorted(row["action"] for row in records(conn)) == [f"writer-{number}" for number in range(count)]


@pytest.mark.parametrize("established", [False, True])
def test_persistent_database_hard_link_is_refused_before_any_write(tmp_path, established):
    import os
    from auto_pm.infrastructure.studio_journal import journal

    slot = tmp_path / "state"
    with journal(slot):
        pass
    marker = slot / "studio-state-established"
    if not established:
        marker.unlink()
    database = slot / "studio-state.sqlite"
    mirror = tmp_path / "foreign copy"
    os.link(database, mirror)
    saved = mirror.read_bytes()
    with pytest.raises(StudioStateError, match="唯一链接"):
        with journal(slot, write=True):
            pytest.fail("A multiply linked database was opened")
    assert mirror.read_bytes() == saved and database.stat().st_nlink == 2
    assert marker.exists() == established


def test_markerless_foreign_journal_never_acquires_local_identity_marker(tmp_path):
    from auto_pm.infrastructure.studio_journal import journal

    source, candidate = tmp_path / "source", tmp_path / "another studio"
    with journal(source):
        pass
    candidate.mkdir()
    foreign = candidate / "studio-state.sqlite"
    shutil.copyfile(source / "studio-state.sqlite", foreign)
    original = foreign.read_bytes()
    with pytest.raises(StudioStateError, match="身份不符"):
        with journal(candidate, write=True):
            pytest.fail("Foreign studio journal was accepted")
    assert not (candidate / "studio-state-established").exists()
    assert foreign.read_bytes() == original


@pytest.mark.parametrize("held", [False, True], ids=["maintenance", "awaiting-review"])
def test_ordinary_hook_entrypoints_preserve_owner_repair(workspace, held):
    from auto_pm.application.core.project_service import ProjectService
    from test_m1_hooks import workspace_cli

    root, _ = workspace
    service = ProjectService(str(root))
    assert service.install_git_hooks(str(root))["success"]
    hooks = root / ".git" / "hooks"
    professional = (hooks / "pre-commit").read_bytes()
    enter(workspace, "hooks")
    if held:
        action(workspace, "abandon-maintenance")
    history = studio_history(root)
    for args in ((), ("--repair-existing",)):
        result = workspace_cli(root, "git-hook", "install", *args)
        assert result.exit_code and "接续本人维修" in result.output, result.output
    for method in (service.install_git_hooks, service.uninstall_git_hooks):
        result = method(str(root))
        assert not result["success"] and "接续本人维修" in result["message"]
    assert (hooks / "pre-commit").read_bytes() == professional and not (hooks / "commit-msg").exists()
    assert studio_history(root) == history
    if held:
        enter(workspace, "hooks")
    assert action(workspace, "disable-hook")["mode"] == "MAINTENANCE"
    assert not (hooks / "pre-commit").exists()
    assert action(workspace, "end-maintenance")["mode"] == "PAUSED"


def test_paused_desktop_upgrade_keeps_complete_pair_repair_available(workspace):
    from test_m1_hooks import workspace_cli

    root, _ = workspace
    assert workspace_cli(root, "git-hook", "install").exit_code == 0
    assert action(workspace, "pause")["mode"] == "PAUSED"
    result = workspace_cli(root, "git-hook", "install", "--repair-existing")
    assert result.exit_code == 0 and "无需修复" in result.output, result.output
    assert studio_mode(root) == "PAUSED"


def test_maintenance_waits_for_hook_publication(workspace, monkeypatch):
    from auto_pm.application.core import project_service

    root, _ = workspace
    entered, release = threading.Event(), threading.Event()
    publish = project_service.install_owned_hooks

    def slow_publish(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return publish(*args, **kwargs)

    monkeypatch.setattr(project_service, "install_owned_hooks", slow_publish)
    with ThreadPoolExecutor(max_workers=2) as pool:
        install = pool.submit(project_service.ProjectService(str(root)).install_git_hooks, str(root))
        assert entered.wait(10)
        maintenance = pool.submit(enter, workspace, "hooks")
        try:
            with pytest.raises(TimeoutError):
                maintenance.result(timeout=0.15)
        finally:
            release.set()
        assert install.result(timeout=10)["success"]
        assert maintenance.result(timeout=10)["mode"] == "MAINTENANCE"
    assert studio_history(root)[-1]["state"]["maintenance"]["before"]["hooks"]["professional"]


def test_complete_previous_workspace_hooks_wait_for_owner_review(workspace, monkeypatch):
    from auto_pm.ui.cli import git_hook
    from test_m1_hooks import workspace_cli

    root, _ = workspace
    old = "C:/Old/runtime/python.exe -I -B -X utf8 C:/Old/trial_cli.py"
    new = "E:/New/runtime/python.exe -I -B -X utf8 E:/New/trial_cli.py"
    monkeypatch.setattr(git_hook, "_installed_launcher", lambda: old)
    assert workspace_cli(root, "git-hook", "install").exit_code == 0
    paths = [root / ".git/hooks" / name for name in ("pre-commit", "commit-msg")]
    before = [path.read_bytes() for path in paths]
    assert all(old.encode() in contents for contents in before)
    enter(workspace, "hooks")
    monkeypatch.setattr(git_hook, "_installed_launcher", lambda: new)
    for held in (False, True):
        if held:
            action(workspace, "abandon-maintenance")
        for args in ((), ("--repair-existing",)):
            result = workspace_cli(root, "git-hook", "install", *args)
            assert result.exit_code and "接续本人维修" in result.output, result.output
            assert [p.read_bytes() for p in paths] == before
    assert action(workspace, "end-maintenance")["mode"] == "PAUSED"
    result = workspace_cli(root, "git-hook", "install", "--repair-existing")
    assert result.exit_code == 0, result.output
    assert [p.read_bytes() for p in paths] == [s.replace(old.encode(), new.encode()) for s in before]


_HOOK_SETTINGS_PROBE = """
import json, sys
from pathlib import Path
from PySide6.QtCore import QMetaObject, QObject, QUrl
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtWidgets import QApplication
import auto_pm
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.workbench_facade import WorkbenchFacade
from auto_pm.ui.qml.bridges.system_bridge import SystemBridge
from auto_pm.ui.qml.bridges.workbench_bridge import WorkbenchBridge
app = QApplication([])
bridge = WorkbenchBridge(WorkbenchFacade(ProjectService(sys.argv[1])))
system = SystemBridge()
engine = QQmlApplicationEngine()
for key, value in (("workbenchBridge", bridge), ("systemBridge", system)):
    engine.rootContext().setContextProperty(key, value)
engine.load(QUrl.fromLocalFile(str(Path(auto_pm.__file__).parent / "ui/qml/views/SettingsView.qml")))
view, = engine.rootObjects()
assert view.setProperty("currentProjectId", sys.argv[2])
button = view.findChild(QObject, "installProfessionalHookButton")
assert button and button.property("enabled")
assert QMetaObject.invokeMethod(button, "clicked")
app.processEvents()
banner = view.findChild(QObject, "settingsResultBanner")
message = banner.property("text")
assert message and banner.property("visible")
assert QMetaObject.invokeMethod(view, "loadData")
assert banner.property("text") == message
if len(sys.argv) > 3:
    assert view.setProperty("currentProjectId", sys.argv[3])
    app.processEvents()
    assert not banner.property("text") and not banner.property("visible")
    assert QMetaObject.invokeMethod(button, "clicked")
    app.processEvents()
    second = banner.property("text")
    assert banner.property("visible") and "未修复" in second
    assert ("工程：" + sys.argv[4]) in second.splitlines()[0]
    assert second != message
    assert view.setProperty("currentProjectId", sys.argv[2])
    assert not banner.property("text")
print(json.dumps(message))
"""


def test_h04_guidance_after_launcher_retirement(workspace, tmp_path):
    """Two installations read one maintenance record, including after its evidence goes stale."""
    import sys
    import venv
    from pathlib import Path

    from test_m1_hooks import git as git_result
    from test_m1_hooks import workspace_cli

    root, identifier = workspace
    old = tmp_path / "old cockpit"
    venv.EnvBuilder(with_pip=False, symlinks=False).create(old)
    old_python = old / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site_dir, = old.glob("**/site-packages")
    # Share this installed wheel and its dependencies, but use a disposable real interpreter.
    dirs = [p for p in sys.path if Path(p).name in ("site-packages", "dist-packages")]
    (site_dir / "installed-wheel.pth").write_text("\n".join(dirs) + "\n", encoding="utf-8")
    cmd = [str(old_python), "-I", "-X", "utf8", "-m", "auto_pm.ui.cli", "-w", str(root)]
    subprocess.run([*cmd, "git-hook", "install"], cwd=root, check=True, timeout=60)
    tracked = root / "sample.py"
    tracked.write_bytes(b"answer = 42\n")
    git(root, "add", "sample.py")
    guard = git_result(root, "commit", "-m", "Synthetic undocumented change", check=False)
    assert guard.returncode and "auto-pm pre-commit" in guard.stderr
    setup = """
import sys
from auto_pm.application.core.studio_state_service import transition
transition(sys.argv[1], project_id=sys.argv[2], action="enter-maintenance", pin=sys.argv[3],
           reason="Synthetic recovery", condition="Owner reviews original hooks", target="hooks")
"""
    subprocess.run([str(old_python), "-I", "-c", setup, str(root), identifier, PIN], cwd=root, check=True)
    original_history = studio_history(root)
    assert original_history[-1]["state"]["maintenance"]["hook_launcher"]["argv"][0] == old_python.as_posix()
    hooks = root / ".git/hooks"
    paths = [tracked, hooks / "pre-commit", hooks / "commit-msg", root / ".git/config"]


    def snapshot():
        return [(p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in paths]

    def check(expected):
        before = snapshot()
        process = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-c", _HOOK_SETTINGS_PROBE, str(root), identifier],
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
            cwd=root, text=True, encoding="utf-8", capture_output=True, timeout=60,
        )
        assert process.returncode == 0, process.stderr
        gui_message = json.loads(process.stdout.strip().splitlines()[-1])
        cli = workspace_cli(root, "git-hook", "install", "--repair-existing")
        assert cli.exit_code != 0 and gui_message in cli.output, (gui_message, cli.output)
        with pytest.raises(StudioStateError) as caught:
            action(workspace, "repair-hook")
        for message in (gui_message, str(caught.value)):
            for field in ("未修复", str(root), "pre-commit", "commit-msg", "拒绝原因", "工程负责人", expected):
                assert field in message
            assert "上次检查通过" not in message
        assert snapshot() == before and studio_mode(root) == "MAINTENANCE"
        assert studio_history(root) == original_history

    check("状态未知")
    old_python.rename(old_python.with_name("retired-python"))
    check("受信启动器缺失")
    check("受信启动器缺失")
    config = paths[-1].read_bytes()
    git(root, "config", "user.name", "Another synthetic team")
    check("状态未知")
    paths[-1].write_bytes(config)
    with paths[2].open("ab") as stream:
        stream.write(b"\n# Synthetic team modification\n")
    check("状态未知")


def test_h04_guidance_stays_with_selected_project(workspace):
    import sys

    root, first_id = workspace
    second_id = "SW-2099-902"
    second = root / f"{second_id}_Second"
    second.mkdir()
    (second / ".copier-answers.yml").write_text(json.dumps({
        "project_id": second_id, "project_name": "Second", "stack": "python",
    }), encoding="utf-8")
    enter(workspace, "hooks")
    history = studio_history(root)
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", _HOOK_SETTINGS_PROBE,
         str(root), first_id, second_id, str(second)],
        cwd=root, env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stderr
    first = json.loads(result.stdout.strip().splitlines()[-1])
    assert first.splitlines()[0] == f"未修复。工程：{root}"
    assert studio_history(root) == history and studio_mode(root) == "MAINTENANCE"
