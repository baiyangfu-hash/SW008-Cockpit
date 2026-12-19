"""Read-only view of the open cockpit and the local detached registrations."""

from __future__ import annotations

from html import escape
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from auto_pm.application.core.project_center import CenterProject
from auto_pm.application.core.project_specification import specification_summary
from auto_pm.application.core.studio_state_service import studio_operating_status
from auto_pm.ui.project_browser import Listing

_CONNECTION = {
    "disabled": "离线 · GitHub 检查已关闭",
    "unchecked": "尚未检查",
    "checking": "检查中 · 结果未核验",
    "connected": "上次检查可读",
    "unconfigured": "连接条件不足 · 未核验",
    "permission": "上次检查无访问权限",
    "unavailable": "上次检查未能连接",
}
_APPROVAL = {
    "BLOCKED": "不可用 · 请本人核对原规则与登记",
    "PIN_REQUIRED": "已配置批准口令 · 须在原工单确认",
    "LEGACY_CONFIRMATION": "沿用原确认方式",
}


def _studio(project: CenterProject) -> str:
    # A missing journal can yield the service's initial mode. Never infer an open
    # studio from that default, or from an ACTIVE record without a live window.
    try:
        state = studio_operating_status(project.root)
        if state["window_managed"] is not True or not state["windows"]:
            return "未核验"
        if state["recovery_pending"]:
            return "已暂停 · 原维修待复核"
        if state["mode"] == "ACTIVE":
            try:
                (project.root / ".git").lstat()
            except FileNotFoundError:
                return "本地草稿 · 无营业操作"
        return {"ACTIVE": "营业中", "PAUSED": "已暂停", "MAINTENANCE": "本人维修中"}.get(
            state["mode"], "未核验",
        )
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return "未核验"


def _label(text: str, key: str = "", tone: str = "") -> QLabel:
    label = QLabel()
    label.setObjectName(key)
    label.setProperty("tone", tone)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _card(parent: QVBoxLayout | QHBoxLayout, title: str) -> QVBoxLayout:
    panel = QWidget()
    panel.setObjectName("connectionCard")
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(9)
    layout.addWidget(_label(title, tone="heading"))
    parent.addWidget(panel)
    return layout


