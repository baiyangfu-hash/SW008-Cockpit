"""Exercise the creation preview in real Qt sessions with isolated portable examples."""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest


@pytest.mark.parametrize("stack", ["python", "plc"])
def test_default_category_retains_workspace(tmp_path: Path, stack: str) -> None:
    from auto_pm.application.core.paths import (
        project_workspace_for_parent,
        resolve_project_destination,
    )

    category = Path(resolve_project_destination(str(tmp_path), stack))
    assert project_workspace_for_parent(category / "line") == tmp_path
    research = tmp_path / "01_Project自动化项目管理" / "Python自动化项目总库" / "02_在研项目"
    research.mkdir(parents=True)
    assert project_workspace_for_parent(Path(resolve_project_destination(str(tmp_path), stack))) == tmp_path


@pytest.mark.production_guards
@pytest.mark.parametrize("state", ["opened", "restore_failed", "empty"])
def test_new_project_numbering_follows_open_workspace(tmp_path: Path, state: str) -> None:
    import auto_pm

    profile = tmp_path / "profile"
    profile.mkdir()
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", __file__, str(tmp_path),
         str(Path(auto_pm.__file__).resolve().parents[1]), state],
        env=env, capture_output=True, encoding="utf-8", timeout=45,
    )
    assert child.returncode == 0, child.stdout + child.stderr


