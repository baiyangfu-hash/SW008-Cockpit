"""Use real synthetic project folders, CLI commands and the professional desktop service."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from click.testing import CliRunner

from auto_pm.application.core.project_scanner import ProjectIdentityError
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.system_facade import SystemFacade
from auto_pm.ui.cli.__main__ import cli
from auto_pm.ui.factories import make_pm_session_service
from auto_pm.ui.qml.bridges.system_bridge import SystemBridge

PID = "SW-2099-811"
OTHER = "SW-2099-812"


def make_project(path: Path, pid: str):
    path.mkdir(parents=True)
    (path / ".copier-answers.yml").write_text(
        f"project_id: {pid}\nproject_name: {path.name}\nstack: python\nbusiness_line: SW\n",
        encoding="utf-8",
    )
    return path


def run(workspace, *args):
    return CliRunner().invoke(cli, ["-w", str(workspace), *map(str, args)])


def test_duplicate_create_import_and_explicit_project_read(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    def create(name):
        return run(ws, "project", "create", "--stack", "python", "--id", PID, "--name", name)
    assert (first := create("First")).exit_code == 0, first.output
    assert (duplicate := create("Second")).exit_code != 0 and "已被使用" in duplicate.output
    imported = make_project(tmp_path / "source" / "Copy", PID)
    result = run(ws, "project", "import", imported)
    assert result.exit_code != 0 and "已被使用" in result.output
    assert sorted(item.name for item in ws.rglob(".copier-answers.yml")) == [".copier-answers.yml"]

    old = make_project(ws / "Elsewhere" / "Second", PID)
    service = ProjectService(str(ws))
    assert len([p for p in service.list_projects() if p.project_id == PID]) == 2
    result = run(ws, "project", "show", PID)
    assert result.exit_code != 0 and "多个工程" in result.output
    assert ProjectService(str(old)).get_project(PID).path == str(old)


def test_two_project_creators_cannot_reserve_same_number(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    svc = ProjectService(str(ws))
    started = Event()
    def second():
        started.set()
        with svc.reserve_project_destination(PID, str(ws / "Second")):
            pytest.fail("second claimant obtained a duplicate ID")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with svc.reserve_project_destination(PID, str(ws / "First")):
            competing = pool.submit(second)
            assert started.wait(timeout=5)
            make_project(ws / "First", PID)
        with pytest.raises(ProjectIdentityError, match="已被使用"):
            competing.result(timeout=5)


def test_workspace_root_with_nested_same_id_is_one_logical_project(tmp_path):
    make_project(tmp_path / "old", PID)
    make_project(tmp_path / "old" / "PLC" / "assets", PID)
    assert ProjectService(str(tmp_path)).get_project(PID).path == str(tmp_path / "old")


def test_session_cli_uses_named_owner_for_view_check_and_archive(tmp_path):
    ws = tmp_path / "workspace"
    a = make_project(ws / "group" / "Alpha", PID)
    b = make_project(ws / "group" / "Beta", OTHER)
    sa = a / f"PM_SESSION_{PID}.md"
    sb = b / f"PM_SESSION_{OTHER}.md"
    sa.write_text("## 2. Current Focus\nA-only\n## 6. 实施\nA data\n", encoding="utf-8")
    sb.write_text("## 2. Current Focus\nB-only\n## 6. 实施\nB data\n", encoding="utf-8")
    before = sa.read_bytes(), sb.read_bytes()
    for action in (["view"], ["check"], ["archive", "--section", "6", "--dry-run"]):
        result = run(ws, "pm-session", *action, "--project-root", a, "--project-id", OTHER)
        assert result.exit_code != 0 and "没有项目" in result.output
    view = run(ws, "pm-session", "view", "--project-id", OTHER)
    assert view.exit_code == 0 and "B-only" in view.output and "A-only" not in view.output
    assert (sa.read_bytes(), sb.read_bytes()) == before


def test_desktop_session_switch_and_archive_only_selected_project(tmp_path):
    a = make_project(tmp_path / "group" / "Alpha", PID)
    b = make_project(tmp_path / "group" / "Beta", OTHER)
    for path, code in ((a, PID), (b, OTHER)):
        (path / f"PM_SESSION_{code}.md").write_text(
            "## 2. Current Focus\n" + path.name + "\n## 6. 实施\n\nitem 1\nitem 2\n", encoding="utf-8")
    sa, sb = a / f"PM_SESSION_{PID}.md", b / f"PM_SESSION_{OTHER}.md"
    before = sa.read_bytes()
    bridge = SystemBridge(SystemFacade(pm_session_service=make_pm_session_service(str(tmp_path))))
    assert "多个工程" in bridge.runPmSessionCheck()["error"]
    assert bridge.runPmSessionCheck(PID)["file_path"] == str(sa)
    assert bridge.runPmSessionCheck(OTHER)["file_path"] == str(sb)
    assert "error" in bridge.runPmSessionCheck("SW-2099-999")
    preview = bridge.archivePmSession("6", 0, True, OTHER)
    assert preview["is_dry_run"] and Path(preview["archive_file"]).is_relative_to(b)
    changed = bridge.archivePmSession("6", 0, False, OTHER)
    assert not changed["is_dry_run"] and Path(changed["archive_file"]).is_file()
    assert sa.read_bytes() == before


def test_ambiguous_legacy_roots_are_not_repaired_on_startup(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from auto_pm.ui import ledger_self_heal

    make_project(tmp_path / "A", PID)
    make_project(tmp_path / "B", PID)
    c = make_project(tmp_path / "C", OTHER)
    context = Mock()
    context.resolve.return_value = SimpleNamespace(conflicts=())
    monkeypatch.setattr(ledger_self_heal, "WorkspaceContextService", lambda _: context)
    repair = Mock()
    ledger_self_heal.heal_project_ledgers(str(tmp_path), ProjectService(str(tmp_path)).list_projects(), repair, "启动")
    repair.auto_fix.assert_called_once_with(str(c))


def test_real_window_refuses_ambiguous_project_then_opens_selected_root(tmp_path):
    import os
    import subprocess
    import sys

    import auto_pm

    ws = tmp_path / "workspace"
    make_project(ws / "A", PID)
    make_project(ws / "B", PID)
    make_project(ws / "C", OTHER)
    profile = tmp_path / "profile"
    profile.mkdir()
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    env["PYTHONPATH"] = str(Path(auto_pm.__file__).resolve().parent.parent)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    subprocess.run([sys.executable, str(Path(__file__).resolve()), str(ws)], env=env, check=True, timeout=60)


if __name__ == "__main__":
    import sys
    import traceback

    from PySide6.QtCore import QObject, QTimer
    from PySide6.QtGui import QGuiApplication

    from auto_pm.ui.qml_main_window import run_qml_gui

    application = QGuiApplication([])
    errors = []

    def exercise():
        try:
            window, = application.topLevelWindows()
            window.switchToProjectTab(PID, "A", 0)
            assert window.property("currentPage") == "projectList"
            assert window.property("currentProjectId") == ""
            refusal = window.findChild(QObject, "projectIdentityDialog")
            assert refusal.property("visible")
            refusal.close()
            window.switchToProjectTab(OTHER, "C", 0)
            assert window.property("currentPage") == "workspace"
            assert window.property("currentProjectId") == OTHER
        except BaseException:
            errors.append(traceback.format_exc())
        finally:
            application.quit()

    QTimer.singleShot(350, exercise)
    exit_code = run_qml_gui(sys.argv[1])
    assert not errors, "\n".join(errors)
    sys.exit(exit_code)
