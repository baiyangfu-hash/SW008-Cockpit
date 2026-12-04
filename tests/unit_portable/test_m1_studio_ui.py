"""Synthetic daily-window, process-death and optional professional hook regressions."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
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
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication
from auto_pm.ui.personal_cockpit import PersonalCockpit
from auto_pm.ui.boss_qml_window import shutdown_cockpit

root, project_id, scenario = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
pin = sys.stdin.readline().rstrip("\\n")
app = QApplication([])
def open_window():
    session = PersonalCockpit(root.parent / "unused demo", lambda: None)
    session.open_folder(root)
    app.processEvents()
    window, = session.engine.rootObjects()
    assert window.findChild(QObject, "studioModeButton") is not None
    return session
session = open_window()
seen = [session.bridge.studioInfo()["mode"]]
if scenario == "reopen":
    assert seen == ["PAUSED"], seen
    assert not session.bridge.setStudioMode(project_id, "resume", "")["success"]
    assert session.bridge.studioInfo()["mode"] == "PAUSED"
if seen[0] == "PAUSED":
    response = session.bridge.setStudioMode(project_id, "resume", pin)
    assert response["success"], response
assert session.bridge.studioInfo()["mode"] == "ACTIVE"
if scenario == "close":
    other = open_window()
    assert other.bridge.studioInfo()["mode"] == "ACTIVE"
    session.engine.rootObjects()[0].close()
    assert shutdown_cockpit(session.engine, session.bridge)
    assert other.bridge.studioInfo()["mode"] == "ACTIVE"
    session = other
if scenario == "crash":
    print(json.dumps(seen), flush=True)
    os._exit(83)
session.engine.rootObjects()[0].close()
assert shutdown_cockpit(session.engine, session.bridge)
print(json.dumps(seen), flush=True)
"""


def run_window(project, project_id, scenario, pin):
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", _WINDOW, str(Path(auto_pm.__file__).resolve().parent.parent),
         str(project), project_id, scenario],
        input=pin + "\n", capture_output=True, encoding="utf-8", timeout=60,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
    )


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
