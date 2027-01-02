"""Read-only recovery guidance and explicit first enrollment in the bundled console."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from auto_pm.application.core.approval_proof_service import ApprovalProofService
from auto_pm.application.core.approval_registry_diagnostics import inspect_registration
from auto_pm.application.core.studio_state_service import (
    _authority_root,
    _committed_roster,
    require_owner_session,
    studio_operating_status,
)
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.infrastructure.control_root_guard import require_control_root
from auto_pm.ui.agent_handoff import installed_cli_argv

MANUAL = (
    "请本人在可信交互终端使用随包 CLI，将 --workspace 和 --control-root 都指定为上方原控制根，"
    "运行 pm approver-pin init --approver 本人姓名。仅在终端按提示隐藏输入两次。"
)


def _status(kind: str, message: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "message": message,
        "canEnroll": kind == "first",
        "ready": kind in ("ready", "changed"),
    }


def _registry(root: Path) -> dict[str, Any]:
    service = ApprovalProofService(root)
    result = inspect_registration(service, *service._read_policy())
    return {**_status(result.kind, result.message), "commitTarget": result.commit_target}


def enrollment_status(root: Path, project_id: str) -> dict[str, Any]:
    try:
        if not (root / ".git").exists():
            return _status("folder", "普通文件夹可保存私人草稿。请打开已登记的 Git 工作空间。")
        original = require_control_root(root)
        if _authority_root(original) != original:
            return _status("blocked", "请回已登记工作室的原控制根。")
        status = studio_operating_status(original)
        if status["maintenance"] or status["recovery_pending"]:
            return _status("repair", status["next_action"] or "请本人先完成原维修复核。")
        if status["mode"] != "PAUSED" or not status["windows"]:
            return _status("blocked", "请重新核对原工作室窗口及暂停状态。")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return _status("blocked", "原控制根或工作室状态无法核验，请返回原工作室。")
    try:
        roster = _committed_roster(original, require_clean=True)
        WorkspaceContextService(str(original)).registered_project_path(
            project_id, registry_text=roster
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return _status("blocked", "工程名册或所选工程的归属无法核验，请核对已提交名册和当前工程。")
    try:
        return _registry(original)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return _status("blocked", "批准登记无法核验。请核对原工作室，勿覆盖登记。")


def enrollment_argv(root: Path, name: str) -> list[str]:
    name = name.strip()
    if not name or not name.isprintable() or name.startswith("-") or len(name) > 80:
        raise ValueError("请核对本人姓名。")
    return [
        *installed_cli_argv(str(root), str(root)),
        "pm",
        "approver-pin",
        "init",
        "--approver",
        name,
    ]


def open_enrollment(root: Path, name: str) -> subprocess.Popen[bytes]:
    require_owner_session()
    args = enrollment_argv(root, name)
    interpreter = Path(args[0])
    bundle = interpreter.parent.parent
    console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    if (
        not console
        or not interpreter.is_absolute()
        or interpreter.name.lower() != "python.exe"
        or not interpreter.is_file()
        or args[5] != str(bundle / "trial_cli.py")
        or not (bundle / "git" / "cmd" / "git.exe").is_file()
    ):
        raise RuntimeError(MANUAL)
    return subprocess.Popen(args, cwd=bundle, shell=False, creationflags=console)
