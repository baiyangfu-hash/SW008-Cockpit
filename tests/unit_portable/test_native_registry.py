"""Offline build trial. No signer, owner emulation, approval, lease or credential."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_agent_onboard import _git
from test_agent_onboard import _snapshot_tree as snapshot
from test_agent_onboard import plain_synthetic_path as plain_synthetic_path
from test_studio_enrollment import ONE, TWO

from auto_pm.application.core.approval_proof_service import ApprovalProofError, ApprovalProofService
from auto_pm.application.core.project_git_conversion import preview_git_conversion
from auto_pm.infrastructure import native_registry as layout
from auto_pm.infrastructure import personal_workspace as personal
from auto_pm.ui.cli.__main__ import cli
from auto_pm.ui.studio_enrollment import _registry


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plain_synthetic_path: None) -> Path:
    return _prepare_lab(tmp_path, monkeypatch)


def _prepare_lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Existing fixture for synthetic paths only. Do not alter identity/session markers.
    profile = tmp_path / "profile"
    profile.mkdir()
    for name in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.setenv(name, str(profile))
    workspace = tmp_path / "lab"
    workspace.mkdir()
    return workspace


def _create(lab: Path, serial: int = 820) -> Path:
    pid = f"SW-2099-{serial}"
    result = CliRunner().invoke(
        cli,
        [
            "-w",
            str(lab),
            "project",
            "create",
            "--stack",
            "python",
            "--id",
            pid,
            "--name",
            "Synthetic",
            "--dest-dir",
            str(lab),
        ],
    )
    assert result.exit_code == 0, result.output
    print("project create python", result.exit_code, pid)
    (root,) = lab.glob(f"{pid}*")
    assert (root / ".copier-answers.yml").is_file()
    return root


@pytest.fixture
def enabled(lab: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(layout, "ENABLED", True)
    return lab


def _bound_fixture(lab: Path, serial: int = 820, *, finish: bool = True) -> Path:
    # Construct only the mechanical binding fixture. No owner command or permission override.
    root = _create(lab, serial)
    assert layout._receipt(root).is_file()
    assert not (root / ".git").exists()
    slot = personal.register_personal_workspace(root)
    assert preview_git_conversion(root).action == "initialize"
    staged = root / ".fixture-initial"
    staged.mkdir()
    _git(staged, "init", "-q", "--template=", "--initial-branch=main")
    layout.stage_initial_layout(root, staged / ".git")
    (staged / ".git").rename(root / ".git")
    staged.rmdir()
    assert personal.apply_git_rebind(personal.preview_git_rebind(root)) == slot
    if finish:
        layout.finish_initial_layout(root, slot)
    return root


def _commit(root: Path, path: str) -> None:
    _git(root, "add", "--", path)
    _git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "Synthetic registry fixture",
    )


def _status(root: Path, state: str) -> dict[str, object]:
    before = snapshot(root)
    result = CliRunner().invoke(cli, ["-w", str(root), "pm", "approver-pin", "status", "--json"])
    assert result.exit_code == 0, result.output
    data: dict[str, object] = json.loads(result.stdout)
    assert data["state"] == state
    assert "verifier" not in result.stdout and "origin" not in result.stdout
    assert snapshot(root) == before
    print("pm approver-pin status --json", result.exit_code, state)
    return data


def test_default_build_does_not_provision(lab: Path) -> None:
    assert not layout.ENABLED
    root = _create(lab)
    assert not layout._receipt(root).exists()
    assert not (root / layout.NEW).parent.exists()
    assert ApprovalProofService(root).registry_relative_path == layout.OLD


def test_native_working_head_and_owner(enabled: Path) -> None:
    root = _bound_fixture(enabled)
    service = ApprovalProofService(root)
    assert service.registry_relative_path == layout.NEW
    assert _registry(root)["kind"] == "first"
    _status(root, "suspended")
    _commit(root, ".copier-answers.yml")
    assert _registry(root)["kind"] == "first"
    with pytest.raises(ApprovalProofError):
        service.committed_keys()
    assert service.write_working_keys([ONE]) == root / layout.NEW
    assert service.working_keys() == [ONE]
    assert _registry(root)["kind"] == "pending"
    _status(root, "suspended")
    _commit(root, layout.NEW)
    assert _registry(root)["kind"] == "ready"
    assert service.committed_studio_owner() == ONE
    assert _status(root, "enforced")["approvers"] == [
        {"approver": ONE.approver, "key_id": ONE.key_id}
    ]
    service.write_working_keys([TWO])
    assert service.committed_studio_owner() == ONE
    assert _status(root, "enforced")["working_tree_differs_from_committed"]
    _commit(root, layout.NEW)
    assert service.committed_studio_owner() == TWO
    assert not (root / layout.OLD).parent.exists()
    print("new only / first > pending > ready / HEAD retained until commit")


@pytest.mark.parametrize(
    "case",
    [
        "clone",
        "restored",
        "team",
        "parent",
        "legacy",
        "incomplete",
        "other",
        "changed-id",
        "unbound",
    ],
)
def test_native_conflict_is_never_legacy(enabled: Path, case: str) -> None:
    root = _bound_fixture(enabled)
    target = ApprovalProofService(root).write_working_keys([ONE])
    _commit(root, layout.NEW)
    if case == "clone":
        copy = enabled / "cloned"
        _git(enabled, "clone", "-q", "--no-local", str(root), str(copy))
        root = copy
    elif case == "restored":
        root = shutil.copytree(root, enabled / "restored")
    elif case == "parent":
        _git(enabled, "init", "-q")
    elif case in {"team", "legacy"}:
        conflict = root / (personal.TEAM_REGISTRY if case == "team" else layout.OLD)
        conflict.parent.mkdir()
        conflict.write_text("{}", encoding="utf-8")
    elif case == "changed-id":
        answers = root / ".copier-answers.yml"
        answers.write_text(
            answers.read_text("utf-8").replace("SW-2099-820", "SW-2099-829"), encoding="utf-8"
        )
    elif case == "unbound":
        from auto_pm.application.core.approval_proof_service import registry_text

        target.write_text(registry_text([ONE]), encoding="utf-8")
        _commit(root, layout.NEW)
    elif case == "incomplete":
        data = json.loads(target.read_bytes())
        del data["origin"]
        target.write_text(json.dumps(data), encoding="utf-8")
        _commit(root, layout.NEW)
    else:
        other = _bound_fixture(enabled, 821)
        target.write_bytes(ApprovalProofService(other).write_working_keys([ONE]).read_bytes())
        _commit(root, layout.NEW)
    service = ApprovalProofService(root)
    before = snapshot(root)
    with pytest.raises(ApprovalProofError):
        service.committed_studio_owner()
    with pytest.raises(ApprovalProofError):
        service.write_working_keys([TWO])
    assert before == snapshot(root)
    assert not _status(root, "suspended")["approvers"]


@pytest.mark.parametrize("active", [False, True])
def test_existing_checkout_uses_only_original(
    lab: Path, monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    _git(lab, "init", "-q")
    personal.register_personal_workspace(lab)
    service = ApprovalProofService(lab)
    assert service.write_working_keys([ONE]) == lab / layout.OLD
    _commit(lab, layout.OLD)
    before = snapshot(lab)
    monkeypatch.setattr(layout, "ENABLED", active)
    assert service.registry_relative_path == layout.OLD
    _status(lab, "enforced")
    assert service.committed_studio_owner() == ONE
    assert not (lab / layout.NEW).parent.exists()
    assert not layout._receipt(lab).exists()
    assert snapshot(lab) == before


def test_interrupted_initialization_cannot_finish_by_recovery(enabled: Path) -> None:
    root = _bound_fixture(enabled, finish=False)
    assert preview_git_conversion(root).action == "bind"
    assert not _status(root, "suspended")["approvers"]
    with pytest.raises(ApprovalProofError):
        ApprovalProofService(root).write_working_keys([ONE])
    assert not (root / layout.OLD).parent.exists()
    assert not (root / layout.NEW).parent.exists()


@pytest.mark.parametrize("kind", ["team", "parent", "personal"])
def test_existing_boundary_does_not_record_birth(enabled: Path, kind: str) -> None:
    if kind == "parent":
        _git(enabled, "init", "-q")
    elif kind == "team":
        path = enabled / personal.TEAM_REGISTRY
        path.parent.mkdir()
        path.write_text('{"schema_version":"workspace-registry.v1","projects":[]}', encoding="utf-8")
    else:
        personal.register_personal_workspace(enabled)
    root = _create(enabled)
    assert not layout._receipt(root).exists()
    assert ApprovalProofService(root).registry_relative_path == layout.OLD


@pytest.mark.parametrize(
    "case", ["birth", "pending", "sealed", "clone", "restore", "working", "index", "conflict"]
)
def test_disabled_reader_does_not_reenroll_native_root(
    enabled: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "birth":
        root = _create(enabled)
    else:
        root = _bound_fixture(enabled, finish=case != "pending")
    if case in {"clone", "restore", "working", "index", "conflict"}:
        target = ApprovalProofService(root).write_working_keys([ONE])
        _commit(root, layout.NEW)
        dest = enabled / "copy"
        if case == "clone":
            _git(enabled, "clone", "-q", "--no-local", str(root), str(dest))
        elif case == "restore":
            shutil.copytree(root, dest, ignore=shutil.ignore_patterns(".git"))
        else:
            dest.mkdir()
            _git(dest, "init", "-q")
            (dest / layout.NEW).parent.mkdir()
            shutil.copyfile(target, dest / layout.NEW)
            if case == "index":
                _git(dest, "add", "--", layout.NEW)
                (dest / layout.NEW).rename(dest / "saved.json")
            elif case == "conflict":
                (dest / layout.OLD).parent.mkdir()
                (dest / layout.OLD).write_text("{}", encoding="utf-8")
        root = dest
    monkeypatch.setattr(layout, "ENABLED", False)
    before = snapshot(enabled.parent)
    service = ApprovalProofService(root)
    with pytest.raises(ApprovalProofError):
        service.committed_keys()
    with pytest.raises(ApprovalProofError):
        service.working_keys()
    with pytest.raises(ApprovalProofError):
        service.write_working_keys([ONE])
    assert snapshot(enabled.parent) == before
    assert not _registry(root)["canEnroll"]
    assert not _status(root, "suspended")["approvers"]
    assert (root / layout.OLD).exists() == (case == "conflict")
    print("disabled", case, "refused / pre-existing bytes preserved")


def test_same_name_reopen_and_missing_source(enabled: Path) -> None:
    """Only the mechanical Git binding is a fixture. Reopen uses a fresh, stock process."""
    import subprocess
    import sys

    from auto_pm.application.core.desk_access import DeskAccessError, DeskCredentialStore

    a = _bound_fixture(enabled, 831)
    b = _bound_fixture(enabled, 832)
    slot_a, slot_b = personal.personal_state_root(a), personal.personal_state_root(b)
    assert slot_a and slot_b and slot_a != slot_b
    other = snapshot(b), snapshot(slot_b)
    service = ApprovalProofService(a)
    assert service.registry_relative_path == layout.NEW
    assert not (a / layout.NEW).parent.exists()
    before = snapshot(a), snapshot(slot_a)
    assert not _status(a, "suspended")["approvers"]
    with pytest.raises(ApprovalProofError):
        service.committed_studio_owner()
    with pytest.raises(DeskAccessError, match="尚无签发账本"):
        DeskCredentialStore(a).require_issue_ready()
    assert before == (snapshot(a), snapshot(slot_a))
    assert service.write_working_keys([ONE]) == a / layout.NEW
    _commit(a, ".copier-answers.yml")
    _commit(a, layout.NEW)
    assert service.committed_studio_owner() == ONE
    before_a = snapshot(a)
    result = subprocess.run(
        [sys.executable, "-B", "-m", "auto_pm", "-w", str(enabled),
         "project", "list", "--search", "SW-2099-831", "--json"],
        capture_output=True, encoding="utf-8", timeout=45,
    )
    assert result.returncode == 0, result.stderr
    row, = json.loads(result.stdout)
    assert row["project_id"] == "SW-2099-831" and Path(row["path"]) == a
    assert row["name"] == "Synthetic"
    print("fresh CLI project list 0 / same business ID and absolute path")
    # No inherited feature toggle, approval, or session override. Only reopen the
    # existing project. A closed build must never enroll a second authority.
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", _REOPEN, str(a), str(slot_a)],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
        capture_output=True, encoding="utf-8", timeout=60,
    )
    assert child.returncode == 0, child.stderr
    assert "restored original slot" in child.stdout
    assert personal.personal_state_root(a) == slot_a
    assert before_a == snapshot(a)
    assert service.committed_studio_owner() == ONE
    assert not (a / layout.OLD).parent.exists() and not (b / layout.OLD).parent.exists()
    assert not (b / layout.NEW).parent.exists()
    assert other == (snapshot(b), snapshot(slot_b))
    print("fresh Qt restore 0 / original LOCAL slot / same-name B + slot unchanged")


_REOPEN = """
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
from auto_pm.infrastructure.personal_workspace import personal_state_root
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.personal_cockpit import PersonalCockpit
from auto_pm.ui.studio_enrollment import _registry

