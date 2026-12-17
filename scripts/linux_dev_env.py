#!/usr/bin/env python3
"""Single reproducible Linux cloud dev bootstrap and read-only check entrypoint.

Standard-library only so it runs on a fresh Linux host BEFORE creating a virtualenv.
Never invokes sudo, never escalates privileges, never touches user personal ledgers
or credentials, and never relaxes mypy strict rules.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PROFILES = ("cli", "gui")

LOCKFILE_BY_PROFILE: dict[str, str] = {
    "cli": "requirements/linux-py312-cli.txt",
    "gui": "requirements/linux-py312-gui.txt",
    "source": "requirements/linux-py312-source.txt",
}

RUFF_BASELINE_TARGETS: tuple[str, ...] = (
    "scripts/ci_hygiene_check.py",
    "scripts/linux_dev_env.py",
    "tests/test_ci_hygiene_check.py",
    "tests/test_upgrade_package.py",
    "tests/test_fault_a_readback.py",
    "tests/test_linux_dev_env.py",
    "tests/upgrade_package.py",
    "tests/fault_a_portable_acceptance.py",
    "auto_pm/infrastructure/runtime_locator.py",
    "auto_pm/application/core/agent_onboard_service.py",
    "auto_pm/ui/cli/agent.py",
    "auto_pm/ui/cli/__main__.py",
    "auto_pm/ui/boss_qml_window.py",
    "auto_pm/ui/personal_cockpit.py",
    "auto_pm/ui/qml/bridges/pm_cockpit_bridge.py",
)

MYPY_CLI_BASELINE_TARGETS: tuple[str, ...] = (
    "scripts/ci_hygiene_check.py",
    "scripts/linux_dev_env.py",
    "auto_pm/infrastructure/runtime_locator.py",
    "auto_pm/application/core/agent_onboard_service.py",
    "auto_pm/ui/cli/agent.py",
    "auto_pm/ui/cli/__main__.py",
)

MYPY_GUI_EXTRA_TARGETS: tuple[str, ...] = (
    "auto_pm/ui/boss_qml_window.py",
    "auto_pm/ui/personal_cockpit.py",
    "auto_pm/ui/qml/bridges/pm_cockpit_bridge.py",
)

FAST_PYTEST_SUITES: tuple[str, ...] = (
    "tests/test_ci_hygiene_check.py",
    "tests/test_upgrade_package.py",
    "tests/test_release_promotion.py",
    "tests/test_fault_a_readback.py",
    "tests/test_linux_dev_env.py",
)

_PIN_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;#]+)$")
_QT_MISSING_LIB_RE = re.compile(r"(lib[A-Za-z0-9_+.-]+\.so(?:\.[0-9]+)*)")


class DevEnvError(RuntimeError):
    """Raised when a prerequisite, lockfile, or check fails with actionable remediation."""


def _normalize_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lockfile(path: Path) -> dict[str, str]:
    """Parse an exact-pinned requirements file (recursively resolving `-r` includes)."""
    resolved = path.resolve()
    if not resolved.is_file():
        raise DevEnvError(f"锁依赖清单不存在：{resolved}")
    pins: dict[str, str] = {}
    for line_no, raw in enumerate(resolved.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw.split("#", 1)[0].strip()
        if not stripped:
            continue
        if stripped.startswith("-r "):
            included = (resolved.parent / stripped[3:].strip()).resolve()
            pins.update(parse_lockfile(included))
            continue
        match = _PIN_RE.match(stripped)
        if match is None:
            raise DevEnvError(
                f"锁依赖清单仅允许精确版本锁定 `pkg==x.y.z`（{resolved.name}:{line_no} -> {stripped!r}）"
            )
        pkg, version = match.group(1), match.group(2)
        pins[_normalize_pkg(pkg)] = version
    return pins


def evaluate_pip_check_output(output: str, *, profile: str) -> list[str]:
    """Filter `pip check` output: GUI profile allows 0 issues; CLI profile allows ONLY auto-pm -> PySide6."""
    issues: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("no broken requirements found"):
            continue
        if (
            profile == "cli"
            and line.lower().startswith("auto-pm ")
            and "requires pyside6" in line.lower()
            and "not installed" in line.lower()
        ):
            continue
        issues.append(line)
    return issues


def resolve_check_targets(
    repo_root: Path,
    *,
    profile: str,
    changed_python: Sequence[str] = (),
) -> tuple[list[str], list[str]]:
    """Build deduplicated RUFF and MYPY target lists, always keeping baseline clean files covered."""
    ruff_targets: list[str] = []
    seen_ruff: set[str] = set()
    for rel in (*RUFF_BASELINE_TARGETS, *changed_python):
        norm = rel.strip().replace("\\", "/")
        if not norm or norm in seen_ruff:
            continue
        if (repo_root / norm).is_file():
            seen_ruff.add(norm)
            ruff_targets.append(norm)

    base_mypy = (
        (*MYPY_CLI_BASELINE_TARGETS, *MYPY_GUI_EXTRA_TARGETS)
        if profile == "gui"
        else MYPY_CLI_BASELINE_TARGETS
    )
    mypy_targets: list[str] = []
    seen_mypy: set[str] = set()
    gui_only_set = set(MYPY_GUI_EXTRA_TARGETS)
    for rel in (*base_mypy, *changed_python):
        norm = rel.strip().replace("\\", "/")
        if not norm or norm in seen_mypy:
            continue
        if not (norm.startswith("auto_pm/") or norm.startswith("scripts/")):
            continue
        if profile == "cli" and norm in gui_only_set:
            continue
        if (repo_root / norm).is_file():
            seen_mypy.add(norm)
            mypy_targets.append(norm)

    return ruff_targets, mypy_targets


def venv_python_path(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _run(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        env=env,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _sanitized_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Avoid inheriting ambient agent/auto-pm workspace variables during dev-env checks."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("AUTO_PM_")
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def check_prerequisites(*, require_venv_module: bool = True) -> dict[str, str]:
    """Fail with clear, actionable diagnostics when Python 3.12, venv, or Git are missing."""
    if sys.version_info < (3, 12):
        raise DevEnvError(
            f"需要 Python 3.12+（推荐 3.12），当前为 {sys.version.split()[0]}。"
            "补救：请先安装 Python 3.12（例如 Ubuntu/Debian：`sudo apt-get install -y python3.12 python3.12-venv`），"
            "然后用 `python3.12 scripts/linux_dev_env.py ...` 重新执行。"
        )
    git_bin = shutil.which("git")
    if not git_bin:
        raise DevEnvError(
            "未检测到 `git` 命令。补救：请先安装 Git（例如 Ubuntu/Debian：`sudo apt-get install -y git`）。"
        )
    if require_venv_module and (
        importlib.util.find_spec("venv") is None or importlib.util.find_spec("ensurepip") is None
    ):
        raise DevEnvError(
            "当前 Python 缺少标准库 `venv` 或 `ensurepip` 模块，无法创建隔离虚拟环境。"
            "补救：Ubuntu/Debian 请由管理员执行 `sudo apt-get install -y python3.12-venv` 后重试（本脚本不会自动提权）。"
        )
    return {
        "python": sys.version.split()[0],
        "git": git_bin,
    }


def _git_head(repo_root: Path) -> str:
    proc = _run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture=True)
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def _list_changed_python(repo_root: Path, python_exe: Path, base_ref: str) -> list[str]:
    if not base_ref or base_ref == "0" * 40:
        return []
    verify = _run(["git", "cat-file", "-e", f"{base_ref}^{{commit}}"], cwd=repo_root, capture=True)
    if verify.returncode != 0:
        return []
    proc = _run(
        [str(python_exe), "-I", "-S", "scripts/ci_hygiene_check.py", "--list-changed-python", base_ref],
        cwd=repo_root,
        env=_sanitized_env(),
        capture=True,
    )
    if proc.returncode != 0:
        raise DevEnvError(f"无法枚举相对 {base_ref} 的变更 Python 文件：{proc.stderr.strip()}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _inspect_installed_packages(python_exe: Path, repo_root: Path, *, isolated: bool = False) -> dict[str, str]:
    probe = (
        "import importlib.metadata as md, json, sys; "
        "pkgs = {d.metadata['Name']: d.version for d in md.distributions() if d.metadata.get('Name')}; "
        "print(json.dumps({'python': sys.version.split()[0], 'packages': pkgs}))"
    )
    flags = ["-I", "-B"] if isolated else []
    proc = _run([str(python_exe), *flags, "-c", probe], cwd=repo_root, env=_sanitized_env(), capture=True)
    if proc.returncode != 0:
        raise DevEnvError(f"无法读取虚拟环境已安装包清单：{proc.stderr.strip()}")
    payload = json.loads(proc.stdout)
    raw_pkgs = payload.get("packages") or {}
    return {_normalize_pkg(str(k)): str(v) for k, v in raw_pkgs.items()}


def _verify_headless_qt(python_exe: Path, repo_root: Path) -> dict[str, str]:
    """Verify PySide6 + Qt/QML load cleanly in headless Linux (`offscreen` + `software`)."""
    probe = (
        "import json, PySide6; "
        "from PySide6 import QtCore, QtGui, QtQml, QtQuickControls2, QtWidgets; "
        "app = QtGui.QGuiApplication(['sw008-headless-qt-check']); "
        "engine = QtQml.QQmlEngine(); "
        "QtQuickControls2.QQuickStyle.setStyle('Basic'); "
        "engine.deleteLater(); "
        "print(json.dumps({'pyside6': PySide6.__version__, 'qt': QtCore.qVersion()}))"
    )
    env = _sanitized_env({"QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"})
    proc = _run([str(python_exe), "-c", probe], cwd=repo_root, env=env, capture=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        libs = sorted(set(_QT_MISSING_LIB_RE.findall(detail)))
        lib_hint = f"（缺少共享库：{', '.join(libs)}）" if libs else ""
        raise DevEnvError(
            f"无桌面 Qt/QML 加载自检失败{lib_hint}：\n{detail}\n"
            "补救：若在无桌面 Linux 上缺少 Qt 运行时共享库，请由管理员手动安装系统包"
            "（例如 Ubuntu/Debian：`sudo apt-get install -y libegl1 libxkbcommon0 libopengl0 libdbus-1-3 libfontconfig1`），"
            "或改用 `--profile cli` 仅执行 CLI 开发自检（本脚本不自动提权）。"
        )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    data: dict[str, str] = json.loads(lines[-1])
    return data


def setup_environment(
    repo_root: Path,
    *,
    profile: str,
    venv_dir: Path,
    base_ref: str = "",
    skip_check: bool = False,
) -> dict[str, Any]:
    """Idempotently create a Linux venv, install locked dependencies, and run read-only checks."""
    check_prerequisites(require_venv_module=True)
    lock_rel = LOCKFILE_BY_PROFILE[profile]
    lock_path = repo_root / lock_rel
    parse_lockfile(lock_path)

    py_exe = venv_python_path(venv_dir)
    if not py_exe.is_file():
        print(f"[setup] 创建隔离虚拟环境：{venv_dir}")
        created = _run([sys.executable, "-m", "venv", str(venv_dir)], cwd=repo_root, capture=True)
        if created.returncode != 0:
            raise DevEnvError(
                f"创建虚拟环境失败：{created.stderr.strip() or created.stdout.strip()}\n"
                "补救：Ubuntu/Debian 请确认已安装 `python3.12-venv` 且目标目录可写。"
            )
    else:
        print(f"[setup] 复用已有虚拟环境（幂等）：{venv_dir}")

    print(f"[setup] 按锁文件安装依赖（profile={profile}）：{lock_rel}")
    install_deps = _run(
        [
            str(py_exe),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "-r",
            str(lock_path),
        ],
        cwd=repo_root,
        env=_sanitized_env(),
    )
    if install_deps.returncode != 0:
        raise DevEnvError(
            f"安装锁依赖失败（退出码 {install_deps.returncode}）。"
            "补救：请检查网络与 PyPI 连通性（或配置 `PIP_INDEX_URL` / 离线 wheelhouse）后重试。"
        )

    print("[setup] 以 --no-deps --no-build-isolation 安装当前仓可编辑入口")
    install_pkg = _run(
        [
            str(py_exe),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-deps",
            "--no-build-isolation",
            "-e",
            ".",
        ],
        cwd=repo_root,
        env=_sanitized_env(),
    )
    if install_pkg.returncode != 0:
        raise DevEnvError(f"安装当前仓可编辑包失败（退出码 {install_pkg.returncode}）。")

    if skip_check:
        return {"ok": True, "profile": profile, "venv": str(venv_dir), "checked": False}
    return run_checks(repo_root, profile=profile, python_exe=py_exe, base_ref=base_ref)


def _checked_packages(repo_root: Path, python_exe: Path, profile: str) -> dict[str, str]:
    check_prerequisites(require_venv_module=False)
    if not python_exe.is_file():
        raise DevEnvError(f"指定的 Python 解释器不存在：{python_exe}。请先运行 `setup`。")

    lock_rel = LOCKFILE_BY_PROFILE[profile]
    expected_pins = parse_lockfile(repo_root / lock_rel)
    installed = _inspect_installed_packages(python_exe, repo_root, isolated=profile == "source")

    # 1. Verify exact lockfile versions (no drift).
    drift: list[str] = []
    for pkg, expected_ver in sorted(expected_pins.items()):
        actual_ver = installed.get(pkg)
        if actual_ver != expected_ver:
            drift.append(f"{pkg}: expected=={expected_ver}, installed={actual_ver or 'MISSING'}")
    if drift:
        remedy = (
            "请用 source --setup --venv <新目录> 重建独立环境。"
            if profile == "source"
            else f"请重新执行 `python3 scripts/linux_dev_env.py setup --profile {profile}`。"
        )
        raise DevEnvError(
            f"已安装依赖与锁清单 {lock_rel} 不一致：\n  "
            + "\n  ".join(drift)
            + f"\n补救：{remedy}"
        )

    # 2. Verify pip check consistency.
    flags = ["-I", "-B"] if profile == "source" else []
    pip_check = _run([str(python_exe), *flags, "-m", "pip", "check"], cwd=repo_root, env=_sanitized_env(), capture=True)
    combined_pip_out = (pip_check.stdout + "\n" + pip_check.stderr).strip()
    broken = evaluate_pip_check_output(combined_pip_out, profile=profile)
    if broken:
        raise DevEnvError("依赖一致性检查（pip check）失败：\n  " + "\n  ".join(broken))
    if profile == "source" and pip_check.returncode:
        raise DevEnvError(f"pip check 退出码 {pip_check.returncode}")
    return installed


def run_checks(
    repo_root: Path,
    *,
    profile: str,
    python_exe: Path,
    base_ref: str = "",
) -> dict[str, Any]:
    """Run read-only dependency, hygiene, headless Qt (gui), ruff, mypy, and fast unit checks."""
    installed = _checked_packages(repo_root, python_exe, profile)
    lock_rel = LOCKFILE_BY_PROFILE[profile]

    commit = _git_head(repo_root)
    py_ver_proc = _run([str(python_exe), "-c", "import sys; print(sys.version.split()[0])"], cwd=repo_root, capture=True)
    py_version = py_ver_proc.stdout.strip()
    summary: dict[str, Any] = {
        "ok": False,
        "commit": commit,
        "profile": profile,
        "lockfile": lock_rel,
        "python_version": py_version,
        "tool_versions": {
            "pytest": installed.get("pytest", ""),
            "ruff": installed.get("ruff", ""),
            "mypy": installed.get("mypy", ""),
            "pydantic": installed.get("pydantic", ""),
            "PySide6": installed.get("pyside6", "not-installed (cli profile)"),
        },
    }
    print(
        f"[check] commit={commit[:12]} profile={profile} python={py_version} "
        f"mypy={summary['tool_versions']['mypy']} ruff={summary['tool_versions']['ruff']} "
        f"PySide6={summary['tool_versions']['PySide6']}"
    )

    # 3. CLI import smoke (read-only).
    cli_ver = _run([str(python_exe), "-m", "auto_pm", "--version"], cwd=repo_root, env=_sanitized_env(), capture=True)
    if cli_ver.returncode != 0:
        raise DevEnvError(f"`python -m auto_pm --version` 失败：{cli_ver.stderr.strip() or cli_ver.stdout.strip()}")
    summary["auto_pm_version_output"] = cli_ver.stdout.strip()

    # 4. Zero-dependency UTF-8/BOM, public hygiene, and release-notes parity gate.
    hygiene = _run(
        [str(python_exe), "-I", "-S", "scripts/ci_hygiene_check.py", "--root", str(repo_root)],
        cwd=repo_root,
        env=_sanitized_env(),
    )
    if hygiene.returncode != 0:
        raise DevEnvError("ci_hygiene_check.py 检查未通过。")

    # 5. Headless Qt check in GUI profile.
    if profile == "gui":
        qt_info = _verify_headless_qt(python_exe, repo_root)
        summary["headless_qt"] = qt_info
        print(f"[check] 无桌面 Qt/QML 加载通过：PySide6={qt_info['pyside6']} Qt={qt_info['qt']}")
    else:
        summary["headless_qt"] = {"skipped": True, "reason": "cli profile does not install PySide6"}

    # 6. Unified ruff + Windows-target mypy ratchet (always printing exact targets!).
    changed_py = _list_changed_python(repo_root, python_exe, base_ref)
    ruff_targets, mypy_targets = resolve_check_targets(repo_root, profile=profile, changed_python=changed_py)
    summary["ruff_targets"] = ruff_targets
    summary["mypy_targets"] = mypy_targets
    print(f"[check] RUFF_TARGETS ({len(ruff_targets)}): " + " ".join(ruff_targets))
    print(f"[check] MYPY_TARGETS ({len(mypy_targets)}): " + " ".join(mypy_targets))

    ruff_proc = _run([str(python_exe), "-m", "ruff", "check", *ruff_targets], cwd=repo_root, env=_sanitized_env())
    if ruff_proc.returncode != 0:
        raise DevEnvError("ruff check 未通过。")

    cache_null = "NUL" if os.name == "nt" else "/dev/null"
    mypy_cmd = [
        str(python_exe),
        "-m",
        "mypy",
        "--platform",
        "win32",
        "--no-incremental",
        "--no-sqlite-cache",
        f"--cache-dir={cache_null}",
        "--follow-imports=silent",
        *mypy_targets,
    ]
    mypy_proc = _run(mypy_cmd, cwd=repo_root, env=_sanitized_env())
    if mypy_proc.returncode != 0:
        raise DevEnvError("mypy（Windows 目标严格检查）未通过。")

    # 7. Fast portable infrastructure & hygiene unit tests.
    existing_suites = [suite for suite in FAST_PYTEST_SUITES if (repo_root / suite).is_file()]
    summary["pytest_suites"] = existing_suites
    print(f"[check] PYTEST_SUITES ({len(existing_suites)}): " + " ".join(existing_suites))
    pytest_proc = _run(
        [str(python_exe), "-m", "pytest", "-q", "-o", "addopts=", *existing_suites],
        cwd=repo_root,
        env=_sanitized_env(),
    )
    if pytest_proc.returncode != 0:
        raise DevEnvError("基础卫生/升级/环境单元测试未通过。")

    summary["ok"] = True
    print("[check] ALL CHECKS PASSED")
    return summary


def check_source(repo_root: Path, venv_dir: Path, *, setup: bool) -> dict[str, Any]:
    """Start the actual source QML window in a disposable workspace, independently of CI."""
    if platform.system() != "Linux" or sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12):
        raise DevEnvError("源码短检需要 Linux CPython 3.12，请用 python3.12 运行。")
    check_prerequisites(require_venv_module=False)
    commit = _git_head(repo_root)
    if commit == "unknown":
        raise DevEnvError("无法确认源码提交，请在 Git 检出中运行。")
    if setup and not os.path.lexists(venv_dir):
        setup_environment(repo_root, profile="source", venv_dir=venv_dir, skip_check=True)
    python_exe = venv_python_path(venv_dir)
    if not (venv_dir / "pyvenv.cfg").is_file() or not python_exe.is_file() or not os.access(python_exe, os.X_OK):
        raise DevEnvError("独立虚拟环境不存在或不完整，请用 source --setup --venv <新目录> 创建。")
    installed = _checked_packages(repo_root, python_exe, "source")
    # -I outside the source tree ensures an unrelated installed wheel cannot stand in for this checkout.
    probe = """
