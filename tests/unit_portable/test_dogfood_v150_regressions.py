"""Regression tests for v1.5.0 Dogfood findings (Issue #81: P1-P6, P8, P9)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import auto_pm
from auto_pm.application.core.agent_onboard_service import AgentOnboardError, AgentOnboardService
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.local_project_registration import register_local_folder
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.project_center import (
    CenterProject,
    archive_project,
    center_project_for_path,
    center_projects,
    preview_takeover,
    restore_project_listing,
)
from auto_pm.application.core.project_git_conversion import (
    convert_git_binding,
    preview_git_conversion,
)
from auto_pm.application.core.studio_state_service import StudioStateError, studio_operating_status
from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    detach_personal_root,
    enclosing_personal_workspace,
    has_git_boundary,
    personal_state_root,
    register_personal_workspace,
    registered_personal_roots,
)
from auto_pm.ui.project_browser import Listing


@pytest.fixture
def isolated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return profile


def _git(repo: Path, *args: str) -> None:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_", "AUTO_PM_"))
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)


def _ignore_empty_ancestor_git(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if has_git_boundary(folder):
        assert all(
            marker.is_dir() and not any(marker.iterdir())
            for parent in folder.parents
            if (marker := parent / ".git").exists()
        )
        monkeypatch.setattr(
            "auto_pm.infrastructure.personal_workspace.has_git_boundary",
            lambda path: (Path(path) / ".git").exists(),
        )
        monkeypatch.setattr(
            "auto_pm.application.core.local_project_registration.has_git_boundary",
            lambda path: any(
                (part / ".git").exists()
                for part in (Path(path), *Path(path).parents)
                if part != Path(Path(path).anchor)
            ),
        )


def test_p8_detached_empty_parent_does_not_block_child_takeover(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scenario 1: accidentally taken-over empty parent directory -> detached -> child takeover works.
    parent = tmp_path / "outer-container"
    child = parent / "demo-app"
    child.mkdir(parents=True)
    (child / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _ignore_empty_ancestor_git(parent, monkeypatch)

    parent_slot = register_personal_workspace(parent)
    detach_personal_root(parent, parent_slot)

    assert enclosing_personal_workspace(child) is None
    preview = preview_takeover(child)
    assert preview.folder == child.resolve()
    child_slot = register_personal_workspace(child)
    assert personal_state_root(child) == child_slot
    # Parent itself still remains detached and requires explicit reattach.
    with pytest.raises(PersonalWorkspaceError, match="已解除接管"):
        personal_state_root(parent)

    # Scenario 2: parent converted to managed Git -> detached -> empty .git removed -> child takeover still works.
    git_parent = tmp_path / "outer-git-container"
    git_child = git_parent / "sub" / "demo-app"
    git_child.mkdir(parents=True)
    (git_child / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    git_parent_slot = register_personal_workspace(git_parent)
    convert_git_binding(preview_git_conversion(git_parent))
    detach_personal_root(git_parent, git_parent_slot)
    shutil.rmtree(git_parent / ".git")

    assert enclosing_personal_workspace(git_child) is None
    assert preview_takeover(git_child).folder == git_child.resolve()
    git_child_slot = register_personal_workspace(git_child)
    assert personal_state_root(git_child) == git_child_slot

    # Security negative 1: active parent STILL blocks independent child takeover.
    active_parent = tmp_path / "active-parent"
    active_child = active_parent / "child"
    active_child.mkdir(parents=True)
    register_personal_workspace(active_parent)
    assert enclosing_personal_workspace(active_child) == active_parent.resolve()
    with pytest.raises(PersonalWorkspaceError, match="已接管工作空间"):
        preview_takeover(active_child)

    # Security negative 2: detached parent that owns local child registrations STILL refuses and names parent.
    parent_with_children = tmp_path / "parent-with-children"
    nested = parent_with_children / "nested-child"
    nested.mkdir(parents=True)
    slot_with_children = register_personal_workspace(parent_with_children)
    register_local_folder(parent_with_children, nested)
    detach_personal_root(parent_with_children, slot_with_children)
    with pytest.raises(PersonalWorkspaceError, match=r"上级目录 .*parent-with-children.*子工程登记"):
        preview_takeover(nested)

    # Security negative 3: active (non-detached) parent with broken Git identity refuses AND names parent.
    broken_parent = tmp_path / "broken-active-parent"
    broken_child = broken_parent / "child"
    broken_child.mkdir(parents=True)
    register_personal_workspace(broken_parent)
    convert_git_binding(preview_git_conversion(broken_parent))
    shutil.rmtree(broken_parent / ".git")
    with pytest.raises(PersonalWorkspaceError, match=r"上级目录 .*broken-active-parent.*原登记状态异常"):
        preview_takeover(broken_child)


def test_p8_existing_team_or_unverifiable_parent_still_stops_takeover_and_onboarding(
    tmp_path: Path, isolated_profile: Path,
) -> None:
    parent = tmp_path / "outer"
    child = parent / "demo"
    child.mkdir(parents=True)
    slot = register_personal_workspace(parent)
    detach_personal_root(parent, slot)
    child_slot = register_personal_workspace(child)
    pid = f"LOCAL-{child_slot.name[:16].upper()}"
    assert AgentOnboardService(child).onboard(project_id=pid)["project"]["project_id"] == pid
    with pytest.raises(StudioStateError, match="已解除接管"):
        studio_operating_status(parent)

    roster = parent / REGISTRY
    roster.parent.mkdir()
    roster.write_text('{"projects":[]}', encoding="utf-8")
    with pytest.raises(PersonalWorkspaceError, match="outer"):
        preview_takeover(child)
    with pytest.raises(PersonalWorkspaceError, match="outer"):
        register_personal_workspace(child)
    with pytest.raises(StudioStateError, match="多个已登记工作室"):
        studio_operating_status(child)
    with pytest.raises(AgentOnboardError, match="outer"):
        AgentOnboardService(child).onboard(project_id=pid)
    assert not (child_slot / ".auto-pm" / "continuity.db").exists()

    parent.rename(tmp_path / "previous")
    child.mkdir(parents=True)
    with pytest.raises(PersonalWorkspaceError, match="上级目录 .*outer"):
        preview_takeover(child)
    assert (slot / "detached").is_file()


def test_p5_hiding_unavailable_binding_only_changes_visibility_and_keeps_protection(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from auto_pm.ui.qml.bridges.update_download import _protected

    folder = tmp_path / "original"
    folder.mkdir()
    slot = register_personal_workspace(folder)
    identity = (slot / "identity.json").read_bytes()
    away = tmp_path / "away"
    folder.rename(away)
    row, = center_projects()
    assert row.status == "原绑定不可用"
    archive_project(row)
    assert not center_projects() and not (slot / "detached").exists()
    assert registered_personal_roots() == ((folder, slot, "原绑定不可用"),)
    away.rename(folder)
    assert not center_projects()
    assert folder in _protected(tmp_path / "other", tmp_path / "downloads")
    original = center_project_for_path(folder)
    assert original and original.archived and original.slot == slot and original.status == "已接管"
    with monkeypatch.context() as session:
        session.setenv("AUTO_PM_AGENT", "codex")
        with pytest.raises(StudioStateError):
            restore_project_listing(original)
    assert not center_projects()
    restore_project_listing(original)
    assert center_projects() == (original,) and not original.archived
    assert personal_state_root(folder) == slot and not (slot / "detached").exists()
    assert (slot / "identity.json").read_bytes() == identity


def test_p5_archive_inactive_or_deleted_project_hides_card_without_deleting_ledger(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "vanished-project"
    folder.mkdir()
    (folder / "README.md").write_text("# vanished\n", encoding="utf-8")
    _ignore_empty_ancestor_git(folder, monkeypatch)

    slot = register_personal_workspace(folder)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    draft = PlanningDraft.from_intent(
        PmIntent(
            request_id="REQ-VANISHED-001",
            subject_project_id=pid,
            objective="保留归档账本历史",
            acceptance_criteria=("不删除账本文件",),
        )
    )
    store = ContinuityStore(folder)
    store.create_planning_draft(draft)
    ledger_bytes = store.db_path.read_bytes()
    convert_git_binding(preview_git_conversion(folder))

    # Active project MUST be refused by archive_project.
    active_row = next(row for row in center_projects() if row.slot == slot)
    assert active_row.status == "已接管"
    with pytest.raises(PersonalWorkspaceError, match="仅可将已解除接管或原绑定不可用"):
        archive_project(active_row)

    # Detach and delete the folder to reproduce the exact zombie deadlock (detached + missing .git -> 原绑定不可用).
    detach_personal_root(folder, slot)
    shutil.rmtree(folder)
    zombie_row = next(row for row in center_projects() if row.slot == slot)
    assert zombie_row.status == "已解除接管"
    assert zombie_row.recovery_state == "原绑定不可用"
    assert zombie_row.display_status == "原绑定不可用"

    # Agent session MUST NOT be allowed to archive.
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    with pytest.raises(StudioStateError):
        archive_project(zombie_row)
    monkeypatch.delenv("AUTO_PM_AGENT")

    # Owner archives the zombie card -> disappears from lobby, ledger untouched on disk.
    identity = (slot / "identity.json").read_bytes()
    archive_project(zombie_row)
    assert all(row.slot != slot for row in center_projects())
    assert any(archived_slot == slot for _, archived_slot, _ in registered_personal_roots(include_archived=True))
    assert (slot / "identity.json").read_bytes() == identity
    assert (slot / "detached").is_file()
    assert store.db_path.read_bytes() == ledger_bytes

    # Intact folder that was detached + archived can still be explicitly re-taken over later.
    intact = tmp_path / "intact-project"
    intact.mkdir()
    intact_slot = register_personal_workspace(intact)
    detach_personal_root(intact, intact_slot)
    intact_row = next(row for row in center_projects() if row.slot == intact_slot)
    archive_project(intact_row)
    assert all(row.slot != intact_slot for row in center_projects())
    assert center_project_for_path(intact) == intact_row
    assert (intact, intact_slot, "已解除接管") in registered_personal_roots()

    re_preview = preview_takeover(intact)
    assert re_preview.resumes is True
    assert register_personal_workspace(intact, reattach=True) == intact_slot
    assert any(row.slot == intact_slot and row.status == "已接管" for row in center_projects())


def test_p1_p2_p3_clarify_fail_fast_spec_gate_and_rejects_git_metadata_scope(
    tmp_path: Path, isolated_profile: Path,
) -> None:
    folder = tmp_path / "plc-unbound"
    folder.mkdir()
    (folder / ".plc.json").write_text(json.dumps({"name": "PLC-SIM-001"}), encoding="utf-8")
    (folder / "README.md").write_text("# plc\n", encoding="utf-8")
    slot = register_personal_workspace(folder)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    service = AgentOnboardService(folder)
    handoff = service.build_handoff(pid, cli_argv=["auto-pm", "-w", str(folder)])

    # P2: copied instruction clearly distinguishes pure read-only Q&A from file-modifying demands.
    assert "纯只读盘点或架构问答（严格零写盘、不建工单、不开工位）" in handoff["clipboard_text"]
    assert "ASK_CLARIFYING_QUESTIONS" in handoff["clipboard_text"]
    assert "REVIEW_SCOPE_SPECIFICATIONS" in handoff["clipboard_text"]

    # P1: unbound PLC project fails fast with REVIEW_SCOPE_SPECIFICATIONS on first clarify call (no multi-turn loop).
    first = service.clarify(
        project_id=pid,
        expect_identity=handoff["binding_identity"],
        personal_handoff=True,
        objective="根目录补一个 README",
    )
    assert first["stage"] == "scope_specification_required"
    assert first["next_action"] == "REVIEW_SCOPE_SPECIFICATIONS"
    assert first["ready_for_scope_draft"] is False
    assert first["specifications"]["missing"] == ["plc"]

    # P3: .git and .auto-pm are NEVER accepted into validated_scope_paths and guide user to Project Center.
    for forbidden in (".git", ".git/config", ".auto-pm/continuity.db"):
        res = service.clarify(
            project_id=pid,
            expect_identity=handoff["binding_identity"],
            personal_handoff=True,
            objective="建立本地 Git 仓库",
            acceptance_criteria=("本地存在基线提交",),
            scope_paths=(forbidden,),
        )
        assert res["validated_scope_paths"] == []
        assert res["ready_for_scope_draft"] is False
        assert res["next_action"] == "ASK_CLARIFYING_QUESTIONS"
        if ".git" in forbidden:
            assert any("转为受管 Git 工程…" in q and "无需先绑定规范库" in q for q in res["questions"])
        else:
            assert any(".auto-pm" in q for q in res["questions"])


def test_p4_onboard_distinguishes_no_git_no_commit_and_has_commit(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "git-readiness-project"
    folder.mkdir()
    (folder / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _ignore_empty_ancestor_git(folder, monkeypatch)
    slot = register_personal_workspace(folder)
    pid = f"LOCAL-{slot.name[:16].upper()}"

    def git_check() -> dict[str, str]:
        report = AgentOnboardService(folder).onboard(project_id=pid)
        return next(item for item in report["checks"] if item["id"] == "git_isolation_readiness")

    no_git = git_check()
    assert no_git["status"] == "warn"
    assert "转为受管 Git 工程…" in no_git["summary"]
    assert "无需先绑定规范库" in no_git["summary"]

    # Convert to managed Git without committing -> MUST remain warn (NO_COMMIT), not pass!
    convert_git_binding(preview_git_conversion(folder))
    no_commit = git_check()
    assert no_commit["status"] == "warn"
    assert "尚无首次提交" in no_commit["summary"]

    # After initial baseline commit -> transitions to pass!
    _git(folder, "add", ".")
    _git(folder, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "init")
    has_commit = git_check()
    assert has_commit["status"] == "pass"
    assert "有效基线提交" in has_commit["summary"]


def test_p6_listing_title_deduplicates_identical_project_id_and_name(tmp_path: Path) -> None:
    folder = tmp_path / "20_PLC项目" / "DJ-2099-005"
    folder.mkdir(parents=True)
    slot = tmp_path / "slot"
    slot.mkdir()
    proj = CenterProject(folder, folder, slot, "LOCAL-1234567890ABCDEF", "已接管")

    same = Listing(proj, "DJ-2099-005", "DJ-2099-005", "未分类", "已接管")
    assert same.title == "DJ-2099-005  ·  20_PLC项目/DJ-2099-005"

    distinct = Listing(proj, "同名工程", "SIM-101", "未分类", "已接管")
    assert distinct.title == "同名工程  ·  SIM-101  ·  20_PLC项目/DJ-2099-005"

    unnumbered = Listing(proj, "普通工程", "", "未分类", "已接管")
    assert unnumbered.title == "普通工程  ·  无业务编号  ·  20_PLC项目/DJ-2099-005"


_GUI_DOGFOOD_REGRESSION_SCRIPT = r"""
import shutil
import subprocess
import sys
from pathlib import Path