a, slot = map(Path, sys.argv[1:])
app = QApplication([])
session = PersonalCockpit(a.parent / "unused-demo", lambda: None)
session.open_folder(a, restore=True)
app.processEvents()
try:
    assert session.workspace == a and personal_state_root(a) == slot
    assert session.engine.rootObjects()[0].property("currentProjectId") == "LOCAL-" + slot.name[:16].upper()
    registry = _registry(a)
    assert not registry["canEnroll"] and not registry["ready"]
    print("restored original slot")
finally:
    assert shutdown_cockpit(session.engine, session.bridge)
    app.processEvents()
"""


@pytest.mark.parametrize("stage", ["before-open", "before-conversion", "conflict"])
def test_incomplete_birth_keeps_original_slot(enabled: Path, stage: str) -> None:
    """A partial restore is a stopped operation, even before there is a Git seal."""
    root = _create(enabled, 841)
    receipt = layout._receipt(root)
    slot = None if stage == "before-open" else personal.register_personal_workspace(root)
    if slot is not None:
        assert preview_git_conversion(root).action == "initialize"
    if stage == "conflict":
        receipt.write_text("incomplete", encoding="ascii")
    else:
        receipt.rename(receipt.with_suffix(".unavailable"))
    before = snapshot(enabled), snapshot(personal.personal_data_directory())
    if slot is not None:
        with pytest.raises(personal.PersonalWorkspaceError):
            preview_git_conversion(root)
        with pytest.raises(personal.PersonalWorkspaceError):
            personal.personal_state_root(root)
    with pytest.raises(personal.PersonalWorkspaceError):
        personal.register_personal_workspace(root)
    with pytest.raises(ApprovalProofError):
        ApprovalProofService(root).committed_keys()
    assert before == (snapshot(enabled), snapshot(personal.personal_data_directory()))
    assert not any((root / p).exists() for p in (".git", layout.OLD, layout.NEW))
    print(stage, "refused / project + personal records unchanged")


def _require_plain_parent(directory: Path) -> None:
    # Inspect both the actual spelling and the resolved path without any mount masking.
    try:
        for start in {directory.absolute(), directory.resolve(strict=True)}:
            for parent in (start, *start.parents):
                try:
                    (parent / ".git").lstat()
                except FileNotFoundError:
                    continue
                pytest.fail("Fresh reopen requires a temporary directory without a Git boundary")
    except OSError as exc:
        pytest.fail(f"Cannot verify fresh reopen directory ancestry: {type(exc).__name__}")


def test_enabled_reopen_fresh_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh interpreter, same original A. Only the offline test build selects the new layout."""
    import subprocess
    import sys

    # Do not request the plain_synthetic_path fixture in either interpreter.
    _require_plain_parent(tmp_path)
    enabled = _prepare_lab(tmp_path, monkeypatch)
    _require_plain_parent(enabled)
    monkeypatch.setattr(layout, "ENABLED", True)
    a = _bound_fixture(enabled, 842)
    slot = personal.personal_state_root(a)
    assert slot is not None
    _commit(a, ".copier-answers.yml")
    assert ApprovalProofService(a).write_working_keys([ONE]) == a / layout.NEW
    _commit(a, layout.NEW)
    before = snapshot(a)
    original = (slot / "identity.json").read_bytes()
    probe = enabled.parent / "test_reopen.py"
    probe.write_text(_ENABLED_REOPEN.replace("EXPECTED_SLOT", slot.name), encoding="utf-8")
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "pytest", "-q", "-s", "-o", "addopts=",
         "-p", "no:cacheprovider", str(probe)],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent),
             "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
        capture_output=True, encoding="utf-8", timeout=75,
    )
    assert child.returncode == 0, child.stdout + child.stderr
    assert "same LOCAL / ready / enforced" in child.stdout
    assert snapshot(a) == before and not (a / layout.OLD).parent.exists()
    assert (slot / "identity.json").read_bytes() == original
    print("enabled fresh Qt + CLI 0 / same LOCAL / ready / enforced / original identity intact")