import json, sys, tomllib
from importlib.metadata import version
from pathlib import Path
root = Path(sys.argv[1])
if sys.prefix == sys.base_prefix or sys.version_info[:2] != (3, 12) or sys.implementation.name != "cpython":
    sys.exit("请选择 CPython 3.12 独立虚拟环境。")
cfg = (Path(sys.prefix) / 'pyvenv.cfg').read_text().lower().replace(' ', '')
if 'include-system-site-packages=false' not in cfg.splitlines():
    sys.exit("请使用不继承系统包的独立虚拟环境。")
import auto_pm
if Path(auto_pm.__file__).resolve() != root / "auto_pm" / "__init__.py":
    sys.exit("当前虚拟环境未指向此源码检出，请用新目录执行 source --setup。")
product = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
if not (auto_pm.__version__ == version("auto-pm") == product):
    sys.exit("源码与安装版本不同，请重建独立环境。")
from PySide6 import __version__ as pyside
from PySide6.QtCore import QTimer, qVersion
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickWindow
from auto_pm.ui.boss_qml_window import run_boss_cockpit
app = QGuiApplication([])
seen = []
def inspect_window():
    seen.extend(w.title() for w in app.topLevelWindows() if isinstance(w, QQuickWindow) and w.isVisible())
    app.quit()