def _exercise(base: Path, state: str) -> None:
    from click.testing import CliRunner
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLabel, QLineEdit, QPushButton
    from test_window_snapshot import window_snapshot

    from auto_pm import __version__
    from auto_pm.application.core.paths import read_workspace_preference
    from auto_pm.infrastructure.continuity_store import ContinuityStore
    from auto_pm.infrastructure.personal_workspace import personal_data_directory
    from auto_pm.ui.boss_qml_window import shutdown_cockpit
    from auto_pm.ui.cli.__main__ import cli
    from auto_pm.ui.personal_cockpit import PersonalCockpit
    from auto_pm.ui.portable_examples import PROJECT_ID, validate_example

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    root, other = base / "workspace", base / "other"
    alternate = root / "alternate"
    alternate.mkdir(parents=True)
    other.mkdir()
    result = CliRunner().invoke(cli, [
        "-w", str(root), "project", "create", "--stack", "python", "--auto-id", "--name", "First",
    ])
    assert result.exit_code == 0, result.output
    first, = (root / "0100_项目").iterdir()
    next_folder = first.name.replace("001_First", "002_Second")
    assert next_folder.endswith("002_Second")
    ignored = root / "_ignored"
    ignored.mkdir()
    backup = root / "备份"
    backup.mkdir()
    deep = root / "one/two/three/four/five"
    deep.mkdir(parents=True)

    # Use the launcher's own examples, never create personal bindings or fake a current window.
    launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / "packaging/windows/trial_gui.py"))
    active = first.parent / "Demo Workspace"
    preview = base / "examples" / ("b" * 24) / "Demo Workspace"
    for folder in (active, preview):
        folder.mkdir(parents=True)
        launcher["seed_project"](folder)
        store = ContinuityStore(folder)
        try:
            store.initialize(datetime.now(UTC).isoformat(), __version__)
        finally:
            store.close_read_snapshot()
        validate_example(folder)

    registrations = personal_data_directory() / "personal-workspaces"

    def snapshot() -> dict[Path, object]:
        folders = [root, other, preview]
        if registrations.exists():
            folders.append(registrations)
        owner = session.bridge._window_session if session.bridge is not None else None
        assert (owner is not None) == (state == "opened")
        return window_snapshot(active, owner, *folders)

    failures: list[Exception] = []
    session = PersonalCockpit(active, lambda: None, examples=base / "examples")
    previous = None
    problem = ""
    if state != "empty":
        session.open_folder(active, restore=True)
        app.processEvents()
        assert session.engine is not None and session.bridge is not None
        assert session.workspace == read_workspace_preference() == active
        assert session.engine.rootObjects()[0].property("currentProjectId") == PROJECT_ID
        if state == "restore_failed":
            assert shutdown_cockpit(session.engine, session.bridge)
            app.processEvents()
            previous = read_workspace_preference()
            assert previous == active
            # The new launcher no longer recognizes A as its demo. A has no personal binding.
            session = PersonalCockpit(base / "new-demo", lambda: None, examples=base / "examples")
    before = snapshot()
    if previous is not None:
        with pytest.raises(ValueError, match="请确认要打开的本地工程目录") as refusal:
            session.open_folder(previous, restore=True)
        problem = f"上次工程未能打开：{refusal.value}"
        assert session.workspace is None and session.engine is None and session.bridge is None
        assert snapshot() == before

    def check_form() -> None:
        dialog = app.activeModalWidget()
        assert isinstance(dialog, QDialog)
        try:
            fields = {field.accessibleName(): field for field in dialog.findChildren(QLineEdit)}
            location = fields["存放目录"]
            choose = dialog.findChild(QComboBox, "newProjectType")
            scope = dialog.findChild(QLabel, "newProjectNumberingRoot")
            assert choose is not None and scope is not None
            create = next(b for b in dialog.findChildren(QPushButton) if b.text() == "创建并打开")
            fields["工程名称"].setText("Second")
            assert not create.isEnabled()
            choose.setCurrentIndex(1)
            if state != "opened":
                assert location.text() == str(Path.home() / "Projects")
                assert not create.isEnabled() and not Path(location.text()).exists()
                assert "尚未确定工作区" in scope.text() and str(root) not in scope.text()
                if state == "restore_failed":
                    location.setText(str(active))
                    assert not create.isEnabled()
                    assert any("不能在已有工程内新建" in label.text() for label in dialog.findChildren(QLabel))
                location.setText(str(other))
                assert create.isEnabled() and scope.text() == f"编号范围：{other}"
                expected = other / first.name.replace("001_First", "001_Second")
                assert any(f"创建位置 {expected}" in label.text() for label in dialog.findChildren(QLabel))
                return
            assert location.text() == str(first.parent)
            choose.setCurrentIndex(2)
            assert location.text() == str(root / "0100_PLC自动化")
            assert not create.isEnabled() and not Path(location.text()).exists()
            choose.setCurrentIndex(1)
            for parent in (first.parent, alternate):
                location.setText(str(parent))
                assert create.isEnabled()
                assert scope.text() == f"编号范围：{root}"
                assert f"模板 python-starter\n创建位置 {parent / next_folder}" in [
                    label.text() for label in dialog.findChildren(QLabel)
                ]
            choose.setCurrentIndex(2)
            assert location.text() == str(alternate) and not create.isEnabled()
            choose.setCurrentIndex(1)
            for rejected in (active, first, other, ignored, backup, deep):
                location.setText(str(rejected))
                assert not create.isEnabled()
                assert scope.text() == f"编号范围：{root}"
        except Exception as error:
            failures.append(error)
        finally:
            next(b for b in dialog.findChildren(QPushButton) if b.text() == "取消").click()

    def center() -> None:
        lobby = app.activeModalWidget()
        assert isinstance(lobby, QDialog)
        try:
            entry = lobby.findChild(QLineEdit, "projectDirectory")
            new_project = lobby.findChild(QPushButton, "createTypedProject")
            assert entry is not None and new_project is not None
            if problem:
                status = lobby.findChild(QLabel, "projectCenterStatus")
                assert status is not None and status.text() == problem and entry.text() == str(active)
            chooser = next(c for c in lobby.findChildren(QComboBox) if c.accessibleName() == "已有版本的示例")
            chooser.setCurrentIndex(1)
            chooser.activated.emit(1)
            assert entry.text() == str(preview)
            QTimer.singleShot(0, check_form)
            new_project.click()
            assert entry.text() == str(preview)
        except Exception as error:
            failures.append(error)
        finally:
            lobby.reject()

    engine = session.engine
    try:
        QTimer.singleShot(0, center)
        assert not session.choose_folder(previous, problem)
        if failures:
            raise failures[0]
        assert session.engine is engine
        if state == "opened":
            assert engine is not None and session.workspace == active
            assert engine.rootObjects()[0].property("currentProjectId") == PROJECT_ID
        else:
            assert session.workspace is None and session.engine is None
        assert read_workspace_preference() == (None if state == "empty" else active)
        assert snapshot() == before
    finally:
        if engine is not None and session.bridge is not None:
            assert shutdown_cockpit(engine, session.bridge)
        app.processEvents()


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[2])
    _exercise(Path(sys.argv[1]).resolve(), sys.argv[3])