_ENABLED_REOPEN = """
from pathlib import Path

from PySide6.QtWidgets import QApplication
from test_native_registry import ONE, _require_plain_parent, _status
from auto_pm.application.core.approval_proof_service import ApprovalProofService
from auto_pm.infrastructure import native_registry, personal_workspace
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.personal_cockpit import PersonalCockpit
from auto_pm.ui.studio_enrollment import _registry


def test_reopen(monkeypatch):
    root = Path(__file__).parent / "lab" / "SW-2099-842_Synthetic"
    _require_plain_parent(root.parent)
    monkeypatch.setattr(native_registry, "ENABLED", True)
    slot = personal_workspace.personal_state_root(root)
    assert slot is not None and slot.name == "EXPECTED_SLOT"
    app = QApplication([])
    session = PersonalCockpit(root.parent / "unused-demo", lambda: None)
    session.open_folder(root, restore=True)
    app.processEvents()
    try:
        assert session.workspace == root and personal_workspace.personal_state_root(root) == slot
        assert session.engine.rootObjects()[0].property("currentProjectId") == "LOCAL-" + slot.name[:16].upper()
        service = ApprovalProofService(root)
        assert service.registry_relative_path == native_registry.NEW
        assert service.committed_studio_owner() == ONE
        assert _registry(root)["kind"] == "ready"
        assert len(_status(root, "enforced")["approvers"]) == 1
        print("same LOCAL / ready / enforced")
    finally:
        assert shutdown_cockpit(session.engine, session.bridge)
        app.processEvents()
"""


