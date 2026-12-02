"""Direct acceptance harness: installed wheel only; no source-tree product imports."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROBE = r"""
import importlib, importlib.metadata as md, json, sys
from pathlib import Path
dist = md.distribution("auto-pm")
entries = [e for e in dist.entry_points if e.group == "console_scripts" and e.name == "auto-pm"]
assert len(entries) == 1, f"Expected one auto-pm console entry, got {entries!r}"
module = importlib.import_module(entries[0].module)
import auto_pm
for path in (Path(auto_pm.__file__).resolve(), Path(module.__file__).resolve()):
    assert path.is_relative_to(Path(sys.prefix).resolve()), f"Import outside clean venv: {path}"
assert not any(Path(p).resolve() == Path(sys.argv[1]).resolve() for p in sys.path if p)
entries[0].load()
print(json.dumps({"console": entries[0].value, "package": auto_pm.__file__,
                  "entry_module": module.__file__, "python": sys.executable}, ensure_ascii=False))
"""
READ = r"""
import json, sys
from pathlib import Path
from auto_pm.app_context import AppContext
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
workspace = Path(sys.argv[1]).resolve()
ctx = AppContext(str(workspace), str(workspace))
assert Path(ctx.workspace_root).resolve() == workspace
assert Path(ctx.control_root).resolve() == workspace
value = PmCockpitService(workspace, control_root=workspace).snapshot().model_dump(mode="json")
for name in ("projects", "boards", "pending_scope_cards"):
    if name in value:
        assert not value[name], f"Data inherited by empty workspace: {name}={value[name]!r}"
print(json.dumps({"workspace": str(workspace), "snapshot": value}, ensure_ascii=False))
"""
GUI = r"""
import importlib.metadata as md, json, sys
from pathlib import Path
from PySide6.QtCore import QTimer, qInstallMessageHandler, QtMsgType
from PySide6.QtGui import QGuiApplication
workspace, artifact = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
expected = json.loads(sys.argv[3]) if len(sys.argv) == 4 else None
messages = []
def message(kind, context, text):
    messages.append((int(kind), text))
    print(f"QT[{int(kind)}] {text}", file=sys.stderr, flush=True)
qInstallMessageHandler(message)
app = QGuiApplication(["installed-product-smoke"])
observed = {"window_loaded": False, "visible": False, "errors": []}
def finish():
    try:
        windows = list(app.topLevelWindows())
        observed["window_loaded"] = bool(windows)
        observed["visible"] = any(w.isVisible() for w in windows)
        for window in windows:
            if window.isVisible() and hasattr(window, "grabWindow"):
                if expected is not None:
                    from PySide6.QtQml import qmlContext
                    bridge = qmlContext(window).contextProperty("pmCockpitBridge")
                    result = bridge.loadSnapshot()
                    cards = result["snapshot"]["projects"]
                    observed["ledger_cards"] = cards
                    assert result["success"] and len(cards) == 1, result
                    for key, value in expected["card"].items():
                        assert cards[0][key] == value, cards[0]
                    if expected.get("binding_error"):
                        notices = " ".join(result["snapshot"]["notices"])
                        assert "绑定" in notices and "身份" in notices, notices
                image = window.grabWindow()
                if not image.isNull():
                    image.save(str(artifact))
                    observed["screenshot"] = str(artifact)
                    break
    except BaseException as exc:
        observed["errors"].append(repr(exc))
    finally:
        app.quit()
# Exercise installed entry's actual gui command; only add a timed normal quit.
# No replacement of services, product resources, path resolver, or persistence.
QTimer.singleShot(400 if expected else 4000, finish)
entry = next(e for e in md.distribution("auto-pm").entry_points
             if e.group == "console_scripts" and e.name == "auto-pm")
args = ["--workspace", str(workspace)]
if expected is None:
    args += ["--control-root", str(workspace)]
result = entry.load().main(args=[*args, "gui", "--debug"], standalone_mode=False)
bad = [text for kind, text in messages if kind in (int(QtMsgType.QtCriticalMsg), int(QtMsgType.QtFatalMsg))
       or any(token in text for token in ("ReferenceError:", "TypeError:", "failed to load component",
                                          "is not installed", "is not a type"))]
