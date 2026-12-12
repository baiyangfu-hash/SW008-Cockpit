"""Resume an open personal studio from the daily window."""

from pathlib import Path

from auto_pm.application.core.personal_project import personal_project_mapping
from auto_pm.application.core.studio_state_service import (
    _authority_root,
    _record,
    _slot,
    _state,
    require_owner_session,
)
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.infrastructure.studio_journal import StudioStateError, journal


def resume_personal_window(root: Path, project_id: str, token: str) -> bool:
    """Return False when the window must keep its existing enrollment flow."""
    try:
        require_owner_session()
    except StudioStateError:
        # Agent sessions can read the existing guidance but cannot resume here.
        return False
    if not (root / ".git").exists() or personal_project_mapping(root) is None:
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
