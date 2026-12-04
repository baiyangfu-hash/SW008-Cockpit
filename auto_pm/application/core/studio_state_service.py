"""Operate a registered engineering studio without using the business ledger as an authority."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from auto_pm.application.core.approval_proof_service import ApprovalProofService
from auto_pm.application.core.lease_handover_service import agent_markers
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.infrastructure.control_root_guard import (
    clean_git_environment,
    require_governed_worktree,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.git_timeout import run_git_bounded_strict_text
from auto_pm.infrastructure.personal_workspace import (
    personal_state_root,
    private_checkout_root,
    runtime_data_root,
)
from auto_pm.infrastructure.studio_journal import (
    StudioStateError,
    append,
    current_backup,
    initial,
    journal,
    records,
    set_current_backup,
)

_guard = threading.local()


def studio_registered(workspace_root: str | Path) -> bool:
    """Legacy services may still operate in unregistered folders, which never acquire a studio."""
    root = Path(workspace_root).resolve()
    try:
        return (
            personal_state_root(root) is not None
            or os.path.lexists(root / REGISTRY)
            or any(
                os.path.lexists(root / ".auto-pm" / name)
                for name in ("studio-state-established", "studio-state.sqlite")
            )
        )
    except (OSError, RuntimeError, ValueError) as error:
        raise StudioStateError(str(error)) from error


def _slot(root: str | Path) -> Path:
    try:
        return runtime_data_root(root)
    except (OSError, RuntimeError, ValueError) as error:
        raise StudioStateError(str(error)) from error


def _authority_root(workspace_root: str | Path) -> Path | None:
    root = Path(workspace_root).resolve()
    try:
        source = private_checkout_root(root) or root
        # Git can run commands in a linked checkout outside the engineering workspace.
        # Verify its backlink and look up the owning primary checkout's policy there.
        for parent in (source, *source.parents):
            marker = parent / ".git"
            if marker.is_file():
                common = run_git_bounded_strict_text(
                    [
                        "git",
                        "-C",
                        str(parent),
                        "rev-parse",
                        "--path-format=absolute",
                        "--git-common-dir",
                    ],
                    default_timeout=10,
                    error_cls=StudioStateError,
                    where=parent,
                    env=clean_git_environment(),
                    capture_output=True,
                )
                if common.returncode or common.stderr.strip() or not common.stdout.strip():
                    raise StudioStateError("不能验证关联工位的原工程")
                original = Path(common.stdout.strip()).parent
                require_governed_worktree(original, parent, allow_external_linked=True)
                source = original
                break
            if os.path.lexists(marker):
                break
        candidates = [parent for parent in (source, *source.parents) if studio_registered(parent)]
        if len(candidates) > 1:
            raise StudioStateError("目录同时属于多个已登记工作室，请从原控制根核对归属。")
        return next(iter(candidates), None)
    except (ValueError, RuntimeError, OSError) as error:
        raise StudioStateError(str(error)) from error


def _state(conn, slot: Path) -> dict:
    entries = records(conn, last=True)
    state = entries[0]["state"] if entries else initial()
    if state["window_managed"]:
        from auto_pm.infrastructure.studio_window import window_session_alive

        try:
            state["windows"] = [
                token for token in state["windows"] if window_session_alive(slot, token)
            ]
        except (OSError, RuntimeError, ValueError) as error:
            raise StudioStateError(f"无法核验工作室窗口：{error}") from error
        if not state["windows"] and state["mode"] == "ACTIVE":
            state["mode"] = "PAUSED"
    return state


def _operating_status(workspace_root: str | Path) -> dict:
    slot = _slot(_authority_root(workspace_root) or workspace_root)
    with journal(slot, create=False) as conn:
        state = _state(conn, slot)
        return {
            "mode": state["mode"],
            "windows": len(state["windows"]),
            "window_managed": state["window_managed"],
            "maintenance": state["maintenance"],
        }


def studio_mode(workspace_root: str | Path) -> str:
    return _operating_status(workspace_root)["mode"]


def studio_status(workspace_root: str | Path) -> dict:
    status = _operating_status(workspace_root)
    root = _authority_root(workspace_root)
    if root is None:
        status["owner"] = {"ready": False, "reason": "尚未登记工作室。"}
    else:
        try:
            key = ApprovalProofService(root).committed_studio_owner()
            status["owner"] = {"ready": True, "name": key.approver, "key_id": key.key_id}
        except (OSError, RuntimeError, ValueError) as error:
            status["owner"] = {"ready": False, "reason": str(error)}
    return status


def studio_history(workspace_root: str | Path) -> list[dict]:
    with journal(_slot(workspace_root), create=False) as conn:
        return records(conn)


def _record(conn, action: str, state: dict, **details) -> None:
    append(conn, {"action": action, "at": datetime.now(UTC).isoformat(), "state": state, **details})


@contextmanager
def _operation(root, operation: str, allowed: tuple[str, ...]):
    authority = _authority_root(root)
    if authority is None:
        yield
        return
    slot = _slot(authority)
    if not hasattr(_guard, "modes"):
        _guard.modes = {}

    # Nested business calls preserve the physical outer lock and still apply the narrower rule.
    def check(mode):
        if mode not in allowed:
            raise StudioStateError(
                f"工作室当前为 {mode}，不能执行 {operation}；在办任务保留原断点。"
            )

    if slot in _guard.modes:
        check(_guard.modes[slot])
        yield
        return
    with journal(slot) as conn:
        mode = _state(conn, slot)["mode"]
        check(mode)
        _guard.modes[slot] = mode
        try:
            yield
        finally:
            del _guard.modes[slot]


def business_operation(workspace_root: str | Path, operation: str):
    return _operation(workspace_root, operation, ("ACTIVE",))


def draft_operation(workspace_root: str | Path, operation: str):
    return _operation(workspace_root, operation, ("ACTIVE", "PAUSED"))


@contextmanager
def local_registration_change(workspace_root: Path):
    """Serialize personal roster edits; changing local membership never resumes business."""
    slot = _slot(workspace_root)
    with journal(slot, write=True) as conn:
        if _state(conn, slot)["mode"] == "MAINTENANCE":
            raise StudioStateError("本人维修期间不能变更本地工程登记。")
        yield


def attach_window(workspace_root: str | Path, token: str) -> str:
    from auto_pm.infrastructure.studio_window import window_session_alive

    if _authority_root(workspace_root) != Path(workspace_root).resolve():
        raise StudioStateError("只能在已登记工作室的原控制根管理窗口")
    try:
        if not WorkspaceContextService(str(workspace_root)).registered_project_ids():
            raise StudioStateError("工作室尚未登记工程")
    except (OSError, RuntimeError, ValueError) as error:
        raise StudioStateError(str(error)) from error
    slot = _slot(workspace_root)
    with journal(slot, write=True) as conn:
        if not window_session_alive(slot, token):
            raise StudioStateError("驾驶舱窗口的系统锁无效。")
        state = _state(conn, slot)
        if token not in state["windows"]:
            state["window_managed"] = True
            state["windows"].append(token)
            _record(conn, "window-open", state)
        return state["mode"]


def pause_on_close(workspace_root: str | Path, token: str) -> str:
    slot = _slot(workspace_root)
    with journal(slot, write=True, create=False) as conn:
        state = _state(conn, slot)
        if token in state["windows"]:
            state["windows"].remove(token)
            if not state["windows"] and state["mode"] == "ACTIVE":
                state["mode"] = "PAUSED"
            _record(conn, "window-close", state)
        return state["mode"]


def require_owner_session() -> None:
    if agent_markers(os.environ) or any(
        os.environ.get(key) for key in ("GEMINI_CLI", "GEMINI_CLI_SESSION_ID")
    ):
        raise StudioStateError("这是 Agent 会话，工作室状态须由本人在自己的终端或驾驶舱变更。")


def _digest(path: Path) -> str:
    require_safe_workspace_path(Path(path.anchor), path, label="维修目标")
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return "missing"
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
        raise StudioStateError(f"维修目标不是唯一链接的普通文件：{path.name}")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _hook_snapshot(root: Path, project: Path) -> dict:
    from auto_pm.application.core.project_service import ProjectService
    from auto_pm.infrastructure.control_root_guard import clean_git_environment
    from auto_pm.infrastructure.git_hook_install import project_hooks_directory
    from auto_pm.infrastructure.git_timeout import run_git_bounded_text

    if not os.path.lexists(project / ".git"):
        return {"policy": "no-project-git"}
    custom = run_git_bounded_text(
        ["git", "-C", str(project), "config", "--get", "core.hooksPath"],
        default_timeout=15,
        error_cls=StudioStateError,
        where=project,
        env=clean_git_environment(),
        capture_output=True,
    )
    if custom.returncode == 0:
        return {
            "policy": "external",
            "configuration": hashlib.sha256(custom.stdout.encode()).hexdigest(),
        }
    if custom.returncode != 1 or custom.stderr:
        raise StudioStateError("无法核对工程 Git 钩子配置")
    hooks = project_hooks_directory(project)
    return {
        "policy": "local",
        "pre-commit": _digest(hooks / "pre-commit"),
        "commit-msg": _digest(hooks / "commit-msg"),
        "professional": ProjectService(str(root)).is_git_hooks_installed(str(project)),
    }


def _maintenance_snapshot(root: Path, project: Path) -> dict:
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    store = ContinuityStore(root)
    ledger = {
        suffix or "database": _digest(Path(str(store.db_path) + suffix))
        for suffix in ("", "-wal", "-journal")
    }
    return {"ledger": ledger, "hooks": _hook_snapshot(root, project)}


def _check_exit(root: Path, repair: dict, after: dict) -> dict:
    from auto_pm.infrastructure.continuity_backup import ContinuityBackupService

    before = repair["before"]
    prior_hooks, hooks = before["hooks"], after["hooks"]
    if repair["target"] == "hooks" and before["ledger"] != after["ledger"]:
        raise StudioStateError("限定维修钩子期间账本发生改动，需核对原状态。")
    if prior_hooks != hooks:
        if (
            repair["target"] != "hooks"
            or not hooks.get("professional")
            or prior_hooks.get("policy") != "local"
            or hooks.get("policy") != "local"
            or (not prior_hooks.get("professional") and prior_hooks.get("pre-commit") != "missing")
            or prior_hooks.get("commit-msg") != hooks.get("commit-msg")
        ):
            raise StudioStateError("第三方钩子或限定范围以外的钩子发生变更；请先恢复原配置。")
    service = ContinuityBackupService(root)
    try:
        if not service.ledger_exists():
            if before["ledger"]["database"] != "missing":
                raise StudioStateError("原业务账本已丢失。")
            return {"ledger": "unused", "hooks": hooks["policy"]}
        report = service.verify_live()
        if not report.ok:
            raise StudioStateError("业务账本健康复核失败：" + "；".join(report.findings))
        if repair["target"] == "ledger" and before["ledger"] != after["ledger"]:
            backup = repair.get("backup")
            if not backup or (backup["sha256"], backup["events"], backup["head"]) != (
                after["ledger"]["database"],
                report.events,
                report.head_event_hash,
            ):
                raise StudioStateError(
                    "恢复文件无法与本工作室故障前的最新备份核对；旧备份后的新增工作不得丢弃。"
                )
            if any(
                after["ledger"][suffix] not in ("missing", hashlib.sha256(b"").hexdigest())
                for suffix in ("-wal", "-journal")
            ):
                raise StudioStateError("恢复备份旁有未合并的账本更改，请先核对。")
        return {
            "ledger": "verified",
            "events": report.events,
            "head": report.head_event_hash,
            "hooks": hooks["policy"],
        }
    finally:
        service.close_read_snapshot()


def transition(
    workspace_root: str | Path,
    *,
    project_id: str,
    action: str,
    pin: str,
    reason: str = "",
    condition: str = "",
    target: str = "",
) -> dict:
    require_owner_session()
    root = Path(workspace_root).resolve()
    if action not in {"pause", "resume", "enter-maintenance", "end-maintenance", "repair-hook"}:
        raise StudioStateError("不支持此工作室操作。")
    if action == "enter-maintenance" and (
        not reason.strip() or not condition.strip() or target not in ("hooks", "ledger")
    ):
        raise StudioStateError("本人维修须声明原因、结束条件及目标（hooks 或 ledger）。")
    try:
        if _authority_root(root) != root:
            raise StudioStateError("工作室状态须在已登记工作室原控制根变更。")
        registry = root / REGISTRY
        if os.path.lexists(registry):
            registry = require_safe_workspace_path(root, registry, label="已登记工程清单")
            result = run_git_bounded_strict_text(
                ["git", "-C", str(root), "show", "HEAD:" + REGISTRY.as_posix()],
                default_timeout=15,
                error_cls=StudioStateError,
                where=root,
                env=clean_git_environment(),
                capture_output=True,
            )
            if (
                result.returncode
                or result.stderr
                or json.loads(result.stdout) != json.loads(registry.read_text(encoding="utf-8-sig"))
            ):
                raise StudioStateError("本人操作要求已登记工程的清单与治理仓库 HEAD 一致。")
        project = WorkspaceContextService(str(root)).registered_project_path(project_id)
        proof_service = ApprovalProofService(root)
        owner = proof_service.committed_studio_owner()
        slot = _slot(root)
        failure = ""
        with journal(slot, write=True) as conn:
            state = _state(conn, slot)
            request = json.dumps(
                [
                    str(root),
                    str(project),
                    project_id,
                    action,
                    reason,
                    condition,
                    target,
                    state["maintenance"],
                ],
                ensure_ascii=False,
                sort_keys=True,
            )
            proof = proof_service.attest(pin, purpose="studio-" + action, subject=request)
            # attest re-reads HEAD; rotation while the PIN was entered cannot select a different owner.
            if proof.key_id != owner.key_id or proof_service.committed_studio_owner() != owner:
                raise StudioStateError("工作室负责人登记已改变。")
            audit = {
                "owner": proof.approver,
                "key_id": proof.key_id,
                "evidence": proof.evidence_ref,
                "project": project_id,
                "project_path": str(project),
                "reason": reason,
            }
            repair = state["maintenance"]
            if action in ("pause", "resume"):
                if repair:
                    raise StudioStateError("请先按原范围结束本人维修。")
                if action == "resume" and state["window_managed"] and not state["windows"]:
                    raise StudioStateError("请先重新打开已登记工作室，再显式恢复营业。")
                state["mode"] = "PAUSED" if action == "pause" else "ACTIVE"
            elif action == "enter-maintenance":
                if repair:
                    raise StudioStateError("已有本人维修进行中，请先核对并结束原维修。")
                fresh = current_backup(slot) if target == "ledger" else ""
                state["maintenance"] = {
                    "project": project_id,
                    "project_path": str(project),
                    "target": target,
                    "owner_key": proof.key_id,
                    "reason": reason.strip(),
                    "condition": condition.strip(),
                    "before": _maintenance_snapshot(root, project),
                    "backup": next(
                        (
                            e["backup"]
                            for e in reversed(records(conn))
                            if e["action"] == "ledger-backup" and e["backup"]["sha256"] == fresh
                        ),
                        None,
                    )
                    if target == "ledger"
                    else None,
                }
                state["mode"] = "MAINTENANCE"
            else:
                if not repair or (
                    repair["project"],
                    repair["project_path"],
                    repair["owner_key"],
                ) != (project_id, str(project), proof.key_id):
                    raise StudioStateError("维修必须对应发起时的本人、工程编号和目录。")
                if action == "repair-hook":
                    if repair["target"] != "hooks":
                        raise StudioStateError("钩子超出本次维修范围。")
                    from auto_pm.application.core.project_service import ProjectService

                    before = _hook_snapshot(root, project)
                    if before["policy"] != "local" or (
                        before["pre-commit"] != "missing" and not before["professional"]
                    ):
                        raise StudioStateError(
                            "仅可修复本产品的项目提交钩子，保留团队和第三方配置。"
                        )
                    result = ProjectService(str(root)).install_git_hooks(str(project))
                    if not result["success"]:
                        raise StudioStateError(result["message"])
                    audit.update(before=before, after=_hook_snapshot(root, project))
                else:
                    try:
                        audit["after"] = _maintenance_snapshot(root, project)
                        audit["health"] = _check_exit(root, repair, audit["after"])
                    except (OSError, ValueError, RuntimeError) as error:
                        failure = f"退出维修复核失败：{error}"
                        audit["health"] = {"refused": failure}
                    if not failure:
                        state.update(mode="PAUSED", maintenance=None)
            _record(conn, action if not failure else action + "-refused", state, **audit)
        if failure:
            raise StudioStateError(failure)
        return {
            "mode": state["mode"],
            "project": project_id,
            "action": action,
            "owner": proof.approver,
        }
    except StudioStateError:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise StudioStateError(str(error)) from error


@contextmanager
def studio_backup(workspace_root):
    """Record a receipt only during the actual verified online copy from the original ledger."""
    authority = _authority_root(workspace_root)
    if authority is None:
        yield lambda report: None
        return
    if authority != Path(workspace_root).resolve():
        raise StudioStateError("仅可从工作室原控制根备份账本。")
    slot = _slot(authority)
    with journal(slot, write=True) as conn:
        state = _state(conn, slot)
        if state["mode"] == "MAINTENANCE":
            raise StudioStateError("维修期间不能登记新的备份来源。")

        def receipt(report):
            set_current_backup(slot, report.sha256)
            _record(
                conn,
                "ledger-backup",
                state,
                backup={
                    "file": report.path.name,
                    "sha256": report.sha256,
                    "events": report.events,
                    "head": report.head_event_hash,
                },
            )

        yield receipt