@pytest.mark.parametrize("case", ["native", "legacy", "missing"])
def test_enrollment_commit_hint(enabled: Path, case: str) -> None:
    """Only display the inspected target. No owner action, credential or approval."""
    from PySide6.QtCore import QMetaObject, QObject
    from PySide6.QtWidgets import QApplication

    from auto_pm.application.core.studio_state_service import attach_window, pause_on_close
    from auto_pm.infrastructure.studio_window import StudioWindowSession
    from auto_pm.ui.boss_qml_window import shutdown_cockpit
    from auto_pm.ui.personal_cockpit import PersonalCockpit

    if case == "legacy":
        root = enabled
        _git(root, "init", "-q")
        personal.register_personal_workspace(root)
        expected, other = layout.OLD, layout.NEW
    else:
        root = _bound_fixture(enabled, 843)
        _commit(root, ".copier-answers.yml")
        expected, other = layout.NEW, layout.OLD
    policy = ApprovalProofService(root)
    assert _registry(root)["commitTarget"] == expected
    assert policy.write_working_keys([ONE]) == root / expected
    token = StudioWindowSession(personal.runtime_data_root(root))
    try:
        attach_window(root, token.token)
        pause_on_close(root, token.token)
    finally:
        token.close()
    app = QApplication.instance() or QApplication([])
    session = PersonalCockpit(root.parent / "unused-demo", lambda: None)
    session.open_folder(root, restore=True)
    assert session.engine is not None and session.bridge is not None
    try:
        app.processEvents()
        session.bridge.stopSnapshotRefresh()
        window, = session.engine.rootObjects()
        dialog = window.findChild(QObject, "studioEnrollmentDialog")
        assert dialog is not None
        assert QMetaObject.invokeMethod(dialog, "refresh")
        assert QMetaObject.invokeMethod(dialog, "open")
        app.processEvents()
        button = window.findChild(QObject, "studioEnrollmentInstructions")
        assert button is not None
        assert button.property("visible") and button.property("enabled")
        if case == "missing":
            # Synthetic pending file is incomplete when the user requests instructions.
            pending = root / expected
            data = json.loads(pending.read_bytes())
            del data["origin"]
            pending.write_text(json.dumps(data), encoding="utf-8")
        before = snapshot(root)
        assert QMetaObject.invokeMethod(button, "clicked")
        app.processEvents()
        hint = window.findChild(QObject, "studioEnrollmentCommitHint")
        assert hint is not None
        text = hint.property("text")
        assert hint.property("visible") and other not in text
        if case == "missing":
            assert expected not in text and "暂停提交" in text and "重新检查" in text
        else:
            assert expected in text and "key ID" in text
        assert snapshot(root) == before and not (root / other).exists()
        print(case, text)
    finally:
        assert shutdown_cockpit(session.engine, session.bridge)
        app.processEvents()