QTimer.singleShot(250, inspect_window)
work = Path.cwd() / "empty"
work.mkdir()
rc = run_boss_cockpit(str(work), debug=True, control_root=str(work))
if rc or seen != ["我的驾驶舱"] or app.platformName() != "offscreen" or QQuickWindow.sceneGraphBackend() != "software":
    sys.exit(f"驾驶舱源码离屏启动或关闭失败，退出码 {rc}，可见窗口 {seen}")
print(json.dumps(dict(python=sys.version.split()[0], product=product, pyside6=pyside, qt=qVersion(),
                      platform=app.platformName(), backend=QQuickWindow.sceneGraphBackend(), window=seen[0])))
"""
    with tempfile.TemporaryDirectory(prefix="sw008-source-") as tmp:
        env = {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": tmp, "TMPDIR": tmp,
            "XDG_RUNTIME_DIR": tmp, "LANG": "C.UTF-8",
            "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software",
        }
        try:
            proc = subprocess.run(
                [str(python_exe), "-I", "-B", "-c", probe, str(repo_root)],
                cwd=tmp, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise DevEnvError("源码离屏启动或关闭超过 30 秒，请检查 Qt 环境。") from exc
    if proc.returncode or not proc.stdout.strip():
        raise DevEnvError(f"源码短检失败，请检查当前检出、Qt 共享库及插件。\n{proc.stderr.strip()}")
    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except ValueError as exc:
        raise DevEnvError("离屏窗口未返回可识别的启动结果。") from exc
    if info["pyside6"] != installed["pyside6"] or info["qt"] != installed["pyside6"]:
        raise DevEnvError("Qt 实际加载版本与 PySide6 锁定版本不同。")
    lockfile = LOCKFILE_BY_PROFILE["source"]
    return {
        "ok": True, "commit": commit, "profile": "source", "lockfile": lockfile,
        "pins": len(parse_lockfile(repo_root / lockfile)), **info,
    }


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except OSError:
                pass

    parser = argparse.ArgumentParser(
        description="SW008-Cockpit Linux 云端一键环境准备与只读自检入口（零第三方依赖）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="幂等创建隔离虚拟环境、按锁安装依赖并执行只读开工自检")
    p_setup.add_argument("--profile", choices=PROFILES, default="gui", help="cli（轻量）或 gui（含锁定 PySide6）")
    p_setup.add_argument("--venv", type=Path, default=Path(".venv-linux"), help="隔离虚拟环境目录")
    p_setup.add_argument("--base-ref", default="", help="可选基准提交，用于追加 diff 变更文件到检查列表")
    p_setup.add_argument("--skip-check", action="store_true", help="仅安装依赖，暂不运行自检")
    p_setup.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    p_setup.add_argument("--json", dest="as_json", action="store_true", help="输出 JSON 摘要")

    p_check = sub.add_parser("check", help="执行只读依赖一致性、卫生、Qt 加载（gui 档）、ruff/mypy 与快测自检")
    p_check.add_argument("--profile", choices=PROFILES, default="gui", help="cli（轻量）或 gui（含锁定 PySide6）")
    p_check.add_argument("--venv", type=Path, default=None, help="指定已创建的虚拟环境目录（默认用当前 Python）")
    p_check.add_argument("--base-ref", default="", help="可选基准提交，用于追加 diff 变更文件到检查列表")
    p_check.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    p_check.add_argument("--json", dest="as_json", action="store_true", help="输出 JSON 摘要")

    p_source = sub.add_parser("source", help="核对锁定环境并离屏启动本检出的驾驶舱，独立于完整 check")
    p_source.add_argument("--setup", action="store_true", help="仅在目录不存在时建环境，已有目录只检查")
    p_source.add_argument("--venv", type=Path, default=Path(".venv"))
    p_source.set_defaults(root=Path(__file__).resolve().parents[1], as_json=True)

    args = parser.parse_args(list(argv) if argv is not None else None)
    repo_root = args.root.resolve()
    try:
        if args.command == "source":
            result = check_source(repo_root, repo_root / args.venv, setup=args.setup)
        elif args.command == "setup":
            venv_dir = args.venv if args.venv.is_absolute() else (repo_root / args.venv)
            result = setup_environment(
                repo_root,
                profile=args.profile,
                venv_dir=venv_dir,
                base_ref=args.base_ref,
                skip_check=args.skip_check,
            )
        else:
            py_exe = (
                venv_python_path(args.venv if args.venv.is_absolute() else (repo_root / args.venv))
                if args.venv is not None
                else Path(sys.executable)
            )
            result = run_checks(
                repo_root,
                profile=args.profile,
                python_exe=py_exe,
                base_ref=args.base_ref,
            )
    except DevEnvError as error:
        if args.as_json:
            print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False, indent=2))
        else:
            print(f"[ERROR] {error}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
