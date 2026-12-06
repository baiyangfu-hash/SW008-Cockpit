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
    print("PICKER_RESULT " + json.dumps({"selected": str(chosen[0]), "result": "PICKER_REPAIRED", "message": message}, ensure_ascii=True))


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
    ledger = project / "04_监控/01_变更管理/02_变更记录/01_版本变更台账.md"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("# Synthetic change ledger\n", encoding="utf-8")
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
        env.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software", QML_DISABLE_DISK_CACHE="1")
        evidence = scratch.parent / "evidence"
        evidence.mkdir(exist_ok=True)
        for name, data in original.items():
            (evidence / ("original-" + name)).write_bytes(data)
        picker = command([new / "runtime/python.exe", "-I", "-B", "-X", "utf8", Path(__file__).resolve(),
                          "--drive-picker", root])
        picker_record, = [json.loads(line.removeprefix("PICKER_RESULT ")) for line in picker.splitlines()
                          if line.startswith("PICKER_RESULT ")]
        assert Path(picker_record["selected"]).resolve() == root.resolve() and picker_record["result"] == "PICKER_REPAIRED"
        assert "无需修复" in cli(new)
        updated = {name: digest(path) for name, path in hooks.items()}
        assert all(launcher(new) in p.read_bytes() and launcher(old) not in p.read_bytes() and first[n] != updated[n]
                   for n, p in hooks.items())
        trials = []

        def checked_commit(label, message, expected_phases, permitted):
            trace = scratch / (label + ".jsonl")
            def snapshot():
                return {"head": git("rev-parse", "HEAD").strip(), "index": git("write-tree").strip()}
            before = snapshot()
            proc = subprocess.run([str(git_program), "commit", "-m", message], cwd=root,
                                  env={**env, "GIT_TRACE2_EVENT": trace.as_posix()}, capture_output=True,
                                  encoding="utf-8", errors="replace", timeout=90)
            after = snapshot()
            phases = [event["hook_name"] for line in trace.read_text(encoding="utf-8").splitlines()
                      if (event := json.loads(line)).get("child_class") == "hook"]
            trials.append(dict(case=label, before=before, after=after, phases=phases,
                               exit_code=proc.returncode, output=proc.stderr + proc.stdout))
            (evidence / "git.json").write_text(json.dumps(trials, ensure_ascii=False, indent=2), encoding="utf-8")
            assert phases == expected_phases, (label, phases)
            if permitted:
                assert proc.returncode == 0 and before["head"] != after["head"]
                assert git("rev-parse", "HEAD^{tree}").strip() == before["index"] == after["index"]
            else:
                assert proc.returncode != 0 and "auto-pm " + phases[-1] in proc.stdout + proc.stderr
                assert before == after

        checked_commit("accepted-doc", "Update synthetic documentation", list(hooks), True)
        misplaced = root / "example.py"
        misplaced.write_text("answer = 42\n", encoding="utf-8")
        git("add", "example.py")
        checked_commit("rejected-unowned", "Synthetic unassigned example", ["pre-commit"], False)
        git("restore", "--staged", "example.py")
        (project / "sample.py").write_text("count = 1\n", encoding="utf-8")
        git("add", (project / "sample.py").relative_to(root))
        checked_commit("rejected-missing-card", "Synthetic undocumented change", list(hooks), False)

        # Establish a new synthetic team-owned input on this same project after the Git trials.
        # Leave the unknown file in place after the read-only refusal.
        foreign = hooks["commit-msg"].read_bytes() + b"# Synthetic team-owned content\n"
        hooks["commit-msg"].write_bytes(foreign)
        unknown = {name: path.read_bytes() for name, path in hooks.items()}
        for name, data in unknown.items():
            (evidence / ("unknown-" + name)).write_bytes(data)
        before_refusal = (git("rev-parse", "HEAD"), git("write-tree"))
        conflict_proc = subprocess.run([str(new / "runtime/python.exe"), "-I", "-B", "-X", "utf8",
                                        str(new / "trial_cli.py"), "-w", str(root), "git-hook", "install",
                                        "--repair-existing"], cwd=root, env=env, capture_output=True,
                                       encoding="utf-8", errors="replace", timeout=90)
        conflict = conflict_proc.stdout + conflict_proc.stderr
        assert conflict_proc.returncode != 0 and "commit-msg" in conflict and "保留" in conflict, conflict
        assert all(path.read_bytes() == unknown[name] for name, path in hooks.items())
        assert before_refusal == (git("rev-parse", "HEAD"), git("write-tree"))
        return {"candidate": "8955472db7f17f81d407be7a74897f15b5ca06ee",
                "old_path_unavailable": not old.exists(), "picker": picker_record,
                "original_sha256": first, "repaired_sha256": updated,
                "unknown_exit": conflict_proc.returncode, "unknown_message": conflict,
                "unknown_sha256_after": {n: digest(p) for n,p in hooks.items()},
                "unknown_head": before_refusal[0].strip(), "unknown_index": before_refusal[1].strip(),
                "initial_head": initial_head, "git_trials": trials}
    finally:
        parked.rename(old)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--drive-picker":
        drive_picker(Path(sys.argv[2]))
        sys.exit(0)
    scratch, old, new = map(Path, sys.argv[1:])
    result = hooks_trial(old, new, scratch)
    (scratch.parent / "evidence" / "report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