print(json.dumps({"gui": observed, "entry_result": result, "qml_errors": bad}, ensure_ascii=False))
assert observed["window_loaded"] and observed["visible"], "No visible default QML window"
assert not observed["errors"] and not bad, "GUI or QML error; see captured diagnostics"
assert result in (None, 0), f"GUI exit code: {result}"
"""
CHECK_CLI = r"""
import json, subprocess, sys
from pathlib import Path
console, workspace, expected, foreign = sys.argv[1:]
assert not (Path(workspace) / ".git").exists(), "Fixture must not be a Git workspace"
proc = subprocess.run([console, "--workspace", workspace, "--control-root", workspace,
                       "project", "list", "--json"], capture_output=True,
                      text=True, encoding="utf-8", errors="strict", timeout=90)
print(proc.stdout, end="")
print(proc.stderr, file=sys.stderr, end="")
assert proc.returncode == 0, f"Actual console failed: exit={proc.returncode}"
rows = json.loads(proc.stdout)
ids = [row["project_id"] for row in rows]
assert ids == [expected], f"Selected {workspace}: expected only {expected}, got {ids}"
assert foreign not in ids
print(json.dumps({"selected_workspace": workspace, "actual_project_ids": ids}, ensure_ascii=False))
"""

PERMISSIONS = r"""
import csv, json, os, stat, subprocess, sys
from pathlib import Path

action, target, backup = sys.argv[1:]
target, backup = Path(target), Path(backup)
if os.name == "nt":
    output = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True)
    _, sid = next(csv.reader(output.strip().splitlines()))
    trustee = "*" + sid
    if action == "lock":
        args = ["/deny", trustee + ":(OI)(CI)(WD,AD,WEA,WA,DE,DC)"]
    else:
        args = ["/remove:d", trustee]
    subprocess.run(["icacls", str(target), *args], check=True)
elif action == "lock":
    modes = {str(path): stat.S_IMODE(path.stat().st_mode)
             for path in (target, *target.rglob("*")) if not path.is_symlink()}
    backup.write_text(json.dumps(modes), encoding="utf-8")
    for path, mode in modes.items():
        Path(path).chmod(mode & ~0o222)
elif backup.exists():
    for path, mode in json.loads(backup.read_text(encoding="utf-8")).items():
        Path(path).chmod(mode)
print(f"{action}: {target}")
"""

ADVANCED_GUI = r"""
import importlib.metadata as md, json, sys, traceback
from pathlib import Path

import auto_pm
from PySide6.QtCore import QObject, QTimer, QtMsgType, QUrl, qInstallMessageHandler
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import qmlContext
from PySide6.QtQuick import QQuickItem

case = json.loads(sys.argv[1])
config = Path(case["config"])
artifact = Path(case["screenshot"])
messages, errors = [], []

def qt_message(kind, context, text):
    messages.append((kind, text))
    print(f"QT[{int(kind)}] {text}", file=sys.stderr, flush=True)

def verify_create_denied(folder):
    probe = folder / ".installed-product-write-probe"
    try:
        with probe.open("xb"):
            pass
    except PermissionError:
        return
    probe.unlink()
    raise AssertionError(f"Process can create a file in read-only {folder}")

def verify_write_denied(path):
    try:
        with path.open("r+b"):
            pass
    except PermissionError:
        return
    raise AssertionError(f"Process can open read-only {path} for writing")

def read_preference():
    return config.read_text(encoding="utf-8") if config.exists() else ""

qInstallMessageHandler(qt_message)
app = QGuiApplication(["installed-professional-workbench"])

