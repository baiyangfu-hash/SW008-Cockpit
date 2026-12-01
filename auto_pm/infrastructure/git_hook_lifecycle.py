"""Install and remove the two optional Git integrations without taking ownership of user scripts."""

from __future__ import annotations

import os
import stat
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    clean_git_environment,
    is_link_like,
    require_control_root,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.git_timeout import run_git_bounded_text

Scope = Literal["project", "workspace"]
_HOOK_NAMES = ("pre-commit", "commit-msg")
_TEMPLATES = {
    "project": {"pre-commit": "project-pre-commit.sh"},
    "workspace": {"pre-commit": "workspace-pre-commit.sh", "commit-msg": "workspace-commit-msg.sh"},
}


@lru_cache
def _script(scope: str, name: str) -> bytes:
    path = Path(__file__).with_name("hook_scripts") / _TEMPLATES[scope][name]
    # The historical installers wrote LF bytes, including on Windows.
    return path.read_text(encoding="utf-8").encode("utf-8")


def _owner(path: Path) -> str:
    if is_link_like(path):
        return "linked"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "absent"
    if not stat.S_ISREG(info.st_mode):
        return "foreign"
    for scope, templates in _TEMPLATES.items():
        if path.name in templates:
            expected = _script(scope, path.name)
            if info.st_size == len(expected):
                with path.open("rb") as stream:
                    if stream.read(len(expected) + 1) == expected:
                        return scope
    return "foreign"


def _custom_hooks_path(root: Path) -> str | None:
    result = run_git_bounded_text(
        ["git", "-C", str(root), "config", "--get", "core.hooksPath"],
        default_timeout=10,
        error_cls=ControlRootGuardError,
        where=root,
        capture_output=True,
        check=False,
        env=clean_git_environment(),
    )
    if result.returncode == 1 and not result.stderr:
        return None
    if result.returncode or result.stderr:
        raise ControlRootGuardError(f"无法确认 Git 钩子目录：{result.stderr.strip()}")
    return result.stdout.rstrip("\r\n")


def inspect_hooks(root: str | Path) -> dict[str, Any]:
    """Describe app-owned files under the primary repo and the effective hooks configuration."""
    root = Path(root).absolute()
    status: dict[str, Any] = {
        "success": True,
        "message": "",
        "git_repository": False,
        "custom_hooks_path": None,
        "hooks": {},
        "active_hooks": [],
        "uses_default_hooks": False,
    }
    try:
        if not root.is_dir():
            raise ValueError(f"目录不存在：{root}")
        if not os.path.lexists(root / ".git"):
            status["message"] = "此目录没有独立的 Git 仓库"
            return status
        status["git_repository"] = True
        if is_link_like(root) or is_link_like(root / ".git") or not (root / ".git").is_dir():
            raise ValueError("仅可管理主仓库实际 .git 目录中的钩子")
        root = require_control_root(root)
        folder = require_safe_workspace_path(root, root / ".git/hooks", label="Git 钩子目录")
        custom = _custom_hooks_path(root)
        status["custom_hooks_path"] = custom
        # A custom path can be shared by multiple repositories. Leave its scripts to its owner.
        uses_default = custom is None or Path(os.path.abspath(root / custom)) == folder
        status["uses_default_hooks"] = uses_default
        states = {name: _owner(folder / name) for name in _HOOK_NAMES}
        status["hooks"] = states
        active = [
            name
            for name, owner in states.items()
            if owner in _TEMPLATES
            and uses_default
            and (os.name == "nt" or os.access(folder / name, os.X_OK))
        ]
        status["active_hooks"] = active
        labels = {
            "absent": "未安装",
            "foreign": "用户脚本或已修改",
            "linked": "链接",
            "project": "项目检查",
            "workspace": "工作区门禁",
        }
        summary = "，".join(f"{name}（{labels[state]}）" for name, state in states.items())
        if uses_default:
            status["message"] = (
                f"{folder}：{summary}。已识别并生效的驾驶舱钩子：{'、'.join(active) or '无'}"
            )
        else:
            status["message"] = (
                f"Git 使用自定义 core.hooksPath={custom}。默认目录 {folder}：{summary}"
            )
    except (OSError, ValueError, ControlRootGuardError) as error:
        status.update(success=False, message=str(error))
    return status


def _publish_hook(path: Path, content: bytes) -> None:
    """Publish an executable, complete script only if the destination is still vacant."""
    staging = path.with_name(f".auto-pm-{uuid4().hex}.tmp")
    stream = staging.open("xb")
    try:
        with stream:
            stream.write(content)
        staging.chmod(0o755)
        os.link(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def install_hooks(root: str | Path, *, scope: Scope) -> dict[str, Any]:
    status = inspect_hooks(root)
    if not status["success"]:
        return status
    if not status["uses_default_hooks"]:
        return {
            **status,
            "success": False,
            "message": f"无法安装到默认钩子目录。{status['message']}",
        }
    wanted = _TEMPLATES[scope]
    for name in wanted:
        if status["hooks"][name] != "absent" and not (
            status["hooks"][name] == scope and name in status["active_hooks"]
        ):
            return {
                **status,
                "success": False,
                "message": f"已保留现有的 {name}。{status['message']}",
            }
    folder = Path(root).absolute() / ".git/hooks"
    created: list[Path] = []
    try:
        folder.mkdir(exist_ok=True)
        for name in wanted:
            if status["hooks"][name] == "absent":
                path = folder / name
                try:
                    _publish_hook(path, _script(scope, name))
                    created.append(path)
                except FileExistsError:
                    if _owner(path) != scope:
                        raise
    except (OSError, ControlRootGuardError) as error:
        for path in created:
            if _owner(path) == scope:
                path.unlink(missing_ok=True)
        return {**inspect_hooks(root), "success": False, "message": f"Git 钩子安装失败：{error}"}
    return inspect_hooks(root)


def disable_hooks(
    root: str | Path, *, scope: Literal["project", "workspace", "all"] = "all"
) -> dict[str, Any]:
    status = inspect_hooks(root)
    if not status["success"] or not status["git_repository"]:
        return status
    if not status["uses_default_hooks"]:
        return {
            **status,
            "success": False,
            "message": f"请在自定义钩子目录管理集成。{status['message']}",
        }
    try:
        folder = Path(root).absolute() / ".git/hooks"
        for name, owner in status["hooks"].items():
            if owner in _TEMPLATES and scope in ("all", owner):
                path = folder / name
                if _owner(path) == owner:
                    path.unlink(missing_ok=True)
    except (OSError, ControlRootGuardError) as error:
        return {**inspect_hooks(root), "success": False, "message": f"Git 钩子停用失败：{error}"}
    return inspect_hooks(root)
