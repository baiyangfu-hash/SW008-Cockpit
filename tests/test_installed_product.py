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

M1_SUITES = (
    "vartable", "implementation_privacy", "change_ledger", "project_identity",
    "delivery_selection", "hooks", "intake_roots", "studio_state", "studio_gate", "studio_ui",
    "studio_cli", "workbench_pause",
)

M2_SUITES = (
    "test_m2a_tracks", "test_m2a_triage", "test_m2a_register", "test_m2a_daily", "test_m2a_workbench",
    "test_m2b_desk", "test_m2b_focus", "test_m2b_specs", "test_m2_desk_handoff",
    "test_installed_role_orient", "test_agent_onboard", "test_slice1b_workstation_visibility", "test_optional_github",
    "test_spec_vault", "test_spec_vault_cli", "test_spec_vault_consumers",
    "test_project_spec_snapshot", "test_spec_coverage_report",
)

P2_SUITES = (
    "test_update_check",
)

PROTECTION_MODULES = (
    "test_h02_preview",
    *(f"test_m1_{name}" for name in M1_SUITES), *M2_SUITES,
    *P2_SUITES,
    "test_r1_worktree", "test_r1_vartable_export", "test_r1_entrypoints_final", "test_r13_restore_refusal", "test_r13_isolated_backup",
    "test_credential_readiness",
    "test_studio_enrollment", "test_native_registry",
    "test_spec_candidate",
    "test_continuity_github_issue",
)

RUN_REQUIRED_TESTS = """
import sys
from pathlib import Path
import xml.etree.ElementTree as ET
import pytest

suite, report = sys.argv[1:]
if Path(suite).is_dir():
    # Local imports between disposable fixtures. Product imports still use the installed wheel.
    sys.path.append(str(Path(suite).resolve()))
status = pytest.main(["-q", "-ra", "--durations=8", "--import-mode=importlib", "--junitxml", report, suite])
if status:
    sys.exit(status)
cases = ET.parse(report).findall(".//testcase")
if not cases or any(case.find("skipped") is not None for case in cases):
    sys.exit("Required installed-product cases were skipped or missing")
if Path(suite).is_dir():
    reported = {part for case in cases for part in case.attrib["classname"].split(".")}
    missing = {module.stem for module in Path(suite).glob("test_*.py")} - reported
    if missing:
        sys.exit(f"No installed-product results for {sorted(missing)}")
"""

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
QTimer.singleShot(4000, finish)
entry = next(e for e in md.distribution("auto-pm").entry_points
             if e.group == "console_scripts" and e.name == "auto-pm")
