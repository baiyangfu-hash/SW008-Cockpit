"""Synthetic daily-window, process-death and optional professional hook regressions."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from test_m1_studio_cli import (
    account as account,  # Explicitly register the shared disposable account fixture.
)
from test_m1_studio_cli import make_project

import auto_pm
from auto_pm.application.core.project_service import ProjectService, _project_hook_script
from auto_pm.application.core.studio_state_service import studio_mode
from auto_pm.infrastructure.studio_window import StudioWindowSession, window_session_alive


def test_liveness_probe_detects_real_process_exit(tmp_path):
    source = Path(auto_pm.__file__).resolve().parent.parent
    script = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from auto_pm.infrastructure.studio_window import StudioWindowSession
window = StudioWindowSession(Path(sys.argv[2]))
print(window.token, flush=True)
sys.stdin.readline()
os._exit(83)
"""
    with subprocess.Popen(
        [sys.executable, "-I", "-c", script, str(source), str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as child:
        try:
            assert child.stdout is not None
            token = child.stdout.readline().strip()
            assert window_session_alive(tmp_path, token)
            assert child.stdin is not None
            child.stdin.write("\n")
            child.stdin.flush()
            assert child.wait(timeout=15) == 83
            assert not window_session_alive(tmp_path, token)
        finally:
            child.kill()
    with pytest.raises(ValueError):
        window_session_alive(tmp_path, "../other")
    local = StudioWindowSession(tmp_path)
    assert window_session_alive(tmp_path, local.token)
    local.close()
    assert not window_session_alive(tmp_path, local.token)


_WINDOW = """
import json, os, sys
from pathlib import Path
def mark(stage):
    with Path(sys.argv[5]).open("ab", buffering=0) as receipt:
        receipt.write(stage.encode("ascii") + b"\\n")
mark("boot")
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication
from auto_pm.ui.personal_cockpit import PersonalCockpit
from auto_pm.ui.boss_qml_window import shutdown_cockpit

mark("imports_done")
root, project_id, scenario = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
pin = sys.stdin.readline().rstrip("\\n")
mark("input_done")
app = QApplication([])
mark("app_ready")
def open_window():
    mark("construct")
    session = PersonalCockpit(root.parent / "unused demo", lambda: None)
    mark("open_folder")
    session.open_folder(root)
    mark("events")
    app.processEvents()
    mark("events_done")
    window, = session.engine.rootObjects()
    assert window.findChild(QObject, "studioModeButton") is not None
    return session
session = open_window()
mark("studio_info")
seen = [session.bridge.studioInfo()["mode"]]
if scenario == "reopen":
    assert seen == ["PAUSED"], seen
    assert not session.bridge.setStudioMode(project_id, "resume", "")["success"]
    assert session.bridge.studioInfo()["mode"] == "PAUSED"
if seen[0] == "PAUSED":
    mark("resume")
    response = session.bridge.setStudioMode(project_id, "resume", pin)
    assert response["success"], response
assert session.bridge.studioInfo()["mode"] == "ACTIVE"
mark("active")
if scenario == "close":
    other = open_window()
    assert other.bridge.studioInfo()["mode"] == "ACTIVE"
    session.engine.rootObjects()[0].close()
    assert shutdown_cockpit(session.engine, session.bridge)
    assert other.bridge.studioInfo()["mode"] == "ACTIVE"
    session = other
if scenario == "crash":
    mark("crash_flush")
    print(json.dumps(seen), flush=True)
    mark("crash_exit")
    os._exit(83)
mark("shutdown")
session.engine.rootObjects()[0].close()
assert shutdown_cockpit(session.engine, session.bridge)
mark("shutdown_done")
print(json.dumps(seen), flush=True)
"""


def _reader_state(child, name):
    # CPython on Windows uses a separate reader thread per pipe.
    thread = getattr(child, name + "_thread", None)
    if thread is None:
        return "unknown"
    return "waiting" if thread.is_alive() else "done"


def _stages(receipt):
    try:
        lines = receipt.read_bytes().decode("ascii").splitlines()
    except (OSError, UnicodeError):
        return "unavailable"
    return ",".join(s for s in lines if s.isidentifier() and f'mark("{s}")' in _WINDOW) or "none"


def run_window(project, project_id, scenario, pin):
    with tempfile.TemporaryDirectory() as temp:
        receipt = Path(temp) / "stages"
        child = subprocess.Popen(
            [sys.executable, "-I", "-X", "utf8", "-c", _WINDOW, str(Path(auto_pm.__file__).resolve().parent.parent),
             str(project), project_id, scenario, str(receipt)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        )
        try:
            out, _ = child.communicate(input=pin + "\n", timeout=60)
        except subprocess.TimeoutExpired:
            # Capture before killing. Do not wait again for possibly inherited pipes.
            code = child.poll()
            state = "alive" if code is None else f"exited({code})"
            pipes = f"stdout={_reader_state(child, 'stdout')} stderr={_reader_state(child, 'stderr')}"
            stages = _stages(receipt)
            if code is None:
                child.kill()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    state += "/kill_pending"
            pytest.fail(f"{scenario} timeout=60 direct={state} {pipes} stages={stages}", pytrace=False)
        summary = f"{scenario} direct={child.returncode} stages={_stages(receipt)}"
        print(summary)
        return subprocess.CompletedProcess([scenario], child.returncode, out if child.returncode == 0 else "", summary)


@pytest.mark.parametrize("scenario", ["close", "crash"])
@pytest.mark.usefixtures("account")
def test_registered_window_close_crash_and_explicit_reopen(tmp_path, scenario):
    key = secrets.token_urlsafe(32)
    project, project_id = make_project(tmp_path, "window-project", owner_pin=key)
    child = run_window(project, project_id, scenario, key)
    assert child.returncode == (83 if scenario == "crash" else 0), child.stderr
    assert studio_mode(project) == "PAUSED"
    reopened = run_window(project, project_id, "reopen", key)
    assert reopened.returncode == 0, reopened.stderr
    assert json.loads(reopened.stdout.strip().splitlines()[-1]) == ["PAUSED"]
    assert studio_mode(project) == "PAUSED"
    assert (project / "notes.txt").read_text(encoding="utf-8") == "window-project\n"


@pytest.mark.usefixtures("account")
def test_paused_professional_hook_preserves_team_guard(tmp_path):
    key = secrets.token_urlsafe(32)
    project, project_id = make_project(tmp_path, "hook-project", owner_pin=key)
    service = ProjectService(str(project))
    hooks = project / ".git" / "hooks"
    old = hooks / "pre-commit"
    old.write_bytes(_project_hook_script())
    old.chmod(0o755)
    team = hooks / "commit-msg"
    original = b"#!/bin/sh\necho team-guard-enforced >&2\nexit 1\n"
    team.write_bytes(original)
    team.chmod(0o755)
    assert service.install_git_hooks(str(project))["success"]
    assert service.is_git_hooks_installed(str(project))
    assert team.read_bytes() == original

    closed = run_window(project, project_id, "close", key)
    assert closed.returncode == 0, closed.stderr
    assert studio_mode(project) == "PAUSED"
    blocked = subprocess.run(
        ["git", "-C", str(project), "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
         "commit", "--allow-empty", "-m", "synthetic"],
        capture_output=True, encoding="utf-8", errors="replace", timeout=45,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert blocked.returncode != 0
    assert "工作室暂停" in blocked.stderr and "team-guard-enforced" in blocked.stderr, blocked.stderr
    assert team.read_bytes() == original


@pytest.mark.usefixtures("account")
def test_new_project_wizard_disposes_both_native_dialogs_and_closes_cleanly(tmp_path):
    # Isolate Qt shutdown as the portable launcher does, including native object destruction.
    script = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QObject, QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QPushButton
from auto_pm.ui.personal_cockpit import PersonalCockpit
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.application.core.studio_state_service import studio_status

app = QApplication([])
base = Path(sys.argv[2])
destination = base / "engineering projects"
destination.mkdir()
session = PersonalCockpit(base / "demo", lambda: None)
def fill():
    dialog = app.activeModalWidget()
    assert dialog.windowTitle() == "新建工程"
    dialog.findChild(QComboBox, "newProjectType").setCurrentIndex(1)
    for field in dialog.findChildren(QLineEdit):
        field.setText("Greenhouse" if field.accessibleName() == "工程名称" else str(destination))
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "创建并打开").click()
def launch():
    chooser = app.activeModalWidget()
    QTimer.singleShot(100, fill)
    chooser.findChild(QPushButton, "createTypedProject").click()
QTimer.singleShot(100, launch)
assert session.choose_folder()
window, = session.engine.rootObjects()
assert window.isVisible() and window.title() == "我的驾驶舱"
assert not any(w.title() in ("工程中心", "新建工程") for w in app.topLevelWindows())
assert (session.workspace / "main.py").is_file()
def item(name):
    return window.findChild(QObject, name)
def until(check):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if check():
            return
        QTest.qWait(25)
        time.sleep(.01)
    raise AssertionError(window.property("statusMessage"))
until(lambda: bool(item("planningProject").property("currentValue")))
item("planningKind").setProperty("currentIndex", 0)
item("planningObjective").setProperty("text", "Synthetic greenhouse")
item("planningAcceptance").setProperty("text", "Synthetic draft persists")
save = item("savePlanningDraft")
assert save.isEnabled()
pos = save.mapToScene(save.boundingRect().center())
QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                 QPoint(round(pos.x()), round(pos.y())))
if os.name != "nt" and any((p / ".git").exists() for p in session.workspace.parents):
    # The managed Linux temp directory has an unreadable ancestor .git. The normal
    # product must refuse an unversioned project's draft under that policy.
    assert "Git" in window.property("statusMessage"), window.property("statusMessage")
else:
    draft = window.property("planningDraft")
    if hasattr(draft, "toVariant"):
        draft = draft.toVariant()
    assert draft and draft["objective"] == "Synthetic greenhouse", draft
prior = session.workspace
def cancel_new():
    chooser = app.activeModalWidget()
    QTimer.singleShot(100, lambda: app.activeModalWidget().reject())
    chooser.findChild(QPushButton, "createTypedProject").click()
    assert app.activeModalWidget() == chooser
    chooser.reject()
QTimer.singleShot(100, cancel_new)
assert not session.choose_folder()
assert session.workspace == prior and session.engine.rootObjects()[0] == window and window.isVisible()
assert [w for w in app.topLevelWindows() if w.title() in ("工程中心", "新建工程")] == []
QTimer.singleShot(0, window.close)
assert app.exec() == 0
assert shutdown_cockpit(session.engine, session.bridge)
state = studio_status(session.workspace)
assert state["mode"] == "PAUSED" and state["windows"] == 0
print("new-project-window-closed", flush=True)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", script, str(Path(auto_pm.__file__).resolve().parent.parent),
         str(tmp_path)], cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
    )
    assert result.returncode == 0, result.stderr
    assert "new-project-window-closed" in result.stdout


def test_owned_window_pool_waits_for_native_callback_exit(tmp_path, monkeypatch):
    import threading

    from PySide6.QtCore import QCoreApplication

    from auto_pm.ui.boss_qml_window import build_cockpit_bridge
    from auto_pm.ui.qml.bridges.pm_cockpit_bridge import _SnapshotWorker

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QCoreApplication.instance() or QCoreApplication([])
    bridge = build_cockpit_bridge(str(tmp_path))
    started, complete = threading.Event(), threading.Event()

    publish_result = _SnapshotWorker.run

    def return_later(worker):
        publish_result(worker)
        started.set()
        complete.wait(timeout=5)

    monkeypatch.setattr(_SnapshotWorker, "run", return_later)
    assert bridge.requestSnapshot()["accepted"]
    try:
        assert started.wait(2)
        # The result is published but Qt is still in the callback. Keep the
        # worker/bridge valid until it returns; a short timeout must retain both.
        assert not bridge.pending_tasks()
        assert not bridge.shutdown(timeout_ms=10)
        assert bridge._snapshot_worker is not None and bridge._snapshot_worker.done
    finally:
        complete.set()
        assert bridge.shutdown(timeout_ms=2000)
    assert app is not None