@pytest.mark.parametrize("team", [False, True])
def test_create_reads_team_roster_and_suggests_register_only_for_team(
    enabled: Path, monkeypatch: pytest.MonkeyPatch, team: bool,
) -> None:
    from auto_pm.application.core.workspace_registry_service import WorkspaceRegistryService

    roster = enabled / personal.TEAM_REGISTRY
    original = b'{"schema_version":"workspace-registry.v1","projects":[]}'
    if team:
        roster.parent.mkdir()
        roster.write_bytes(original)

    reads: list[str] = []
    registry = WorkspaceRegistryService.registry
    is_file = Path.is_file

    def observe_registry(service: WorkspaceRegistryService):
        reads.append("registry")
        return registry(service)

    def observe_file(path: Path) -> bool:
        if path == roster:
            reads.append("is_file")
        return is_file(path)

    # Preserve real reads and ancestor marker checks; observe the old loader itself.
    monkeypatch.setattr(WorkspaceRegistryService, "registry", observe_registry)
    monkeypatch.setattr(Path, "is_file", observe_file)
    runner = CliRunner()
    project = ["-w", str(enabled), "project"]
    create = [*project, "create", "--stack", "python", "--id", "SW-2099-825",
              "--name", "Synthetic", "--dest-dir", str(enabled)]
    notice = "工程已创建，尚未登记。请本人从工程大厅打开该目录，完成个人工作区接管。"
    preview = runner.invoke(cli, [*create, "--dry-run"])
    assert preview.exit_code == 0 and notice not in preview.output
    assert not list(enabled.glob("SW-2099-825*"))
    if not team:
        assert not reads
    reads.clear()
    result = runner.invoke(cli, create)
    assert result.exit_code == 0, result.output
    root, = enabled.glob("SW-2099-825*")
    assert personal.personal_state_root(root) is None and not (root / ".git").exists()
    if team:
        assert "registry" in reads and "is_file" in reads
        assert "main.py project register" in result.output and notice not in result.output
        assert layout.verified_birth(root) is None
        registration = runner.invoke(cli, [*project, "register", "SW-2099-825", "--dry-run"])
        assert registration.exit_code == 0 and "未写入" in registration.output
        assert roster.read_bytes() == original
    else:
        assert not reads and not roster.exists()
        assert notice in result.output and "project register" not in result.output
        assert layout.verified_birth(root) is not None


