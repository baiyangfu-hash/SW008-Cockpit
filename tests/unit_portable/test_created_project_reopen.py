"""Controlled Qt handoff after creation. No owner impersonation or real personal enrollment."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch

import pytest


@pytest.mark.production_guards
def test_reopen_after_creation_during_snapshot(tmp_path: Path) -> None:
    import auto_pm

    profile = tmp_path / "profile"
    profile.mkdir()
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", __file__, str(tmp_path), str(Path(auto_pm.__file__).resolve().parents[1])],
        env=env, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert child.returncode == 0, child.stdout + child.stderr
    print(child.stdout.strip())


def _exercise(base: Path) -> None:
    from click.testing import CliRunner
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QDialog, QLabel, QLineEdit, QPushButton
    from test_window_snapshot import window_snapshot

    from auto_pm.application.core.paths import read_workspace_preference
    from auto_pm.application.core.project_center import preview_takeover
    from auto_pm.application.core.project_service import ProjectService
    from auto_pm.application.core.studio_state_service import require_owner_session
    from auto_pm.application.workbench_use_cases import WorkbenchUseCases
    from auto_pm.infrastructure.personal_workspace import checkout_identity, personal_state_root
    from auto_pm.infrastructure.studio_journal import StudioStateError
    from auto_pm.ui import personal_cockpit as gui
    from auto_pm.ui.boss_qml_window import shutdown_cockpit
    from auto_pm.ui.cli.__main__ import cli

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / "packaging/windows/trial_gui.py"))
    launcher["ensure_demo"]()
    active = launcher["DEMO"]
    session = gui.PersonalCockpit(active, launcher["ensure_demo"])
    session.open_folder(active, restore=True)
    engine, bridge = session.engine, session.bridge
    assert engine is not None and bridge is not None
    window, = engine.rootObjects()
    assert session.workspace == read_workspace_preference() == active and window.property("visible")

    root = base / "projects"
    root.mkdir()
    runner = CliRunner()

    def listing() -> list[dict[str, Any]]:
        rows = runner.invoke(cli, ["-w", str(root), "project", "list", "--json"])
        assert rows.exit_code == 0, rows.output
        return list(json.loads(rows.stdout))

    # One real CLI create. Only the completed wizard result is substituted below.
    result = runner.invoke(cli, [
        "-w", str(root), "project", "create", "--stack", "python", "--auto-id", "--name", "Handoff",
    ])
    assert result.exit_code == 0, result.output
    original, = listing()
    code, folder = original["project_id"], Path(original["path"])
    assert folder.is_absolute() and folder.is_relative_to(root) and (folder / "main.py").is_file()
    assert personal_state_root(folder) is None
    pending = gui._PendingOpen(code, folder, checkout_identity(folder), None)
    preview = preview_takeover(folder)
    assert pending.checked_registration_id(preview) == ""
    for changed in (replace(preview, detected_id=""), replace(preview, folder=root), replace(preview, identity="")):
        with pytest.raises(ValueError, match="已变化"):
            pending.checked_registration_id(changed)

    def files() -> dict[Path, object]:
        assert bridge._window_session is not None
        return window_snapshot(active, bridge._window_session, root, active)

    before = files()
    started, release = Event(), Event()
    read = bridge._service.snapshot

    def hold_read(**kwargs: Any) -> Any:
        started.set()
        assert release.wait(10)
        return read(**kwargs)

    def idle() -> None:
        deadline = monotonic() + 10
        while bridge._snapshot_worker is not None:
            assert monotonic() < deadline, bridge.pending_tasks()
            app.processEvents()
            sleep(0.01)

    try:
        require_owner_session()
    except StudioStateError as error:
        refusal = str(error)
    else:
        refusal = ""
    failures: list[Exception] = []

    def inspect_lobby() -> None:
        lobby = app.activeModalWidget()
        assert isinstance(lobby, QDialog)
        try:
            create = lobby.findChild(QPushButton, "createTypedProject")
            entry = lobby.findChild(QLineEdit, "projectDirectory")
            status = lobby.findChild(QLabel, "projectCenterStatus")
            assert create and entry and status
            idle()
            with patch.object(bridge._service, "snapshot", side_effect=hold_read):
                assert bridge.requestSnapshot()["accepted"] and started.wait(5)
                assert bridge.pending_tasks() == ("_SnapshotWorker",)
                worker = bridge._snapshot_worker
                create.click()
                app.processEvents()
                assert "当前工程正在处理任务" in status.text() and "本人确认接管原目录" in status.text()
                assert not create.isEnabled() and create.isHidden()
                receipt = lobby.findChild(QLabel, "createdProjectReceipt")
                reopen = lobby.findChild(QPushButton, "reopenCreatedProject")
                assert receipt and receipt.isVisible(), receipt
                assert reopen and reopen.isVisible() and reopen.isEnabled(), reopen
                text = receipt.text()
                assert "已创建" in text and "尚未打开" in text and f"工程编号 {code}" in text
                assert str(folder) in text and entry.text() == str(folder)
                assert session.workspace == active and personal_state_root(folder) is None
                release.set()
                idle()
                assert worker is not None and worker.done and worker.result is not None and not worker.error
            # Changing the lobby field cannot divert the retry. Decline any actual confirmation.
            entry.setText(str(active))
            assert receipt.text() == text
            create.click()
            reopen.click()
            assert entry.text() == str(folder) and receipt.text() == text
            if refusal:
                assert refusal in status.text() and not confirm.called
            else:
                confirm.assert_called_once()
                assert str(folder) in confirm.call_args.args[2] and code in confirm.call_args.args[2]
            assert lobby.isVisible() and session.workspace == active and window.property("visible")
        except Exception as error:
            failures.append(error)
        finally:
            release.set()
            lobby.reject()

    try:
        with (
            patch.object(session, "_new_project", return_value=(code, folder)) as wizard,
            patch.object(session, "open_folder", wraps=session.open_folder) as attempt,
            patch.object(gui, "_confirmed", return_value=False) as confirm,
            patch.object(gui, "register_personal_workspace", side_effect=AssertionError) as register,
            patch.object(ProjectService, "generate_project_code", side_effect=AssertionError) as number,
            patch.object(ProjectService, "reserve_project_destination", side_effect=AssertionError) as reserve,
            patch.object(WorkbenchUseCases, "create_project", side_effect=AssertionError) as create_again,
        ):
            QTimer.singleShot(0, inspect_lobby)
            assert not session.choose_folder()
            if failures:
                raise failures[0]
            wizard.assert_called_once()
            attempt.assert_called_once_with(folder)
            for forbidden in (register, number, reserve, create_again):
                forbidden.assert_not_called()
        assert session.engine is engine and session.workspace == read_workspace_preference() == active
        assert [(item["project_id"], item["path"]) for item in listing()] == [(code, str(folder))]
        lookup = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "auto_pm", "-w", str(root),
             "project", "list", "--search", code, "--json"],
            cwd=sys.argv[2], capture_output=True, encoding="utf-8", check=True, timeout=15,
        )
        found, = json.loads(lookup.stdout)
        assert found["project_id"] == code and Path(found["path"]) == folder
        assert files() == before and personal_state_root(folder) is None
        print("CLI create=1, wizard result=1, busy open=1, reopen button=1, additional creates/IDs/registrations=0")
        print("Fresh process: one original business ID and absolute path. A/B file bytes and live lock identity retained.",
              "Agent refusal" if refusal else "Owner confirmation cancelled")
    finally:
        release.set()
        assert shutdown_cockpit(engine, bridge)
        app.processEvents()


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[2])
    _exercise(Path(sys.argv[1]).resolve())