def exercise():
    window = None
    try:
        window, = [item for item in app.topLevelWindows() if item.isVisible()]
        context = qmlContext(window)
        settings = context.objectForName("settingsView")
        bridge = context.contextProperty("workbenchBridge")
        model = context.contextProperty("projectModel")
        package_file = Path(auto_pm.__file__).resolve()
        verify_create_denied(Path(sys.prefix))
        verify_create_denied(package_file.parent.parent)
        verify_create_denied(package_file.parent)
        verify_write_denied(package_file)
        observed_preference = read_preference()
        expected_preference = case["preference_before"]
        assert observed_preference == expected_preference, (observed_preference, expected_preference)
        if case["error"] == "save":
            verify_create_denied(config.parent)
            verify_write_denied(config)

        window.navigateToPage("settings")
        assert settings.property("visible"), "Settings page is not visible"

        def assert_active(expected, project_id):
            settings_root = settings.property("settingsData")["workspace_root"]
            bridge_root = bridge.getSettingsSummary()["workspace_root"]
            ids = [model.data(model.index(row, 0), model.ProjectIdRole)
                   for row in range(model.rowCount())]
            print(json.dumps({"settings_root": settings_root, "bridge_root": bridge_root,
                              "project_ids": ids}, ensure_ascii=False), flush=True)
            assert Path(settings_root) == Path(bridge_root) == Path(expected)
            assert ids == [project_id], f"Professional workbench project list: {ids}"

        assert_active(case["initial_root"], case["initial_id"])
        if case["target"]:
            error = case["error"]
            if error == "save":
                # Pass the same local-file URL produced when the folder picker accepts a selection.
                settings.requestChangeWorkspaceFolder.emit(QUrl.fromLocalFile(case["target"]))
            else:
                # Drive the same QML dialog handler as pressing 保存 in the workbench.
                settings.requestShowGlobalSettings.emit()
                dialog = window.findChild(QObject, "globalSettingsDialog")
                assert dialog.property("visible"), "Global settings dialog did not open"
                assert dialog.setProperty("workspaceRoot", case["target"])
                button, = [child for child in dialog.findChildren(QQuickItem)
                           if child.property("text") == "保存" and hasattr(child, "clicked")]
                button.clicked.emit()
                assert not dialog.property("visible"), "Global settings dialog did not close"
            message = settings.property("resultMessage")
            print(json.dumps({"target": case["target"], "result_message": message},
                             ensure_ascii=False), flush=True)
            assert message and case["active_root"] in message, message
            assert case["preference_after"] in message, message
            if error == "invalid":
                assert "路径不存在" in message, message
            elif error == "reload":
                assert "重载失败" in message and "not a database" in message, message
            elif error == "sync":
                assert "重载失败" in message and "has no attribute 'get'" in message, message
            elif error == "save":
                assert "已打开" in message and "保存失败" in message, message
            else:
                assert "已打开并记住" in message, message
            assert_active(case["active_root"], case["active_id"])

        observed_preference = read_preference()
        expected_preference = case["preference_after"]
        print(json.dumps({"preference_file": str(config), "saved_root": observed_preference},
                         ensure_ascii=False), flush=True)
        assert observed_preference == expected_preference, (observed_preference, expected_preference)
    except Exception:
        errors.append(traceback.format_exc())
    finally:
        try:
            if window is not None:
                image = window.grabWindow()
                if not image.isNull():
                    image.save(str(artifact))
        finally:
            app.quit()

entry = next(e for e in md.distribution("auto-pm").entry_points
             if e.group == "console_scripts" and e.name == "auto-pm")
args = ["--workspace", case["explicit"]] if case["explicit"] else []
QTimer.singleShot(200, exercise)
result = entry.load().main(args=[*args, "gui", "--advanced", "--debug"], standalone_mode=False)
bad_qml = [text for kind, text in messages if kind in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg)
           or any(token in text for token in ("ReferenceError:", "TypeError:", "failed to load component",
                                              "is not installed", "is not a type", "Binding loop detected"))]
assert not errors and not bad_qml, "\n".join(errors + bad_qml)
assert result in (None, 0), f"Professional workbench exit code: {result}"
"""

ABSENT = r"""
import importlib.metadata as md, importlib.util
assert importlib.util.find_spec("auto_pm") is None, "auto_pm importable after uninstall"
try:
    md.distribution("auto-pm")
except md.PackageNotFoundError:
    pass
else:
    raise AssertionError("auto-pm distribution metadata remains")
