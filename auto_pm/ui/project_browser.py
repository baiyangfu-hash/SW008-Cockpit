"""Filter registered projects without changing the active cockpit or the directory binding."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QModelIndex, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from auto_pm.application.core.project_center import CenterProject
from auto_pm.application.core.project_scanner import ProjectScanner
from auto_pm.contracts.workspace_context import kind_label
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path


@dataclass(frozen=True)
class Listing:
    project: CenterProject
    name: str
    number: str
    category: str
    status: str

    @property
    def title(self) -> str:
        alias = self.project.folder
        return f"{self.name}  ·  {self.number or '无业务编号'}  ·  {alias.parent.name}/{alias.name}"

    @classmethod
    def read(cls, project: CenterProject) -> Listing:
        # Business metadata is a display hint only. Never use it as a ledger identifier.
        number = project.project_id if project.team_project else ""
        name = project.folder.name
        if project.status == "已接管":
            try:
                folder = require_safe_workspace_path(project.root, project.folder, label="工程目录")
                scanner = ProjectScanner(str(project.root))
                require_safe_workspace_path(folder, folder / scanner.COPIER_ANSWERS_FILE, label="工程元数据")
                info = scanner.read_copier_answers(str(folder), identity_only=True)
                if info is None:
                    require_safe_workspace_path(folder, folder / scanner.PLC_JSON_FILE, label="工程元数据")
                    info = scanner.read_plc_json(str(folder), identity_only=True)
                if info is None:
                    info = scanner.read_pm_session(str(folder))
                if info and (not project.team_project or info.project_id == number):
                    number = number or info.project_id
                    name = info.name or name
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
                pass  # A damaged optional label must not hide recovery actions.
        return cls(project, " ".join(name.split()), " ".join(number.split()),
                   kind_label(project.kind), project.display_status)


class ProjectBrowser(QWidget):
    """Keep the original picker as the single item model and selection controller."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[Listing] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setObjectName("projectSearch")
        self.search.setPlaceholderText("搜索名称、业务编号或登记编号")
        self.search.setAccessibleName("搜索工程")
        self.search.setClearButtonEnabled(True)
        reset = QPushButton("清除筛选")
        reset.setObjectName("resetProjectFilters")
        bar.addWidget(self.search, 1)
        bar.addWidget(reset)
        layout.addLayout(bar)
        filters = QHBoxLayout()
        self.category = QComboBox()
        self.status = QComboBox()
        for combo, key, label in ((self.category, "projectCategory", "业务分类"),
                                  (self.status, "registrationStatus", "登记状态")):
            combo.setObjectName(key)
            combo.setAccessibleName(label)
            filters.addWidget(combo, 1)
            combo.currentIndexChanged.connect(self.filter)
        layout.addLayout(filters)
        self.picker = QComboBox(self)
        self.picker.setObjectName("registeredProjects")
        self.picker.hide()
        self.view = QListView()
        self.view.setModel(self.picker.model())
        self.view.setAccessibleName("已登记工程")
        self.view.setObjectName("projectList")
        self.view.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
        self.view.setMinimumHeight(128)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.view.selectionModel().currentChanged.connect(self._choose)
        self.picker.currentIndexChanged.connect(self.highlight)
        layout.addWidget(self.view, 1)
        self.count = QLabel()
        self.count.setObjectName("projectCount")
        layout.addWidget(self.count)
        self.search.textChanged.connect(self.filter)
        reset.clicked.connect(self.reset)

    def _choose(self, index: QModelIndex) -> None:
        if index.row() > 0 and not self.view.isRowHidden(index.row()):
            self.picker.setCurrentIndex(index.row())

    def highlight(self, index: int) -> None:
        with QSignalBlocker(self.view.selectionModel()):
            self.view.setCurrentIndex(self.picker.model().index(index, 0) if index > 0 else QModelIndex())

    def populate(self, projects: tuple[CenterProject, ...], current: CenterProject | None,
                 initial: Path | None) -> None:
        self.rows = [Listing.read(project) for project in projects]
        for combo, title, values in (
            (self.category, "全部分类", {row.category for row in self.rows}),
            (self.status, "全部登记状态", {row.status for row in self.rows}),
        ):
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItems([title, *sorted(values)])
        with QSignalBlocker(self.search):
            self.search.clear()
        with QSignalBlocker(self.picker), QSignalBlocker(self.view.selectionModel()):
            self.picker.clear()
            self.picker.addItem("选择已登记工程…", None)
            self.view.setRowHidden(0, True)
            for row in self.rows:
                project = row.project
                marker = "当前  ·  " if project == current else ""
                self.picker.addItem(
                    f"{marker}{row.title}\n{row.category}  ·  {row.status}  ·  {project.project_id}", project,
                )
                self.picker.setItemData(self.picker.count() - 1, str(project.folder), Qt.ItemDataRole.ToolTipRole)
        self.filter()
        matches = [i for i, row in enumerate(self.rows, 1)
                   if (row.project == current if current else row.project.folder == initial)]
        with QSignalBlocker(self.picker):
            self.picker.setCurrentIndex(matches[0] if len(matches) == 1 else 0)
        self.highlight(self.picker.currentIndex())

    def reset(self) -> None:
        self.search.clear()
        self.category.setCurrentIndex(0)
        self.status.setCurrentIndex(0)
        self.filter()

    def filter(self) -> None:
        query = self.search.text().strip().casefold()
        visible = 0
        selected = self.picker.currentIndex()
        with QSignalBlocker(self.view.selectionModel()):
            for i, row in enumerate(self.rows, 1):
                match = (query in f"{row.title} {row.project.project_id}".casefold()
                         and (not self.category.currentIndex() or row.category == self.category.currentText())
                         and (not self.status.currentIndex() or row.status == self.status.currentText()))
                self.view.setRowHidden(i, not match)
                visible += int(match)
        if selected > 0 and self.view.isRowHidden(selected):
            self.picker.setCurrentIndex(0)
        self.count.setText(f"已显示 {visible} / {len(self.rows)} 个工程" if visible else "未找到工程")