base = Path(sys.argv[1])
if len(sys.argv) > 2:
    sys.path.insert(0, sys.argv[2])

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QFileDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QWidget
from auto_pm.application.core.project_center import archive_project, center_projects
from auto_pm.application.core.project_git_conversion import convert_git_binding, preview_git_conversion
from auto_pm.application.core.studio_state_service import studio_operating_status
from auto_pm.infrastructure import personal_workspace
from auto_pm.infrastructure.personal_workspace import detach_personal_root, register_personal_workspace
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.personal_cockpit import PersonalCockpit

if personal_workspace.has_git_boundary(base):
    assert all(
        marker.is_dir() and not any(marker.iterdir())
        for parent in base.parents
        if (marker := parent / ".git").exists()
    )
    personal_workspace.has_git_boundary = lambda path: (Path(path) / ".git").exists()

app = QApplication([])
app.setQuitOnLastWindowClosed(False)

for converted in (False, True):
    outer = base / ("former-git" if converted else "plain")
    child = outer / "nested" / "demo"
    child.mkdir(parents=True)
    marker = child / "README.md"
    marker.write_bytes(b"synthetic")
    parent_slot = register_personal_workspace(outer)
    if converted:
        convert_git_binding(preview_git_conversion(outer))
    detach_personal_root(outer, parent_slot)
    if converted:
        (outer / ".git").rename(base / "retired-empty-git")
    for reopen in (False, True):
        window = PersonalCockpit(base / "unused", lambda: None)
        window.open_folder(child, restore=reopen)
        try:
            selected, = [item for item in center_projects() if item.folder == child]
            report = window._read_project(selected)
            assert report["read_only"] and report["project"]["project_id"] == window._current_id() == selected.project_id
            assert Path(report["project"]["project_root"]) == child
            if not reopen:
                original = selected.slot
            assert selected.slot == original and window.workspace == child
            assert studio_operating_status(child)["windows"] == 1
            assert not (original / ".auto-pm" / "continuity.db").exists()
            assert (parent_slot / "detached").is_file() and marker.read_bytes() == b"synthetic"
        finally:
            assert shutdown_cockpit(window.engine, window.bridge)
        assert studio_operating_status(child)["windows"] == 0