print("uninstall: package and distribution metadata absent")
"""

def snapshot(root: Path) -> dict[str, str]:
    value = {}
    for path in sorted(root.rglob("*")):
        key = path.relative_to(root).as_posix()
        if path.is_symlink():
            value[key] = "LINK:" + str(path.readlink())
        elif path.is_file():
            value[key] = hashlib.sha256(path.read_bytes()).hexdigest()
        elif path.is_dir():
            value[key + "/"] = "DIR"
    return value

def clean_environment(trial: Path) -> dict[str, str]:
    # Preserve OS identity/HOME; remove old control roots and Python source injection.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("AUTO_PM_", "CODEX_", "PYTHONPATH", "PYTHONHOME"))
           and k.upper() not in {"VIRTUAL_ENV", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT"}}
    for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        path = trial / "user-config" / key
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    if sys.platform == "darwin":
        env["HOME"] = str(trial / "user-config")
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    return env

def timeout_output(stream: bytes | str | None) -> str:
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return stream or ""

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("full", "completion", "release"), default="full")
    parser.add_argument("--require-release", action="store_true", help="Release acceptance has shipped in the tested history")
    parser.add_argument("--wheel", required=True)
    parser.add_argument("--report-dir", required=True)
    parser.add_argument("--constraints", help="Optional audited pip constraints; does not install its contents")
    args = parser.parse_args()
    wheel, reports = Path(args.wheel).resolve(), Path(args.report_dir).resolve()
    assert wheel.is_file(), f"Missing wheel: {wheel}"
    constraint = Path(args.constraints).resolve() if args.constraints else None
    if constraint is not None:
        assert constraint.is_file(), f"Missing constraints: {constraint}"
    constraint_args = ["--constraint", str(constraint)] if constraint else []
    reports.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parents[1]
    full = args.profile == "full"
    probes = [args.profile] if not full else ["completion"]
    if full and (args.require_release or Path(__file__).with_name("installed_release_probe.py").is_file()):
        probes.append("release")
    if full and Path(__file__).with_name("installed_github_probe.py").is_file():
        probes.append("github")
    print(f"Installed wheel profile {args.profile}, required probes {', '.join(probes)}", flush=True)
    trial = Path(tempfile.mkdtemp(prefix="sw008-installed-", dir=str(reports.parent)))
    assert not trial.is_relative_to(source), "Trial must be outside source checkout"
    workspaces = [trial / "工作空间 甲", trial / "工作空间 乙"]
    for root in workspaces:
        root.mkdir()
    caller = trial / "启动位置 outside source"
    caller.mkdir()
    watched = [*workspaces, caller]
    before = {str(root): snapshot(root) for root in watched}
    env, steps = clean_environment(trial), []
    venv_root = trial / "clean-venv"
    python = venv_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    console = venv_root / ("Scripts/auto-pm.exe" if os.name == "nt" else "bin/auto-pm")

    def stage(name: str, argv: list[str], timeout: int = 120, category: str = "PRODUCT",
              *, host_environment: bool = False) -> bool:
        print(f"::group::{name}", flush=True)
        started = time.monotonic()
        try:
            proc = subprocess.run(argv, cwd=caller, env=None if host_environment else env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout)
            output, code = proc.stdout + "\n" + proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as exc:
            stdout, stderr = timeout_output(exc.stdout), timeout_output(exc.stderr)
            output, code = f"{argv[0]} exceeded its {timeout}s deadline.\n{stdout}\n{stderr}", -1
        except OSError as exc:
            output, code = f"{argv[0]}: {exc}", -1
        print(output, flush=True)
        print(f"exit={code}\n::endgroup::", flush=True)
        (reports / (name + ".log")).write_text(output, encoding="utf-8")
        label = "PASS" if code == 0 else category
        if code and re.search(r"TLS|SSLError|ConnectionError|connection timed out|Temporary failure|"
                              r"Could not fetch URL|Network is unreachable|WinError 10060", output, re.I):
            label = "ENVIRONMENT"
        steps.append({"stage": name, "result": label, "exit": code,
                      "seconds": round(time.monotonic() - started, 2)})
        return code == 0

    def manifests() -> dict[str, dict[str, str]]:
        return {str(root): snapshot(root) for root in watched}

    def unchanged(name: str, expected: dict[str, dict[str, str]] = before) -> None:
        changes = {}
        for root in watched:
            original, actual = expected[str(root)], snapshot(root)
            if original != actual:
                changes[str(root)] = {"before": original, "after": actual}
        (reports / (name + "-workspace-changes.json")).write_text(
            json.dumps(changes, ensure_ascii=False, indent=2), encoding="utf-8")
        steps.append({"stage": name + "-workspace-unchanged",
                      "result": "PRODUCT" if changes else "PASS", "changes": changes})

    def set_read_only(action: str, name: str, target: Path, group: str = "workbench") -> bool:
        backup = trial / f"{name}-permissions.json"
        return stage(f"07-{group}-{action}-{name}",
                     [sys.executable, "-I", "-B", "-X", "utf8", "-c", PERMISSIONS,
                      action, str(target), str(backup)], category="ENVIRONMENT")

    def check_professional_workbench(identities: tuple[str, str]) -> None:
        if os.name == "nt":
            config_home = Path(env["APPDATA"])
        elif sys.platform == "darwin":
            config_home = Path(env["HOME"]) / "Library" / "Application Support"
        else:
            config_home = Path(env["XDG_CONFIG_HOME"])
        config = config_home / "auto-pm" / ".auto-pm-workspace"
        missing = trial / "不存在 的工作空间"
        broken = trial / "重载失败 的工作空间"
        failed_sync = trial / "索引失败 的工作空间"
        broken.mkdir()
        poison_cache = """