class ConnectionRecoveryDialog(QDialog):
    """Closing the page returns to the unchanged lobby. No registration action lives here."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("connectionRecovery")
        self.setWindowTitle("连接与恢复")
        self.resize(min(930, parent.width()), min(600, parent.height()))
        self.setMinimumWidth(540)
        self.setStyleSheet("""
            #connectionRecovery, #connectionBody, QScrollArea { background: #101823; border: none; }
            QWidget#connectionCard { background: #182331; border: 1px solid #2a394c; border-radius: 9px; }
            QLabel { color: #c2d2e7; background: transparent; }
            QLabel[tone="heading"] { color: #f0f5ff; font-weight: bold; font-size: 15px; }
            QLabel[tone="accent"] { color: #78e3cf; font-weight: bold; }
            QLabel#connectionProject { border: 1px solid transparent; }
            QLabel#connectionProject:focus { border-color: #78e3cf; }
            QLabel[tone="notice"] { color: #ffcf86; }
            QLabel[tone="source"] { color: #a5b9ce; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(12)
        header = QHBoxLayout()
        outer.addLayout(header)
        header.addWidget(_label("连接与恢复    ·    打开时的只读状态", tone="heading"), 1)
        self.report = QPushButton("查看当前工程体检报告")
        self.report.setObjectName("connectionReport")
        self.report.setAutoDefault(False)
        self.report.setEnabled(False)
        header.addWidget(self.report)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        body.setObjectName("connectionBody")
        self.content = QVBoxLayout(body)
        self.content.setContentsMargins(0, 0, 0, 0)
        self.content.setSpacing(12)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        footer = QHBoxLayout()
        outer.addLayout(footer)
        footer.addWidget(_label(
            "恢复绑定与重新接管均不解除审批限制。恢复营业不代表工单获批，Agent 开工仍须通过原有检查。",
        ), 1)
        back = QPushButton("返回项目大厅")
        back.setObjectName("backToLobby")
        back.setDefault(True)
        back.clicked.connect(self.reject)
        footer.addWidget(back)

    def show_current(self, project: CenterProject, report: dict[str, Any], connection: str) -> None:
        row = Listing.read(project)
        # Only the open project's verified folder belongs here, never the lobby selection.
        folder = str(project.folder)
        title = f"当前工程    {row.title}    {project.project_id}"
        # Soft wraps also work for long components and Windows separators.
        display = "\u200b".join(folder[i:i + 24] for i in range(0, len(folder), 24))
        heading = _label(f"{title}\n工程目录    {display}", "connectionProject", "accent")
        heading.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        heading.setAccessibleName(title)
        heading.setAccessibleDescription(folder)
        # Rich tooltips wrap in Qt. Treat names as text and preserve repeated spaces.
        tip = escape(display).replace(" ", "&nbsp;")
        heading.setToolTip(f"<qt>{tip}</qt>")
        self.content.addWidget(heading)
        cards = QHBoxLayout()
        cards.setSpacing(12)
        self.content.addLayout(cards)
        local = _card(cards, "当前工程的连接")
        local.addWidget(_label("GitHub    " + _CONNECTION.get(connection, "未核验"), "connectionState"))
        local.addWidget(_label("远端门禁    未核验 · 本页不联网", "connectionRemote", "notice"))
        local.addWidget(_label("适用规范    " + specification_summary(report["specifications"]), "connectionSpec"))
        local.addWidget(_label("本页仅查看已有记录。连接设置请回原窗口核对。", tone="source"))
        local.addStretch()
        local.addWidget(_label("来源 · 当前窗口连接记录、只读体检", tone="source"))
        checks = _card(cards, "营业与审批")
        checks.addWidget(_label("工作室    " + _studio(project), "connectionStudio"))
        readiness = report["project"]["approval_readiness"]
        checks.addWidget(_label("审批设置    " + _APPROVAL.get(readiness, "未核验"), "connectionPolicy",
                                "notice" if readiness == "BLOCKED" else ""))
        orders = "体检为零工单" if report["zero_orders"] is True else "单笔批准未核验 · 请回原单核对"
        checks.addWidget(_label("工单    " + orders, "connectionOrders"))
        checks.addWidget(_label("暂停或恢复营业须回原窗口，按原流程办理。", tone="source"))
        checks.addStretch()
        checks.addWidget(_label("来源 · 原控制根营业记录、只读体检", tone="source"))
        self.report.setEnabled(True)

    def show_unknown(self, message: str) -> None:
        # A report opened from this page can detect a change since the page opened.
        if heading := self.findChild(QLabel, "connectionProject"):
            QToolTip.hideText()
            heading.clear()
            heading.setToolTip("")
            heading.setAccessibleDescription("")
            heading.setAccessibleName("")
            heading.hide()
            for panel in self.findChildren(QWidget, "connectionCard"):
                panel.hide()
            self.report.setEnabled(False)
        self.content.addWidget(_label(message, "connectionUnknown", "notice"))

    def show_detached(
        self,
        projects: tuple[CenterProject, ...],
        *,
        archived: tuple[CenterProject, ...] = (),
    ) -> None:
        section = _card(self.content, "已解除接管的工程")
        section.addWidget(_label("来源 · 本机登记清单。请返回项目大厅，核对原目录和登记编号后由本人分步确认。", tone="source"))
        entries = [p for p in projects if p.status == "已解除接管" and not p.team_project]
        if not entries:
            section.addWidget(_label("本次未读到已解除接管的登记。"))
        for project in entries:
            state = project.recovery_state
            missing_dir = not project.folder.is_dir()
            if state == "原登记待恢复":
                hint = "原绑定待恢复 · 先在大厅选择「恢复原绑定…」，保留原账本"
            elif state == "绑定已恢复，仍未接管":
                action = "重新接管…" if project.root == project.folder else "重新接管子工程…"
                hint = f"绑定已恢复，仍未接管 · 须另行确认「{action}」"
            elif not state and missing_dir:
                hint = "原目录不存在或无法访问 · 原登记已保留，暂不能重新接管，请先核对原目录"
            elif not state:
                hint = "已解除接管 · 原绑定未核验，重新接管前请核对原登记并点击「重新接管…」"
            else:
                hint = "原绑定未核验 · 请先核对原目录及 Git 身份"
            row = _label(
                f"{' '.join(project.folder.parent.name.split())}/{' '.join(project.folder.name.split())}    {project.project_id}\n{hint}",
                "detachedRegistration", "notice" if state or missing_dir else "",
            )
            row.setToolTip(str(project.folder))
            section.addWidget(row)

        hidden = _card(self.content, "已移出列表的工程")
        hidden.addWidget(_label(
            "来源 · 本机已隐藏登记清单。找回列表与重新接管分两步：先在大厅核对原目录并点击「接管本地目录…」恢复列表显示，再另行确认是否重新接管。",
            tone="source",
        ))
        hidden_entries = [p for p in archived if p.archived and not p.team_project]
        if not hidden_entries:
            hidden.addWidget(_label("本次未读到已移出列表的登记。"))
        for project in hidden_entries:
            folder = str(project.folder)
            display = "\u200b".join(folder[i:i + 24] for i in range(0, len(folder), 24))
            missing_dir = not project.folder.is_dir()
            status_label = project.display_status
            if missing_dir:
                hint = "原目录不存在或无法访问 · 原登记与账本已保留，请先核对原目录位置"
            elif status_label == "原绑定不可用":
                hint = "原绑定不可用 · 原登记与账本已保留；如需放回列表核对，请在大厅选择原目录后点击「接管本地目录…」"
            else:
                hint = f"{status_label} · 已移出大厅列表，原登记与账本已保留；请在大厅选择原目录后点击「接管本地目录…」恢复列表显示"
            row = _label(
                f"{' '.join(project.folder.parent.name.split())}/{' '.join(project.folder.name.split())}    {project.project_id}\n"
                f"原目录    {display}\n{hint}",
                "archivedRegistration", "notice" if missing_dir or status_label == "原绑定不可用" else "",
            )
            row.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row.setAccessibleDescription(folder)
            row.setToolTip(f"<qt>{escape(display).replace(' ', '&nbsp;')}</qt>")
            hidden.addWidget(row)
        self.content.addStretch()
