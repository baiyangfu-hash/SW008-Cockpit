"""Read-only observations for a refused workspace hook repair."""
from __future__ import annotations

import hashlib
import os
import shlex
import stat
from pathlib import Path

from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.infrastructure.git_hook_install import (
    hook_launcher_argv,
    project_hooks_directory,
    workspace_hook_scripts,
)


def _file_identity(path: Path) -> str:
    if not path.is_absolute() or path.as_posix().startswith("//"):
        raise ValueError("A local absolute path is required")
    require_safe_workspace_path(path.anchor, path, label="门禁核验文件")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("A regular file is required")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _binding(project: Path, argv: list[str]) -> dict:
    hooks = project_hooks_directory(project)
    modes = {}
    for name, script in workspace_hook_scripts(shlex.join(argv)).items():
        path = hooks / name
        if _file_identity(path) != hashlib.sha256(script).hexdigest() or not os.access(path, os.X_OK):
            raise ValueError("Hook pair differs from the installed writer")
        modes[name] = path.stat().st_mode
    return {"project": str(project), "modes": modes, "config": _file_identity(project / ".git/config"), "argv": argv}


def capture_hook_launcher(project: Path) -> dict | None:
    """Bind only our own running installation, never a path taken from a team's script."""
    try:
        argv = hook_launcher_argv()
        receipt = _binding(project, argv)
        files = [argv[0]]
        if argv[-1].endswith(".py"):
            files.append(argv[-1])
        receipt["files"] = {name: _file_identity(Path(name)) for name in files}
        return receipt
    except (OSError, ValueError, RuntimeError):
        return None


def _missing_launcher(project: Path, repair: dict) -> str:
    if repair.get("project_path") != str(project) or repair.get("target") != "hooks":
        return ""
    receipt = repair.get("hook_launcher")
    if not isinstance(receipt, dict):
        return ""
    try:
        argv = receipt["argv"]
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            return ""
        binding = _binding(project, argv)
        if any(receipt.get(key) != value for key, value in binding.items()):
            return ""
        files = [argv[0]] + ([argv[-1]] if argv[-1].endswith(".py") else [])
        if set(files) != set(receipt["files"]):
            return ""
        missing = []
        for name in files:
            try:
                if _file_identity(Path(name)) != receipt["files"][name]:
                    return ""
            except FileNotFoundError:
                missing.append(name)
        return "、".join(missing)
    except (KeyError, TypeError, OSError, ValueError, RuntimeError):
        return ""


def hook_repair_refusal(project: Path, reason: str, repair: dict | None) -> str:
    missing = _missing_launcher(project, repair or {})
    observation = f"受信启动器缺失（{missing}）" if missing else "状态未知"
    return (
        f"未修复。工程：{project}\n涉及的 Git 钩子：pre-commit、commit-msg。\n"
        f"拒绝原因：{reason}\n提交门禁：{observation}。\n"
        "请工程负责人从原工作室接续本人维修，与团队核对钩子归属、启动器和原件，再验证提交检查。"
    )
