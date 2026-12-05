"""Choose the change cabinet for ordinary PM planning; formal team changes keep their existing service."""

from __future__ import annotations

from pathlib import Path

from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.file_locator import AmbiguousChangeNumberError, ChangeFileLocator
from auto_pm.domain.change.parser import ChgParser
from auto_pm.domain.change.path_resolver import scan_change_files
from auto_pm.domain.models import ChangeSummary
from auto_pm.infrastructure.db.connection import DatabaseManager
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

    def find_change_file(self, change_number: str, project_id: str | None = None, require_unique: bool = False) -> str | None:
        if project_id:
            return super().find_change_file(change_number, project_id)
        # Private cabinets have no copied team governance files or project anchors.
        # Resolve an omitted --pid through the original workspace's list of projects.
        matches = []
        for candidate in WorkspaceContextService(str(self._workspace)).registered_project_ids():
            path = super().find_change_file(change_number, candidate)
            if path:
                matches.append(path)
        if len(matches) > 1:
            raise AmbiguousChangeNumberError(f"多个个人工程含有变更 {change_number}，请用 --pid 指定工程。")
        return matches[0] if matches else None

    def scan_all_change_files(self) -> list[ChangeSummary]:
        summaries = []
        for project_id in WorkspaceContextService(str(self._workspace)).registered_project_ids():
            cabinet = self.get_project_path(project_id)
            if cabinet:
                for path in scan_change_files(cabinet):
                    summaries.append(self._parser.to_summary(self._parser.parse(path)))
        return summaries


def planning_changes(workspace: Path, *, db: DatabaseManager | None = None) -> ChangeService:
    state = personal_state_root(workspace)
    if state is None:
        return ChangeService(str(workspace), db=db)
    # The desktop database also indexes already-shared changes. Separate personal
    # cabinets remain authoritative even when shared and private numbers match.
    return ChangeService(
        str(workspace), journal_root=str(state), locator=_PersonalChangeFiles(workspace, state)
    )
