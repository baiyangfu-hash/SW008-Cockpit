"""Expose explicit private workspace registration to both daily-window launchers."""

from pathlib import Path

from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot

from auto_pm.application.core.local_project_registration import (
    local_registration_available,
    register_local_folder,
)
from auto_pm.infrastructure.personal_workspace import personal_state_root


class LocalWorkspaceRegistration(QObject):
    firstBinding = Signal()

    def __init__(self, root: Path, *, allowed: bool = True):
        super().__init__()
        self._root = root
        self._allowed = allowed

    @Property(bool, constant=True)
    def available(self) -> bool:
        try:
            return self._allowed and local_registration_available(self._root)
        except (RuntimeError, OSError, ValueError):
            return False

    @Property(QUrl, constant=True)
    def workspaceUrl(self) -> QUrl:
        return QUrl.fromLocalFile(str(self._root))

    @Slot(QUrl, result="QVariant")
    def registerFolder(self, selected: QUrl) -> dict:
        if not self.available or not selected.isLocalFile():
            return {"success": False, "message": "请从原工作空间选择本机工程目录。"}
        try:
            before = personal_state_root(self._root)
            project = register_local_folder(self._root, Path(selected.toLocalFile()))
        except (ValueError, OSError, RuntimeError) as error:
            return {"success": False, "message": str(error)}
        if before is None:
            self.firstBinding.emit()
        return {"success": True, "message": f"已在本机登记 {project.project_id}。"}
