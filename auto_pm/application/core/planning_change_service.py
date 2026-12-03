"""Choose the change cabinet for ordinary PM planning; formal team changes keep their existing service."""

from __future__ import annotations

from pathlib import Path

from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.file_locator import ChangeFileLocator
from auto_pm.domain.change.parser import ChgParser
from auto_pm.infrastructure.personal_planning import personal_project_cabinet
from auto_pm.infrastructure.personal_workspace import personal_state_root


class _PersonalChangeFiles(ChangeFileLocator):
    def __init__(self, workspace: Path, state: Path) -> None:
        super().__init__(str(state / "planning"), ChgParser())
        self._workspace = workspace
        self._state = state

    def get_project_path(self, project_id: str) -> str | None:
        # Read subject identity from the real checkout. The files below this directory
        # are the user's change artifacts; they never act as a governance registry.
        if personal_state_root(self._workspace) != self._state:
            raise ValueError("个人工程绑定已变更，请重新打开原工程")
        try:
            WorkspaceContextService(str(self._workspace)).resolve(
                project_id=project_id, start_path=self._workspace
            )
        except WorkspaceContextError:
            return None
        return str(personal_project_cabinet(self._state, project_id))


def planning_changes(workspace: Path) -> ChangeService:
    state = personal_state_root(workspace)
    if state is None:
        return ChangeService(str(workspace))
    return ChangeService(
        str(workspace), journal_root=str(state), locator=_PersonalChangeFiles(workspace, state)
    )
