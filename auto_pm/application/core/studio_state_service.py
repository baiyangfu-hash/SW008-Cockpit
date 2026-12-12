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
from auto_pm.application.core.hook_repair_guidance import capture_hook_launcher, hook_repair_refusal
from auto_pm.application.core.lease_handover_service import agent_markers
from auto_pm.application.core.personal_project import REGISTRY, personal_project_mapping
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


def studio_operating_status(workspace_root: str | Path) -> dict:
    slot = _slot(_authority_root(workspace_root) or workspace_root)
    with journal(slot, create=False) as conn:
        state = _state(conn, slot)
        repair = state["maintenance"]
        held = bool(repair and repair.get("awaiting_recovery"))
        return {
            "mode": "PAUSED" if held else state["mode"],
            "recovery_pending": held,
            "windows": len(state["windows"]),
            "window_managed": state["window_managed"],
            "maintenance": repair,
            "next_action": (
                f"已暂停并保留原维修现场。请本人核实原账本和钩子，"
                f"使用 studio end-maintenance --project {repair['project']} 复核原维修范围；"
                "需继续处理时，以原工程和目标重新进入维修。"
                if held else ""
            ),
        }


def studio_mode(workspace_root: str | Path) -> str:
    return studio_operating_status(workspace_root)["mode"]


def studio_status(workspace_root: str | Path) -> dict:
    status = studio_operating_status(workspace_root)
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
def _operation(root, operation: str, allowed: tuple[str, ...], *, hook_project: Path | None = None):
    authority = _authority_root(root)
    if authority is None:
        yield
        return
    slot = _slot(authority)
    if not hasattr(_guard, "states"):
        _guard.states = {}

    # Nested business calls preserve the physical outer lock and still apply the narrower rule.
    def check(state):
        mode = state["mode"]
        if mode not in allowed:
            reason = f"工作室当前为 {mode}，不能执行 {operation}；在办任务保留原断点。"
            if hook_project is not None:
                reason = hook_repair_refusal(hook_project, reason, state["maintenance"])
            raise StudioStateError(reason)

    if slot in _guard.states:
        check(_guard.states[slot])
        yield
        return
    with journal(slot) as conn:
        state = _state(conn, slot)
        check(state)
        _guard.states[slot] = state
        try:
            yield
        finally:
            del _guard.states[slot]


def business_operation(workspace_root: str | Path, operation: str):
    return _operation(workspace_root, operation, ("ACTIVE",))


def hook_configuration_operation(workspace_root: str | Path, project: str | Path):
    """Serialize ordinary hook writes with owner transitions, including abandoned maintenance."""
    root = Path(workspace_root).resolve()
    target = Path(project).resolve()
    authority = _authority_root(root)
    if target != root:
        target_authority = _authority_root(target)
        if authority and target_authority and authority != target_authority:
            raise StudioStateError("钩子目标属于另一工作室，请从原工程办理。")
        authority = target_authority or authority
    # Closing the desktop normally pauses it. Offline upgrades still need to relocate
    # hooks in that state. A pending repair retains MAINTENANCE in the journal.
    return _operation(authority or root, "普通钩子配置，请从原工作室接续本人维修", ("ACTIVE", "PAUSED"), hook_project=target)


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


def resume_personal_window(root: Path, project_id: str, token: str) -> bool:
    """Resume the open personal studio only. Other studios use the usual approval flow."""
    # Agent sessions retain the existing read-only guidance. The button is only
    # available in Git studios, never in the plain-folder draft view.
    if _agent_session() or not (root / ".git").exists() or personal_project_mapping(root) is None:
        return False
    slot = _slot(root)
    with journal(slot, write=True, create=False) as conn:
        state = _state(conn, slot)
        if not state["window_managed"] or token not in state["windows"]:
            raise StudioStateError("原工作室窗口已关闭，请重新打开。")
        if state["maintenance"] is not None or state["mode"] != "PAUSED":
            raise StudioStateError("工作室状态已变化，请刷新后重试。")
        if _authority_root(root) != root or _slot(root) != slot:
            raise StudioStateError("工作室已变化，请重新打开原工程。")
        WorkspaceContextService(str(root)).resolve(
            project_id=project_id, start_path=root, require_personal=True,
        )
        state["mode"] = "ACTIVE"
        _record(conn, "resume", state, project=project_id, reason="个人工作室窗口恢复营业")
    return True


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


def _agent_session() -> bool:
    return bool(agent_markers(os.environ)) or any(
        os.environ.get(key) for key in ("GEMINI_CLI", "GEMINI_CLI_SESSION_ID")
    )


def require_owner_session() -> None:
    if _agent_session():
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
        "professional": ProjectService(str(root)).is_git_hooks_installed(str(project), include_earlier_portable=True),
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
            or not (hooks.get("professional") or
                    (repair.get("disabled_hooks") == hooks and prior_hooks.get("professional") and hooks.get("pre-commit") == "missing"))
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