pending = base / "pending-binding"
pending.mkdir()
pending_slot = register_personal_workspace(pending)
detach_personal_root(pending, pending_slot)
subprocess.run(["git", "init", "-q", "-b", "main", str(pending)], check=True)
pending_row = next(row for row in center_projects() if row.slot == pending_slot)
assert pending_row.recovery_state == "原登记待恢复"
archive_project(pending_row)

managed = base / "managed-proj"
managed.mkdir()
(managed / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
managed_slot = register_personal_workspace(managed)
convert_git_binding(preview_git_conversion(managed))

zombie = base / "zombie-proj"
zombie.mkdir()
(zombie / "README.md").write_text("# zombie\n", encoding="utf-8")
zombie_slot = register_personal_workspace(zombie)
convert_git_binding(preview_git_conversion(zombie))
detach_personal_root(zombie, zombie_slot)
shutil.rmtree(zombie)

bad_vault = base / "wrong-vault-folder"
bad_vault.mkdir()

session = PersonalCockpit(base / "demo", lambda: None)
errors = []

def run_checks(dialog):
    try:
        card = dialog.findChild(QWidget, "selectionCard")
        assert card is not None
        # P6: per-project buttons live inside the right selection preview card; spec vault stays outside (footer).
        for name in (
            "switchRegisteredProject", "copyCenterOnboard", "refreshProjectChecks",
            "recoverGitBinding", "detachRegisteredProject", "archiveInactiveProject",
        ):
            assert card.findChild(QPushButton, name) is not None, f"Missing {name} inside selectionCard"
        assert card.findChild(QPushButton, "bindProjectSpecVault") is None
        assert dialog.findChild(QPushButton, "bindProjectSpecVault") is not None

        picker = dialog.findChild(QComboBox, "registeredProjects")
        recover = dialog.findChild(QPushButton, "recoverGitBinding")
        archive = dialog.findChild(QPushButton, "archiveInactiveProject")
        detach = dialog.findChild(QPushButton, "detachRegisteredProject")
        status = dialog.findChild(QLabel, "projectCenterStatus")

        # P6: already managed Git project shows disabled "已纳入受管 Git".
        managed_idx = next(i for i in range(1, picker.count()) if picker.itemData(i).slot == managed_slot)
        picker.setCurrentIndex(managed_idx)
        assert recover.text() == "已纳入受管 Git" and not recover.isEnabled()
        assert not archive.isEnabled()

        # P9: invalid spec vault error names the selected folder and exact reason.
        QFileDialog.getExistingDirectory = lambda *args, **kwargs: str(bad_vault)

        def accept_vault():
            box = app.activeModalWidget()
            if isinstance(box, QMessageBox):
                box.button(QMessageBox.StandardButton.Yes).click()

        QTimer.singleShot(30, accept_vault)
        dialog.findChild(QPushButton, "bindProjectSpecVault").click()
        assert "wrong-vault-folder" in status.text() and "spec_registry.json" in status.text(), status.text()

        # P5: zombie card enables archive button even though detach & recover are disabled; Cancel keeps, Yes hides.
        zombie_idx = next(i for i in range(1, picker.count()) if picker.itemData(i).slot == zombie_slot)
        picker.setCurrentIndex(zombie_idx)
        assert not detach.isEnabled() and not recover.isEnabled()
        assert archive.isEnabled() and archive.text() == "移出列表…"

        def answer(button, title, choice):
            def click():
                box = app.activeModalWidget()
                assert isinstance(box, QMessageBox) and box.windowTitle() == title
                assert box.defaultButton() == box.button(QMessageBox.StandardButton.Cancel)
                box.button(choice).click()
            QTimer.singleShot(30, click)
            button.click()

        answer(archive, "确认移出工程列表", QMessageBox.StandardButton.Cancel)
        assert any(picker.itemData(i).slot == zombie_slot for i in range(1, picker.count()))

        answer(archive, "确认移出工程列表", QMessageBox.StandardButton.Yes)
        assert all(picker.itemData(i).slot != zombie_slot for i in range(1, picker.count()))
        assert (zombie_slot / "identity.json").is_file()
        assert "已移出工程列表" in status.text()

        submit = dialog.findChild(QPushButton, "takeOverExistingProject")
        dialog.findChild(QLineEdit, "projectDirectory").setText(str(pending))
        answer(submit, "确认恢复列表显示", QMessageBox.StandardButton.Cancel)
        assert pending_row.archived and not picker.currentData()
        answer(submit, "确认恢复列表显示", QMessageBox.StandardButton.Yes)
        assert picker.currentData() == pending_row and not pending_row.archived
        assert recover.isEnabled() and not submit.isEnabled()
        assert pending_row.recovery_state == "原登记待恢复"
        answer(recover, "确认恢复原绑定", QMessageBox.StandardButton.Yes)
        assert picker.currentData().slot == pending_slot and submit.isEnabled()
        assert pending_row.recovery_state == "绑定已恢复，仍未接管"
        answer(submit, "重新接管此工程？", QMessageBox.StandardButton.Cancel)
        assert (pending_slot / "detached").is_file() and session.workspace is None
    except BaseException as error:
        errors.append(error)
    finally:
        dialog.reject()


class Driver(QObject):
    seen = False

    def eventFilter(self, widget, event):
        if not self.seen and event.type() == QEvent.Type.Show and isinstance(widget, QDialog) and widget.windowTitle() == "工程中心":
            self.seen = True
            QTimer.singleShot(0, lambda: run_checks(widget))
        return False


driver = Driver()
app.installEventFilter(driver)
assert not session.choose_folder()
app.removeEventFilter(driver)
if errors:
    raise errors[0]
assert driver.seen
"""


def test_p5_p6_p9_gui_project_center_archive_managed_git_button_and_spec_error(
    tmp_path: Path, isolated_profile: Path,
) -> None:
    script = tmp_path / "gui_dogfood_regressions.py"
    script.write_text(_GUI_DOGFOOD_REGRESSION_SCRIPT, encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AUTO_PM_", "GIT_", "GEMINI_CLI", "CODEX_"))
    }
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(isolated_profile)
    env.update(
        QT_QPA_PLATFORM="offscreen",
        QML_DISABLE_DISK_CACHE="1",
        PYTHONUTF8="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    source_root = str(Path(auto_pm.__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(tmp_path), source_root],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=45,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
