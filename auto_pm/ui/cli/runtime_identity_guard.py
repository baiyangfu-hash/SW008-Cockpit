"""Runtime-identity refusal for command-line write commands (TD-SW008-174).

The thin SDK (``auto_pm.api``) re-resolves the runtime identity before every write and refuses on any conflict
(``RUNTIME_IDENTITY_DIVERGENCE`` / ``RUNTIME_IDENTITY_UNVERIFIED``).  The ``pm`` command line used to write anyway;
these helpers give each write command the same refusal, keyed by the project the write belongs to.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import click

from auto_pm.app_context import AppContext
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.infrastructure.control_root_guard import ControlRootGuardError, require_safe_workspace_path
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.ui.cli.guard_refusal import GuardClickRefusal


def require_runtime_identity(
    ctx: click.Context, project_id: str, start_path: Path | None = None, candidate_release: str = ""
) -> None:
    """Refuse the write (``ClickException``) when the runtime identity for ``project_id`` has any conflict.

    With an empty ``project_id`` the project is derived from the directory ``start_path`` (a change order's own folder).
    ``candidate_release`` (D-157) is only ever passed by a command that writes nothing but its own output folder; it lifts the
    pointer-versus-loaded-release divergence for that one installed, verified, not-yet-switched release and nothing else.
    """

    app_ctx: AppContext = ctx.find_root().obj
    try:
        context = WorkspaceContextService(
            str(app_ctx.control_root), execution_root=app_ctx.workspace_root, candidate_release_id=candidate_release
        ).resolve(project_id=project_id, start_path=start_path or app_ctx.control_root)
    except WorkspaceContextError as error:
        raise click.ClickException(str(error)) from error
    if context.conflicts:
        raise GuardClickRefusal("G-IDENTITY-WRITE", "运行身份未通过校验，已拒绝写入：" + "；".join(context.conflicts))


# The runtime (release pointer and loaded package) is one folder shared by every registered project, so a command that
# belongs to no project (opening a station, opening a PR, building a delivery ...) is checked against the cockpit's own project.
COCKPIT_PROJECT_ID = "SW-2026-008"


def require_runtime_identity_for_workspace(ctx: click.Context, candidate_release: str = "") -> None:
    """Guard a write command that belongs to the whole workspace, not to one project (TD-SW008-214)."""

    if candidate_release:  # the plain call stays exactly as it was, so only the one command that names a candidate ever differs
        require_runtime_identity(ctx, COCKPIT_PROJECT_ID, candidate_release=candidate_release)
    else:
        require_runtime_identity(ctx, COCKPIT_PROJECT_ID)


WARNINGS_META_KEY = "runtime_identity_warnings"
WARNINGS_FIELD = "runtime_identity_warnings"


def recorded_warnings(ctx: click.Context | None) -> list[str]:
    """The identity warnings this command invocation raised, for its JSON receipt (empty when there were none)."""

    return list(ctx.find_root().meta.get(WARNINGS_META_KEY, [])) if ctx is not None else []


def _warn(ctx: click.Context, text: str) -> None:
    click.echo(text, err=True)
    ctx.find_root().meta.setdefault(WARNINGS_META_KEY, []).append(text)


def check_workspace_runtime(ctx: click.Context, *, read_only: bool = False) -> None:
    """Check the actual workspace without assuming it contains the cockpit project."""
    app_ctx: AppContext = ctx.find_root().obj
    try:
        conflicts = WorkspaceContextService(
            str(app_ctx.control_root), execution_root=app_ctx.workspace_root
        ).workspace_runtime_conflicts()
    except (WorkspaceContextError, OSError) as error:
        conflicts = (str(error),)
    if conflicts:
        reason = "；".join(conflicts)
        if read_only:
            _warn(ctx, f"警告：工作区运行身份无法核对：{reason}")
        else:
            raise GuardClickRefusal("G-IDENTITY-WRITE", f"工作区运行身份未通过，已拒绝写入：{reason}")


def check_selected_workspace(ctx: click.Context, workspace: Path) -> None:
    """Check the same root the command will actually read and update."""
    app = ctx.find_root().obj
    if workspace.resolve() != Path(app.control_root).resolve():
        raise click.ClickException("所选工作空间与原控制根不一致，请从原工程重新打开。")
    check_workspace_runtime(ctx)


def checked_workspace_file(ctx: click.Context, path: Path, *, writable: bool = False) -> Path:
    root = Path(ctx.find_root().obj.control_root).resolve()
    try:
        file = require_safe_workspace_path(root, path.absolute(), label="工程操作目标")
        if any(part.casefold() in {".git", ".auto-pm", "sys-2026-001_workspacegovernance"}
               for part in file.relative_to(root).parts):
            raise click.ClickException("所选文件属于工作室管理目录。")
        if writable and file.exists() and (not file.is_file() or file.stat().st_nlink != 1):
            raise click.ClickException("请选择工程内的独立普通文件。")
        return file
    except (ControlRootGuardError, OSError) as error:
        raise click.ClickException(str(error)) from error


def project_for_target(ctx: click.Context, path: Path) -> str:
    app = ctx.find_root().obj
    try:
        subject = WorkspaceContextService(str(app.control_root), execution_root=app.workspace_root).resolve(
            start_path=path.parent)
    except WorkspaceContextError as error:
        raise click.ClickException(str(error)) from error
    if subject.conflicts:
        raise GuardClickRefusal("G-IDENTITY-WRITE", "目标工程身份冲突：" + "；".join(subject.conflicts))
    return subject.subject_project_id


def warn_runtime_identity(ctx: click.Context, project_id: str | Callable[[], str]) -> None:
    """Recovery commands never refuse (they are what repairs a broken runtime); a conflict is reported on stderr and in the JSON receipt.

    ``project_id`` may be a callable so that a failed lookup (the very Run being repaired may be unreadable) also only warns.
    """

    try:
        resolved = project_id() if callable(project_id) else project_id
        app_ctx: AppContext = ctx.find_root().obj
        context = WorkspaceContextService(
            str(app_ctx.control_root), execution_root=app_ctx.workspace_root
        ).resolve(project_id=resolved, start_path=app_ctx.control_root)
        conflicts = tuple(context.conflicts)
    except Exception as error:  # the guard's own failure must never stop a command that repairs a broken runtime
        _warn(ctx, f"警告：运行身份无法核对，命令照常执行：{error}")
        return
    if conflicts:
        _warn(ctx, "警告：运行身份有冲突，命令照常执行：" + "；".join(conflicts))


def project_of_mission(ctx: click.Context, mission_id: str) -> str:
    """The project a Mission belongs to, for commands that are given only a Mission."""

    app_ctx: AppContext = ctx.find_root().obj
    try:
        return ContinuityStore(app_ctx.control_root).get_mission(mission_id.strip()).subject_project_id
    except (ContinuityStoreError, ValueError) as error:
        raise click.ClickException(str(error)) from error


def project_of_run(ctx: click.Context, run_id: str) -> str:
    """The project a Run belongs to (Run -> Work -> project)."""

    app_ctx: AppContext = ctx.find_root().obj
    store = ContinuityStore(app_ctx.control_root)
    try:
        return store.get_work(store.get_run(run_id.strip()).work_id).subject_project_id
    except (ContinuityStoreError, ValueError) as error:
        raise click.ClickException(str(error)) from error


def project_of_work(ctx: click.Context, work_id: str) -> str:
    """The project a Work item belongs to."""

    app_ctx: AppContext = ctx.find_root().obj
    try:
        return ContinuityStore(app_ctx.control_root).get_work(work_id.strip()).subject_project_id
    except (ContinuityStoreError, ValueError) as error:
        raise click.ClickException(str(error)) from error


def project_of_checkpoint(ctx: click.Context, checkpoint_id: str) -> str:
    """The project a checkpoint belongs to (checkpoint -> Run -> Work)."""

    app_ctx: AppContext = ctx.find_root().obj
    store = ContinuityStore(app_ctx.control_root)
    try:
        return store.get_work(store.get_run(store.get_checkpoint(checkpoint_id.strip()).run_id).work_id).subject_project_id
    except (ContinuityStoreError, ValueError) as error:
        raise click.ClickException(str(error)) from error


def project_of_handoff(ctx: click.Context, handoff_id: str) -> str:
    """The project a v2 handoff belongs to (handoff -> Work)."""

    app_ctx: AppContext = ctx.find_root().obj
    store = ContinuityStore(app_ctx.control_root)
    try:
        return store.get_work(store.get_handoff(handoff_id.strip()).work_id).subject_project_id
    except (ContinuityStoreError, ValueError) as error:
        raise click.ClickException(str(error)) from error


def require_runtime_identity_for_change(
    ctx: click.Context, change_number: str, project_id: str | None, *, change_service: ChangeService | None = None,
) -> None:
    """Guard a command that is given a change number and maybe a project.

    The project comes from ``--pid``, else from the change order itself, else from the folder the order lives in.  A change order
    that cannot be found (or is ambiguous) has no project to check: the command reports that itself and writes nothing.  A change
    order that *is* found but names no project must still be checked, or it would be a way around the guard: its project is taken
    from its folder, and when even that fails the command is refused with a hint to give ``--pid``.
    """

    resolved = (project_id or "").strip()
    if resolved:
        require_runtime_identity(ctx, resolved)
        return
    app_ctx: AppContext = ctx.find_root().obj
    try:
        service = change_service if change_service is not None else ChangeService(app_ctx.workspace_root)
        change = service.get_change_request(change_number)
    except Exception:  # ambiguous or unreadable: the command itself reports it, and it writes nothing
        return
    if change is None:
        return
    resolved = (getattr(change, "project_id", "") or "").strip()
    if resolved:
        require_runtime_identity(ctx, resolved)
        return
    file_path = (getattr(change, "file_path", "") or "").strip()
    if not file_path:
        raise click.ClickException(f"变更单 {change_number} 没有标明所属项目，无法校验运行身份；请补 --pid")
    path = Path(file_path)
    folder = (path if path.is_absolute() else Path(app_ctx.workspace_root) / path).parent
    try:
        require_runtime_identity(ctx, "", start_path=folder)
    except click.ClickException as error:
        if "运行身份未通过校验" in error.message:
            raise
        raise click.ClickException(f"变更单 {change_number} 没有标明所属项目，也推不出所在项目（{error.message}）；请补 --pid") from error


def project_of_planning_request(ctx: click.Context, request_id: str) -> str:
    """The project a saved planning request (draft) belongs to."""

    app_ctx: AppContext = ctx.find_root().obj
    try:
        return ContinuityStore(app_ctx.control_root).get_planning_draft(request_id).subject_project_id
    except (ContinuityStoreError, ValueError) as error:
        raise click.ClickException(str(error)) from error


def require_runtime_identity_for_card(ctx: click.Context, card_id: str) -> None:
    """Refuse an implementation-card write when the runtime identity of the card's project has a conflict.

    A card that cannot be read has no project to check; the command then reports the missing or broken card itself,
    before it writes anything.
    """

    from auto_pm.application.core.implementation_card_service import ImplementationCardService

    app_ctx: AppContext = ctx.find_root().obj
    try:
        project_id = ImplementationCardService(Path(app_ctx.control_root)).load(card_id).project_id
    except Exception:  # noqa: BLE001 - the command's own read reports the real reason
        return
    require_runtime_identity(ctx, project_id)
