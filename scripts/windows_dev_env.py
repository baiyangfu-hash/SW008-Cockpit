#!/usr/bin/env python3
"""Isolated Windows development setup and read-only capability checks."""

from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from linux_dev_env import DevEnvError, parse_lockfile, venv_python_path
from windows_dev_mingit import MinGitPin, prepare_mingit
from windows_dev_mingit import file_sha256 as _digest

ROOT = Path(__file__).resolve().parents[1]
LOCKFILE = Path("requirements/windows-py312.txt")
VENV_NAME = ".venv-windows"
MARKER = ".sw008-windows-dev"
SETUP = r"py -3.12 -B scripts\windows_dev_env.py setup"
PYPI = "https://pypi.org/simple"
# These tools are needed by the repository's normal pytest and type-check commands.
DEV_TOOLS = ("pip", "pytest-cov", "pytest-env", "pytest-xdist", "types-PyYAML")

VENV_PROBE = """
import importlib.metadata as md, json, sqlite3, sys, sysconfig
from pathlib import Path
print(json.dumps({
    'prefix': str(Path(sys.prefix).resolve()),
    'base': str(Path(sys.base_prefix).resolve()),
    'python': sys.version.split()[0],
    'platform': sysconfig.get_platform(),
    'implementation': sys.implementation.name,
    'sqlite': sqlite3.sqlite_version,
    'packages': {d.metadata['Name']: d.version for d in md.distributions() if d.metadata.get('Name')},
}))
"""

QT_PROBE = """
import json, PySide6
from PySide6.QtCore import QUrl, qVersion
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
app = QGuiApplication([])
engine = QQmlEngine()
component = QQmlComponent(engine)
component.setData(b'import QtQuick; import QtQuick.Controls; Button {}', QUrl())
if not component.isReady():
    raise RuntimeError('; '.join(error.toString() for error in component.errors()))
control = component.create()
if control is None:
    raise RuntimeError('Qt Quick Controls did not create a control')
print(json.dumps({'pyside6': PySide6.__version__, 'qt': qVersion()}))
"""

CLI_PROBE = """
import runpy, sys
sys.path.insert(0, sys.argv[1])
sys.argv = ['auto_pm', '--version']
runpy.run_module('auto_pm', run_name='__main__')
"""

GIT_PROCESS_PROBE = """
import hashlib, shutil, subprocess, sys
from pathlib import Path

def verify_git_process(selected):
    on_path = shutil.which('git')
    if not on_path or Path(on_path).resolve() != Path(selected['path']).resolve():
        raise SystemExit('pytest did not resolve the verified Git launcher: ' + str(on_path))
    observed = subprocess.check_output(['git', '--exec-path'], text=True).strip()
    if Path(observed).resolve() != Path(selected['exec_path']).resolve():
        raise SystemExit('pytest Git resolved a different runtime: ' + observed)
    version = subprocess.check_output(['git', '--version'], text=True).strip()
    if 'version' in selected and version != selected['version']:
        raise SystemExit('pytest Git version changed: ' + version)
    core = selected['core_path']
    fingerprint = {'version': version}
    for key, path in (('launcher_sha256', on_path), ('core_sha256', core)):
        with open(path, 'rb') as executable:
            fingerprint[key] = hashlib.file_digest(executable, 'sha256').hexdigest()
        if fingerprint[key] != selected[key]:
            raise SystemExit('pytest Git executable SHA-256 changed: ' + path)
    print('pytest Git:', on_path, fingerprint['launcher_sha256'], '|',
          core, fingerprint['core_sha256'], '|', observed, flush=True)
    return fingerprint
"""

VERIFY_PROBE = GIT_PROCESS_PROBE + """
launcher, exec_path, core, launcher_sha256, core_sha256, source, *tests = sys.argv[1:]
verify_git_process(dict(path=launcher, exec_path=exec_path, core_path=core,
                        launcher_sha256=launcher_sha256, core_sha256=core_sha256))
sys.path.insert(0, source)
import pytest
sys.exit(pytest.main(tests))
"""


def git_process_environment(env: dict[str, str], git_dir: Path) -> dict[str, str]:
    redirected = {
        "PATH", "GIT_EXEC_PATH", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR",
        "GIT_INDEX_FILE", "NODEFAULTCURRENTDIRECTORYINEXEPATH",
    }
    controlled = {
        key: value for key, value in env.items() if key.upper() not in redirected
    }
    inherited_path = next((value for key, value in env.items() if key.upper() == "PATH"), "")
    helper_dir = git_dir.parent / "usr" / "bin"
    git_paths = [str(git_dir)]
    if helper_dir.is_dir():
        git_paths.append(str(helper_dir))
    controlled["PATH"] = os.pathsep.join(filter(None, (*git_paths, inherited_path)))
    controlled["NoDefaultCurrentDirectoryInExePath"] = "1"
    return controlled


