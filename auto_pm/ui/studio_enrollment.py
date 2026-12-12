"""Read-only recovery guidance and explicit first enrollment in the bundled console."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from auto_pm.application.core.approval_proof_service import (
    REGISTRY_RELATIVE_PATH,
    ApprovalProofError,
    ApprovalProofService,
    parse_registry,
)
from auto_pm.application.core.studio_state_service import (
    _authority_root,
    _committed_roster,
    require_owner_session,
    studio_operating_status,
)
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.infrastructure.control_root_guard import (
    require_control_root,
    require_safe_workspace_path,
)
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


_INDEX_WARNING = "暂存登记与工作区不一致或无法核验，请先核对将提交的负责人和编号。"


def _initial_branch(service: ApprovalProofService) -> bool:
    """Only an absent local branch with no other refs can be a first commit."""
    symbolic = service._git("symbolic-ref", "-q", "HEAD")
    ref = symbolic.stdout.decode("utf-8").removesuffix("\n")
    if symbolic.returncode or symbolic.stderr or not ref.startswith("refs/heads/"):
        return False
    valid = service._git("check-ref-format", ref)
    if valid.returncode or valid.stderr:
        return False
    exists = service._git("show-ref", "--verify", "--quiet", ref)
    refs = service._git("for-each-ref", "--count=1")
    return (
        exists.returncode == 1
        and not exists.stderr
        and not refs.returncode
        and not refs.stderr
        and not refs.stdout
    )


def _index_agrees(service: ApprovalProofService, content: bytes | None, *, committed: bool) -> bool:
    """Read only the exact stage-zero blob. Missing is OK before the first add."""
    try:
        staged = service._git("ls-files", "--stage", "-z", "--", REGISTRY_RELATIVE_PATH)
        if staged.returncode or staged.stderr:
            return False
        if not staged.stdout:
            return not committed
        header, _, name = staged.stdout.partition(b"\t")
        if content is None or name != REGISTRY_RELATIVE_PATH.encode() + b"\0":
            return False
        mode, oid, stage = header.split()
        if stage != b"0" or mode not in (b"100644", b"100755"):
            return False
        blob = service._git("cat-file", "blob", oid.decode("ascii"))
        return (
            not blob.returncode
            and not blob.stderr
            and blob.stdout.replace(b"\r\n", b"\n") == content.replace(b"\r\n", b"\n")
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False


def _registry(root: Path) -> dict[str, Any]:
    service = ApprovalProofService(root)
    keys, problem, enclosing = service._read_policy()
    if enclosing:
        return _status("blocked", "上级工作空间管理批准登记，请回原控制根核对。")
    if keys:
        try:
            owner = service.committed_studio_owner()
        except ApprovalProofError:
            return _status(
                "ambiguous", "无法唯一核实负责人。请核对原登记中的 studio_owner_key_id。"
            )
        active = f"已生效负责人 {owner.approver} · key ID {owner.key_id}"
        try:
            path = require_safe_workspace_path(root, service.registry_path, label="批准登记")
            raw = path.read_bytes() if path.is_file() and path.stat().st_nlink == 1 else None
            if not _index_agrees(service, raw, committed=True):
                return _status(
                    "changed", active + "。仍按原登记核验，新口令尚未生效。" + _INDEX_WARNING
                )
            if raw is not None and parse_registry(raw.decode("utf-8")) == keys:
                head = service._git("show", f"HEAD:{REGISTRY_RELATIVE_PATH}")
                if (
                    not head.returncode
                    and not head.stderr
                    and json.loads(head.stdout) == json.loads(raw)
                ):
                    return _status("ready", active)
        except (OSError, RuntimeError, ValueError):
            pass
        return _status(
            "changed",
            active
            + "。工作区登记有变化或不可读，仍按原登记核验。新口令尚未生效，请核对负责人编号。",
        )

    path = require_safe_workspace_path(root, service.registry_path, label="批准登记")
    head = service._git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if head.returncode or head.stderr:
        if head.returncode != 1 or head.stderr or not _initial_branch(service):
            return _status("damaged", "无法核验原 Git 提交，请核对原登记，勿覆盖。")
    else:
        listed = service._git("ls-tree", "--name-only", "HEAD", "--", REGISTRY_RELATIVE_PATH)
        if listed.returncode or listed.stderr or listed.stdout.strip():
            return _status("damaged", "已提交登记损坏或不可读，请按原治理流程核对，勿覆盖登记。")
    history = service._git("rev-list", "-n", "1", "--all", "--reflog", "--", REGISTRY_RELATIVE_PATH)
    if history.returncode or history.stderr or history.stdout.strip():
        return _status("blocked", "原登记曾启用或历史无法核验，请按原治理流程核对，勿重新登记。")
    if os.path.lexists(path):
        if not path.is_file() or path.stat().st_nlink != 1:
            return _status("blocked", "登记路径异常，请核对原登记。")
        try:
            raw = path.read_bytes()
            if not _index_agrees(service, raw, committed=False):
                return _status("blocked", _INDEX_WARNING)
            content = raw.decode("utf-8")
            working = parse_registry(content)
            data = json.loads(content)
        except (ApprovalProofError, ValueError, OSError):
            return _status("damaged", "工作区登记损坏或不可读，请核对原登记，勿覆盖。")
        if (
            len(working) != 1
            or data.get("studio_owner_key_id", working[0].key_id) != working[0].key_id
        ):
            return _status("ambiguous", "登记尚未提交，须先核对负责人归属和 studio_owner_key_id。")
        return _status(
            "pending", f"待本人提交 · {working[0].approver} · key ID {working[0].key_id}"
        )
    if not _index_agrees(service, None, committed=False):
        return _status("blocked", _INDEX_WARNING)
    if problem:
        return _status("blocked", "无法核实原登记或暂存区，请按原治理流程核对。")
    return _status("first", "尚未登记本人口令。首次登记只写工作区文件，提交后才生效。")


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