import sys
from pathlib import Path
from auto_pm.db.connection import DatabaseManager
workspace = Path(sys.argv[1])
cache = Path(DatabaseManager(str(workspace)).db_path)
assert not cache.is_relative_to(workspace)
cache.parent.mkdir(parents=True, exist_ok=True)
cache.write_bytes(b"deliberately invalid SQLite cache")
"""
        if not stage("07-workbench-prepare-broken-cache",
                     [str(python), "-I", "-B", "-X", "utf8", "-c", poison_cache, str(broken)]):
            return
        # This workspace's SQLite schema succeeds, while index sync returns status=failed.
        malformed_project = failed_sync / "SW-2099-903_合成项目 3"
        malformed_project.mkdir(parents=True)
        (malformed_project / ".copier-answers.yml").write_text("- malformed-payload\n", encoding="utf-8")
        watched.extend((broken, failed_sync))
        for root in (broken, failed_sync):
            before[str(root)] = snapshot(root)
        (reports / "professional-workspace-before.json").write_text(
            json.dumps(manifests(), ensure_ascii=False, indent=2), encoding="utf-8")

        def launch(name: str, initial: int, active: int, saved: int | None, after: int,
                   *, explicit: bool = False, target: Path | None = None, error: str = "") -> bool:
            stage_name = f"07-workbench-{name}"
            case = {"config": str(config), "screenshot": str(reports / (stage_name + ".png")),
                    "initial_root": str(workspaces[initial]), "initial_id": identities[initial],
                    "active_root": str(workspaces[active]), "active_id": identities[active],
                    "preference_before": str(workspaces[saved]) if saved is not None else "",
                    "preference_after": str(workspaces[after]),
                    "explicit": str(workspaces[initial]) if explicit else "",
                    "target": str(target) if target is not None else "", "error": error}
            return stage(stage_name, [str(python), "-I", "-B", "-X", "utf8", "-c", ADVANCED_GUI,
                                       json.dumps(case, ensure_ascii=False)], 90)

        try:
            if not set_read_only("lock", "installation", venv_root):
                return
            if not launch("switch-from-a-to-b", 0, 1, None, 1, explicit=True, target=workspaces[1]):
                return
            launch("restart-restores-b", 1, 1, 1, 1)
            launch("explicit-a-overrides-b", 0, 0, 1, 1, explicit=True)
            launch("invalid-path-keeps-b", 1, 1, 1, 1, target=missing, error="invalid")
            launch("reload-failure-keeps-b", 1, 1, 1, 1, target=broken, error="reload")
            launch("index-sync-failure-keeps-b", 1, 1, 1, 1, target=failed_sync, error="sync")
            launch("restart-after-reload-failure", 1, 1, 1, 1)
            try:
                if set_read_only("lock", "preferences", config.parent):
                    launch("write-failure-reports-a-active-b-saved", 1, 0, 1, 1,
                           target=workspaces[0], error="save")
            finally:
                set_read_only("restore", "preferences", config.parent)
            launch("restart-after-write-failure", 1, 1, 1, 1)
        finally:
            set_read_only("restore", "installation", venv_root)
            (reports / "professional-workspace-after.json").write_text(
                json.dumps(manifests(), ensure_ascii=False, indent=2), encoding="utf-8")
            unchanged("professional-use")

    def check_ledgers() -> None:
        probe = Path(__file__).with_name("installed_ledger_probe.py").resolve()
        command = [str(python), "-I", "-B", "-X", "utf8", str(probe)]
        manifest = reports / "ledger-fixtures.json"
        if not stage("07-ledger-fixtures", [*command, "prepare", str(trial / "账本验收"), str(manifest)]):
            return
        fixtures = json.loads(manifest.read_text(encoding="utf-8"))
        for folder in fixtures["watched"]:
            watched.append(Path(folder))
            before[folder] = snapshot(Path(folder))
        (reports / "ledger-before.json").write_text(json.dumps(
            manifests(), ensure_ascii=False, indent=2), encoding="utf-8")
        locked = []
        try:
            for name, folder in fixtures["read_only"].items():
                locked.append((name, Path(folder)))
                if not set_read_only("lock", name, Path(folder), "ledger"):
                    return
            cases = fixtures["cases"]
            for index, case in enumerate([*cases, cases[0]], 1):
                name = case["name"]
                step = f"07-ledger-{index}-{name}"
                stage(step + "-cli", [*command, "read", str(console), str(manifest), name])
                card = {"project_id": fixtures["project_id"], "project_name": fixtures["project_name"],
                        "mission_id": fixtures["mission_id"]}
                if name == "mismatch":
                    card["mission_id"] = ""
                else:
                    card["mission"] = case["title"]
                expected = {"card": card, "binding_error": name == "mismatch"}
                stage(step + "-gui", [str(python), "-I", "-B", "-X", "utf8", "-c", GUI,
                      case["workspace"], str(reports / (step + ".png")), json.dumps(expected)], 90)
        finally:
            for name, folder in reversed(locked):
                set_read_only("restore", name, folder, "ledger")
        (reports / "ledger-after.json").write_text(json.dumps(
            manifests(), ensure_ascii=False, indent=2), encoding="utf-8")
        unchanged("ledger-reads")

    lifecycle_probe = str(Path(__file__).with_name("installed_management_probe.py").resolve())
    management_workspace = trial / "暂停与卸载"
    management_manifest = reports / "management-projects-before.json"
    retained_manifest = reports / "management-retained-data.json"
    host_probe = [sys.executable, "-I", "-B", "-X", "utf8", lifecycle_probe]
    test_probe = [str(python), "-I", "-B", "-X", "utf8", lifecycle_probe]

    task_marker = reports / ("synthetic-task-" + trial.name + ".json")
    hosted_windows = (os.name == "nt" and os.environ.get("GITHUB_ACTIONS") == "true"
                      and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted")
    sentinel_probe = [sys.executable, "-I", "-B", "-X", "utf8",
                      str(Path(__file__).with_name("installed_task_sentinel.py").resolve())]

    def windows_registrations(name: str) -> None:
        if full and os.name == "nt":
            destination = reports / f"windows-{name}.json"
            baseline = ["--baseline", str(reports / "windows-before-install.json")] if name != "before-install" else []
            sentinel = ["--sentinel", str(task_marker)] if hosted_windows else []
            stage("windows-" + name, [*host_probe, "windows-state", str(destination), *baseline, *sentinel],
                  host_environment=True)
            # Evidence only; never substitute for the registration gate above.
            diagnostic = Path(__file__).with_name("windows_runner_task_control.ps1")
            if (hosted_windows and diagnostic.is_file()
                    and os.environ.get("GITHUB_HEAD_REF") == "codex/optional-github"):
                stage("windows-task-diagnostic-" + name,
                      [shutil.which("pwsh.exe") or "pwsh.exe", "-NoProfile", "-NonInteractive",
                       "-File", str(diagnostic), "-ProductSnapshot", "-ReportPath",
                       str(reports / f"task-control-{name}.json")],
                      timeout=45, category="ENVIRONMENT", host_environment=True)

    vault_fixture = trial / "独立规范库验收"
    vault_probe = str(Path(__file__).with_name("installed_vault_probe.py").resolve())
    host_vault = [sys.executable, "-I", "-B", "-X", "utf8", vault_probe]
    installed_vault = [str(python), "-I", "-B", "-X", "utf8", vault_probe]
    vault_prepared = full and stage("00-prepare-vault-fixtures", [*host_vault, "prepare", str(vault_fixture)])
    vault_before = snapshot(vault_fixture)
    if full:
        (reports / "vault-before-install.json").write_text(
            json.dumps(vault_before, indent=2, ensure_ascii=False), encoding="utf-8")

    def compare_vault(phase: str) -> None:
        if not full:
            return
        current = snapshot(vault_fixture)
        changed = sorted(key for key in current.keys() | vault_before.keys()
                         if current.get(key) != vault_before.get(key))
        (reports / f"vault-{phase}.json").write_text(
            json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
        steps.append({"stage": "vault-" + phase, "result": "PRODUCT" if changed else "PASS",
                      "changed_entries": changed})

    protected_vaults = {"shared-vault": vault_fixture / "第三处 中文资料",
                        "legacy-vault": vault_fixture / "旧布局" / "00_Obsidian_Base全局规范文件仓库"}
    if vault_prepared:
        locked = [set_read_only("lock", name, folder, "vault") for name, folder in protected_vaults.items()]
        vault_prepared = all(locked) and stage("00-vault-enforced-read-only",
                         [*host_vault, "verify-read-only", str(vault_fixture)], category="ENVIRONMENT")

    prepared = full and stage("00-prepare-management-projects", [*host_probe, "prepare",
                     str(management_workspace), str(management_manifest)])
    ready = stage("00-create-venv", [sys.executable, "-I", "-X", "utf8", "-m", "venv", str(venv_root)],
                  180, category="ENVIRONMENT")
    try:
        if full and hosted_windows:
            stage("00-create-disabled-task", [*sentinel_probe, "create", str(task_marker)],
                  category="ENVIRONMENT", host_environment=True)
        windows_registrations("before-install")
        installed = ready and stage("01-install-wheel", [str(python), "-I", "-X", "utf8", "-m", "pip", "install",
                                             "--disable-pip-version-check", *constraint_args, str(wheel)], 900)
        if installed:
            compare_vault("after-install")
            windows_registrations("after-install")
            stage("02-pip-check", [str(python), "-I", "-X", "utf8", "-m", "pip", "check"])
            stage("03-installed-provenance", [str(python), "-I", "-X", "utf8", "-c", PROBE, str(source)])
            stage("04-real-console-help", [str(console), "--help"])
            for feature in probes:
                script = Path(__file__).with_name(f"installed_{feature}_probe.py").resolve()
                evidence = reports / feature
                evidence.mkdir(exist_ok=True)
                stage(f"07-{feature}-wheel", [
                    str(python), "-I", "-B", "-X", "utf8", str(script), str(evidence), str(console),
                ], 300)
        if installed and full:
            for index, root in enumerate(workspaces, 1):
                stage(f"05-{index}-cli-read", [str(console), "--workspace", str(root),
                                              "--control-root", str(root), "project", "list"])
                stage(f"06-{index}-snapshot-read", [str(python), "-I", "-X", "utf8", "-c", READ, str(root)])
                stage(f"07-{index}-gui-start-exit", [str(python), "-I", "-X", "utf8", "-c", GUI, str(root),
                                                    str(reports / f"gui-{index}.png")], 90)
                unchanged(f"workspace-{index}")
            # Completely synthetic scanner fixtures; no repository/registry/database is copied.
            identities = ("SW-2099-901", "SW-2099-902")
            for index, root in enumerate(workspaces):
                folder = root / f"{identities[index]}_合成项目 {index + 1}"
                folder.mkdir()
                content = json.dumps({"project_id": identities[index],
                                      "project_name": f"合成项目 {index + 1}",
                                      "stack": "python", "business_line": "SW"},
                                     ensure_ascii=False, indent=2).encode("utf-8")
                metadata = folder / ".copier-answers.yml"  # JSON is valid YAML.
                metadata.write_bytes(content)
                # Extend expected fixture state only; never accept unexplained earlier product writes.
                before[str(root)][folder.name + "/"] = "DIR"
                before[str(root)][folder.name + "/.copier-answers.yml"] = hashlib.sha256(content).hexdigest()
            (reports / "synthetic-projects-before.json").write_text(
                json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")
            for index, root in enumerate(workspaces):
                stage(f"07-project-isolation-{index + 1}",
                      [str(python), "-I", "-X", "utf8", "-c", CHECK_CLI, str(console), str(root),
                       identities[index], identities[1 - index]])
                unchanged(f"synthetic-project-{index + 1}")
            (reports / "synthetic-projects-after.json").write_text(
                json.dumps(manifests(), ensure_ascii=False, indent=2), encoding="utf-8")
            check_professional_workbench(identities)
            check_ledgers()
            if prepared:
                stage("07-pause-resume-and-hooks", [*test_probe, "exercise", str(management_workspace),
                      str(management_manifest), str(console), str(retained_manifest)], 180)
                windows_registrations("after-use")
            if vault_prepared:
                stage("07-shared-vault", [*installed_vault, "exercise", str(vault_fixture),
                      str(console), str(reports)], 240)
                compare_vault("after-use")
    finally:
        try:
            # Add a separate sentinel and preserve the complete pre-uninstall manifests.
            for root in workspaces:
                sentinel = root / "用户资料 保留.txt"
                sentinel.write_bytes(b"uninstall must preserve this user file\n")
            before_uninstall = manifests()
            if python.is_file():
                stage("08-uninstall", [str(python), "-I", "-X", "utf8", "-m", "pip", "uninstall", "-y", "auto-pm"])
                if full:
                    stage("08-repeat-uninstall", [str(python), "-I", "-X", "utf8", "-m", "pip", "uninstall", "-y", "auto-pm"])
                stage("09-uninstall-provenance", [str(python), "-I", "-X", "utf8", "-c", ABSENT])
                steps.append({"stage": "10-console-removed", "result": "PRODUCT" if console.exists() else "PASS"})
            unchanged("after-uninstall", before_uninstall)
            windows_registrations("after-uninstall")
        finally:
            if hosted_windows and task_marker.is_file():
                stage("10-remove-disabled-task", [*sentinel_probe, "remove", str(task_marker)],
                      category="ENVIRONMENT", host_environment=True)
        compare_vault("after-uninstall")
        for name, folder in protected_vaults.items():
            if folder.is_dir():
                set_read_only("restore", name, folder, "vault")
        if retained_manifest.is_file():
            stage("10-use-projects-after-removal", [*test_probe, "post-uninstall", str(management_workspace),
                  str(management_manifest), str(retained_manifest)])
        first_failure = next((step["stage"] for step in steps if step["result"] != "PASS"), None)
        summary = {"profile": args.profile, "required_probes": probes, "wheel": str(wheel), "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                   "source": str(source), "trial": str(trial), "steps": steps,
                   "first_failure": first_failure,
                   "constraints": str(constraint) if constraint else None,
                   "limits": ["Acceptance uses synthetic fixtures. Only the listed stages ran.",
                              "Product logs may use the hosted runner's disposable real user profile."]}
        (reports / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            outcome = f"Failed at {first_failure}" if first_failure else "Passed"
            with Path(step_summary).open("a", encoding="utf-8") as stream:
                stream.write(f"### Installed wheel · {args.profile} · {outcome}\n\n")
                stream.write("| Stage | Result | Seconds |\n| --- | --- | ---: |\n")
                for step in steps:
                    stream.write(f"| {step['stage']} | {step['result']} | {step.get('seconds', '')} |\n")
    return 1 if any(step["result"] != "PASS" for step in steps) else 0

if __name__ == "__main__":
    raise SystemExit(main())
