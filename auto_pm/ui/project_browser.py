"""Filter registered projects without changing the active cockpit or the directory binding."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import (
    QModelIndex,
    QPersistentModelIndex,
    QRect,
    QSignalBlocker,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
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
        if self.number and self.number.casefold() != self.name.casefold():
            head = f"{self.name}  ·  {self.number}"
        else:
            head = self.name if self.number else f"{self.name}  ·  无业务编号"
        return f"{head}  ·  {alias.parent.name}/{alias.name}"

    @property
    def business_label(self) -> str:
        return self.number or "无业务编号"

    @property
    def registration_label(self) -> str:
        prefix = "团队登记" if self.project.team_project else "登记编号"
        return f"{prefix} {self.project.project_id}"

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


_COLUMNS = (("工程 / 目录", 39), ("业务 / 登记号", 24), ("分类", 14), ("登记状态", 23))


class _ProjectRows(QStyledItemDelegate):
    """Change the presentation only. Keep the original list items and accessible names."""

    def __init__(self, browser: ProjectBrowser) -> None:
        super().__init__(browser.view)
        self.browser = browser

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        view = self.browser.view
        line = option.fontMetrics.height() + 3
        if self.browser.cards.isChecked():
            # Reserve the scrollbar before wrapping so its appearance cannot change the column count.
            width = view.maximumViewportSize().width() - view.verticalScrollBar().sizeHint().width() - 2
            return QSize(width // 2 if width >= max(420, 20 * line) else width, 5 * line + 22)
        return QSize(view.viewport().width(), 2 * line + 10)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem,
              index: QModelIndex | QPersistentModelIndex) -> None:
        if not 1 <= index.row() <= len(self.browser.rows):
            return
        row = self.browser.rows[index.row() - 1]
        current = row.project == self.browser.current_project
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        cards = self.browser.cards.isChecked()
        area = option.rect.adjusted(3, 3, -3, -3) if cards else option.rect.adjusted(0, 0, -1, -1)
        line = option.fontMetrics.height() + 3
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor("#1d3451" if selected else "#182331"))
        painter.setPen(QColor("#88baff" if selected else "#2e625f" if current else "#2a394c"))
        painter.drawRoundedRect(area, 7 if cards else 0, 7 if cards else 0)

        def label(box: QRect, text: str, color: str = "#b2c4da", bold: bool = False) -> None:
            font = option.font
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen(QColor(color))
            visible = QFontMetrics(font).elidedText(text, Qt.TextElideMode.ElideMiddle, box.width())
            painter.drawText(box, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, visible)

        path = str(row.project.folder)
        accent = "#6ee1c9" if current else "#a9ceff"
        if cards:
            box = QRect(area.left() + 10, area.top() + 6, area.width() - 20, line)
            marker = "当前工程" if current else "正在预览" if selected else "工程编号"
            label(box, f"{marker}   ·   {row.business_label}", accent)
            label(box.translated(0, line), row.name, "#f2f6ff", True)
            label(box.translated(0, 2 * line), row.registration_label, "#96adc8")
            label(box.translated(0, 3 * line), path)
            label(box.translated(0, 4 * line + 4), f"{row.category}   ·   {row.status}", accent)
        else:
            x = area.left()
            title = ("当前  " if current else "") + row.name
            fields = (title, row.business_label, row.category, row.status)
            for column, ((_, portion), value) in enumerate(zip(_COLUMNS, fields, strict=True)):
                width = area.width() * portion // 100
                cell = QRect(x + 5, area.top() + 4, width - 8, line)
                if column == 0:
                    label(cell, value, accent if current else "#f2f6ff", True)
                    label(cell.translated(0, line), path)
                elif column == 1:
                    label(cell, row.business_label, "#edf5ff" if row.number else "#9bb1ca")
                    label(cell.translated(0, line), row.project.project_id, "#8fa6c2")
                else:
                    label(cell.translated(0, line // 2), value)
                x += width
        painter.restore()


class ProjectBrowser(QWidget):
    """Keep the original picker as the single item model and selection controller."""

    filtered = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[Listing] = []
        self.current_project: CenterProject | None = None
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
        modes = QHBoxLayout()
        self.count = QLabel()
        self.count.setObjectName("projectCount")
        modes.addWidget(self.count, 1)
        self.cards = QPushButton("卡片")
        table = QPushButton("表格")
        for button, key in ((self.cards, "projectCards"), (table, "projectTable")):
            button.setObjectName(key)
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setAutoDefault(False)
            button.setStyleSheet("QPushButton:checked { background: #274867; color: white; }")
            modes.addWidget(button)
        self.cards.setChecked(True)
        layout.addLayout(modes)
        self.header = QWidget()
        header = QHBoxLayout(self.header)
        header.setContentsMargins(10, 0, 4, 0)
        header.setSpacing(0)
        for title, portion in _COLUMNS:
            header.addWidget(QLabel(title), portion)
        self.header.hide()
        layout.addWidget(self.header)
        self.picker = QComboBox(self)
        self.picker.setObjectName("registeredProjects")
        self.picker.hide()
        self.view = QListView()
        self.view.setModel(self.picker.model())
        self.view.setAccessibleName("已登记工程")
        self.view.setObjectName("projectList")
        self.view.setStyleSheet("QListView#projectList { background: #101923; padding: 3px; }")
        self.view.setItemDelegate(_ProjectRows(self))
        self.view.setFlow(QListView.Flow.LeftToRight)
        self.view.setWrapping(True)
        self.view.setResizeMode(QListView.ResizeMode.Adjust)
        self.view.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
        self.view.setMinimumHeight(128)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.view.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.view.selectionModel().selectionChanged.connect(self._choose)
        self.picker.currentIndexChanged.connect(self.highlight)
        self.empty = QLabel(self.view.viewport())
        self.empty.setObjectName("emptyProjectList")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        QVBoxLayout(self.view.viewport()).addWidget(self.empty)
        layout.addWidget(self.view, 1)
        self.cards.toggled.connect(self._change_layout)
        self.search.textChanged.connect(self.filter)
        reset.clicked.connect(self.reset)

    def _change_layout(self, cards: bool) -> None:
        self.header.setVisible(not cards)
        if (layout := self.layout()) is not None:
            layout.activate()
        self.view.doItemsLayout()
        if self.picker.currentIndex() > 0:
            self.view.scrollTo(self.picker.model().index(self.picker.currentIndex(), 0))

    def _choose(self) -> None:
        # Ctrl-click can deselect the current index without moving keyboard focus.
        indexes = self.view.selectionModel().selectedIndexes()
        row = indexes[0].row() if len(indexes) == 1 else 0
        self.picker.setCurrentIndex(row if row > 0 and not self.view.isRowHidden(row) else 0)

    def highlight(self, index: int) -> None:
        with QSignalBlocker(self.view.selectionModel()):
            self.view.setCurrentIndex(self.picker.model().index(index, 0) if index > 0 else QModelIndex())

    def populate(self, projects: tuple[CenterProject, ...], current: CenterProject | None,
                 initial: Path | None, *, select_default: bool = True) -> None:
        self.current_project = current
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
                   if select_default and (row.project == current if current else row.project.folder == initial)]
        with QSignalBlocker(self.picker):
            self.picker.setCurrentIndex(matches[0] if len(matches) == 1 else 0)
        self.highlight(self.picker.currentIndex())

    def reset(self) -> None:
        self.search.clear()
        self.category.setCurrentIndex(0)
        self.status.setCurrentIndex(0)
        self.filter()

    @property
    def visible_count(self) -> int:
        return sum(1 for i in range(1, len(self.rows) + 1) if not self.view.isRowHidden(i))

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
        self.count.setText(f"已显示 {visible} / {len(self.rows)} 个工程")
        self.empty.setText(
            "没有匹配的登记\n请点击「清除筛选」查看全部登记，或点击「接管本地目录…」「新建工程…」。"
            if self.rows else
            "尚无已登记的工程\n请点击「新建工程…」或「接管本地目录…」，也可点击「体验示例」（可选）。"
        )
        self.empty.setVisible(not visible)
        self.filtered.emit()
