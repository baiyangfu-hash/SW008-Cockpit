"""Old and new installed Windows Qt entry points must reopen one original example and draft."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path


def exercise_previous_example(old_bundle: Path, new_bundle: Path, scratch: Path) -> dict:
    scratch.mkdir(parents=True)

    def visit(mode: str, bundle: Path, account: str) -> dict:
        profile = scratch / account
        profile.mkdir(exist_ok=True)
        env = {**os.environ, "HOME": str(profile), "USERPROFILE": str(profile),
               "LOCALAPPDATA": str(profile / "AppData" / "Local"), "APPDATA": str(profile / "AppData" / "Roaming"),
               "XDG_CONFIG_HOME": str(profile / "config"), "XDG_DATA_HOME": str(profile / "data"),
               "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software", "QML_DISABLE_DISK_CACHE": "1"}
        path = os.pathsep.join([str(bundle / "git" / "cmd"), str(bundle / "runtime"), env["PATH"]])
        result = subprocess.run(
            [str(bundle / "runtime" / "python.exe"), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
             mode, str(bundle)], cwd=scratch, env={**env, "PATH": path}, timeout=100, capture_output=True,
            encoding="utf-8", errors="replace",
        )
        if result.returncode:
            raise RuntimeError(f"示例 {mode} 验证失败：{result.stdout[-1800:]}\n{result.stderr[-2200:]}")
        return json.loads(result.stdout.strip().splitlines()[-1])

    account = "old-clean-account"
    first = visit("seed", old_bundle, account)
    if first.get("failed"):
        account = "old-existing-example-account"
        old = visit("existing", old_bundle, account)
        origin = "Existing synthetic demo initialized at its permanent path by the unmodified 1.3.3 seed function; saved by the original GUI."
    else:
        old = first
        origin = "Old release first-run button and old release GUI draft save."
    hidden = old_bundle.with_name(old_bundle.name + "-temporarily-hidden")
    if hidden.exists():
        raise RuntimeError(f"Temporary old installation path already exists: {hidden}")
    old_bundle.rename(hidden)
    try:
        assert not old_bundle.exists()
        new = visit("restore", new_bundle, account)
        assert new["selected"] == old["selected"] == old["bundle_default"]
        if old["version"] == "1.3.3":
            assert new["selected"] != new["bundle_default"] and not Path(new["bundle_default"]).exists()
        assert old["requests"] == new["requests"] and len(old["requests"]) == 1
        clean = visit("seed", new_bundle, "new-clean-account")
        reopened = visit("restore", new_bundle, "new-clean-account")
        assert clean["selected"] == clean["bundle_default"] == reopened["selected"]
        assert clean["requests"] == reopened["requests"] and len(clean["requests"]) == 1
    finally:
        hidden.rename(old_bundle)
    return {"entry": "each bundle's trial_gui.main with its own installed Qt runtime (offscreen)",
            "old_first_run": first, "historical_fixture_source": origin, "old": old, "new": new,
            "old_installation_hidden_during_restore": True, "same_request_and_directory": True,
            "clean_candidate_first_run": clean, "clean_candidate_reopened": reopened}


def observe(mode: str, bundle: Path) -> dict:
    from PySide6.QtCore import QTimer
    from PySide6.QtQml import QQmlEngine
    from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton

    import auto_pm
    from auto_pm.application.core.paths import read_workspace_preference

    assert Path(auto_pm.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    packaged = runpy.run_path(str(bundle / "trial_gui.py"))
    if mode == "existing":
        assert auto_pm.__version__ == "1.3.3"
        packaged["DEMO"].mkdir(parents=True)
        packaged["seed"](packaged["DEMO"])
    requested = "Keep the earlier portable example's saved draft"
    app = QApplication.instance() or QApplication([])
    errors = []
    observation = {}
    opened = False
    tries = 0

    def inspect_gui():
        nonlocal opened, tries
        try:
            tries += 1
            dialog = app.activeModalWidget()
            if isinstance(dialog, QDialog):
                messages = [item.text() for item in dialog.findChildren(QLabel)]
                historical_error = "打开失败：工作室状态记录与当前工作区身份不符。"
                if opened and mode == "seed" and auto_pm.__version__ == "1.3.3" and historical_error in messages:
                    observation.update(failed=True, message=historical_error, version=auto_pm.__version__)
                    dialog.reject()
                    return
                if mode not in {"seed", "existing"} or opened or dialog.windowTitle() not in {"选择工程", "工程中心"}:
                    raise AssertionError(f"Unexpected chooser for {mode}: {messages}")
                opened = True
                next(button for button in dialog.findChildren(QPushButton) if button.text() == "体验示例").click()
                QTimer.singleShot(250, inspect_gui)
                return
            windows = [w for w in app.topLevelWindows() if w.isVisible() and w.title() == "我的驾驶舱"]
            if not windows:
                if tries > 45:
                    raise AssertionError("The installed cockpit never opened")
                QTimer.singleShot(250, inspect_gui)
                return
            window, = windows
            bridge = QQmlEngine.contextForObject(window).contextProperty("pmCockpitBridge")
            if mode in {"seed", "existing"}:
                assert opened
                saved = bridge.createPlanningDraft(packaged["PROJECT_ID"], requested, "The original ID reappears", "iteration")
                assert saved["success"], saved
            drafts = [row for row in bridge.loadSnapshot()["snapshot"]["planning_workflow"] if row["revision"] == 0]
            assert [row["objective"] for row in drafts] == [requested], drafts
            selected = read_workspace_preference()
            assert selected and (selected / ".auto-pm" / "continuity.db").is_file()
            observation.update(selected=str(selected), requests=[row["request_id"] for row in drafts],
                               version=auto_pm.__version__, bundle_default=str(packaged["DEMO"]))
            assert window.close()
        except Exception as error:
            errors.append(error)
            for widget in app.topLevelWidgets():
                widget.close()
            QTimer.singleShot(0, app.quit)

    QTimer.singleShot(300, inspect_gui)
    status = packaged["main"]()
    if errors:
        raise errors[0]
    assert status == 0 and observation
    if not observation.get("failed"):
        root = Path(observation["selected"])
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-m", "auto_pm",
                                 "-w", str(root), "pm", "drafts", "--project-id", packaged["PROJECT_ID"]],
                                cwd=root, check=True, timeout=30, capture_output=True,
                                encoding="utf-8", errors="strict")
        cli_rows = json.loads(result.stdout)["drafts"]
        observation["cli_requests"] = [row["draft"]["request_id"] for row in cli_rows]
        assert observation["cli_requests"] == observation["requests"]
    return observation


if __name__ == "__main__":
    print(json.dumps(observe(sys.argv[1], Path(sys.argv[2])), ensure_ascii=False))