@pytest.mark.parametrize("location", ["workspace", "destination"])
@pytest.mark.parametrize("anchor", ["copier", "plc", "session"])
def test_native_create_rejects_existing_identity_without_display_reads(
    enabled: Path, monkeypatch: pytest.MonkeyPatch, location: str, anchor: str,
) -> None:
    from auto_pm.application.core.project_scanner import ProjectScanner

    destination = enabled.parent / "outside"
    destination.mkdir()
    existing = (enabled if location == "workspace" else destination) / "Existing"
    existing.mkdir()
    pid = "SW-2099-826"
    if anchor == "copier":
        (existing / ".copier-answers.yml").write_text(f"project_id: {pid}\n", encoding="utf-8")
    elif anchor == "plc":
        (existing / ".plc.json").write_text(json.dumps({"name": pid}), encoding="utf-8")
    else:
        (existing / f"PM_SESSION_{pid}.md").touch()

    def unexpected(*args: object) -> None:
        pytest.fail("Duplicate check requested presentation metadata")

    for name in ("_read_version_from_pyproject", "_attach_asset_summary", "_enrich_from_plc_json"):
        monkeypatch.setattr(ProjectScanner, name, unexpected)
    before = snapshot(enabled), snapshot(destination)
    result = CliRunner().invoke(cli, [
        "-w", str(enabled), "project", "create", "--stack", "python", "--id", pid,
        "--name", "Different", "--dest-dir", str(destination),
    ])
    assert result.exit_code != 0 and "已被使用" in result.output, result.output
    assert (snapshot(enabled), snapshot(destination)) == before


