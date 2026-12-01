"""Offline/online transition through the installed default GUI; no real network or credentials."""
from __future__ import annotations

import importlib.metadata as md
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Event
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import qmlContext
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest

from auto_pm.application.core import github_integration
from auto_pm.infrastructure.continuity_store import ContinuityStore

PROJECT = "SW-2099-903"


def main(evidence: Path, console: Path) -> None:
    evidence.mkdir(parents=True, exist_ok=True)
    app = QGuiApplication(["installed-github-probe"])
    entry = next(e for e in md.distribution("auto-pm").entry_points if e.name == "auto-pm")
    assert Path(github_integration.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    states: list[str] = []
    errors: list[BaseException] = []
    calls: list[list[str]] = []
    outcome = "connected"
    started, release = Event(), Event()
    real_run = subprocess.run

    def execute(args, **kwargs):
        if args[:1] != ["gh"]:
            return real_run(args, **kwargs)
        calls.append(args)
        assert args == ["gh", "api", "--hostname", "github.com", "repos/example/synthetic", "--jq", ".full_name"]
        assert kwargs["timeout"] <= 7 and kwargs["env"]["GH_PROMPT_DISABLED"] == "1"
        if outcome == "timeout":
            started.set()
            release.wait(3)
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if outcome == "permission":
            return subprocess.CompletedProcess(args, 1, "", "HTTP 401")
        return subprocess.CompletedProcess(args, 0, "example/synthetic\n", "")

    with tempfile.TemporaryDirectory(prefix="sw008-github-") as temp:
        workspace = Path(temp) / "项目 和 GitHub"
        workspace.mkdir()
        real_run(["git", "-C", workspace, "init", "-q"], check=True)
        real_run(["git", "-C", workspace, "remote", "add", "origin",
                  "https://github.com/example/synthetic.git"], check=True)
        folder = workspace / "项目"
        folder.mkdir()
        metadata = folder / ".copier-answers.yml"
        metadata.write_text(json.dumps({"project_id": PROJECT, "project_name": "合成工程",
                                        "stack": "python", "business_line": "SW"}), encoding="utf-8")
        registry = workspace / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"projects": [{"project_id": PROJECT, "project_root": folder.name,
                                                       "development_root": folder.name}]}), encoding="utf-8")

        # New managed projects must initialize their local ledger explicitly.
        ContinuityStore(workspace).initialize("2026-01-01T00:00:00Z", "1.3.3")

        def exercise() -> None:
            nonlocal outcome
            try:
                (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
                bridge = qmlContext(window).contextProperty("pmCockpitBridge")
                github = bridge.githubIntegration

                def wait_until(condition):
                    for _ in range(250):
                        if condition():
                            return
                        QTest.qWait(20)
                    raise AssertionError(str((github.property("state"), github.property("message"))))

                def state(expected: str):
                    wait_until(lambda: github.property("state") == expected)
                    status = window.findChild(QQuickItem, "githubConnectionStatus")
                    assert status.property("text") == github.property("message")
                    states.append(expected)

                def click(name: str):
                    button = window.findChild(QQuickItem, name)
                    assert button and button.isEnabled() and button.isVisible(), name
                    assert button.width() > 0 and button.height() > 0
                    pos = button.mapToScene(button.boundingRect().center())
                    QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                                     QPoint(round(pos.x()), round(pos.y())))

                def local_project():
                    data = bridge.loadSnapshot()["snapshot"]["projects"]
                    assert [card["project_id"] for card in data] == [PROJECT], data

                # Startup tries the configured repository without a click or a setting file.
                state("connected")
                assert len(calls) == 1 and not github_integration.preference_path(workspace).exists()
                assert github_integration.github_enabled(workspace)
                assert not github_integration.github_enabled(workspace.parent)
                local_project()
                outcome = "timeout"
                click("githubGoOnlineButton")
                wait_until(started.is_set)
                state("checking")
                local_project()
                draft = bridge.createPlanningDraft(PROJECT, "输出状态", "正确显示状态", "ITERATION")
                assert draft["success"], draft
                release.set()
                state("unavailable")
                local_project()
                outcome = "permission"
                github._retry.timeout.emit()
                state("permission")
                outcome = "connected"
                click("githubGoOnlineButton")
                state("connected")
                # Switching off during a request must not resurrect the old result.
                outcome = "timeout"
                started.clear()
                release.clear()
                click("githubGoOnlineButton")
                wait_until(started.is_set)
                click("githubGoOfflineButton")
                state("disabled")
                count = len(calls)
                release.set()
                QTest.qWait(200)
                state("disabled")
                assert len(calls) == count and not github_integration.github_enabled(workspace)
                local_project()
                from auto_pm.ui.qml.bridges.github_integration_bridge import GithubIntegrationBridge
                reopened = GithubIntegrationBridge(str(workspace), bridge)
                assert reopened.property("state") == "disabled"
                reopened.refresh()
                assert len(calls) == count and not github._retry.isActive()
                outcome = "connected"
                click("githubGoOnlineButton")
                state("connected")
                assert github_integration.github_preference(workspace) is True
                click("githubGoOfflineButton")
                state("disabled")
                img = window.grabWindow()
                if not img.isNull():
                    img.save(str(evidence / "offline-cockpit.png"))
            except BaseException as error:
                errors.append(error)
            finally:
                release.set()
                app.quit()

        with patch.object(github_integration.subprocess, "run", side_effect=execute):
            QTimer.singleShot(350, exercise)
            result = entry.load().main(args=["--workspace", str(workspace), "gui", "--debug"], standalone_mode=False)
        assert result in (None, 0), result
        if errors:
            raise errors[0]
        refused = real_run([console, "-w", workspace, "release", "ship", "abc1234", "--json"],
                           capture_output=True, text=True, encoding="utf-8")
        report = json.loads(refused.stdout)
        assert refused.returncode == 2 and report["gate"]["state"] == "disabled", refused
        assert not report["can_switch"] and not report["deployed"] and report["next_step"], report
        assert len(calls) == 6, calls
        (evidence / "github-mode.json").write_text(json.dumps({"states": states, "requests": len(calls),
            "local_project_and_draft_work_during_timeout": True, "disabled_release_gate_refused": True}),
            encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
