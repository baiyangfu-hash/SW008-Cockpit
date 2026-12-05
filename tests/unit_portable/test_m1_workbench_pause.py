"""A professional window may inspect a held team workspace without repairing its files."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_m1_change_ledger import PID, invoke, make_change, workspace as workspace
from test_m1_studio_cli import account as account

import auto_pm
from auto_pm.application.change_facade import ChangeFacade
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.studio_state_service import transition
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.ledger_reconciler import LedgerReconciler
from auto_pm.domain.change.path_resolver import find_ledger_file


_OPEN_AND_SWITCH = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlEngine
from auto_pm.ui.qml_main_window import run_qml_gui

held, other, project_id, missing = sys.argv[2:]
app = QGuiApplication([])
errors = []
def inspect():
    try:
        window, = [w for w in app.topLevelWindows() if w.isVisible()]
        context = QQmlEngine.contextForObject(window)
        workbench = context.contextProperty("workbenchBridge")
        watcher = context.contextProperty("fileWatcherBridge")
        def check_held():
            assert not watcher.isWatcherEnabled() and watcher.watchedDirectoryCount() == 0
            assert not Path(missing).exists()
            assert project_id in [p["project_id"] for p in workbench.listProjects()]
            watcher.syncNow()
            assert not watcher.isWatcherEnabled()
            assert not (Path(held) / ".auto-pm" / "index.db").exists()
        check_held()
        for path in (other, held):
            result = workbench.saveWorkspaceRoot(path)
            assert result["success"] and result["runtime_reloaded"], result
            if path == other:
                assert watcher.isWatcherEnabled()
            else:
                check_held()
    except BaseException:
        import traceback
        errors.append(traceback.format_exc())
    finally:
        app.quit()
QTimer.singleShot(200, inspect)
assert run_qml_gui(held) == 0
if errors:
    raise AssertionError(errors[0])
"""


@pytest.mark.usefixtures("account")
@pytest.mark.parametrize("action", ["pause", "enter-maintenance"])
def test_professional_open_switch_and_readonly_reconcile_in_held_team(workspace, action, tmp_path):
    root, project, pin = workspace
    change = make_change(ChangeService(str(root)), "missing a synthetic ledger row")
    ledger = Path(find_ledger_file(str(project)))
    ledger.unlink()
    extra = ({"reason": "Inspect synthetic ledger", "condition": "Health checked", "target": "ledger"}
             if action == "enter-maintenance" else {})
    transition(root, project_id=PID, action=action, pin=pin, **extra)
    mode = "MAINTENANCE" if action == "enter-maintenance" else "PAUSED"
    facade = ChangeFacade(project_service=ProjectService(str(root)), workspace_root=str(root),
                          ledger_reconciler=LedgerReconciler())
    assert facade.reconcile_ledger(PID).payload.missing_in_ledger == [change.change_number]
    assert mode in facade.reconcile_ledger(PID, auto_fix=True).message
    assert mode in invoke(root, ["ledger", "reconcile", PID, "--fix"], 1)
    assert not ledger.exists()

    other = tmp_path / "another workspace"
    other.mkdir()
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", _OPEN_AND_SWITCH,
         str(Path(auto_pm.__file__).resolve().parent.parent), str(root), str(other), PID, str(ledger)],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software",
             "QML_DISABLE_DISK_CACHE": "1"},
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert not ledger.exists()
    assert not (root / ".auto-pm" / "index.db").exists()
    if action == "enter-maintenance":
        transition(root, project_id=PID, action="end-maintenance", pin=pin)
    transition(root, project_id=PID, action="resume", pin=pin)
    assert facade.reconcile_ledger(PID, auto_fix=True).payload.is_clean
    assert change.change_number in ledger.read_text(encoding="utf-8-sig")


@pytest.mark.usefixtures("account")
def test_queued_file_notification_and_worker_respect_a_later_pause(workspace, monkeypatch):
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtTest import QTest

    from auto_pm.ui.qml.bridges.file_watcher_bridge import FileWatcherBridge, _SyncWorker

    root, _, pin = workspace
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    watcher = FileWatcherBridge(str(root))
    starts = []
    watcher.syncStarted.connect(lambda: starts.append(True))
    try:
        watcher.toggleWatcher(True)
        assert watcher.isWatcherEnabled() and watcher.watchedDirectoryCount() > 0
        queued = _SyncWorker(str(root), watcher)
        # Simulate a file event already waiting in the debounce timer when the owner pauses.
        watcher._on_dir_changed(str(root))
        transition(root, project_id=PID, action="pause", pin=pin)
        queued.run()
        assert queued.done and "PAUSED" in queued.result[3]
        QTest.qWait(2500)
        assert not starts and not watcher.isWatcherEnabled()
        assert watcher.watchedDirectoryCount() == 0
        assert not (root / ".auto-pm" / "index.db").exists()
        transition(root, project_id=PID, action="resume", pin=pin)
        QTest.qWait(2500)
        assert watcher.isWatcherEnabled() and watcher.watchedDirectoryCount() > 0
    finally:
        watcher.prepareForReload()
        watcher.deleteLater()
        app.processEvents()
