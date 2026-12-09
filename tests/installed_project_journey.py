"""Exercise the installed template, project CLI and personal GUI using a fresh synthetic workspace."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import auto_pm


def drive_window(action: str, destination: Path) -> None:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QPushButton

    from auto_pm.application.core.paths import read_workspace_preference
    from auto_pm.ui.personal_cockpit import run_personal_cockpit

    app = QApplication([])
    failures = []
    opened = []

    def schedule(callback):
        def guarded():
            try:
                callback()
            except Exception as error:
                failures.append(error)
                for widget in app.topLevelWidgets():
                    widget.close()
                app.quit()
        QTimer.singleShot(200, guarded)

    def button(dialog, label):
        return next(item for item in dialog.findChildren(QPushButton) if item.text() == label and item.isVisible())

    def confirm_open():
        for _ in range(70):
            windows = [w for w in app.topLevelWindows() if w.isVisible() and w.title() == "我的驾驶舱"]
            if windows:
                break
            QTest.qWait(100)
        assert len(windows) == 1, "The project was not opened in the personal cockpit"
        selected = read_workspace_preference()
        assert selected is not None and selected.parent == destination
        assert selected.name.endswith("_Greenhouse")
        opened.append(selected.name)
        assert windows[0].close()

    def fill_dialog():
        dialog = app.activeModalWidget()
        assert dialog is not None and dialog.windowTitle() == "新建工程"
        dialog.findChild(QComboBox, "newProjectType").setCurrentIndex(1)
        fields = {field.accessibleName(): field for field in dialog.findChildren(QLineEdit)}
        fields["工程名称"].setText("Greenhouse")
        fields["存放目录"].setText(str(destination))
        QTest.mouseClick(button(dialog, "创建并打开"), Qt.MouseButton.LeftButton)
        schedule(confirm_open)

    def select_create():
        picker = app.activeModalWidget()
        assert picker is not None and picker.windowTitle() == "工程中心"
        schedule(fill_dialog)
        QTest.mouseClick(button(picker, "新建工程…"), Qt.MouseButton.LeftButton)

    schedule(select_create if action == "create" else confirm_open)
    code = run_personal_cockpit(destination / "unused-demo", lambda: None)
    if failures:
        raise failures[0]
    assert code == 0 and len(opened) == 1
    print(json.dumps({"opened": opened[0], "entry": "installed personal cockpit"}, ensure_ascii=False))


def acceptance(evidence_dir: Path) -> None:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "schema_version": "project-journey.v1", "result": "FAIL", "steps": [],
        "template": "built-in generic Python starter", "inputs": "synthetic only",
    }
    script = Path(__file__).resolve()

    @contextmanager
    def step(name, channel, *, cli_paths=(), gui_paths=()):
        row = {"id": name, "status": "FAIL", "channel": channel}
        if cli_paths:
            row["cli_paths"] = cli_paths
        if gui_paths:
            row["gui_paths"] = gui_paths
        report["steps"].append(row)
        try:
            yield row
        except Exception as error:
            row["error"] = str(error)
            raise
        row["status"] = "PASS"

    try:
        assert Path(auto_pm.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
        with tempfile.TemporaryDirectory(prefix="sw008-new-project-") as temporary:
            base = Path(temporary).resolve()
            workspace = base / "CLI projects"
            destination = base / "GUI projects"
            workspace.mkdir()
            destination.mkdir()
            env = {
                k: v for k, v in os.environ.items()
                if not k.upper().startswith(("AUTO_PM_", "GIT_", "PYTHONPATH"))
            }
            home = base / "profile"
            home.mkdir()
            for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
                env[key] = str(home)
            env.update(QT_QPA_PLATFORM="offscreen", QML_DISABLE_DISK_CACHE="1", PYTHONUTF8="1",
                       GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1")

            def run(*args, expected=0):
                completed = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", *map(str, args)],
                                           cwd=base, env=env, capture_output=True, text=True, encoding="utf-8",
                                           errors="replace", timeout=90)
                assert completed.returncode == expected, (completed.stdout + completed.stderr)[-3500:]
                return completed.stdout

            def cli(root, *args, expected=0):
                return run("-m", "auto_pm", "-w", root, *args, expected=expected)

            create = ["project", "create", "--id", "SW-2099-931", "--stack", "python", "--name", "Greenhouse"]
            with step("template-discovery", "cli", cli_paths=[["template", "list"]]):
                assert "python-starter" in cli(workspace, "template", "list")
                # The specialist command must never report a generic starter as a standards template.
                specialized = cli(workspace, "python", "init", "SW-2099-934", "--name", "Specialist", expected=1)
                assert "python-tool" in specialized and "模板不存在" in specialized
                assert list(workspace.iterdir()) == []
            with step("create-preview", "cli", cli_paths=[["project", "create"]]):
                assert "DRY-RUN" in cli(workspace, *create, "--dry-run")
                assert list(workspace.iterdir()) == []
            with step("create-project", "cli", cli_paths=[["project", "create"], ["project", "show"]]) as row:
                cli(workspace, *create)
                project = json.loads(cli(workspace, "project", "show", "SW-2099-931", "--json"))
                path = Path(project["path"])
                assert path.is_relative_to(workspace) and project["name"] == "Greenhouse" and project["stack"] == "python"
                assert (path / ".copier-answers.yml").is_file()
                assert run(path / "main.py").strip() == "SW-2099-931 ready"
                row["project_id"] = project["project_id"]
            with step("existing-project-protected", "cli", cli_paths=[["project", "create"]]):
                saved = {f.relative_to(path): f.read_bytes() for f in path.rglob("*") if f.is_file()}
                assert "已存在" in cli(workspace, *create, expected=1)
                assert saved == {f.relative_to(path): f.read_bytes() for f in path.rglob("*") if f.is_file()}
            with step("missing-plc-standard", "cli", cli_paths=[["project", "create"], ["spec", "vault", "show"]]) as row:
                before = set(workspace.rglob("*"))
                failure = cli(workspace, "project", "create", "--stack", "plc", "--id", "DJ-2099-931",
                              "--name", "Fixture", expected=1)
                assert "规范登记表" in failure and "spec vault show" in failure, failure
                vault = json.loads(cli(workspace, "spec", "vault", "show", "--json"))
                registry = Path(vault["registry_path"])
                assert vault["status"] == "unconfigured" and registry.name == "spec_registry.json", vault
                assert not registry.exists(), registry
                assert set(workspace.rglob("*")) == before, "PLC refusal changed the workspace"
                row["vault_status"] = vault["status"]
            with step("gui-create-open", "gui", cli_paths=[["project", "list"]],
                      gui_paths=["personal.select.createTypedProject", "personal.open"]) as row:
                opened = json.loads(run(script, "--gui", "create", "--destination", destination))
                created = destination / opened["opened"]
                project, = json.loads(cli(created, "project", "list", "--json"))
                assert project["name"] == "Greenhouse" and project["stack"] == "python"
                assert Path(project["path"]) == created
                row["personal_project_id"] = project["project_id"]
                row["generated"] = sorted(f.name for f in created.iterdir())
            with step("gui-reopen", "gui", gui_paths=["personal.restoreLastProject"]):
                assert json.loads(run(script, "--gui", "reopen", "--destination", destination)) == opened
            report["result"] = "PASS"
    finally:
        (evidence_dir / "project-journey.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-dir", type=Path)
    parser.add_argument("--gui", choices=("create", "reopen"))
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    if args.gui and args.destination:
        drive_window(args.gui, args.destination)
    elif args.evidence_dir:
        acceptance(args.evidence_dir.resolve())
    else:
        parser.error("--evidence-dir is required")
