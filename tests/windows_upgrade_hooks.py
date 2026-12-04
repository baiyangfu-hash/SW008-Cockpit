"""Exercise replacement of M2's installed workspace hooks with the old bundle offline."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import runpy
import shlex
import subprocess
import sys
from pathlib import Path


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def drive_picker(workspace: Path) -> None:
    """Operate the installed repair dialog, then acknowledge its actual message box."""
    from PySide6.QtCore import QDir, QTimer, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QDialogButtonBox, QFileDialog, QLineEdit, QMessageBox

    bundle = Path(sys.executable).resolve().parent.parent
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    app = QApplication([])
    script = runpy.run_path(str(bundle / "repair_workspace_hooks.py"))
    target = workspace.resolve(strict=True)
    chosen, messages = [], []
    navigation_started = False
    clicked = False
    observed = {}

    def interact():
        nonlocal navigation_started, clicked
        modal = app.activeModalWidget()
        if isinstance(modal, QFileDialog):
            if not navigation_started:
                navigation_started = True
                modal.filesSelected.connect(lambda names: chosen.extend(Path(n).resolve() for n in names))
                # Enter the desired directory. Selecting a child under its parent
                # and accepting in the same tick races Qt's Windows file model.
                modal.setDirectory(QDir.fromNativeSeparators(str(target)))
                editor = modal.findChild(QLineEdit, "fileNameEdit")
                if editor is not None:
                    editor.clear()
                return
            current = Path(modal.directory().absolutePath()).resolve()
            selection = [Path(n).resolve() for n in modal.selectedFiles()]
            observed.update(current=str(current), selection=list(map(str, selection)))
            if clicked or current != target or selection != [target]:
                return
            buttons = modal.findChild(QDialogButtonBox)
            confirm = next((button for button in buttons.buttons()
                            if buttons.buttonRole(button) == QDialogButtonBox.ButtonRole.AcceptRole), None)
            if confirm is not None and confirm.isEnabled():
                clicked = True
                QTest.mouseClick(confirm, Qt.MouseButton.LeftButton)
        elif isinstance(modal, QMessageBox):
            messages.append(modal.text())
            modal.accept()

    def expire():
        modal = app.activeModalWidget()
        if modal is not None:
            modal.reject()

    timer = QTimer()
    timer.timeout.connect(interact)
    timer.start(100)
    QTimer.singleShot(55000, expire)
    result = script["main"]()
    timer.stop()
    assert clicked and chosen == [target] and result == 0 and len(messages) == 1, (observed, chosen, messages)
    label, _, message = messages[0].partition("\n\n")
    assert label.startswith("所选工作区：") and Path(label.removeprefix("所选工作区：")).resolve() == target, messages
    assert "修复到当前驾驶舱" in message, messages
    print("PICKER_RESULT " + json.dumps({"selected": str(chosen[0]), "result": "PICKER_REPAIRED"}, ensure_ascii=True))


def hooks_trial(old: Path, new: Path, scratch: Path) -> dict:
    old, new = old.resolve(strict=True), new.resolve(strict=True)
    shortcut = new / "修复原工程Git钩子.cmd"
    target = shortcut.read_text(encoding="ascii")
    assert r"%~dp0runtime\pythonw.exe" in target and "%~dp0repair_workspace_hooks.py" in target
    if os.name != "nt" or old == new or old.is_relative_to(new) or new.is_relative_to(old):
        raise ValueError("Two distinct Windows portable installations are required")
    scratch.mkdir(parents=True, exist_ok=False)
    if any((p / ".git").exists() for p in (scratch, *scratch.parents)):
        raise ValueError("Use a fresh synthetic directory outside existing Git control roots")
    profile = scratch / "profile"
    profile.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_", "PYTHON"))}
    for key in ("HOME", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        env[key] = str(profile)
    global_config = profile / ".gitconfig"
    global_config.touch()
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(global_config), GIT_TERMINAL_PROMPT="0")
    git_program = new / "git/cmd/git.exe"
    env["PATH"] = os.pathsep.join([str(git_program.parent), env["PATH"]])
    root = scratch / "Synthetic Hooks"
    root.mkdir()

    def command(argv, *, cwd=root, succeeds=True):
        proc = subprocess.run(list(map(str, argv)), cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=90)
        if (proc.returncode == 0) != succeeds:
            raise RuntimeError(f"{argv[0]} exited {proc.returncode}: {proc.stdout[-3000:]}")
        return proc.stdout

    def git(*args, **kwargs):
        return command([git_program, *args], **kwargs)

    def cli(bundle, workspace=root, *, succeeds=True):
        return command([bundle / "runtime/python.exe", "-I", "-B", "-X", "utf8", bundle / "trial_cli.py",
                        "-w", workspace, "git-hook", "install", *(["--repair-existing"] if bundle == new else [])],
                       cwd=workspace, succeeds=succeeds)

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Synthetic reviewer")
    git("config", "user.email", "test@example.invalid")
    project = root / "SW-2026-008_Synthetic"
    project.mkdir()
    (project / ".copier-answers.yml").write_text(json.dumps({
        "project_id": "SW-2026-008", "project_name": "Synthetic", "stack": "python"
    }), encoding="utf-8")
    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": [
        {"project_id": "SW-2026-008", "project_root": project.name, "development_root": project.name}
    ]}), encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "Synthetic registry")
    cli(old)
    hooks = {name: root / ".git/hooks" / name for name in ("pre-commit", "commit-msg")}
    original = {name: path.read_bytes() for name, path in hooks.items()}

    def launcher(bundle):
        return shlex.join([(bundle / "runtime/python.exe").as_posix(), "-I", "-B", "-X", "utf8",
                           (bundle / "trial_cli.py").as_posix()]).encode("utf-8")

    assert all(launcher(old) in raw for raw in original.values())
    first = {name: digest(path) for name, path in hooks.items()}
    previous_python = digest(old / "runtime/python.exe")
    initial_head = git("rev-parse", "HEAD").strip()
    (root / "README.md").write_text("Synthetic update\n", encoding="utf-8")
    git("add", "README.md")
    parked = old.with_name(old.name + ".temporarily-unavailable")
    if parked.exists():
        raise ValueError("The temporary old installation name is already taken")
    old.rename(parked)
    try:
        assert not old.exists()
        unavailable = git("commit", "-m", "Offline old launcher", succeeds=False)
        assert "python.exe" in unavailable.lower(), unavailable
        assert git("rev-parse", "HEAD").strip() == initial_head
        # A foreign script beside our real old hook must prevent any partial repair.
        foreign = original["commit-msg"] + b"# custom team hook\n"
        hooks["commit-msg"].write_bytes(foreign)
        conflict = cli(new, succeeds=False)
        assert "commit-msg" in conflict
        assert hooks["pre-commit"].read_bytes() == original["pre-commit"]
        assert hooks["commit-msg"].read_bytes() == foreign
        hooks["commit-msg"].write_bytes(original["commit-msg"])
        unknown = scratch / "Unregistered"
        unknown.mkdir()
        git("init", "-q", cwd=unknown)
        unregistered = cli(new, unknown, succeeds=False)
        assert "Workspace Registry" in unregistered, unregistered
        assert not any((unknown / ".git/hooks" / n).exists() for n in hooks)
        env.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software", QML_DISABLE_DISK_CACHE="1")
        picker = command([new / "runtime/python.exe", "-I", "-B", "-X", "utf8", Path(__file__).resolve(),
                          "--drive-picker", root])
        picker_record, = [json.loads(line.removeprefix("PICKER_RESULT ")) for line in picker.splitlines()
                          if line.startswith("PICKER_RESULT ")]
        assert Path(picker_record["selected"]).resolve() == root.resolve() and picker_record["result"] == "PICKER_REPAIRED"
        assert "无需修复" in cli(new)
        updated = {name: digest(path) for name, path in hooks.items()}
        assert all(launcher(new) in p.read_bytes() and launcher(old) not in p.read_bytes() and first[n] != updated[n]
                   for n, p in hooks.items())
        env["GIT_TRACE"] = "1"
        trace = git("commit", "-m", "Update synthetic documentation")
        assert "hooks/pre-commit" in trace and "hooks/commit-msg" in trace
        env.pop("GIT_TRACE")
        allowed = git("rev-parse", "HEAD").strip()
        assert allowed != initial_head
        (root / "example.py").write_text("answer = 42\n", encoding="utf-8")
        git("add", "example.py")
        refused = git("commit", "-m", "Synthetic unapproved example", succeeds=False)
        assert "auto-pm pre-commit" in refused and git("rev-parse", "HEAD").strip() == allowed
        return {"old_path_unavailable": True, "old_hook_commit_blocked": True,
                "new_hook_allowed": True, "new_hook_refused": True, "git_head_unchanged_on_refusal": True,
                "picker_repaired": True, "picker_workspace": picker_record["selected"], "custom_preserved": True, "unregistered_refused": True, "original_hook_sha256": first,
                "repaired_hook_sha256": updated, "old_executable_sha256": previous_python,
                "new_executable_sha256": digest(new / "runtime/python.exe"),
                "original_head": initial_head, "allowed_head": allowed}
    finally:
        parked.rename(old)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--drive-picker":
        drive_picker(Path(sys.argv[2]))
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("old-bundle", "new-bundle", "scratch", "report"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    report = json.loads(args.report.read_text(encoding="utf-8"))
    assert report["schema"] == "windows-cross-version.v1" and report["passed"]
    try:
        report["checks"]["hooks"] = hooks_trial(args.old_bundle, args.new_bundle, args.scratch)
    except Exception as error:
        report.update(passed=False, hooks_error=str(error))
        raise
    finally:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