def _run(
    argv: list[str], root: Path, *, hint: str, timeout: int = 30,
    git_dir: Path | None = None, capture: bool = True,
) -> str:
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("AUTO_PM_", "PYTHON", "PYTEST_", "PIP_", "GIT_", "QT_", "QML_"))
    }
    env.update(
        GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        PIP_CONFIG_FILE=os.devnull, QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software", QML_DISABLE_DISK_CACHE="1",
    )
    if git_dir is not None:
        env = git_process_environment(env, git_dir)
    try:
        result = subprocess.run(
            argv, cwd=root, env=env, timeout=timeout, capture_output=capture,
            text=True, encoding="utf-8", errors="replace", check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DevEnvError(f"{Path(argv[0]).name} 无法运行：{error}\n补救：{hint}") from error
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        raise DevEnvError(f"{Path(argv[0]).name} 退出 {result.returncode}：{detail}\n补救：{hint}")
    return (result.stdout or "").strip()


def _host() -> None:
    if (sys.platform != "win32" or sys.implementation.name != "cpython"
            or sys.version_info[:2] != (3, 12) or sysconfig.get_platform() != "win-amd64"):
        raise DevEnvError(
            "Windows 入口需要 Windows x64 CPython 3.12。"
            "补救：Windows 从 python.org 安装官方 x64 3.12 后用 py -3.12 运行。"
            "Linux 云端使用 scripts/linux_dev_env.py。"
        )


def _git(root: Path, launcher: Path, pin: MinGitPin | None) -> dict[str, str]:
    hint = "执行 setup 准备固定版 MinGit，或为 --git-exe 明确提供 Git for Windows 的绝对路径。"
    if not launcher.is_absolute() or launcher.name.casefold() != "git.exe" or not launcher.is_file():
        raise DevEnvError(f"未找到所选的 git.exe。{hint}")
    git = str(launcher.resolve())
    version = _run([git, "--version"], root, hint=hint, git_dir=launcher.parent)
    if not re.fullmatch(r"git version \d+\.\d+\.\d+\.windows\.\d+", version):
        raise DevEnvError(f"所选程序不是可识别的 Git for Windows：{version}\n{hint}")
    if pin is not None and version != f"git version {pin.version}":
        raise DevEnvError(f"MinGit 实际版本与固定版本 {pin.version} 不符：{version}")
    repo_hint = "请在 SW008-Cockpit 的完整 Git 检出目录中运行。"
    top = _run([git, "rev-parse", "--show-toplevel"], root, hint=repo_hint, git_dir=launcher.parent)
    if not top or Path(top).resolve() != root:
        raise DevEnvError(repo_hint)
    _run([git, "worktree", "list", "--porcelain"], root, hint=hint, git_dir=launcher.parent)
    exec_dir = Path(_run([git, "--exec-path"], root, hint=hint, git_dir=launcher.parent)).resolve()
    core = exec_dir.parent.parent / "bin" / "git.exe"
    if not core.is_file():
        raise DevEnvError(f"无法确认 Git for Windows 的实际内核程序。补救：{hint}")
    if pin is not None:
        distribution = launcher.parent.parent.resolve()
        if not exec_dir.is_relative_to(distribution) or not core.resolve().is_relative_to(distribution):
            raise DevEnvError("固定 MinGit 解析到了隔离目录之外的 Git 内核。")
    report = {
        "path": git, "exec_path": str(exec_dir), "core_path": str(core),
        "version": version, "launcher_sha256": _digest(Path(git)), "core_sha256": _digest(core),
    }
    if pin is not None:
        report["archive_sha256"] = pin.sha256
    return report


def _git_hook_smoke(root: Path, git: dict[str, str]) -> None:
    launcher, exec_path = git["path"], Path(git["exec_path"])
    hint = "此 Git 未通过隔离的工作树及提交钩子探针。请保留原环境，核对 Git 的 /bin/sh 和核心工具。"
    with TemporaryDirectory(prefix="sw008 git smoke ") as temporary:
        primary = Path(temporary) / "primary checkout"
        linked = Path(temporary) / "linked checkout"
        git_dir = Path(launcher).parent
        _run([launcher, "init", "-q", "-b", "main", "--template=", str(primary)],
             root, hint=hint, git_dir=git_dir)
        identity = ["-c", "user.name=SW008 smoke", "-c", "user.email=fixture@example.invalid", "-c",
                    "commit.gpgsign=false"]
        commit = [*identity, "commit", "--allow-empty", "-qm", "Synthetic hook smoke"]
        _run([launcher, "-C", str(primary), *commit], root, hint=hint, git_dir=git_dir)
        _run([launcher, "-C", str(primary), "worktree", "add", "-qb", "linked", str(linked)],
             root, hint=hint, git_dir=git_dir)
        hooks = primary / ".git" / "hooks"
        hooks.mkdir()
        prefix = '#!/bin/sh\nset -eu\n'
        scripts = {
            "pre-commit": 'git rev-parse --path-format=absolute --git-common-dir >/dev/null\n'
                          'git --exec-path > observed-git.txt\n'
                          'printf "pre-commit\\n" > observed-hooks.txt\n',
            "commit-msg": 'test -d "$(dirname -- "$1")"\n'
                          'test "$(basename -- "$1")" = COMMIT_EDITMSG\n'
                          'printf "commit-msg\\n" >> observed-hooks.txt\n',
        }
        for name, content in scripts.items():
            hook = hooks / name
            hook.write_bytes((prefix + content).encode("ascii"))
            hook.chmod(0o755)
        _run([launcher, "-C", str(linked), *commit], root, hint=hint, git_dir=git_dir)
        recorded = linked / "observed-hooks.txt"
        used_git = linked / "observed-git.txt"
        if (not recorded.is_file() or recorded.read_text(encoding="utf-8").splitlines() != [
                "pre-commit", "commit-msg"
            ] or not used_git.is_file() or Path(used_git.read_text(encoding="utf-8").strip()).resolve() != exec_path):
            raise DevEnvError(hint)


def _windows_capabilities(root: Path) -> dict[str, str]:
    # Query the actual checkout's volume without creating a file or changing its ACL.
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    volume = ctypes.create_unicode_buffer(32768)
    kernel.GetVolumePathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    kernel.GetVolumeInformationW.argtypes = (
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD, wintypes.LPDWORD,
        wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD,
    )
    filesystem = ctypes.create_unicode_buffer(261)
    flags = wintypes.DWORD()
    if (not kernel.GetVolumePathNameW(str(root), volume, len(volume))
            or not kernel.GetVolumeInformationW(volume, None, 0, None, None, ctypes.byref(flags),
                                                filesystem, len(filesystem))):
        raise DevEnvError("无法查询当前检出目录的 Windows 卷能力。请使用可读取的本机检出目录。")
    required = 0x00000008 | 0x00000080  # Persistent ACLs and reparse points.
    if (flags.value & required) != required:
        raise DevEnvError("当前卷缺少持久 ACL 或重分析点能力。请将仓库检出到支持两者的 Windows 卷。")
    return {"filesystem": filesystem.value}


def _venv(root: Path, *, create: bool) -> Path:
    target = root / VENV_NAME
    marker = target / MARKER
    identity = str(root)
    if target.is_symlink() or target.is_junction():
        raise DevEnvError(f"{VENV_NAME} 是重定向目录。请使用真实检出目录里的专用虚拟环境。")
    if create and not target.exists():
        if importlib.util.find_spec("venv") is None or importlib.util.find_spec("ensurepip") is None:
            raise DevEnvError("Python 缺少 venv 或 ensurepip。请安装 python.org 的完整 Windows 安装程序。")
        target.mkdir()  # Refuse a directory that appeared concurrently.
        marker.write_text(identity, encoding="utf-8")
    if (marker.is_symlink() or not marker.is_file()
            or marker.read_text(encoding="utf-8") != identity):
        raise DevEnvError(
            f"{VENV_NAME} 尚未初始化，或已属于其他用途。"
            f"补救：在没有同名目录的检出中执行 {SETUP}，保留已有环境。"
        )

    python = venv_python_path(target)
    if create and not python.exists():
        _run([sys.executable, "-I", "-B", "-m", "venv", "--copies", str(target)], root,
             hint="确认选用了完整的 x64 CPython 3.12，且本检出目录可写。", timeout=180)
    if (not python.is_file() or python.is_symlink()
            or python.parent.is_symlink() or python.parent.is_junction()):
        raise DevEnvError(f"专用环境解释器不可用。补救：{SETUP}")
    return python


def _installed(python: Path, root: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        _run([str(python), "-I", "-B", "-X", "utf8", "-c", VENV_PROBE], root,
             hint=f"在新的检出目录重新执行 {SETUP}。")
    )
    actual_prefix = Path(data["prefix"])
    if (actual_prefix != python.parent.parent.resolve() or actual_prefix == Path(data["base"])
            or data["implementation"] != "cpython" or data["platform"] != "win-amd64"
            or not data["python"].startswith("3.12.")):
        raise DevEnvError(f"专用环境并非本检出的 x64 CPython 3.12 venv。请保留旧目录，在新检出中运行 {SETUP}。")
    cfg = (actual_prefix / "pyvenv.cfg").read_text(encoding="utf-8")
    if "include-system-site-packages = false" not in cfg.splitlines():
        raise DevEnvError("专用环境允许读取系统包。请保留旧目录，在新的检出中重新初始化。")
    return data


def _package_name(requirement: str) -> str:
    name = re.split(r"[\s<>=!~;\[]", requirement, maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", name).lower()


def _required_dependencies(root: Path) -> list[str]:
    import tomllib

    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return [*project["dependencies"], *DEV_TOOLS]


def _check_dependencies(installed: dict[str, str], pins: dict[str, str], required: list[str]) -> None:
    names = {_package_name(name): version for name, version in installed.items()}
    problems = [f"{name}: 缺失（需要 {pins[name]}）" for name in map(_package_name, required) if name not in names]
    problems.extend(
        f"{name}: 实装 {version}，锁定 {pins.get(name, '未列入锁文件')}"
        for name, version in sorted(names.items()) if version != pins.get(name)
    )
    if problems:
        raise DevEnvError("Windows 依赖与版本锁不一致：\n  " + "\n  ".join(problems) + f"\n补救：{SETUP}")


def _packaging(root: Path, base: Path) -> dict[str, str]:
    hint = r"按 docs\windows-dev.md 检查 PowerShell 7、Windows tar 和 .NET Framework x64 编译器。"
    missing = [part for part in (
        "python.exe", "pythonw.exe", "python312.dll", "python3.dll", "vcruntime140.dll",
        "vcruntime140_1.dll", "DLLs", "Lib", "LICENSE.txt",
    ) if not (base / part).exists()]
    if missing:
        raise DevEnvError(
            "打包所需 CPython 文件缺失：" + ", ".join(missing)
            + "。请安装完整的官方 Windows x64 CPython 3.12。"
        )
    csc = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    pwsh, tar = shutil.which("pwsh"), shutil.which("tar.exe")
    if not (pwsh and tar and csc.is_file()):
        raise DevEnvError(f"缺少 pwsh、tar.exe 或 csc.exe。补救：{hint}")
    ps = _run([pwsh, "-NoProfile", "-NonInteractive", "-Command", "$PSVersionTable.PSVersion.ToString()"],
              root, hint=hint)
    if not ps.partition(".")[0].isdigit() or int(ps.partition(".")[0]) < 7:
        raise DevEnvError(f"需要 PowerShell 7+，实际为 {ps}。补救：{hint}")
    tar_version = _run([tar, "--version"], root, hint=hint)
    if not tar_version.startswith("bsdtar "):
        raise DevEnvError(f"便携包脚本需要 Windows bsdtar 解压 ZIP。补救：{hint}")
    _run([str(csc), "/help"], root, hint=hint)
    return {
        "powershell": ps, "powershell_sha256": _digest(Path(pwsh)),
        "tar": tar_version, "tar_sha256": _digest(Path(tar)), "csc_sha256": _digest(csc),
    }


def _environment(
    root: Path, *, create: bool, packaging: bool,
    git_exe: Path | None = None, mingit_archive: Path | None = None,
) -> dict[str, Any]:
    _host()
    capabilities = _windows_capabilities(root)
    launcher, pin = (git_exe, None) if git_exe is not None else prepare_mingit(
        root, create=create, local_archive=mingit_archive,
    )
    git = _git(root, launcher, pin)
    if create:
        _git_hook_smoke(root, git)
    pins = parse_lockfile(root / LOCKFILE)
    required = _required_dependencies(root)
    unpinned = sorted({_package_name(req) for req in required} - pins.keys())
    if unpinned:
        raise DevEnvError("Windows 锁文件缺少所需项：" + ", ".join(unpinned))
    python = _venv(root, create=create)
    data = _installed(python, root)
    command = [str(python), "-I", "-B", "-X", "utf8"]
    pip = [
        *command, "-m", "pip", "--isolated", "--require-virtualenv", "--disable-pip-version-check", "--no-cache-dir",
    ]
    if create:
        _run([*pip, "install", "--index-url", PYPI, "--only-binary=:all:",
              "--constraint", str(root / LOCKFILE), *required], root, timeout=900,
             hint=f"核对 PyPI 连通性与锁定版本是否提供 Windows x64 wheel，再执行 {SETUP}。")
        data = _installed(python, root)
    _check_dependencies(data["packages"], pins, required)
    _run([*pip, "check"], root, hint=SETUP)
    product = _run([*command, "-c", CLI_PROBE, str(root)], root, hint=SETUP)
    qt = json.loads(_run(
        [*command, "-c", QT_PROBE], root,
        hint=f"先执行 {SETUP}，再核对 Windows x64 Microsoft Visual C++ Runtime 和 PySide6 wheel。",
    ))
    base = Path(data["base"])
    report: dict[str, Any] = {
        "revision": _run([git["path"], "rev-parse", "HEAD"], root, hint="核对当前 Git 检出。"),
        "checkout_clean": not _run([git["path"], "status", "--porcelain"], root, hint="核对当前 Git 检出。"),
        "python": {
            "version": data["python"], "platform": data["platform"], "sqlite": data["sqlite"],
            "runtime_sha256": _digest(base / "python312.dll"),
        },
        "git": git, "qt": qt, "product": product, "windows_capabilities": capabilities,
        "dependency_lock_sha256": _digest(root / LOCKFILE),
        "packages": data["packages"],
        "diagnostics": {"os": platform.platform(), "runner_image": os.environ.get("ImageVersion")},
    }
    if packaging:
        report["packaging"] = _packaging(root, base)
    return report


def _verify_reference(report: dict[str, Any], reference: dict[str, Any]) -> None:
    if not isinstance(reference, dict) or not isinstance(reference.get("git"), dict):
        raise DevEnvError("参考文件不是 Windows 开发环境自检 JSON。")
    if report.get("checkout_clean") is not True or reference.get("checkout_clean") is not True:
        raise DevEnvError("环境对照要求参考与当前检出都干净，且 JSON 回执保存在检出之外。")
    fields = ("revision", "python", "qt", "windows_capabilities", "dependency_lock_sha256", "packages", "packaging")
    drift = [key for key in fields if report.get(key) != reference.get(key)]
    git_fields = ("version", "launcher_sha256", "core_sha256", "archive_sha256")
    drift.extend(f"git.{key}" for key in git_fields if report["git"].get(key) != reference["git"].get(key))
    if drift:
        raise DevEnvError("实际环境与参考自检不一致：" + ", ".join(drift))


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        reconfigure = getattr(sys.stderr, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("setup", "check", "verify"))
    parser.add_argument("--packaging", action="store_true", help="额外检查现有 Windows 打包脚本用到的本机工具")
    parser.add_argument("--against", type=Path, help="用于对照实际能力的同提交 Windows 自检 JSON")
    parser.add_argument("--pytest", nargs="+", metavar="TEST", help="环境对照通过后才运行指定的 pytest 用例")
    git_source = parser.add_mutually_exclusive_group()
    git_source.add_argument("--git-exe", type=Path, help="明确使用已准备的完整 Git for Windows 绝对路径")
    git_source.add_argument("--mingit-archive", type=Path, help="setup 时使用官方已下载的 MinGit ZIP")
    args = parser.parse_args(argv)
    if args.mode == "verify" and not (args.against and args.pytest):
        parser.error("verify 需要 --against 和 --pytest")
    if (args.mode == "setup" and args.against) or (args.mode != "verify" and args.pytest):
        parser.error("--against 用于 check 或 verify；--pytest 仅用于 verify")
    if args.mode != "setup" and args.mingit_archive:
        parser.error("--mingit-archive 仅用于 setup")
    try:
        report = _environment(
            ROOT, create=args.mode == "setup", packaging=args.packaging,
            git_exe=args.git_exe, mingit_archive=args.mingit_archive,
        )
        if args.against:
            _verify_reference(report, json.loads(args.against.read_text(encoding="utf-8-sig")))
        if args.mode == "verify":
            python = venv_python_path(ROOT / VENV_NAME)
            git = report["git"]
            _run(
                [str(python), "-I", "-B", "-X", "utf8", "-c", VERIFY_PROBE,
                 git["path"], git["exec_path"], git["core_path"], git["launcher_sha256"], git["core_sha256"],
                 str(ROOT), *args.pytest],
                ROOT, hint="检查 pytest 原始失败记录。", timeout=720, capture=False,
                git_dir=Path(git["path"]).parent,
            )
    except (DevEnvError, OSError, ValueError, KeyError) as error:
        print(f"[失败] {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
