"""Exercise the actual professional window and the pause barrier before PM setup."""
import json
import os
from pathlib import Path
import subprocess
import sys

import auto_pm
from test_m1_studio_state import action, workspace  # noqa: F401
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.workbench_use_cases import WorkbenchUseCases


def project(root, pid):
    folder = root / f"{pid}_Synthetic"
    folder.mkdir(parents=True)
    (folder / ".copier-answers.yml").write_text(json.dumps({
        "project_id": pid, "project_name": "Synthetic", "stack": "python", "business_line": "SW",
    }), encoding="utf-8")
    return folder


def test_paused_pm_initialization_writes_nothing(workspace):
    root, pid = workspace
    folder = ProjectService(str(root)).get_project(pid).path
    folder = Path(folder)
    def files():
        return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    action(workspace, "pause")
    before = files()
    outcome = WorkbenchUseCases(ProjectService(str(root))).initialize_project_pm(pid)
    assert not outcome.success and "PAUSED" in outcome.message
    assert files() == before



def test_professional_pm_init_click_cancel_confirm_and_reopen(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    root = tmp_path / "workspace"
    a = project(root, "SW-2099-701")
    b = project(root, "SW-2099-702")
    env = {**os.environ, **dict.fromkeys(("HOME","USERPROFILE","XDG_CONFIG_HOME","XDG_DATA_HOME",
                                         "LOCALAPPDATA","APPDATA"),str(profile)),
           "PYTHONPATH": str(Path(auto_pm.__file__).resolve().parent.parent), "AUTO_PM_AUTHOR": "Synthetic",
           "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software", "QML_DISABLE_DISK_CACHE":"1"}
    other = list(b.iterdir())
    for phase in ("create", "reopen"):
        subprocess.run([sys.executable, str(Path(__file__).resolve()), str(root), phase],
                       env=env, check=True, timeout=75)
        assert (a / "PM_SESSION_SW-2099-701.md").is_file()
        assert list(b.iterdir()) == other


def window_check(root, phase):
    from PySide6.QtCore import QPoint, Qt, QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlEngine
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest
    from auto_pm.ui.qml_main_window import run_qml_gui

    app = QGuiApplication([])
    problems = []

    def run():
        try:
            window, = [w for w in app.topLevelWindows() if w.isVisible()]
            pid = "SW-2099-701"
            window.selectProjectContext(pid, "Synthetic")
            QTest.qWait(100)
            def click(label):
                item = next(i for i in window.findChildren(QQuickItem) if i.isVisible() and i.isEnabled()
                            and i.property("text") == label and i.metaObject().indexOfSignal("clicked()") >= 0)
                pos = item.mapToScene(item.boundingRect().center())
                QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, QPoint(round(pos.x()),round(pos.y())))
                QTest.qWait(100)
            session = root / f"{pid}_Synthetic" / f"PM_SESSION_{pid}.md"
            dialog = window.findChild(QQuickItem, "pmInitializeConfirmDialog")
            if phase == "create":
                click("初始化 PM")
                assert dialog.isVisible() and dialog.property("projectId") == pid
                click("取消")
                assert not dialog.isVisible() and not session.exists()
                click("初始化 PM")
                click("确认初始化")
                assert session.is_file() and not dialog.isVisible()
            else:
                assert session.is_file() and not dialog.isVisible()
                bridge = QQmlEngine.contextForObject(window).contextProperty("workbenchBridge")
                assert pid in {p["project_id"] for p in bridge.listProjects()}
        except BaseException as exc:
            problems.append(exc)
        finally:
            app.quit()
    QTimer.singleShot(500, run)
    assert run_qml_gui(str(root)) == 0
    if problems:
        raise problems[0]


if __name__ == "__main__":
    window_check(Path(sys.argv[1]), sys.argv[2])
