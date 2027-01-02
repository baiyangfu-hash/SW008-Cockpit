"""Open the portable cockpit on a user-selected local workspace."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSignalBlocker, Qt, QTimer, QUrl, Slot
from PySide6.QtGui import QResizeEvent
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.constants import DEFAULT_PLC_MODE, get_template_name
from auto_pm.application.core.local_project_registration import (
    ChildGitRecovery,
    local_member_for_path,
    preview_child_git_recovery,
    reattach_local_child,
    recover_child_git,
)
from auto_pm.application.core.paths import (
    project_folder_name,
    project_workspace_for_parent,
    read_workspace_preference,
    resolve_project_destination,
    write_workspace_preference,
)
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.project_center import (
    HAS_COMMIT,
    NO_COMMIT,
    NO_GIT,
    CenterProject,
    TakeoverPreview,
    archive_project,
    baseline_status,
    center_project_for_path,
    center_projects,
    detach_impact,
    detach_project,
    preview_takeover,
    restore_project_listing,
)
from auto_pm.application.core.project_git_conversion import (
    convert_git_binding,
    preview_git_conversion,
    recover_git_binding,
)
from auto_pm.application.core.project_scanner import ProjectScanner, unfindable_project_folder
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.project_specification import (
    SpecificationReport,
    baseline_notes,
    inspect_project_specifications,
    order_specification_note,
    specification_summary,
)
from auto_pm.application.core.studio_state_service import require_owner_session
from auto_pm.application.workbench_use_cases import WorkbenchUseCases
from auto_pm.domain.spec.core.vault import SpecVaultError, bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.infrastructure.personal_workspace import (
    GitRebindPlan,
    PersonalWorkspaceError,
    checkout_identity,
    enclosing_personal_workspace,
    personal_state_root,
    register_personal_workspace,
)
from auto_pm.infrastructure.runtime_locator import RuntimeLocatorError, record_runtime_locator
from auto_pm.ui.agent_handoff import installed_cli_argv
from auto_pm.ui.boss_qml_window import build_cockpit_bridge, shutdown_cockpit
from auto_pm.ui.cli.onboard_report import _DOC, render_report, unavailable_report
from auto_pm.ui.cli.onboard_summary import checked_guidance
from auto_pm.ui.connection_recovery import ConnectionRecoveryDialog
from auto_pm.ui.factories import make_template_service
from auto_pm.ui.local_workspace_registration import LocalWorkspaceRegistration
from auto_pm.ui.portable_examples import is_archived_example, previous_examples, validate_example
from auto_pm.ui.project_browser import ProjectBrowser
from auto_pm.ui.qml.bridges.pm_cockpit_bridge import PmCockpitBridge
from auto_pm.ui.qml.bridges.update_check_bridge import UpdateCheckBridge


@dataclass(frozen=True)
class _PendingOpen:
    """Bind a retry to the actual creation result, never to the editable lobby selection."""

    project_id: str
    folder: Path
    identity: str
    registration: Path | None

    def checked_registration_id(self, preview: TakeoverPreview) -> str:
        """An empty ID means this folder still needs an explicit first takeover."""
        if (preview.folder != self.folder or preview.detected_id != self.project_id
                or preview.identity != self.identity or preview.registration != self.registration
                or preview.resumes):
            raise ValueError("已建工程的目录、编号或登记已变化，请核对原工程。")
        if self.registration is None:
            return ""
        matches = [row for row in center_projects()
                   if row.folder == row.root == self.folder and row.slot == self.registration
                   and row.status == "已接管" and not row.team_project]
        if len(matches) != 1:
            raise ValueError("原登记无法唯一核验，请在工程中心核对原登记。")
        return matches[0].project_id


def _safe_record_runtime_locator() -> None:
    try:
        record_runtime_locator()
    except (OSError, RuntimeLocatorError, PersonalWorkspaceError):
        pass


def _exec_picker(dialog: QDialog) -> bool:
    # Qt's modal loop hides the native dialog when accepted. Its signal callbacks
    # close over its widgets, so waiting for Python GC can keep hidden native
    # windows alive until the QApplication itself is being torn down.
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
        QCoreApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)


def _confirmed(parent: QDialog, title: str, message: str) -> bool:
    buttons = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
    dialog = QMessageBox(QMessageBox.Icon.Question, title, message, buttons, parent)
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
    try:
        return dialog.exec() == QMessageBox.StandardButton.Yes
    finally:
        dialog.deleteLater()


def _specification_text(report: SpecificationReport) -> str:
    lines = [specification_summary(report)]
    lines.extend(
        f"登记 {spec['spec_id']} · {spec['version'] or '版本未知'} · {_DOC.get(spec['status'], '未核验')}"
        for spec in report["applicable"]
    )
    if report["missing"]:
        lines.append("缺项 " + "、".join(report["missing"]))
    lines.extend(baseline_notes(report))
    return "\n".join(lines)


class _PlcPreviewError(ValueError):
    """Present the existing verification result without re-reading the vault or exposing paths."""

    def __init__(self, template: str, report: SpecificationReport) -> None:
        if report["source_status"] == "unbound":
            source = "未绑定规范库"
        elif report["source_status"] != "readable":
            source = "已绑定，登记表不可读" if report["source"] == "external" else "规范来源不可读"
        else:
            source = "外部库已绑定" if report["source"] == "external" else "工作区规范库"
        problems = []
        for item in report["applicable"]:
            status = item["status"]
            if status == "verified":
                continue
            # Registry keys are free-form. Show identifiers only, never a path or raw diagnostic.
            key = item["spec_id"]
            identifier = key if re.fullmatch(r"[\w-][\w.-]*", key) else "PLC 适用项"
            reason = _DOC.get(status, "未核验")
            version = item["version"].strip()
            if status == "version_mismatch" and re.fullmatch(r"[vV]?\d+(?:\.\d+)+", version):
                identifier += f"（登记 {version}）"
            problems.append(f"{reason} · {identifier}")
        if not problems:
            missing = report["source_status"] == "readable" and "plc" in report["missing"]
            problems.append("缺少生效的 PLC 适用项" if missing else "PLC 适用项无法核验")
        self.problem = problems[0]
        self.details = "\n".join([
            f"{source} · PLC 规范未核验", *problems, "",
            "绑定后仍须核验适用项。可用 spec vault show 查看规范来源。",
            "请核对本地绑定、规范登记和适用原文，再点「重新核验」。",
        ])
        self.requirement = f"PLC 新建要求已核验的规范（{template}）"
        self.status = f"{source}，适用项未核验"
        super().__init__(f"{self.requirement} · {self.status}")


def _handoff_text(report: dict[str, Any]) -> str:
    blocked = [item["label"] for item in report["checks"] if item["status"] == "blocked"]
    handoff, hint = checked_guidance(report, bool(blocked), blocked_hint="先核对阻断项。")
    if report["zero_orders"] and handoff != "无法核验":
        handoff += " · 账本状态：只读体检，等需求"
        if blocked:
            handoff += "（仍有阻断）"
    if report["next_action"] == "CONFIRM_ORIGINAL_MISSION" and handoff != "无法核验":
        handoff += "，请本人确认要办理哪一项。"
    lines = [handoff]
    if blocked:
        lines.append("阻断 · " + "、".join(blocked))
    lines.append(f"下一步：{hint}")
    pointers = report["resume_pointers"]
    for mission in pointers["missions"]:
        lines.append(f"{mission['request_id'] or mission['mission_id']} · {mission['state']} · {mission['workstation_status']}")
        if mission["run_id"]:
            lines.append(f"原 Run {mission['run_id']}")
        if mission["checkpoint_id"]:
            summary = " ".join(mission["checkpoint_summary"].split())
            lines.append(f"断点 {mission['checkpoint_id']} · 历史引用『{summary}』")
        if mission["approved_specifications"]:
            lines.append("工单规范 " + "、".join(
                f"{spec['spec_id']} {spec['version']}" for spec in mission["approved_specifications"]
            ))
        lines.append(order_specification_note(mission))
    for entry in pointers["pending_scope_cards"]:
        lines.append(f"{entry['request_id']} · 范围卡第 {entry['revision']} 版")
    for entry in (*pointers["open_notes"], *pointers["open_triage_items"]):
        lines.append(f"{entry['request_id']} · 待澄清或分诊")
    lines.append("交接规范")
    lines.append(_specification_text(report["handoff_specifications"]))
    lines.append("当前任务与断点来自原账本。遗留会话记录供人工参考。")
    return "\n".join(lines)


class _Lobby(QWidget):
    """Keep the project picker and its desktop shortcuts on one surface."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("lobby")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet("""
            #lobby { background: #101823; color: #e6effb; }
            QLabel { color: #bbcce0; background: transparent; }
            QLabel#lobbyTitle, QLabel#brand { color: #f1f6ff; font-weight: bold; font-size: 16px; }
            QLabel#currentProject { color: #78e3cf; font-weight: bold; }
            QLabel#selectedProject { color: #edf5ff; font-weight: bold; }
            QLabel#selectionHint, QLabel#lobbyCaption { color: #aec1d9; }
            QLabel#projectCenterStatus { color: #ffcf86; }
            QLabel#currentBaseline { background: #2b2822; color: #f5d499; border: 1px solid #514330;
                                     border-radius: 6px; padding: 7px; }
            QWidget#lobbyRail { background: #0c131d; border-right: 1px solid #23354a; }
            QLabel#lobbyLocation { background: #173936; color: #74e2cf; border-radius: 6px;
                                   font-weight: bold; padding: 9px; }
            QWidget#selectionCard { background: #182331; border: 1px solid #2a3b51; border-radius: 9px; }
            QLineEdit, QListView, QPlainTextEdit, QComboBox, QPushButton {
                color: #e6effb; background: #162230; border: 1px solid #354862;
                border-radius: 5px; padding: 5px;
                selection-color: white; selection-background-color: #315889;
            }
            QComboBox QAbstractItemView { background: #182331; color: #eef5ff;
                                          selection-background-color: #315889; }
            QPushButton { background: #203145; padding: 6px 9px; }
            QPushButton:hover { background: #2b4160; }
            QPushButton#createTypedProject:enabled { color: #09332d; background: #76e2ce; font-weight: bold; }
            QPushButton#switchRegisteredProject:enabled { color: #11243a; background: #99c6ff; font-weight: bold; }
            QPushButton:disabled { background: #192534; color: #8494aa; border-color: #2b3a4c; }
            QPushButton:focus, QLineEdit:focus, QComboBox:focus, QListView:focus { border: 1px solid #86bafb; }
        """)
        shell = QHBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self.rail = QWidget()
        self.rail.setObjectName("lobbyRail")
        self.nav = QVBoxLayout(self.rail)
        self.nav.setContentsMargins(12, 16, 12, 16)
        brand = QLabel("驾驶舱")
        brand.setObjectName("brand")
        self.nav.addWidget(brand)
        self.nav.addSpacing(20)
        self.nav.addWidget(QLabel("工作空间"))
        location = QLabel("项目大厅")
        location.setObjectName("lobbyLocation")
        self.nav.addWidget(location)
        self.connections = QPushButton("连接与恢复")
        self.connections.setObjectName("openConnections")
        self.connections.setAutoDefault(False)
        self.nav.addWidget(self.connections)
        self.top = QHBoxLayout()
        self.nav.addStretch()
        shell.addWidget(self.rail)
        self.content = QVBoxLayout()
        self.content.setContentsMargins(16, 12, 16, 12)
        self.content.setSpacing(8)
        shell.addLayout(self.content, 1)
        self.footer = QHBoxLayout()
        self.demo = QPushButton("体验示例")
        self.demo.setObjectName("openDemoExample")
        self.demo.setAutoDefault(False)
        self.demo.setToolTip("可选：打开内置演示工程，不影响本机真实工程；新建或接管工程无需先体验示例。")
        self.nav.addWidget(self.demo)
        self.caption = QLabel("仅显示本机已登记的工程")
        self.caption.setObjectName("lobbyCaption")

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        narrow = self.width() < max(1030, self.fontMetrics().height() * 58)
        self.caption.setVisible(self.width() >= 820)
        if self.rail.isHidden() != narrow:
            if narrow:
                self.footer.insertWidget(0, self.demo)
                self.top.insertWidget(1, self.connections)
            else:
                self.nav.insertWidget(self.nav.count() - 1, self.connections)
                self.nav.addWidget(self.demo)
            self.rail.setVisible(not narrow)


class PersonalCockpit(QObject):
    """Keep the previous window and selection until its replacement opens successfully."""

    def __init__(self, demo: Path, prepare_demo: Callable[[], None], examples: Path | None = None) -> None:
        super().__init__()
        self.demo = demo.absolute()
        self.examples = examples
        self.prepare_demo = prepare_demo
        self.workspace: Path | None = None
        self.engine: QQmlApplicationEngine | None = None
        self.bridge: PmCockpitBridge | None = None
        self._choosing = False
        self._report: QDialog | None = None

    def _current_id(self) -> str:
        if self.engine is None:
            return ""
        return str(self.engine.rootObjects()[0].property("currentProjectId") or "")

    def _current(self, project: CenterProject) -> bool:
        return self.workspace == project.root and self._current_id() == project.project_id

    @Slot()
    def _close_report(self) -> None:
        if self._report is not None:
            self._report.close()
            self._report.deleteLater()
            self._report = None

    def _handoff(self, project: CenterProject) -> dict[str, Any]:
        if (project.status != "已接管" or project not in center_projects()
                or personal_state_root(project.root) != project.slot):
            raise ValueError("工程登记已改变，请重新核对。")
        if self._current(project) and self.bridge is not None:
            return self.bridge.project_handoff(project.project_id)
        return AgentOnboardService(project.root).build_handoff(
            project.project_id, cli_argv=installed_cli_argv(str(project.root), str(project.root)),
            selected_team=project.team_project, selected_slot=project.slot,
        )

    def _read_project(self, project: CenterProject) -> dict[str, Any]:
        identity = self._handoff(project)["binding_identity"]
        report = AgentOnboardService(project.root).onboard(project_id=project.project_id, expect_identity=identity)
        data = report["project"]
        if (data["project_id"] != project.project_id or Path(data["project_root"]) != project.folder
                or data["binding_identity"] != identity
                or (data["source"] == "personal-workspace") == project.team_project):
            raise ValueError("当前工程与报告身份不符。")
        return report

    def _show_report(self, parent: QDialog | None = None, project: CenterProject | None = None,
                     report: dict[str, Any] | None = None) -> None:
        # First takeover opens a non-blocking reader. Manual viewing belongs to the current picker.
        self._close_report()
        reader = QDialog(parent)
        reader.setWindowTitle("只读体检报告")
        reader.setObjectName("onboardReport")
        reader.resize(810, 585)
        layout = QVBoxLayout(reader)
        notice = QLabel()
        notice.setObjectName("reportBaseline")
        notice.setTextFormat(Qt.TextFormat.PlainText)
        notice.setWordWrap(True)
        layout.addWidget(notice)
        body = QPlainTextEdit()
        body.setObjectName("reportMarkdown")
        body.setAccessibleName("驾驶舱入门体检报告")
        body.setReadOnly(True)
        layout.addWidget(body)
        try:
            if project is None:
                project, = [item for item in center_projects() if self._current(item)]
            if not self._current(project):
                raise ValueError("请选择当前工程")
            if report is None:
                report = self._read_project(project)
            if self._handoff(project)["binding_identity"] != report["project"]["binding_identity"]:
                raise ValueError("报告身份已改变")
            state = baseline_status(project.root)
            guidance = {
                NO_GIT: "可查看报告、澄清需求和准备草稿。暂不能开隔离工位。独立个人工程可在工程中心另行确认转为受管 Git 工程。",
                NO_COMMIT: "暂不能开隔离工位。请本人在本地 Git 工具中逐项核对文件和暂存区，排除敏感及无关文件后单独确认首次提交。",
                HAS_COMMIT: "执行仍须满足原工单、审批和工位条件。",
            }.get(state, "请先核对原控制根与 Git 状态，暂不进入施工。")
            if state != HAS_COMMIT and report["project"]["has_git"]:
                guidance += "  §5 的 Git 检查仅表示检测到仓库标记。"
            notice.setText(f"原控制根 · {state}。{guidance}  查看报告不授权 Agent 开工。")
            body.setPlainText(render_report(report))
        except (OSError, RuntimeError, ValueError):
            if isinstance(parent, ConnectionRecoveryDialog):
                parent.show_unknown("当前工程身份或原账本未核验。请返回项目大厅重新核对。")
            notice.setText("请在原工程重新核验。")
            body.setPlainText(unavailable_report("当前工程身份或原账本无法核验"))
        close = QPushButton("关闭")
        close.clicked.connect(reader.accept)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
        if parent is None:
            self._report = reader
            reader.show()
        else:
            _exec_picker(reader)

    def open_folder(
        self, folder: Path, *, restore: bool = False, reload: bool = False,
        reattach: bool = False, selected_project_id: str = "",
    ) -> None:
        if not folder.is_absolute() or not folder.is_dir():
            raise ValueError(f"请选择存在的工程目录：{folder}")
        example = folder == self.demo or (self.examples is not None and is_archived_example(folder, self.examples))
        if example:
            validate_example(folder)
        folder = folder.resolve()
        project_id = selected_project_id
        if not example:
            owner = enclosing_personal_workspace(folder)
            if owner is not None:
                slot = personal_state_root(owner)
                member = local_member_for_path(owner, slot, folder) if slot is not None else None
                if member is None:
                    raise ValueError(f"请先从原工作空间打开并登记此工程：{owner}")
                folder, project_id = owner, member.project_id
        if self.workspace == folder and not reload:
            if not example and personal_state_root(folder) is None:
                raise ValueError("当前工程登记无法核验，请到工程中心重新核对。")
            if project_id and self.engine is not None:
                cast(Any, self.engine.rootObjects()[0]).selectRegisteredProject(project_id)
                if self._current_id() != project_id:
                    raise ValueError("原窗口无法定位所选工程。")
                self._close_report()
            return
        if self.bridge and self.bridge.pending_tasks():
            raise RuntimeError("当前工程正在处理任务，请稍后再打开另一个工程。")
        # Confirm directory access before registering it or replacing the remembered path.
        with os.scandir(folder) as entries:
            next(entries, None)
        if not example:
            if restore:
                if personal_state_root(folder) is None:
                    raise ValueError("请确认要打开的本地工程目录。")
            else:
                register_personal_workspace(folder, reattach=reattach)

        store = ContinuityStore(folder)
        try:
            store.require_current_desktop_format()
        finally:
            store.close_read_snapshot()

        engine = QQmlApplicationEngine()
        bridge = build_cockpit_bridge(str(folder), control_root=str(folder))
        registration = LocalWorkspaceRegistration(folder, allowed=not example)
        registration.setParent(engine)
        engine.rootContext().setContextProperty("localWorkspaceRegistration", registration)
        update_bridge = UpdateCheckBridge(str(folder), engine)
        engine.rootContext().setContextProperty("updateCheckBridge", update_bridge)
        try:
            snapshot = bridge.loadSnapshot()["snapshot"]
            if not snapshot["projects"]:
                notices = snapshot.get("notices") or ["无法读取该工程。"]
                raise ValueError(str(notices[0]))
            engine.rootContext().setContextProperty("pmCockpitBridge", bridge)
            engine.rootContext().setContextProperty("personalWorkspacePicker", self)
            engine.rootContext().setContextProperty("personalWorkspacePath", str(folder))
            engine.rootContext().setContextProperty("initialPersonalProjectId", project_id)
            qml = Path(__file__).with_name("qml") / "boss_main.qml"
            engine.load(QUrl.fromLocalFile(str(qml)))
            if not engine.rootObjects():
                raise RuntimeError("驾驶舱界面未能打开。")
            window = engine.rootObjects()[0]
            # Seed the verified snapshot immediately; never accept QML fallback to the first row.
            window.setProperty("snapshot", snapshot)
            if project_id and window.property("currentProjectId") != project_id:
                raise ValueError("未能在新窗口定位所选工程，已保留原窗口。")
            bridge.open_studio_window()
        except Exception:
            shutdown_cockpit(engine, bridge)
            raise
        if self.engine is not None and self.bridge is not None:
            # No GUI events were dispatched between the pending-work check and this handoff.
            if not shutdown_cockpit(self.engine, self.bridge):
                shutdown_cockpit(engine, bridge)
                raise RuntimeError("原工程仍有任务在结束，请稍后重试。")
        self._close_report()
        self.engine, self.bridge, self.workspace = engine, bridge, folder
        cast(Any, window).currentProjectIdChanged.connect(self._close_report)
        cast(Any, window).closing.connect(self._close_report)
        _safe_record_runtime_locator()
        try:
            write_workspace_preference(str(folder))
        except (OSError, UnicodeError) as error:
            engine.rootObjects()[0].setProperty("actionAlert", f"工程已打开，但下次启动的位置未能保存：{error}")

    @Slot()
    def chooseWorkspace(self) -> None:
        # Leave the QML button's call stack before its window can be replaced.
        if not self._choosing:
            self._choosing = True
            QTimer.singleShot(0, self.choose_folder)

    def _new_project(
        self, parent: QDialog, *, previous: Path | None, previewed: Path | None,
    ) -> tuple[str, Path] | None:
        # Only open_folder's successful window handoff establishes the numbering workspace.
        # A failed restore and a lobby preview still guard against nesting inside those folders.
        opened = self.workspace
        workspace = project_workspace_for_parent(opened.parent) if opened else None
        protected = tuple(path for path in (opened, previous, previewed) if path is not None)

        def default_parent(stack: str) -> Path:
            if workspace is not None:
                return Path(resolve_project_destination(str(workspace), stack))
            return Path.home() / "Projects"

        dialog = QDialog(parent)
        dialog.setWindowTitle("新建工程")
        dialog.setMinimumWidth(480)
        form = QFormLayout(dialog)
        normal_spacing = form.verticalSpacing()
        stack_picker = QComboBox()
        stack_picker.setObjectName("newProjectType")
        stack_picker.setAccessibleName("工程类型")
        stack_picker.addItem("选择工程类型…", "")
        stack_picker.addItem("Python", "python")
        stack_picker.addItem("PLC", "plc")
        form.addRow("工程类型", stack_picker)
        name = QLineEdit()
        name.setAccessibleName("工程名称")
        form.addRow("工程名称", name)
        location = QLineEdit()
        location.setAccessibleName("存放目录")
        row = QHBoxLayout()
        row.addWidget(location)
        browse = QPushButton("选择目录…")
        row.addWidget(browse)
        form.addRow("存放目录", row)
        scope = QLabel()
        scope.setObjectName("newProjectNumberingRoot")
        scope.setTextFormat(Qt.TextFormat.PlainText)
        scope.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        scope.setWordWrap(True)
        form.addRow(scope)
        message = QLabel()
        message.setObjectName("newProjectMessage")
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow(message)
        buttons = QHBoxLayout()
        source = QPushButton("查看规范来源…")
        source.setAutoDefault(False)
        buttons.addWidget(source)
        recheck = QPushButton("重新核验")
        recheck.setAutoDefault(False)
        buttons.addWidget(recheck)
        buttons.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(dialog.reject)
        buttons.addWidget(cancel)
        create = QPushButton("创建并打开")
        create.setDefault(True)
        buttons.addWidget(create)
        form.addRow(buttons)
        created = None
        manual_parent = False

        def show_source() -> None:
            reader = QDialog(dialog)
            reader.setWindowTitle("PLC 规范来源与核验结果")
            reader.resize(460, 210)
            layout = QVBoxLayout(reader)
            body = QPlainTextEdit()
            body.setAccessibleName("PLC 规范来源与核验结果")
            body.setReadOnly(True)
            body.setPlainText(source.accessibleDescription())
            layout.addWidget(body)
            close = QPushButton("关闭")
            close.clicked.connect(reader.accept)
            layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
            _exec_picker(reader)

        def show_error(error: Exception) -> None:
            if not isinstance(error, _PlcPreviewError):
                message.setText(str(error))
                return
            # Budget both lines at the minimum width. Wider fonts need a separate
            # line for the cause; only the identifier can be shortened (full in reader).
            metrics = message.fontMetrics()
            margins = form.contentsMargins()
            width = dialog.minimumWidth() - margins.left() - margins.right()
            action = "请核对本地绑定和适用项后重新核验。"
            text = f"{error}\n{error.problem}。{action}"
            if any(metrics.horizontalAdvance(line) > width for line in text.splitlines()):
                reason, _, identifier = error.problem.partition(" · ")
                if identifier:
                    budget = width - metrics.horizontalAdvance(f"。{action}")
                    identifier = metrics.elidedText(identifier, Qt.TextElideMode.ElideRight, budget) + "。"
                text = f"{error.requirement}\n{error.status} · {reason}\n{identifier}{action}"
                form.setVerticalSpacing(0)
            else:
                form.setVerticalSpacing(3)
            # QFormLayout's minimum assumes a one-line path. A wrapped path would
            # otherwise take height from the last line of guidance at larger sizes.
            scope.setMinimumHeight(scope.heightForWidth(width))
            message.setText(text)
            message.setMinimumHeight(message.heightForWidth(width))
            source.setAccessibleDescription(error.details)
            source.show()
            recheck.show()
            create.setEnabled(False)

        def browse_parent() -> None:
            chosen = QFileDialog.getExistingDirectory(dialog, "选择工程存放目录", location.text())
            if chosen:
                # Choosing the suggested path explicitly may leave the field text unchanged.
                with QSignalBlocker(location):
                    location.setText(chosen)
                edit_parent()

        def creation_inputs() -> tuple[Path, str, str, str, str, WorkbenchUseCases, str]:
            directory = Path(location.text().strip())
            project_name = name.text().strip()
            stack = str(stack_picker.currentData() or "")
            if workspace is None and not manual_parent:
                scope.setText("尚未确定工作区，编号范围待确认。")
                raise ValueError("请点「选择目录…」或填写独立的存放目录，再预览工程编号。")
            root = workspace or project_workspace_for_parent(directory) or directory
            scope.setText(f"编号范围：{root}" if root.is_absolute() else "请选择存放目录以核对编号范围。")
            if not stack:
                raise ValueError("请选择工程类型。")
            if not project_name or not directory.is_absolute():
                raise ValueError("请输入工程名称并选择已存在的存放目录。")
            if not directory.is_dir() and not (
                workspace and root.is_dir() and directory == default_parent(stack) and not directory.exists()
            ):
                raise ValueError("存放目录不存在。请点「选择目录…」新建或选择已有目录。")
            directory = require_safe_workspace_path(Path(directory.anchor), directory, label="存放目录")
            if not directory.is_relative_to(root) or root == Path(root.anchor) or root == Path.home():
                raise ValueError("无法在原编号范围内核号，请选择工作区内的工程存放目录。")
            if any(directory.is_relative_to(project) for project in protected):
                raise ValueError("不能在已有工程内新建，请选择该工程的上级目录。")
            # Keep the destination reachable by the same four-level scan used to allocate the ID.
            parts = directory.relative_to(root).parts
            if len(parts) > 4 or any(unfindable_project_folder(part) for part in parts):
                raise ValueError("此目录超出编号扫描范围，请改选工作区内可扫描的目录。")
            scanner = ProjectScanner(str(root))
            for folder in (directory, *directory.parents):
                if folder.is_dir() and scanner.try_identify_project(str(folder)) is not None:
                    raise ValueError("不能在已有工程内新建，请选择该工程的上级目录。")
                if folder == root:
                    break
            template_service = make_template_service(str(directory))
            available = template_service.list_templates() if template_service else []
            mode = DEFAULT_PLC_MODE if stack == "plc" else ""
            template = get_template_name(stack, mode, available=available)
            if template not in available:
                raise ValueError(f"当前没有 {stack_picker.currentText()} 可用模板（需要 {template}）。")
            prerequisite = ""
            if stack == "plc":
                report = inspect_project_specifications(directory, frozenset({"plc"}))
                if report["verification"] != "verified":
                    raise _PlcPreviewError(template, report)
                prerequisite = "\nPLC 规范 " + "、".join(
                    f"{spec['spec_id']} {spec['version']}" for spec in report["applicable"]
                )
            projects = ProjectService(str(root))
            business_line = "DJ" if stack == "plc" else "SW"
            code = projects.generate_project_code(business_line)
            destination = Path(resolve_project_destination(str(root), stack, str(directory)))
            target = destination / project_folder_name(code, project_name)
            if enclosing_personal_workspace(target) is not None:
                raise ValueError("此目录属于已接管工作空间，请先核对原登记并选择独立的存放目录。")
            projects.check_project_destination(code, str(target))
            return directory, project_name, stack, business_line, code, WorkbenchUseCases(
                projects, template_service=template_service,
            ), f"模板 {template}\n创建位置 {target}{prerequisite}"

        def show_preview() -> None:
            scope.clear()
            scope.setMinimumHeight(0)
            message.setMinimumHeight(0)
            form.setVerticalSpacing(normal_spacing)
            message.setWordWrap(True)
            source.hide()
            source.setAccessibleDescription("")
            recheck.hide()
            try:
                if not manual_parent:
                    suggested = default_parent(str(stack_picker.currentData() or "python"))
                    with QSignalBlocker(location):
                        location.setText("" if any(suggested.is_relative_to(p) for p in protected) else str(suggested))
                *_, preview = creation_inputs()
            except (OSError, ValueError, RuntimeError) as error:
                show_error(error)
                create.setEnabled(False)
            else:
                message.setText(preview)
                create.setEnabled(True)
            message.setToolTip(message.text())
            scope.setToolTip(scope.text())

        def edit_parent() -> None:
            nonlocal manual_parent
            manual_parent = True
            show_preview()

        def create_project() -> None:
            nonlocal created
            message.setToolTip("")
            try:
                require_owner_session()
                directory, project_name, stack, business_line, code, use_cases, preview = creation_inputs()
                if message.text() != preview:
                    show_preview()
                    return
                mode = DEFAULT_PLC_MODE if stack == "plc" else ""
                outcome = use_cases.create_project(code, project_name, stack, mode, business_line, str(directory))
            except (OSError, ValueError, RuntimeError) as error:
                show_error(error)
                return
            if not outcome.success or not outcome.payload:
                message.setText(outcome.message)
                return
            created = outcome.payload["project_id"], Path(outcome.payload["path"])
            dialog.accept()

        browse.clicked.connect(browse_parent)
        source.clicked.connect(show_source)
        recheck.clicked.connect(show_preview)
        stack_picker.currentIndexChanged.connect(show_preview)
        name.textChanged.connect(show_preview)
        location.textChanged.connect(edit_parent)
        create.clicked.connect(create_project)
        show_preview()
        name.setFocus()
        _exec_picker(dialog)
        return created

    def choose_folder(self, previous: Path | None = None, problem: str = "") -> bool:
        self._choosing = True
        try:
            dialog = QDialog()
            dialog.setWindowTitle("工程中心")
            dialog.setObjectName("projectCenter")
            screen = dialog.screen().availableGeometry()
            dialog.resize(min(1120, screen.width() - 40), min(690, screen.height() - 64))
            dialog.setMinimumWidth(725)
            shell = QVBoxLayout(dialog)
            shell.setContentsMargins(0, 0, 0, 0)
            lobby = _Lobby()
            shell.addWidget(lobby)
            layout = lobby.content
            entry = QLineEdit(lobby)
            entry.setObjectName("projectDirectory")

            top = lobby.top
            current_label = QLabel()
            current_label.setObjectName("currentProject")
            current_label.setTextFormat(Qt.TextFormat.PlainText)
            current_label.setWordWrap(True)
            top.addWidget(current_label, 1)
            read_report = QPushButton("查看当前工程体检报告")
            read_report.setObjectName("viewOnboardReport")
            top.addWidget(read_report)
            layout.addLayout(top)

            heading = QHBoxLayout()
            title_label = QLabel("项目大厅")
            title_label.setObjectName("lobbyTitle")
            heading.addWidget(title_label)
            heading.addSpacing(6)
            heading.addWidget(lobby.caption)
            heading.addStretch()
            submit = QPushButton("接管本地目录…")
            submit.setObjectName("takeOverExistingProject")
            submit.setAccessibleName("打开已有工程／接管…")
            create = QPushButton("新建工程…")
            create.setObjectName("createTypedProject")
            heading.addWidget(submit)
            heading.addWidget(create)
            layout.addLayout(heading)

            columns = QHBoxLayout()
            columns.setSpacing(12)
            layout.addLayout(columns, 1)
            registry = QVBoxLayout()
            browser = ProjectBrowser()
            picker = browser.picker
            registry.addWidget(browser, 1)
            baseline = QLabel()
            baseline.setObjectName("currentBaseline")
            baseline.setTextFormat(Qt.TextFormat.PlainText)
            baseline.setWordWrap(True)
            registry.addWidget(baseline)
            columns.addLayout(registry, 3)
            card = QWidget()
            card.setObjectName("selectionCard")
            preview_panel = QVBoxLayout(card)
            preview_panel.setContentsMargins(12, 10, 12, 10)
            preview_panel.setSpacing(6)
            columns.addWidget(card, 2)
            preview_panel.addWidget(QLabel("工程预览"))
            selected_label = QLabel()
            selected_label.setObjectName("selectedProject")
            selected_label.setTextFormat(Qt.TextFormat.PlainText)
            selected_label.setWordWrap(True)
            preview_panel.addWidget(selected_label)
            detail = QLabel()
            detail.setTextFormat(Qt.TextFormat.PlainText)
            detail.setWordWrap(True)
            detail.setObjectName("projectCenterDetail")
            preview_panel.addWidget(detail)
            hint = QLabel()
            hint.setObjectName("selectionHint")
            hint.setWordWrap(True)
            preview_panel.addWidget(hint)

            preview_panel.addWidget(QLabel("规范来源与核验"))
            spec_detail = QPlainTextEdit()
            spec_detail.setObjectName("projectCenterSpecifications")
            spec_detail.setAccessibleName("规范来源与核验")
            spec_detail.setReadOnly(True)
            spec_detail.setMinimumHeight(46)
            preview_panel.addWidget(spec_detail, 2)
            preview_panel.addWidget(QLabel("交接状态与下一步"))
            handoff_detail = QPlainTextEdit()
            handoff_detail.setObjectName("projectCenterHandoff")
            handoff_detail.setAccessibleName("交接状态与下一步")
            handoff_detail.setReadOnly(True)
            handoff_detail.setMinimumHeight(52)
            preview_panel.addWidget(handoff_detail, 3)
            switch = QPushButton("进入工程")
            switch.setObjectName("switchRegisteredProject")
            preview_panel.addWidget(switch)
            project_actions = QHBoxLayout()
            copy_entry = QPushButton("复制 Agent 入门入口")
            copy_entry.setObjectName("copyCenterOnboard")
            refresh_checks = QPushButton("重新核验")
            refresh_checks.setObjectName("refreshProjectChecks")
            project_actions.addWidget(copy_entry, 1)
            project_actions.addWidget(refresh_checks)
            preview_panel.addLayout(project_actions)
            recover = QPushButton("转为受管 Git 工程…")
            recover.setObjectName("recoverGitBinding")
            preview_panel.addWidget(recover)
            lifecycle_actions = QHBoxLayout()
            detach = QPushButton("解除接管…")
            detach.setObjectName("detachRegisteredProject")
            archive = QPushButton("移出列表…")
            archive.setObjectName("archiveInactiveProject")
            lifecycle_actions.addWidget(detach, 1)
            lifecycle_actions.addWidget(archive, 1)
            preview_panel.addLayout(lifecycle_actions)
            path_label = QLabel("工程目录")
            row = QHBoxLayout()
            row.addWidget(path_label)
            entry.setAccessibleName("工程目录")
            path_label.setBuddy(entry)
            initial = previous or self.workspace
            if initial is not None:
                entry.setText(str(initial))
                entry.selectAll()
            row.addWidget(entry, 1)
            browse = QPushButton("选择目录…")
            row.addWidget(browse)
            layout.addLayout(row)
            if self.examples is not None:
                try:
                    older = previous_examples(self.examples, self.demo)
                except OSError as error:
                    older = []
                    problem = f"{problem} 无法列出已有示例：{error}".strip()
                if older:
                    layout.addWidget(QLabel("已有版本的示例（选中后点“打开已有工程”）"))
                    chooser = QComboBox()
                    chooser.setAccessibleName("已有版本的示例")
                    chooser.addItem("选择已有示例…")
                    for folder in older:
                        chooser.addItem(str(folder), str(folder))
                    chooser.activated.connect(lambda index: entry.setText(chooser.itemData(index) or ""))
                    layout.addWidget(chooser)
            status = QLabel(problem)
            status.setObjectName("projectCenterStatus")
            status.setTextFormat(Qt.TextFormat.PlainText)
            status.setWordWrap(True)
            layout.addWidget(status)
            actions = lobby.footer
            demo = lobby.demo
            bind_vault = QPushButton("绑定只读规范库…")
            bind_vault.setObjectName("bindProjectSpecVault")
            actions.addWidget(bind_vault)
            actions.addStretch()
            cancel = QPushButton("取消")
            actions.addWidget(cancel)
            cancel.setDefault(True)
            layout.addLayout(actions)

            def selected() -> CenterProject | None:
                return cast(CenterProject | None, picker.currentData())

            preview_report: dict[str, Any] | None = None

            def can_read(project: CenterProject) -> bool:
                # A registered team root is a container. Only its mapped projects have reports.
                return project.status == "已接管" and not (
                    project.project_id.startswith("LOCAL-") and (project.root / REGISTRY).is_file()
                )

            def refresh_projects(*, select_default: bool = True) -> None:
                projects = center_projects()
                matches = [item for item in projects if self._current(item)]
                current = matches[0] if len(matches) == 1 else None
                browser.populate(projects, current, initial, select_default=select_default)
                if self.workspace:
                    missing = "身份未核验"
                elif browser.rows:
                    missing = f"未打开（已有 {len(browser.rows)} 个已登记工程）"
                else:
                    missing = "未打开（尚无已登记工程）"
                title = next((row.title for row in browser.rows if row.project == current), missing)
                current_label.setText(f"当前工程    {title}" + (f"    {current.project_id}" if current else ""))
                readable = current is not None and can_read(current)
                read_report.setEnabled(readable)
                message = ""
                if current and readable and not current.team_project and current.root == current.folder:
                    state = baseline_status(current.root)
                    if state == NO_GIT:
                        message = ("当前工程尚无本地 Git。可先只读体检、保存本地草稿。建 Git 须本人另行确认。"
                                   "如需建立基线，请用 Git 工具首次提交后回来体检。")
                    elif state == NO_COMMIT:
                        message = ("当前工程尚无首次提交。请本人在 Git 工具核对范围并决定是否提交，"
                                   "再回来点「重新核验」并重新复制 Agent 入门入口。")
                    elif state != HAS_COMMIT:
                        message = "当前工程的 Git 或基线未核验，请先核对原目录。"
                baseline.setText(message)
                baseline.setVisible(bool(message))
                project_selected()

            def project_selected() -> None:
                project = selected()
                status.clear()
                with QSignalBlocker(entry):
                    entry.setText(str(project.folder) if project else "")
                show_project(project)

            def path_changed(path: str) -> None:
                folder = Path(path)
                matches = [index for index in range(1, picker.count()) if picker.itemData(index).folder == folder
                           and not browser.view.isRowHidden(index)]
                if picker.currentIndex() not in matches:
                    with QSignalBlocker(picker):
                        picker.setCurrentIndex(matches[0] if len(matches) == 1 else 0)
                    browser.highlight(picker.currentIndex())
                status.clear()
                show_project(selected())

            def unselected_detail() -> str:
                if not browser.rows:
                    return "尚无已登记工程。请点击「新建工程…」或「接管本地目录…」，也可点击「体验示例」（可选）。"
                if not browser.visible_count:
                    return "当前筛选无匹配登记。请点击「清除筛选」查看全部登记，或点击「接管本地目录…」「新建工程…」。"
                if self.workspace is None:
                    return "本窗口尚未打开工程。请从工程列表选择已登记工程预览，确认后点击「进入工程」。"
                return "请从工程列表选择要预览的登记，点击「进入工程」才会切换。"

            def show_project(project: CenterProject | None) -> None:
                nonlocal preview_report
                preview_report = None
                selected_label.setText("尚未选择工程" if project is None else
                                       f"已选 · {browser.rows[picker.currentIndex() - 1].title}\n{project.project_id}")
                active = project is not None and project.status == "已接管"
                current = project is not None and self._current(project)
                if not active:
                    hint.setText("")
                elif current:
                    hint.setText("这是当前工程，可直接查看固定体检报告。")
                elif self.workspace is None:
                    hint.setText("这里只预览，本窗口尚未打开工程。点击「进入工程」后才会打开所选工程。")
                else:
                    hint.setText("这里只预览。进入成功后，新需求才归入所选工程，原工程仍保留接管状态。")
                recovery = project.recovery_state if project else ""
                switch.setEnabled(active)
                refresh_checks.setEnabled(active)
                copy_entry.setEnabled(active)
                detach.setEnabled(bool(project and not project.team_project and project.status != "已解除接管"))
                child = project is not None and project.folder != project.root
                archive.setEnabled(bool(project and not project.team_project and not child and project.status != "已接管"))
                already_managed_git = False
                if active and project is not None and not project.team_project and not child:
                    try:
                        already_managed_git = project.git_status == "已有 Git · 已受管"
                    except (OSError, RuntimeError, ValueError):
                        already_managed_git = False
                unavailable = recovery == "原绑定不可用"
                pending = recovery == "原登记待恢复"
                restored = recovery == "绑定已恢复，仍未接管"
                submit.setEnabled(not (unavailable or pending or restored and child))
                recover.setEnabled(not (
                    unavailable
                    or (restored and not child)
                    or already_managed_git
                    or bool(project and project.team_project)
                ))
                submit.setText("重新接管…" if project and project.status == "已解除接管" else "接管本地目录…")
                if project and project.status == "子登记不可用":
                    recover.setText("恢复子工程登记…")
                elif pending or unavailable:
                    recover.setText("恢复原绑定…")
                elif restored:
                    recover.setText("重新接管子工程…" if child else "恢复原绑定…（已完成）")
                elif already_managed_git:
                    recover.setText("已纳入受管 Git")
                else:
                    recover.setText("转为受管 Git 工程…")
                if project is None:
                    recover.setEnabled(bool(entry.text().strip()))
                    detail.setText(unselected_detail())
                    spec_detail.setPlainText("选择工程后核验适用规范。")
                    handoff_detail.setPlainText("选择工程后读取原账本。")
                    return
                if recovery == "原登记待恢复":
                    detail.setText("可恢复原绑定，不修改工程文件、Git 或原账本。")
                    hint.setText("检测到本地 Git。请先点击「恢复原绑定…」，完成后再另行确认重新接管。")
                    spec_detail.setPlainText("规范未核验。请先恢复原绑定。")
                    handoff_detail.setPlainText("交接状态未核验。请先恢复原绑定。")
                    return
                if recovery == "原绑定不可用":
                    detail.setText("当前工程或 Git 身份无法核验。原登记和记录已保留。")
                    hint.setText("原目录或 Git 身份与登记不符，不会自动重绑或切到其他工程；请核对原目录或点击「移出列表…」。")
                    spec_detail.setPlainText("规范未核验。请核对原工程。")
                    handoff_detail.setPlainText("交接状态未核验。请核对原工程。")
                    return
                if recovery == "绑定已恢复，仍未接管":
                    detail.setText("原记录保留。此时不会打开工程，Agent 也不能入门。")
                    hint.setText("Git 绑定已恢复，仍未接管。请点击「重新接管子工程…」确认。" if child else
                                 "Git 绑定已恢复，仍未接管。核对原目录和登记编号后，点击「重新接管…」才会恢复接管并打开。")
                    spec_detail.setPlainText("规范未核验。请再次确认重新接管。")
                    handoff_detail.setPlainText("交接状态未核验。请再次确认重新接管。")
                    return
                if project.status == "已解除接管" and not project.team_project:
                    if not project.folder.is_dir():
                        submit.setEnabled(False)
                        recover.setEnabled(False)
                        detail.setText("已解除接管  ·  原工程目录不存在或无法访问")
                        hint.setText("原目录缺失或无法访问，原登记与记录已保留，暂不能重新接管。请先核对原目录，或点击「移出列表…」。")
                        spec_detail.setPlainText("规范未核验。原工程目录不存在或无法访问。")
                        handoff_detail.setPlainText("交接状态未核验。原工程目录不存在或无法访问。")
                        copy_entry.setEnabled(False)
                        switch.setEnabled(False)
                        return
                    try:
                        git_status = project.git_status
                        detail.setText(f"{project.status}  ·  {git_status}")
                    except (OSError, RuntimeError, ValueError):
                        detail.setText("已解除接管  ·  Git 状态未核验。")
                    hint.setText("此工程已解除接管，原登记与记录已保留。核对原目录和登记编号后，点击「重新接管…」才会恢复接管并打开。")
                    spec_detail.setPlainText("规范未核验。此工程已解除接管，请核对原登记后点击「重新接管…」。")
                    handoff_detail.setPlainText("交接状态未核验。此工程已解除接管，请核对原登记后点击「重新接管…」。")
                    copy_entry.setEnabled(False)
                    switch.setEnabled(False)
                    return
                try:
                    git_status = project.git_status
                    detail.setText(f"{project.status}  ·  {git_status}")
                except (OSError, RuntimeError, ValueError):
                    detail.setText("Git 状态未核验。")
                if not can_read(project):
                    spec_detail.setPlainText("规范未核验。请选择可用的原工程。")
                    handoff_detail.setPlainText("交接状态未核验。请选择可用的原工程。")
                    copy_entry.setEnabled(False)
                    switch.setEnabled(False)
                    return
                try:
                    report = self._read_project(project)
                    approval_status = {
                        "PIN_REQUIRED": "工单批准口令已配置",
                        "BLOCKED": "工单审批设置不可用",
                        "LEGACY_CONFIRMATION": "工单沿用原确认方式",
                    }.get(report["project"]["approval_readiness"], "工单审批设置未核验")
                    detail.setText(f"{detail.text()}\n{approval_status}")
                    preview_report = report
                    if report["conflicts"]:
                        hint.setText("交接存在冲突，请先核对原记录。")
                        switch.setEnabled(False)
                        copy_entry.setEnabled(False)
                except (OSError, RuntimeError, ValueError):
                    hint.setText("原工程身份或账本未核验，请重新核对。")
                    spec_detail.setPlainText("原工程无法核验，适用规范未核验。")
                    handoff_detail.setPlainText("原工程无法核验，交接状态未核验。")
                    copy_entry.setEnabled(False)
                    switch.setEnabled(False)
                    return
                spec_detail.setPlainText(_specification_text(report["specifications"]))
                handoff_detail.setPlainText(_handoff_text(report))

            def open_report() -> None:
                # The header follows the open window, even when the list previews a different project.
                project = browser.current_project
                if project is None or not self._current(project) or not can_read(project):
                    status.setText("当前工程已改变，请重新打开工程中心核对。")
                    return
                self._show_report(dialog, project)

            def open_connections() -> None:
                # Never consult the preview, directory edit or the first row as a fallback.
                page = ConnectionRecoveryDialog(lobby)
                try:
                    all_projects = center_projects(include_archived=True)
                    projects = tuple(p for p in all_projects if not p.archived)
                    archived = tuple(p for p in all_projects if p.archived and not p.team_project)
                    if self.workspace is None and self.engine is None:
                        page.show_unknown("尚未进入工程。当前连接、营业与审批状态均未核验。")
                    else:
                        project, = [p for p in projects if self._current(p)]
                        if project != browser.current_project or not can_read(project) or self.bridge is None:
                            raise ValueError("当前工程未核验")
                        report = self._read_project(project)
                        github = self.bridge.property("githubIntegration")
                        connection = str(github.property("state")) if isinstance(github, QObject) else ""
                        if (report["read_only"] is not True or report["conflicts"] or not self._current(project)
                                or self._handoff(project)["binding_identity"] != report["project"]["binding_identity"]):
                            raise ValueError("原登记已改变")
                        page.show_current(project, report, connection)
                        page.report.clicked.connect(lambda: self._show_report(page, project))
                    page.show_detached(projects, archived=archived)
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    page.deleteLater()
                    page = ConnectionRecoveryDialog(lobby)
                    page.show_unknown("当前工程身份或原账本未核验。请返回项目大厅重新核对。")
                _exec_picker(page)

            def select_spec_vault() -> None:
                directory = QFileDialog.getExistingDirectory(dialog, "选择现有只读规范库")
                if not directory or not _confirmed(
                    dialog, "确认绑定只读规范库",
                    "当前用户如有其他工程，也会使用这份规范库。只在个人设置中保存来源；规范目录保持原样。",
                ):
                    return
                try:
                    require_owner_session()
                    bind_spec_vault(Path(directory))
                except SpecVaultError as error:
                    chosen = Path(directory).name or directory
                    status.setText(f"规范库无法绑定（所选目录「{chosen}」）：{error}")
                    return
                except (OSError, RuntimeError, ValueError):
                    status.setText("无法更新本机规范库设置。")
                    return
                project_selected()
                status.setText("已更新当前用户的只读规范库。")

            def copy_onboard() -> None:
                project = selected()
                if project is None or project.status != "已接管":
                    return
                try:
                    handoff = self._handoff(project)
                    if not preview_report or handoff["binding_identity"] != preview_report["project"]["binding_identity"]:
                        raise ValueError("所选登记已改变。")
                except (OSError, RuntimeError, ValueError):
                    show_project(project)
                    status.setText("无法核验所选工程的 Agent 入门入口。")
                    return
                clipboard = QApplication.clipboard()
                if clipboard is not None:
                    clipboard.setText(handoff["clipboard_text"])
                    status.setText(f"已复制 {project.project_id} 的新入口。")

            def switch_project() -> None:
                project = selected()
                if project is None or project.status != "已接管":
                    return
                try:
                    if (not preview_report or self._handoff(project)["binding_identity"]
                            != preview_report["project"]["binding_identity"]):
                        raise ValueError("所选工程已改变，请重新核验。")
                    self.open_folder(project.root if project.team_project else project.folder,
                                     restore=True, selected_project_id=project.project_id)
                except (OSError, RuntimeError, ValueError) as error:
                    show_project(project)
                    status.setText(f"切换失败：{error}")
                    return
                dialog.accept()

            def select_directory() -> None:
                folder = QFileDialog.getExistingDirectory(dialog, "选择工程目录", entry.text())
                if not folder:
                    return
                if folder == entry.text():
                    path_changed(folder)
                else:
                    entry.setText(folder)
                entry.setModified(True)

            def require_idle() -> None:
                if self.bridge and self.bridge.pending_tasks():
                    raise RuntimeError("当前工程仍在处理任务，请稍后再恢复绑定。")

            def restore_hidden(project: CenterProject) -> bool:
                if not project.archived:
                    return False
                require_owner_session()
                if _confirmed(
                    dialog, "确认恢复列表显示",
                    f"{project.project_id}\n{project.folder}\n\n"
                    "仅将原登记放回工程列表，不改变接管状态、Git 绑定或账本。",
                ):
                    require_idle()
                    if Path(entry.text()).resolve() != project.folder:
                        raise PersonalWorkspaceError("所选目录已变化，请重新核对。")
                    restore_project_listing(project)
                    refresh_projects(select_default=False)
                    for index in range(1, picker.count()):
                        if picker.itemData(index) == project:
                            picker.setCurrentIndex(index)
                            break
                    status.setText("已恢复列表显示。接管状态未改变，请核对原登记后继续。")
                return True

            def detached_git_preview(project: CenterProject) -> tuple[GitRebindPlan | ChildGitRecovery, bool] | None:
                if (project.team_project or project.status != "已解除接管"
                        or not os.path.lexists(project.folder / ".git")):
                    return None
                require_owner_session()
                require_idle()
                return project.detached_recovery()

            def confirm_original(
                project: CenterProject, plan: GitRebindPlan | ChildGitRecovery, bound: bool, title: str, action: str,
            ) -> bool:
                if not _confirmed(dialog, title, f"{project.project_id}\n{project.folder}\n\n{action}"):
                    return False
                require_idle()
                if (center_project_for_path(Path(entry.text())) != project
                        or project.detached_recovery() != (plan, bound)):
                    raise PersonalWorkspaceError("原登记或 Git 身份在确认后改变，请重新预览。")
                return True

            def resume_detached_root(project: CenterProject) -> bool:
                recovery = detached_git_preview(project)
                if recovery is None:
                    return False
                plan, bound = recovery
                if bound and isinstance(plan, GitRebindPlan):
                    if confirm_original(project, plan, True, "重新接管此工程？", "确认后打开原工程并读取原记录。"):
                        self.open_folder(project.folder, reattach=True, reload=True)
                        dialog.accept()
                else:
                    show_project(project)
                    status.setText("请使用工程中心可用的恢复按钮继续原登记。")
                return True

            def recover_detached_git(project: CenterProject) -> bool:
                recovery = detached_git_preview(project)
                if recovery is None:
                    return False
                plan, bound = recovery
                if bound:
                    if isinstance(plan, GitRebindPlan):
                        show_project(project)
                        status.setText("Git 绑定已恢复，请使用「重新接管…」。")
                    elif confirm_original(
                        project, plan, True, "重新接管此子工程？", "确认后从原父工作空间激活原子登记并读取原记录。",
                    ):
                        reattach_local_child(project.root, project.slot, project.project_id)
                        self.open_folder(project.folder, restore=True, reload=True, selected_project_id=project.project_id)
                        dialog.accept()
                    return True
                if not confirm_original(
                    project, plan, False, "确认恢复原绑定",
                    "只补原登记的 Git 绑定，保留工程文件、Git 与原账本。"
                    "恢复后仍为未接管状态，需本人再次确认重新接管。",
                ):
                    return True
                if isinstance(plan, GitRebindPlan):
                    recover_git_binding(plan)
                else:
                    recover_child_git(plan)
                refresh_projects()
                for index in range(1, picker.count()):
                    row = picker.itemData(index)
                    if row.folder == project.folder and row.slot == project.slot and row.project_id == project.project_id:
                        picker.setCurrentIndex(index)
                        break
                status.setText("绑定已恢复，仍未接管。请再次确认重新接管。")
                return True

            def submit_folder(example: bool = False, *, retry: _PendingOpen | None = None) -> None:
                try:
                    if example:
                        self.prepare_demo()
                        self.open_folder(self.demo)
                    else:
                        selected_folder = retry.folder if retry is not None else Path(entry.text())
                        if retry is None and self.examples is not None and is_archived_example(selected_folder, self.examples):
                            self.open_folder(selected_folder)
                        else:
                            require_owner_session()
                            project = center_project_for_path(selected_folder)
                            if retry is not None and project is not None:
                                raise ValueError("原登记需要单独恢复，请在工程中心核对。")
                            if project and (restore_hidden(project) or resume_detached_root(project)):
                                return
                            preview = preview_takeover(selected_folder)
                            registered_id = retry.checked_registration_id(preview) if retry is not None else ""
                            vault = {"ready": "规范库可读，待按工程核验", "unconfigured": "未绑定规范库"}.get(
                                preview.vault_status, "规范库不可读",
                            )
                            identity = preview.detected_id or "未检测到工程内编号，将使用本机登记编号"
                            records = ("确认后打开原工程，读取原记录。取消不改变当前登记状态。"
                                       if preview.resumes else "待只读体检核对交接记录。")
                            first = preview.registration is None and not preview.resumes
                            if first:
                                records = "确认后打开只读体检报告。不自动建库、提交或开工。取消不登记。"
                            action = "沿用原登记。" if registered_id else "在个人数据目录登记工程。"
                            git_state = baseline_status(preview.folder)
                            if not _confirmed(
                                dialog, "重新接管此工程？" if preview.resumes else "确认打开已有工程",
                                f"{preview.name} · {preview.stack}\n{preview.folder}\n{identity}\n\n"
                                f"{git_state}。{vault}。{records}\n"
                                f"{action}工程文件、Git 和工单保持原样。",
                            ):
                                return
                            if (preview_takeover(selected_folder) != preview
                                    or baseline_status(preview.folder) != git_state):
                                raise ValueError("工程或规范来源在预览后改变，请重新预览。")
                            if registered_id:
                                self.open_folder(preview.folder, restore=True, selected_project_id=registered_id)
                            else:
                                self.open_folder(preview.folder, reattach=preview.resumes, reload=preview.resumes)
                            if first:
                                self._show_report()
                except Exception as error:
                    show_project(selected())
                    status.setText(f"打开失败：{error}")
                    return
                dialog.accept()

            def new_project() -> None:
                if not create.isEnabled():
                    return
                previewed = selected()
                created = self._new_project(
                    dialog, previous=previous, previewed=previewed.folder if previewed else None,
                )
                if created is None:
                    return
                project_id, folder = created
                create.setEnabled(False)
                entry.setText(str(folder))
                identity = ""
                try:
                    identity = checkout_identity(folder)
                    self.open_folder(folder)
                except Exception as error:
                    # Selection changes clear the lobby status, so keep the receipt separate.
                    receipt = QLabel()
                    receipt.setObjectName("createdProjectReceipt")
                    receipt.setTextFormat(Qt.TextFormat.PlainText)
                    receipt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                    receipt.setWordWrap(True)
                    receipt.setText(f"工程已创建，窗口尚未打开。请保留编号和目录，勿重复新建。\n工程编号 {project_id}\n工程目录 {folder}")
                    layout.insertWidget(layout.indexOf(status), receipt)
                    create.hide()
                    try:
                        if not identity:
                            raise ValueError("无法核验创建时的目录身份。")
                        pending = _PendingOpen(project_id, folder, identity, personal_state_root(folder))
                    except (OSError, RuntimeError, ValueError) as verification:
                        status.setText(f"{error} 请保留原目录并核对原登记。{verification}")
                        return
                    guidance = "已有本机登记，打开时沿用原登记。" if pending.registration else "尚未登记，需本人确认接管原目录。"
                    status.setText(f"{error} {guidance}")

                    def reopen_created() -> None:
                        entry.setText(str(pending.folder))
                        submit_folder(retry=pending)

                    reopen = QPushButton("打开已建工程…")
                    reopen.setObjectName("reopenCreatedProject")
                    reopen.clicked.connect(reopen_created)
                    heading.addWidget(reopen)
                    return
                dialog.accept()

            def recover_project() -> None:
                try:
                    require_idle()
                    folder = Path(entry.text())
                    project = center_project_for_path(folder)
                    if project and (restore_hidden(project) or recover_detached_git(project)):
                        return
                    if project and project.status == "子登记不可用":
                        child = preview_child_git_recovery(project.root, project.project_id)
                        if not _confirmed(
                            dialog, "确认恢复子工程登记",
                            f"{child.project_id}\n{child.folder}\n\n"
                            "已核验原目录及编号。只更新原工作空间的子登记，保留原账本、Git 和工程文件。"
                            "恢复后可在原工作空间只读续办，并重新复制 Agent 入门入口。",
                        ):
                            return
                        recover_child_git(child)
                        self.open_folder(child.folder, restore=True, reload=True, selected_project_id=child.project_id)
                        dialog.accept()
                        return
                    plan = preview_git_conversion(folder)
                except (OSError, RuntimeError, ValueError) as error:
                    show_project(selected())
                    status.setText(f"无法预览恢复：{error}")
                    return
                binding = plan.binding
                action = {
                    "initialize": "当前独立工程无 Git。将在工程根写入一个空的本地 .git，再更新个人绑定。",
                    "bind": "当前工程已是独立 Git 根。只在原个人数据目录补记 Git 身份。",
                    "recover": "已核验原工程目录，此处新增了本地 Git。只在原个人数据目录恢复绑定。",
                }[plan.action]
                if not _confirmed(
                    dialog, "确认转为受管 Git 工程",
                    f"工程 {binding.project_id}\n{binding.root}\n\n{action}\n"
                    "保留原草稿、工单、断点、历史以及现有 Git 历史、配置、远端和钩子。\n\n"
                    "取消会保留当前状态。若初始化后中断，可在这里续办绑定。"
                    "转换后请重新复制 Agent 入门入口。基线提交和审批设置由本人另行准备。",
                ):
                    return
                try:
                    convert_git_binding(plan)
                except (OSError, RuntimeError, ValueError) as error:
                    status.setText(f"恢复未能确认：{error}")
                    return
                try:
                    self.open_folder(binding.root, restore=True, reload=True)
                except (OSError, RuntimeError, ValueError) as error:
                    status.setText(f"原绑定已恢复，窗口尚未打开。请重新打开本工程：{error}")
                    return
                dialog.accept()

            def detach_selected() -> None:
                project = selected()
                if project is None or project.team_project:
                    return
                if self.bridge and self.bridge.pending_tasks():
                    status.setText("当前工程仍在处理任务，请稍后再解除接管。")
                    return
                if not _confirmed(
                    dialog, "确认解除接管",
                    f"{project.project_id}\n{project.folder}\n\n{detach_impact(project)}\n"
                    "只解除本机驾驶舱关联，保留工程目录、Git、个人账本和历史。",
                ):
                    return
                try:
                    detach_project(project)
                    if self.workspace == project.root and project.folder == project.root:
                        if self.engine is not None and self.bridge is not None:
                            shutdown_cockpit(self.engine, self.bridge)
                        self._close_report()
                        self.engine = self.bridge = self.workspace = None
                        write_workspace_preference("")
                    elif self.workspace == project.root:
                        self.open_folder(project.root, restore=True, reload=True)
                except (OSError, RuntimeError, ValueError) as error:
                    status.setText(f"解除接管未能全部确认：{error}")
                    return
                # Keep the current marker, but never preview another project after detaching.
                refresh_projects(select_default=False)
                status.setText("已解除接管，工程和历史已保留。")

            def archive_selected() -> None:
                project = selected()
                if project is None or project.team_project or project.folder != project.root or project.status == "已接管":
                    return
                if not _confirmed(
                    dialog, "确认移出工程列表",
                    f"{project.project_id}\n{project.folder}\n\n"
                    "将此已解除或失效的登记从项目大厅列表中隐藏（本地账本与历史仍保留在个人数据目录，不删除任何文件）。\n"
                    "接管状态不变。可通过「接管本地目录…」选择原目录，确认恢复列表显示。",
                ):
                    return
                try:
                    archive_project(project)
                except (OSError, RuntimeError, ValueError) as error:
                    status.setText(f"移出列表未能确认：{error}")
                    return
                refresh_projects(select_default=False)
                status.setText("已移出工程列表，原记录已保留。")

            picker.currentIndexChanged.connect(project_selected)
            browser.filtered.connect(lambda: detail.setText(unselected_detail()) if selected() is None else None)
            entry.textChanged.connect(path_changed)
            bind_vault.clicked.connect(select_spec_vault)
            refresh_checks.clicked.connect(project_selected)
            read_report.clicked.connect(open_report)
            lobby.connections.clicked.connect(open_connections)
            copy_entry.clicked.connect(copy_onboard)
            switch.clicked.connect(switch_project)
            detach.clicked.connect(detach_selected)
            archive.clicked.connect(archive_selected)
            browse.clicked.connect(select_directory)
            create.clicked.connect(new_project)
            recover.clicked.connect(recover_project)

            def choose_takeover() -> None:
                project = selected()
                if not entry.text().strip() or (project and project.status == "已接管" and not entry.isModified()):
                    folder = QFileDialog.getExistingDirectory(dialog, "选择工程目录", entry.text())
                    if not folder:
                        return
                    entry.setText(folder)
                submit_folder()

            submit.clicked.connect(choose_takeover)
            demo.clicked.connect(lambda: submit_folder(True))
            cancel.clicked.connect(dialog.reject)
            refresh_projects()
            if selected() is None and initial:
                entry.setText(str(initial))
            if problem:
                status.setText(problem)
            if browser.rows:
                browser.search.setFocus()
            else:
                cancel.setFocus()
            return _exec_picker(dialog)
        finally:
            self._choosing = False


def run_personal_cockpit(demo: Path, prepare_demo: Callable[[], None], *, examples: Path | None = None) -> int:
    _safe_record_runtime_locator()
    app = QApplication.instance() or QApplication(sys.argv)
    QQuickStyle.setStyle("Basic")
    session = PersonalCockpit(demo, prepare_demo, examples)
    previous = read_workspace_preference()
    problem = ""
    if previous is not None:
        try:
            session.open_folder(previous, restore=True)
        except Exception as error:
            problem = f"上次工程未能打开：{error}"
    if session.engine is None and not session.choose_folder(previous, problem):
        return 0
    status = app.exec()
    if session.engine is not None and session.bridge is not None:
        if not shutdown_cockpit(session.engine, session.bridge):
            return status or 3
    return status