def _committed_roster(root: Path, *, require_clean: bool) -> str | None:
    """Use only the HEAD roster for a governed project. Private personal registrations are separate."""
    working = root / REGISTRY
    present = os.path.lexists(working)
    if not (root / ".git").exists() and not present:
        return None

    def git(*args):
        return run_git_bounded_strict_text(
            ["git", "-C", str(root), *args], default_timeout=15, error_cls=StudioStateError,
            where=root, env=clean_git_environment(), capture_output=True,
        )

    tracked = git("ls-tree", "HEAD", "--", REGISTRY.as_posix())
    if tracked.returncode or tracked.stderr:
        if not present:
            return None  # Personal registration still requires a committed owner for every transition.
        raise StudioStateError("无法核验已提交工程清单。")
    if not tracked.stdout.strip():
        if present:
            raise StudioStateError("工程清单尚未提交，不能用它授予本人维修权限。")
        return None
    result = git("show", "HEAD:" + REGISTRY.as_posix())
    if result.returncode or result.stderr:
        raise StudioStateError("无法读取已提交工程清单。")
    if require_clean:
        if not present or json.loads(require_safe_workspace_path(root, working, label="工程清单").read_text(encoding="utf-8-sig")) != json.loads(result.stdout):
            raise StudioStateError("恢复营业要求工程清单与治理仓库 HEAD 一致。")
        staged = git("diff", "--cached", "--quiet", "HEAD", "--", REGISTRY.as_posix())
        if staged.returncode or staged.stderr:
            raise StudioStateError("工程清单有暂存改动，恢复营业须先按原治理流程核实名册。")
    return result.stdout


def professional_hook_paused(root: Path, project: Path) -> bool:
    status = studio_operating_status(root)
    if status["mode"] == "MAINTENANCE" or status["recovery_pending"]:
        raise StudioStateError("本人维修或待复核期间暂停普通提交。请在原工程使用经本人验证的 studio 维修命令。")
    if status["mode"] != "PAUSED":
        return False
    context = WorkspaceContextService(str(root))
    roster = _committed_roster(root, require_clean=False)
    return any(context.registered_project_path(pid, registry_text=roster) == project.resolve()
               for pid in context.registered_project_ids(registry_text=roster))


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
    if action not in {"pause", "resume", "enter-maintenance", "end-maintenance", "abandon-maintenance", "repair-hook", "disable-hook"}:
        raise StudioStateError("不支持此工作室操作。")
    if action == "enter-maintenance" and (
        not reason.strip() or not condition.strip() or target not in ("hooks", "ledger")
    ):
        raise StudioStateError("本人维修须声明原因、结束条件及目标（hooks 或 ledger）。")
    try:
        roster = _committed_roster(root, require_clean=action == "resume")
        authority = _authority_root(root)
        if authority != root and not (authority is None and roster is not None and (root / ".git").is_dir()):
            raise StudioStateError("工作室状态须在已登记工作室原控制根变更。")
        context = WorkspaceContextService(str(root))
        project = context.registered_project_path(project_id, registry_text=roster)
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
            current_roster = _committed_roster(root, require_clean=action == "resume")
            if current_roster != roster or context.registered_project_path(project_id, registry_text=current_roster) != project:
                raise StudioStateError("登记范围在本人确认期间改变，请重新核实。")
            audit = {
                "owner": proof.approver,
                "key_id": proof.key_id,
                "evidence": proof.evidence_ref,
                "project": project_id,
                "project_path": str(project),
                "reason": reason,
            }
            repair = state["maintenance"]
            held = bool(repair and repair.get("awaiting_recovery"))
            if repair and action not in ("pause", "resume") and (
                repair["project"], repair["project_path"], repair["owner_key"]
            ) != (project_id, str(project), proof.key_id):
                raise StudioStateError("维修必须对应发起时的本人、工程编号和目录。")
            if action in ("pause", "resume"):
                if repair:
                    raise StudioStateError("原维修现场尚待复核，请先按原范围结束本人维修。")
                if action == "resume" and state["window_managed"] and not state["windows"]:
                    raise StudioStateError("请先重新打开已登记工作室，再显式恢复营业。")
                state["mode"] = "PAUSED" if action == "pause" else "ACTIVE"
            elif action == "enter-maintenance" and held:
                if target != repair["target"]:
                    raise StudioStateError("再次维修须接续原工程和目标，保留首次故障快照。")
                del repair["awaiting_recovery"]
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
                if target == "hooks":
                    receipt = capture_hook_launcher(project)
                    if receipt is not None:
                        state["maintenance"]["hook_launcher"] = receipt
                state["mode"] = "MAINTENANCE"
            else:
                if not repair:
                    raise StudioStateError("当前工程尚未进入本人维修。")
                if action == "abandon-maintenance":
                    # Older clients must continue to see a closed maintenance gate. No new
                    # baseline is minted until the original scope passes its normal exit check.
                    repair["awaiting_recovery"] = True
                    audit["health"] = {"pending": "已暂停；保留原维修证据，尚未通过恢复核验。"}
                elif action in ("repair-hook", "disable-hook"):
                    if held:
                        reason = "维修已暂停，请以原目标重新进入维修。"
                        raise StudioStateError(hook_repair_refusal(project, reason, repair))
                    if repair["target"] != "hooks":
                        raise StudioStateError("钩子超出本次维修范围。")
                    from auto_pm.application.core.project_service import ProjectService

                    before = _hook_snapshot(root, project)
                    if before["policy"] != "local" or (
                        before["pre-commit"] != "missing" and not before["professional"]
                    ):
                        reason = "仅可修复本产品的项目提交钩子，保留团队和第三方配置。"
                        raise StudioStateError(hook_repair_refusal(project, reason, repair))
                    service = ProjectService(str(root))
                    result = (service._install_professional_hook(str(project)) if action == "repair-hook"
                              else service._uninstall_professional_hook(str(project)))
                    if not result["success"]:
                        raise StudioStateError(result["message"])
                    after = _hook_snapshot(root, project)
                    if action == "disable-hook":
                        repair["disabled_hooks"] = after
                    else:
                        repair.pop("disabled_hooks", None)
                    audit.update(before=before, after=after)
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
            "mode": "PAUSED" if state["maintenance"] and state["maintenance"].get("awaiting_recovery") else state["mode"],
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