@pytest.mark.parametrize("action", ["create", "import"])
@pytest.mark.parametrize("case", ["denied", "io", "linked", "invalid", "workspace", "other_end", "healthy"])
def test_destination_checks_before_writes(
    enabled: Path, monkeypatch: pytest.MonkeyPatch, action: str, case: str,
) -> None:
    source = enabled.parent / "SW-2099-827_Imported"
    outside = enabled.parent / "outside"
    outside.mkdir()
    source.mkdir()
    (source / "main.py").write_text("pass\n", encoding="utf-8")
    (source / ".copier-answers.yml").write_text("project_id: SW-2099-827\nstack: python\n", encoding="utf-8")
    roster = enabled / personal.TEAM_REGISTRY
    if case in {"workspace", "other_end"}:
        other = outside / "Existing" if action == "create" else source
        broken = enabled / "Existing" if case == "workspace" else other
        broken.mkdir(exist_ok=True)
        (broken / ".copier-answers.yml").write_text("project_id: [\n", encoding="utf-8")
    elif case != "healthy":
        roster.parent.mkdir()
        if case != "denied":
            roster.write_text('{"schema_version":"workspace-registry.v1","projects":[]}', encoding="utf-8")
        if case == "invalid":
            roster.write_text("{}", encoding="utf-8")
        if case == "linked":
            os.link(roster, enabled / "alias.json")

    lstat = os.lstat
    read = Path.read_bytes

    def checked_stat(path, *args, **kwargs):
        if not isinstance(path, int) and Path(os.fsdecode(path)) == roster:
            raise PermissionError("synthetic")
        return lstat(path, *args, **kwargs)

    def checked_read(path: Path) -> bytes:
        if path == roster:
            raise OSError("synthetic")
        return read(path)

    def state():
        data = personal.personal_data_directory()
        paths = (source, enabled, outside, data / "native-origins", data / "personal-workspaces")
        return [(path.exists(), snapshot(path)) for path in paths]

    args = (["--stack", "python", "--id", "SW-2099-827", "--name", "Synthetic", "--dest-dir", str(outside)]
            if action == "create" else [str(source)])
    before = state()
    with monkeypatch.context() as scoped:
        if case == "denied":
            scoped.setattr(os, "lstat", checked_stat)
        elif case == "io":
            scoped.setattr(Path, "read_bytes", checked_read)
        result = CliRunner().invoke(cli, ["-w", str(enabled), "project", action, *args])
    if case == "healthy":
        assert result.exit_code == 0, result.output
        if action == "create":
            created, = outside.glob("SW-2099-827*")
            assert layout.verified_birth(created) is not None
        else:
            copied, = enabled.rglob("main.py")
            assert copied.read_bytes() == (source / "main.py").read_bytes()
        return
    assert result.exit_code == 1 and "无法核实" in result.output, result.output
    assert state() == before