result = entry.load().main(args=["--workspace", str(workspace), "--control-root", str(workspace),
                                "gui", "--debug"], standalone_mode=False)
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
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    return env

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True)
    parser.add_argument("--report-dir", required=True)
    parser.add_argument("--constraints", help="Optional audited pip constraints; does not install its contents")
    parser.add_argument("--protection-receipts", type=Path, help="Verify the Windows groups from this CI run")
    args = parser.parse_args()
    wheel, reports = Path(args.wheel).resolve(), Path(args.report_dir).resolve()
    assert wheel.is_file(), f"Missing wheel: {wheel}"
    constraint = Path(args.constraints).resolve() if args.constraints else None
    if constraint is not None:
        assert constraint.is_file(), f"Missing constraints: {constraint}"
    constraint_args = ["--constraint", str(constraint)] if constraint else []
    reports.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parents[1]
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

    def stage(name: str, argv: list[str], timeout: int = 120, category: str = "PRODUCT") -> bool:
        print(f"::group::{name}", flush=True)
        started = time.monotonic()
        try:
            proc = subprocess.run(argv, cwd=caller, env=env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout)
            output, code = proc.stdout + "\n" + proc.stderr, proc.returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            output, code = repr(exc), -1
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

    def unchanged(name: str) -> None:
        changes = {str(root): {"before": before[str(root)], "after": snapshot(root)}
                   for root in watched if snapshot(root) != before[str(root)]}
        (reports / (name + "-workspace-changes.json")).write_text(
            json.dumps(changes, ensure_ascii=False, indent=2), encoding="utf-8")
        steps.append({"stage": name + "-workspace-unchanged",
                      "result": "PRODUCT" if changes else "PASS", "changes": changes})

    ready = stage("00-create-venv", [sys.executable, "-I", "-X", "utf8", "-m", "venv", str(venv_root)],
                  180, category="ENVIRONMENT")
    installed = ready and stage("01-install-wheel", [str(python), "-I", "-X", "utf8", "-m", "pip", "install",
                                         "--disable-pip-version-check", *constraint_args, str(wheel)], 900)
    try:
        if installed:
            stage("02-pip-check", [str(python), "-I", "-X", "utf8", "-m", "pip", "check"])
            stage("03-installed-provenance", [str(python), "-I", "-X", "utf8", "-c", PROBE, str(source)])
            stage("04-real-console-help", [str(console), "--help"])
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
                json.dumps({str(root): snapshot(root) for root in watched},
                           ensure_ascii=False, indent=2), encoding="utf-8")
            # Separate governed, disposable fixture. No production projects, agents or credentials.
            quality_ready = stage("08-install-workflow-quality-tools", [
                str(python), "-I", "-X", "utf8", "-m", "pip", "install",
                "--disable-pip-version-check", *constraint_args, "pytest>=8,<10", "ruff>=0.5,<0.17", "mypy>=1,<3",
            ], 240, category="ENVIRONMENT")
            if quality_ready:
                plain_folder_probe = trial / "test_personal_plain_drafts.py"
                plain_folder_probe.write_bytes(
                    (source / "tests/unit_portable" / plain_folder_probe.name).read_bytes()
                )
                stage("08-personal-plain-drafts", [
                    str(python), "-I", "-X", "utf8", "-c", RUN_REQUIRED_TESTS,
                    str(plain_folder_probe), str(reports / "plain-draft-checks.xml"),
                ], 120)
                # Keep the protection tests outside the checkout so all product imports come from the wheel.
                if args.protection_receipts:
                    stage("08-project-data-protection", [
                        str(python), "-I", "-X", "utf8", str(source / "tests/protection/gate.py"), "verify",
                        str(args.protection_receipts.resolve()), str(wheel), str(reports),
                    ])
                else:
                    protection_tests = trial / "project-data-tests"
                    protection_tests.mkdir()
                    for module in PROTECTION_MODULES:
                        test_file = f"{module}.py"
                        (protection_tests / test_file).write_bytes(
                            (source / "tests/unit_portable" / test_file).read_bytes()
                        )
                    stage("08-project-data-protection", [
                        str(python), "-I", "-X", "utf8", "-c", RUN_REQUIRED_TESTS,
                        str(protection_tests), str(reports / "project-data-checks.xml"),
                    ], 720)  # The installed suite now includes full Git worktrees and real Qt journeys on Windows.
                release_suite = trial / "release-checks"
                for relative in (
                    "scripts/promote_release.py", "tests/test_release_promotion.py",
                    "tests/upgrade_package.py", "tests/test_upgrade_package.py",
                    "packaging/windows/trial_gui.py", "tests/unit_portable/test_trial_upgrade_continuity.py",
                    "tests/unit_portable/test_database_upgrade_format.py",
                ):
                    target = release_suite / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source / relative, target)
                stage("08-release-and-upgrade-checks", [
                    str(python), "-I", "-X", "utf8", "-c", RUN_REQUIRED_TESTS,
                    str(release_suite / "tests"), str(reports / "release-checks.xml"),
                ], 180)
                quality_suite = trial / "test_m2c_quality.py"
                quality_suite.write_bytes((source / "tests/unit_portable" / quality_suite.name).read_bytes())
                stage("08-quality-outcomes", [
                    str(python), "-I", "-X", "utf8", "-c", RUN_REQUIRED_TESTS,
                    str(quality_suite), str(reports / "quality-outcomes.xml"),
                ], 180)
                # Execute the private, single-checkout authority regression against this installed wheel.
                stage("08-personal-scope-identity", [
                    str(python), "-I", "-X", "utf8", "-c",
                    "import runpy, sys, unittest; ns = runpy.run_path(sys.argv[1]); "
                    "suite = unittest.defaultTestLoader.loadTestsFromTestCase(ns['PersonalPlanningTests']); "
                    "r = unittest.TextTestRunner().run(suite); sys.exit(not r.wasSuccessful() or bool(r.skipped))",
                    str(source / "tests/unit_portable/test_personal_planning.py"),
                ], 120)
                for scenario in ("gui-scope", "claim-only", "gui-accept", "personal-resume", "quality-cases"):
                    stage(f"08-workflow-{scenario}", [
                        str(python), "-I", "-X", "utf8", str(source / "tests" / "installed_workflow_approval_probe.py"),
                        str(trial), scenario, *([str(reports / "mission-quality")] if scenario == "quality-cases" else []),
                    ], 240)
    finally:
        # Only after empty-folder reads, add explicit user fixtures to verify uninstall preservation.
        for root in workspaces:
            sentinel = root / "用户资料 保留.txt"
            content = b"uninstall must preserve this user file\n"
            sentinel.write_bytes(content)
            before[str(root)][sentinel.name] = hashlib.sha256(content).hexdigest()
        if python.is_file():
            stage("08-uninstall", [str(python), "-I", "-X", "utf8", "-m", "pip", "uninstall", "-y", "auto-pm"])
            stage("09-uninstall-provenance", [str(python), "-I", "-X", "utf8", "-c", ABSENT])
            steps.append({"stage": "10-console-removed", "result": "PRODUCT" if console.exists() else "PASS"})
        unchanged("after-uninstall")
        summary = {"wheel": str(wheel), "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                   "source": str(source), "trial": str(trial), "steps": steps,
                   "constraints": str(constraint) if constraint else None,
                   "limits": ["Synthetic projects prove scanner selection, not nonempty-ledger isolation.",
                              "Offscreen QML startup/normal shutdown is not manual usability acceptance.",
                              "No product mutations, migrations, or old-state operations; only synthetic test fixtures.",
                              "Product logs may use the hosted runner's disposable real user profile."]}
        protection_report = reports / "project-data-checks.xml"
        if protection_report.is_file():
            summary["project_data_checks_sha256"] = hashlib.sha256(protection_report.read_bytes()).hexdigest()
        release_report = reports / "release-checks.xml"
        if release_report.is_file():
            summary["release_checks_sha256"] = hashlib.sha256(release_report.read_bytes()).hexdigest()
        quality_report = reports / "quality-outcomes.xml"
        if quality_report.is_file():
            summary["quality_outcomes_sha256"] = hashlib.sha256(quality_report.read_bytes()).hexdigest()
        quality_manifest = reports / "mission-quality" / "manifest.json"
        if quality_manifest.is_file():
            summary["mission_quality_manifest_sha256"] = hashlib.sha256(quality_manifest.read_bytes()).hexdigest()
        (reports / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 1 if any(step["result"] != "PASS" for step in steps) else 0

if __name__ == "__main__":
    raise SystemExit(main())
