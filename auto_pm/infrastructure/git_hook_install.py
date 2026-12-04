"""Install only cockpit-owned scripts into a project's active, repository-local Git hooks."""
from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from auto_pm.infrastructure.git_timeout import run_git_bounded_strict_text


class HookInstallError(ValueError):
    pass


def hook_launcher_argv() -> list[str]:
    """Use the cockpit installation that owns the hook, even in a business checkout."""
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    if sys.platform == "win32" and python.parent.name == "runtime":
        bundled = python.parent.parent / "trial_cli.py"
        if (python.parent / "python312._pth").is_file() and bundled.is_file():
            return [python.as_posix(), "-I", "-B", "-X", "utf8", bundled.as_posix()]
    package_root = Path(__file__).resolve().parents[2]
    source = package_root / "main.py"
    if source.is_file() and (package_root / "pyproject.toml").is_file():
        return [python.as_posix(), "-E", source.as_posix()]
    return [python.as_posix(), "-E", "-P", "-m", "auto_pm.ui.cli"]


def project_hooks_directory(project: Path) -> Path:
    root = project.resolve()
    metadata = root / ".git"
    if not metadata.is_dir() or metadata.resolve() != metadata:
        raise HookInstallError(f"请在含 .git 目录的主工作树安装钩子：{root}")
    result = run_git_bounded_strict_text(
        ["git", "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir", "--git-path", "hooks"],
        default_timeout=15, error_cls=HookInstallError, where=root, cwd=root, capture_output=True,
    )
    paths = result.stdout.splitlines()
    if result.returncode or len(paths) != 3 or Path(paths[0]).resolve() != root or Path(paths[1]).resolve() != metadata:
        raise HookInstallError(f"无法确认钩子所属的 Git 主工作树：{root}")
    expected = metadata / "hooks"
    if Path(paths[2]).resolve() != expected or expected.resolve() != expected:
        raise HookInstallError(f"此仓库使用自定义 core.hooksPath 或链接的钩子目录，请保留现有配置：{paths[2]}")
    return expected


def hook_contents(path: Path) -> bytes | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode) or path.is_symlink():
        raise HookInstallError(f"保留现有钩子（不是普通文件）：{path}")
    return path.read_bytes()


def install_owned_hooks(directory: Path, scripts: dict[str, bytes], *, previous: dict[str, str] | None = None) -> None:
    """Preflight both files before publishing. A retry can complete an interrupted installation."""
    previous = previous or {}
    pending = {}
    for name, script in scripts.items():
        target = directory / name
        original = hook_contents(target)
        if original == script and os.access(target, os.X_OK):
            continue
        if original is not None and original != script and hashlib.sha256(original).hexdigest() != previous.get(name):
            raise HookInstallError(f"保留现有的 {name} 钩子，内容由其他工具或用户管理：{target}")
        pending[name] = original
    if not pending:
        return
    directory.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=directory, prefix=".auto-pm-install-") as staging:
        for name in pending:
            staged = Path(staging) / name
            staged.write_bytes(scripts[name])
            staged.chmod(0o755)
        for name, original in pending.items():
            target = directory / name
            staged = Path(staging) / name
            if original is None:
                # Publish the complete executable without clobbering a concurrent installation.
                try:
                    if os.name == "nt":
                        # Windows rename is no-replace and also works on FAT/exFAT.
                        staged.rename(target)
                    else:
                        os.link(staged, target)
                except FileExistsError:
                    if hook_contents(target) != scripts[name]:
                        raise HookInstallError(f"钩子在安装期间发生变化，已保留：{target}") from None
            elif hook_contents(target) == original:
                os.replace(staged, target)
            else:
                raise HookInstallError(f"钩子在安装期间发生变化，已保留：{target}")
