"""Check the portable creation preview without opening a studio or changing the caller's role."""

from __future__ import annotations

import os
import subprocess
import sys
from functools import partial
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
def test_new_project_ignores_lobby_entry_and_keeps_numbering(tmp_path: Path) -> None:
    import auto_pm

    profile = tmp_path / "profile"
    profile.mkdir()
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", __file__, str(tmp_path), str(Path(auto_pm.__file__).resolve().parents[1])],
        env=env, capture_output=True, encoding="utf-8", timeout=45,
    )
    assert child.returncode == 0, child.stdout + child.stderr


def _exercise(base: Path) -> None:
    from click.testing import CliRunner
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLabel, QLineEdit, QPushButton

    from auto_pm.ui.cli.__main__ import cli
    from auto_pm.ui.personal_cockpit import PersonalCockpit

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

    def snapshot() -> dict[Path, bytes | None]:
        return {p: p.read_bytes() if p.is_file() else None for folder in (root, other) for p in folder.rglob("*")}

    before = snapshot()
    failures: list[Exception] = []
    session = PersonalCockpit(base / "unused", lambda: None)

    def check_form(known: bool) -> None:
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
            if not known:
                assert location.text() == str(Path.home() / "Projects")
                assert not Path(location.text()).exists()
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
            for rejected in (first, other, ignored, backup, deep):
                location.setText(str(rejected))
                assert not create.isEnabled()
                assert scope.text() == f"编号范围：{root}"
        except Exception as error:
            failures.append(error)
        finally:
            next(b for b in dialog.findChildren(QPushButton) if b.text() == "取消").click()

    def center(known: bool) -> None:
        lobby = app.activeModalWidget()
        assert isinstance(lobby, QDialog)
        try:
            entry = lobby.findChild(QLineEdit, "projectDirectory")
            new_project = lobby.findChild(QPushButton, "createTypedProject")
            assert entry is not None and new_project is not None
            entry.setText(str(other if known else first))
            QTimer.singleShot(0, lambda: check_form(known))
            new_project.click()
            assert entry.text() == str(other if known else first)
        except Exception as error:
            failures.append(error)
        finally:
            lobby.reject()

    for previous in (first, None):
        QTimer.singleShot(0, partial(center, previous is not None))
        assert not session.choose_folder(previous)
        if failures:
            raise failures[0]
        assert session.workspace is None and session.engine is None
        assert snapshot() == before


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[2])
    _exercise(Path(sys.argv[1]).resolve())
