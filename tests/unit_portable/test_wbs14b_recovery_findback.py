"""WBS-14B recovery find-back, two-step restore/re-takeover, and counterexample guard tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.production_guards
@pytest.mark.parametrize(
    "scenario",
    ["positive_findback_and_retakeover", "negative_git_mismatch", "negative_deleted_directory"],
)
def test_wbs14b_recovery_findback(tmp_path: Path, scenario: str) -> None:
    import auto_pm

    profile = tmp_path / "profile"
    profile.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    child = subprocess.run(
        [
            sys.executable, "-B", "-X", "utf8", __file__,
            str(tmp_path), str(Path(auto_pm.__file__).resolve().parents[1]), scenario,
        ],
        env=env, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert child.returncode == 0, f"STDOUT:\n{child.stdout}\nSTDERR:\n{child.stderr}"


def _git(folder: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run(["git", "-C", str(folder), *args], check=True, env=env, capture_output=True)


def _cli_onboard(folder: Path) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "auto_pm", "--workspace", str(folder), "agent", "onboard", "--json"],
        capture_output=True, encoding="utf-8", timeout=30,
    )
    data = json.loads(proc.stdout)
    data["_returncode"] = proc.returncode
    return data


def _make_same_name(base: Path, *, git_b: bool) -> tuple[Path, Path, Path, Path]:
    from auto_pm.infrastructure.personal_workspace import register_personal_workspace

    left = base / "zone-a" / "same-name"
    right = base / "zone-b" / "same-name"
    for folder, code, use_git in ((left, "SIM-101", True), (right, "SIM-204", git_b)):
        folder.mkdir(parents=True)
        (folder / "README.md").write_text(f"# 同名工程 ({code})\n", encoding="utf-8")
        (folder / ".copier-answers.yml").write_text(
            f"project_id: {code}\nproject_name: 同名工程\nstack: python\n", encoding="utf-8",
        )
        if use_git:
            _git(folder, "init", "-q")
            _git(folder, "add", ".")
            _git(folder, "commit", "-q", "-m", f"init {code}")
    return left, right, register_personal_workspace(left), register_personal_workspace(right)


def _exercise(base: Path, scenario: str) -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
        QDialog,
        QLabel,
        QLineEdit,
        QListView,
        QMessageBox,
        QPlainTextEdit,
        QPushButton,
    )

    from auto_pm.application.core.project_center import center_projects
    from auto_pm.application.core.project_git_conversion import (
        convert_git_binding,
        preview_git_conversion,
    )
    from auto_pm.infrastructure.personal_workspace import personal_state_root
    from auto_pm.ui.boss_qml_window import shutdown_cockpit
    from auto_pm.ui.personal_cockpit import PersonalCockpit

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    session = PersonalCockpit(base / "unused-demo", lambda: None)
    failures: list[Exception] = []

    def answer_box(expected_title: str, button: QMessageBox.StandardButton, trigger) -> None:
        seen: list[str] = []

        def poll() -> None:
            box = next((w for w in app.topLevelWidgets() if isinstance(w, QMessageBox) and w.isVisible()), None)
            if box is None:
                QTimer.singleShot(20, poll)
                return
            seen.append(box.windowTitle())
            btn = box.button(button)
            if box.windowTitle() != expected_title or btn is None:
                box.reject()
                return
            btn.click()

        QTimer.singleShot(25, poll)
        trigger()
        app.processEvents()
        assert seen == [expected_title], f"Expected {expected_title!r}, saw {seen!r}"

    def inspect_connections(dlg: QDialog, checker) -> None:
        done: list[bool] = []

        def poll() -> None:
            page = next(
                (w for w in app.topLevelWidgets() if isinstance(w, QDialog) and w.objectName() == "connectionRecovery" and w.isVisible()),
                None,
            )
            if page is None:
                QTimer.singleShot(20, poll)
                return
            try:
                app.processEvents()
                assert {b.objectName() for b in page.findChildren(QPushButton)} == {"backToLobby", "connectionReport"}
                checker(page)
                done.append(True)
            except Exception as error:
                failures.append(error)
            finally:
                page.reject()

        QTimer.singleShot(25, poll)
        dlg.findChild(QPushButton, "openConnections").click()
        app.processEvents()
        if failures:
            raise failures[0]
        assert done == [True]

    def pick_folder(dlg: QDialog, folder: Path) -> None:
        picker = dlg.findChild(QComboBox, "registeredProjects")
        view = dlg.findChild(QListView, "projectList")
        assert picker and view
        idx = next(i for i in range(1, picker.count()) if picker.itemData(i).folder == folder.resolve())
        view.setCurrentIndex(picker.model().index(idx, 0))
        app.processEvents()

    def run_center(cb) -> bool:
        def poll() -> None:
            dlg = next(
                (w for w in app.topLevelWidgets() if isinstance(w, QDialog) and w.objectName() == "projectCenter" and w.isVisible()),
                None,
            )
            if dlg is None:
                QTimer.singleShot(25, poll)
                return
            try:
                app.processEvents()
                cb(dlg)
            except Exception as error:
                failures.append(error)
                dlg.reject()

        QTimer.singleShot(35, poll)
        accepted = session.choose_folder()
        if failures:
            raise failures[0]
        return accepted

    try:
        if scenario == "positive_findback_and_retakeover":
            left, right, slot_a, slot_b = _make_same_name(base, git_b=True)
            pid_b = f"LOCAL-{slot_b.name[:16].upper()}"

            def drive(dlg: QDialog) -> None:
                pick_folder(dlg, right)
                answer_box("确认解除接管", QMessageBox.StandardButton.Yes, dlg.findChild(QPushButton, "detachRegisteredProject").click)
                pick_folder(dlg, right)
                answer_box("确认移出工程列表", QMessageBox.StandardButton.Yes, dlg.findChild(QPushButton, "archiveInactiveProject").click)
                assert len(center_projects()) == 1 and len(center_projects(include_archived=True)) == 2

                # Archived registration must still be visible read-only in Connection & Recovery
                def check_archived(page: QDialog) -> None:
                    rows = page.findChildren(QLabel, "archivedRegistration")
                    assert len(rows) == 1
                    text = rows[0].text()
                    assert pid_b in text and "zone-b/same-name" in text and "恢复列表显示" in text
                    assert Path(rows[0].accessibleDescription()) == right.resolve()
                    assert not page.findChildren(QLabel, "detachedRegistration")

                inspect_connections(dlg, check_archived)

                # Step 1: find back by original path -> restore listing only (still detached!)
                dlg.findChild(QLineEdit, "projectDirectory").setText(str(right))
                app.processEvents()
                answer_box("确认恢复列表显示", QMessageBox.StandardButton.Yes, dlg.findChild(QPushButton, "takeOverExistingProject").click)

                hint = dlg.findChild(QLabel, "selectionHint")
                spec = dlg.findChild(QPlainTextEdit, "projectCenterSpecifications")
                handoff = dlg.findChild(QPlainTextEdit, "projectCenterHandoff")
                submit = dlg.findChild(QPushButton, "takeOverExistingProject")
                assert hint and spec and handoff and submit
                assert "重新接管…" in hint.text() and "已解除接管" in hint.text()
                assert "重新接管…" in spec.toPlainText() and "请选择可用的原工程" not in spec.toPlainText()
                assert "重新接管…" in handoff.toPlainText() and "请选择可用的原工程" not in handoff.toPlainText()
                assert submit.isEnabled() and submit.text() == "重新接管…"
                assert session.workspace is None

                cli_detached = _cli_onboard(right)
                assert cli_detached["_returncode"] != 0 and cli_detached.get("ok") is False
                assert "已解除接管" in cli_detached.get("reason", "")

                # Step 2a: cancel explicit re-takeover keeps detached state
                answer_box("重新接管此工程？", QMessageBox.StandardButton.Cancel, submit.click)
                assert session.workspace is None
                assert any(p.folder == right.resolve() and p.status == "已解除接管" for p in center_projects())

                # Step 2b: confirm explicit re-takeover opens target B with same LOCAL registration
                answer_box("重新接管此工程？", QMessageBox.StandardButton.Yes, submit.click)

            assert run_center(drive)
            assert session.workspace == right.resolve()
            assert personal_state_root(left) == slot_a
            assert personal_state_root(right) == slot_b
            assert len(center_projects(include_archived=True)) == 2
            cli_after = _cli_onboard(right)
            assert cli_after["_returncode"] == 0 and cli_after["project"]["project_id"] == pid_b
            return

        if scenario == "negative_git_mismatch":
            left, right, slot_a, slot_b = _make_same_name(base, git_b=False)
            pid_b = f"LOCAL-{slot_b.name[:16].upper()}"
            convert_git_binding(preview_git_conversion(right))

            def detach_and_archive(dlg: QDialog) -> None:
                pick_folder(dlg, right)
                answer_box("确认解除接管", QMessageBox.StandardButton.Yes, dlg.findChild(QPushButton, "detachRegisteredProject").click)
                pick_folder(dlg, right)
                answer_box("确认移出工程列表", QMessageBox.StandardButton.Yes, dlg.findChild(QPushButton, "archiveInactiveProject").click)
                dlg.reject()

            assert not run_center(detach_and_archive)

            # Replace B's .git with an unrelated repo
            shutil.rmtree(right / ".git")
            _git(right, "init", "-q")
            (right / "unrelated.txt").write_text("other\n", encoding="utf-8")
            _git(right, "add", ".")
            _git(right, "commit", "-q", "-m", "unrelated")

            def inspect_mismatch(dlg: QDialog) -> None:
                def check_archived_broken(page: QDialog) -> None:
                    rows = page.findChildren(QLabel, "archivedRegistration")
                    assert len(rows) == 1 and pid_b in rows[0].text() and "原绑定不可用" in rows[0].text()

                inspect_connections(dlg, check_archived_broken)

                dlg.findChild(QLineEdit, "projectDirectory").setText(str(right))
                app.processEvents()
                answer_box("确认恢复列表显示", QMessageBox.StandardButton.Yes, dlg.findChild(QPushButton, "takeOverExistingProject").click)
                detail = dlg.findChild(QLabel, "projectCenterDetail")
                hint = dlg.findChild(QLabel, "selectionHint")
                submit = dlg.findChild(QPushButton, "takeOverExistingProject")
                recover = dlg.findChild(QPushButton, "recoverGitBinding")
                assert detail and hint and submit and recover
                assert "无法核验" in detail.text() and "保留" in detail.text()
                assert "不会自动重绑" in hint.text()
                assert not submit.isEnabled() and not recover.isEnabled()
                dlg.reject()

            assert not run_center(inspect_mismatch)
            assert session.workspace is None
            assert personal_state_root(left) == slot_a
            assert any(p.project_id == pid_b and p.display_status == "原绑定不可用" for p in center_projects())
            cli_broken = _cli_onboard(right)
            assert cli_broken["_returncode"] != 0 and cli_broken.get("ok") is False
            assert "受管 Git 身份" in cli_broken.get("reason", "")
            return

        if scenario == "negative_deleted_directory":
            left, right, slot_a, slot_b = _make_same_name(base, git_b=False)
            pid_b = f"LOCAL-{slot_b.name[:16].upper()}"

            def detach_b(dlg: QDialog) -> None:
                pick_folder(dlg, right)
                answer_box("确认解除接管", QMessageBox.StandardButton.Yes, dlg.findChild(QPushButton, "detachRegisteredProject").click)
                dlg.reject()

            assert not run_center(detach_b)
            shutil.rmtree(right)

            def inspect_missing(dlg: QDialog) -> None:
                pick_folder(dlg, right)
                detail = dlg.findChild(QLabel, "projectCenterDetail")
                hint = dlg.findChild(QLabel, "selectionHint")
                submit = dlg.findChild(QPushButton, "takeOverExistingProject")
                recover = dlg.findChild(QPushButton, "recoverGitBinding")
                archive = dlg.findChild(QPushButton, "archiveInactiveProject")
                assert detail and hint and submit and recover and archive
                assert "原工程目录不存在或无法访问" in detail.text()
                assert "暂不能重新接管" in hint.text()
                assert not submit.isEnabled() and not recover.isEnabled() and archive.isEnabled()

                def check_conn_missing(page: QDialog) -> None:
                    rows = page.findChildren(QLabel, "detachedRegistration")
                    assert len(rows) == 1 and pid_b in rows[0].text() and "原目录不存在或无法访问" in rows[0].text()

                inspect_connections(dlg, check_conn_missing)
                dlg.reject()

            assert not run_center(inspect_missing)
            assert session.workspace is None
            assert personal_state_root(left) == slot_a
            assert len(center_projects(include_archived=True)) == 2
    finally:
        if session.engine is not None and session.bridge is not None:
            shutdown_cockpit(session.engine, session.bridge)


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[2])
    _exercise(Path(sys.argv[1]), sys.argv[3])
