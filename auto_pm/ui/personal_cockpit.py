"""Open the portable cockpit on a user-selected local workspace."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSignalBlocker, Qt, QTimer, QUrl, Slot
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
    baseline_status,
    center_project_for_path,
    center_projects,
    detach_impact,
    detach_project,
    preview_takeover,
)
from auto_pm.application.core.project_git_conversion import (
    convert_git_binding,
    preview_git_conversion,
    recover_git_binding,
)
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.project_specification import (
    SpecificationReport,
    inspect_project_specifications,
    specification_summary,
)
from auto_pm.application.core.studio_state_service import require_owner_session
from auto_pm.application.workbench_use_cases import WorkbenchUseCases
from auto_pm.domain.spec.core.vault import SpecVaultError, bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import (
    GitRebindPlan,
    PersonalWorkspaceError,
    enclosing_personal_workspace,
    personal_state_root,
    register_personal_workspace,
)
from auto_pm.infrastructure.runtime_locator import RuntimeLocatorError, record_runtime_locator
from auto_pm.ui.agent_handoff import installed_cli_argv
from auto_pm.ui.boss_qml_window import build_cockpit_bridge, shutdown_cockpit
from auto_pm.ui.cli.onboard_report import render_report, unavailable_report
from auto_pm.ui.cli.onboard_summary import checked_guidance
from auto_pm.ui.factories import make_template_service
from auto_pm.ui.local_workspace_registration import LocalWorkspaceRegistration
from auto_pm.ui.portable_examples import is_archived_example, previous_examples, validate_example
from auto_pm.ui.project_browser import ProjectBrowser
from auto_pm.ui.qml.bridges.pm_cockpit_bridge import PmCockpitBridge
from auto_pm.ui.qml.bridges.update_check_bridge import UpdateCheckBridge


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
        f"{spec['spec_id']} · {spec['version'] or '版本未知'}"
        for spec in report["applicable"]
    )
    if report["missing"]:
        lines.append("缺项 " + "、".join(report["missing"]))
    return "\n".join(lines)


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
            if mission["specification_verification"] == "unverified":
                lines.append("工单规范当前未核验")
    for entry in pointers["pending_scope_cards"]:
        lines.append(f"{entry['request_id']} · 范围卡第 {entry['revision']} 版")
    for entry in (*pointers["open_notes"], *pointers["open_triage_items"]):
        lines.append(f"{entry['request_id']} · 待澄清或分诊")
    lines.append("交接规范")
    lines.append(_specification_text(report["handoff_specifications"]))
    lines.append("当前任务与断点来自原账本。遗留会话记录供人工参考。")
    return "\n".join(lines)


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

    def _new_project(self, parent: QDialog, initial_parent: str) -> Path | None:
        dialog = QDialog(parent)
        dialog.setWindowTitle("新建工程")
        dialog.setMinimumWidth(480)
        form = QFormLayout(dialog)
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
        location = QLineEdit(initial_parent)
        location.setAccessibleName("存放目录")
        row = QHBoxLayout()
        row.addWidget(location)
        browse = QPushButton("选择目录…")
        row.addWidget(browse)
        form.addRow("存放目录", row)
        message = QLabel()
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setWordWrap(True)
        form.addRow(message)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(dialog.reject)
        buttons.addWidget(cancel)
        create = QPushButton("创建并打开")
        create.setDefault(True)
        buttons.addWidget(create)
        form.addRow(buttons)
        created = None

        def browse_parent() -> None:
            chosen = QFileDialog.getExistingDirectory(dialog, "选择工程存放目录", location.text())
            if chosen:
                location.setText(chosen)

        def creation_inputs() -> tuple[Path, str, str, str, str, WorkbenchUseCases, str]:
            directory = Path(location.text().strip())
            project_name = name.text().strip()
            stack = str(stack_picker.currentData() or "")
            if not stack:
                raise ValueError("请选择工程类型。")
            if not project_name or not directory.is_absolute() or not directory.is_dir():
                raise ValueError("请输入工程名称并选择已存在的存放目录。")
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
                    raise ValueError(f"模板 {template}。PLC 新建要求已核验的适用规范。{specification_summary(report)}。")
                prerequisite = "\nPLC 规范 " + "、".join(
                    f"{spec['spec_id']} {spec['version']}" for spec in report["applicable"]
                )
            projects = ProjectService(str(directory))
            business_line = "DJ" if stack == "plc" else "SW"
            code = projects.generate_project_code(business_line)
            destination = Path(resolve_project_destination(str(directory), stack, str(directory)))
            target = destination / project_folder_name(code, project_name)
            projects.check_project_destination(code, str(target))
            return directory, project_name, stack, business_line, code, WorkbenchUseCases(
                projects, template_service=template_service,
            ), f"模板 {template}\n创建位置 {target}{prerequisite}"

        def show_preview() -> None:
            try:
                *_, preview = creation_inputs()
            except (OSError, ValueError, RuntimeError) as error:
                message.setText(str(error))
                create.setEnabled(False)
            else:
                message.setText(preview)
                create.setEnabled(True)

        def create_project() -> None:
            nonlocal created
            try:
                require_owner_session()
                directory, project_name, stack, business_line, code, use_cases, preview = creation_inputs()
                if message.text() != preview:
                    show_preview()
                    return
                mode = DEFAULT_PLC_MODE if stack == "plc" else ""
                outcome = use_cases.create_project(code, project_name, stack, mode, business_line, str(directory))
            except (OSError, ValueError, RuntimeError) as error:
                message.setText(str(error))
                return
            if not outcome.success or not outcome.payload:
                message.setText(outcome.message)
                return
            created = Path(outcome.payload["path"])
            dialog.accept()

        browse.clicked.connect(browse_parent)
        stack_picker.currentIndexChanged.connect(show_preview)
        name.textChanged.connect(show_preview)
        location.textChanged.connect(show_preview)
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
            dialog.resize(960, 670)
            dialog.setMinimumWidth(725)
            dialog.setStyleSheet("""
                QDialog#projectCenter { background: #f0f4f3; color: #17363c; }
                #projectCenter QLabel { color: #23434a; }
                #projectCenter QLabel#currentProject { color: #08665f; font-weight: bold; }
                #projectCenter QLabel#selectedProject { font-weight: bold; color: #155b58; }
                #projectCenter QWidget#selectionCard { background: white; border: 1px solid #c9dbd8;
                                                        border-radius: 8px; }
                #projectCenter QLabel#selectionHint { color: #49646b; }
                #projectCenter QLineEdit, #projectCenter QListView, #projectCenter QPlainTextEdit,
                #projectCenter QComboBox, #projectCenter QPushButton {
                    color: #17363c; background: white; border: 1px solid #b9cfcb;
                    border-radius: 5px; padding: 5px;
                }
                #projectCenter QListView::item { padding: 7px; border-bottom: 1px solid #dce5e3; }
                #projectCenter QListView::item:selected { color: #104d46; background: #d9f2e9; }
                #projectCenter QPushButton:hover { background: #e2efed; }
                #projectCenter QPushButton#switchRegisteredProject:enabled { background: #11625f; color: white; }
                #projectCenter QPushButton:disabled { background: #e7edec; color: #657676; }
                #projectCenter QPushButton:focus, #projectCenter QLineEdit:focus { border: 1px solid #bf7219; }
            """)
            layout = QVBoxLayout(dialog)
            layout.setContentsMargins(18, 14, 18, 14)
            entry = QLineEdit(dialog)
            entry.setObjectName("projectDirectory")
            current_label = QLabel()
            current_label.setObjectName("currentProject")
            current_label.setTextFormat(Qt.TextFormat.PlainText)
            current_label.setWordWrap(True)
            layout.addWidget(current_label)
            columns = QHBoxLayout()
            layout.addLayout(columns, 1)
            browser = ProjectBrowser()
            picker = browser.picker
            columns.addWidget(browser, 5)
            card = QWidget()
            card.setObjectName("selectionCard")
            preview_panel = QVBoxLayout(card)
            preview_panel.setContentsMargins(14, 12, 14, 12)
            columns.addWidget(card, 4)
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
            preview_panel.addStretch()
            project_actions = QHBoxLayout()
            switch = QPushButton("进入工程")
            switch.setObjectName("switchRegisteredProject")
            detach = QPushButton("解除接管…")
            detach.setObjectName("detachRegisteredProject")
            project_actions.addWidget(switch)
            project_actions.addWidget(detach)
            project_actions.addStretch()
            preview_panel.addLayout(project_actions)
            panels = QHBoxLayout()
            spec_panel = QVBoxLayout()
            spec_panel.addWidget(QLabel("规范来源与核验"))
            spec_detail = QPlainTextEdit()
            spec_detail.setObjectName("projectCenterSpecifications")
            spec_detail.setAccessibleName("规范来源与核验")
            spec_detail.setReadOnly(True)
            spec_detail.setMaximumHeight(185)
            spec_panel.addWidget(spec_detail)
            spec_actions = QHBoxLayout()
            bind_vault = QPushButton("绑定只读规范库…")
            bind_vault.setObjectName("bindProjectSpecVault")
            refresh_checks = QPushButton("重新核验")
            refresh_checks.setObjectName("refreshProjectChecks")
            spec_actions.addWidget(bind_vault)
            spec_actions.addWidget(refresh_checks)
            spec_actions.addStretch()
            spec_panel.addLayout(spec_actions)
            spec_panel.addStretch()
            handoff_panel = QVBoxLayout()
            handoff_panel.addWidget(QLabel("交接状态与下一步"))
            handoff_detail = QPlainTextEdit()
            handoff_detail.setObjectName("projectCenterHandoff")
            handoff_detail.setAccessibleName("交接状态与下一步")
            handoff_detail.setReadOnly(True)
            handoff_detail.setMaximumHeight(185)
            handoff_panel.addWidget(handoff_detail)
            copy_entry = QPushButton("复制 Agent 入门入口")
            copy_entry.setObjectName("copyCenterOnboard")
            read_report = QPushButton("查看当前工程体检报告")
            read_report.setObjectName("viewOnboardReport")
            reading = QHBoxLayout()
            reading.addWidget(read_report)
            reading.addWidget(copy_entry)
            handoff_panel.addLayout(reading)
            handoff_panel.addStretch()
            panels.addLayout(spec_panel, 1)
            panels.addLayout(handoff_panel, 1)
            layout.addLayout(panels)
            path_label = QLabel("工程目录")
            layout.addWidget(path_label)
            row = QHBoxLayout()
            entry.setAccessibleName("工程目录")
            path_label.setBuddy(entry)
            initial = previous or self.workspace
            if initial is not None:
                entry.setText(str(initial))
                entry.selectAll()
            row.addWidget(entry)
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
            actions = QHBoxLayout()
            demo = QPushButton("体验示例")
            actions.addWidget(demo)
            create = QPushButton("新建工程…")
            create.setObjectName("createTypedProject")
            actions.addWidget(create)
            recover = QPushButton("转为受管 Git 工程…")
            recover.setObjectName("recoverGitBinding")
            actions.addWidget(recover)
            actions.addStretch()
            cancel = QPushButton("取消")
            actions.addWidget(cancel)
            submit = QPushButton("接管本地目录…")
            submit.setObjectName("takeOverExistingProject")
            submit.setAccessibleName("打开已有工程／接管…")
            cancel.setDefault(True)
            actions.addWidget(submit)
            layout.addLayout(actions)

            def selected() -> CenterProject | None:
                return cast(CenterProject | None, picker.currentData())

            preview_report: dict[str, Any] | None = None

            def refresh_projects() -> None:
                projects = center_projects()
                current = next((item for item in projects if self._current(item)), None)
                browser.populate(projects, current, initial)
                title = next((row.title for row in browser.rows if row.project == current), "未打开")
                current_label.setText(f"当前工程    {title}" + (f"    {current.project_id}" if current else ""))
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

            def show_project(project: CenterProject | None) -> None:
                nonlocal preview_report
                preview_report = None
                read_report.setEnabled(False)
                selected_label.setText("预览所选工程" if project is None else
                                       f"已选 · {browser.rows[picker.currentIndex() - 1].title}\n{project.project_id}")
                active = project is not None and project.status == "已接管"
                current = project is not None and self._current(project)
                hint.setText(("这是当前工程，可直接查看固定体检报告。" if current else
                              "这里只预览。进入成功后，新需求才归入所选工程，原工程仍保留接管状态。")
                             if active else "")
                recovery = project.recovery_state if project else ""
                switch.setEnabled(active)
                refresh_checks.setEnabled(active)
                copy_entry.setEnabled(active)
                detach.setEnabled(bool(project and not project.team_project and project.status != "已解除接管"))
                child = project is not None and project.folder != project.root
                unavailable = recovery == "原绑定不可用"
                pending = recovery == "原登记待恢复"
                restored = recovery == "绑定已恢复，仍未接管"
                submit.setEnabled(not (unavailable or pending or restored and child))
                recover.setEnabled(not (unavailable or restored and not child))
                submit.setText("重新接管…" if project and project.status == "已解除接管" else "接管本地目录…")
                if project and project.status == "子登记不可用":
                    recover.setText("恢复子工程登记…")
                elif pending or unavailable:
                    recover.setText("恢复原绑定…")
                elif restored:
                    recover.setText("重新接管子工程…" if child else "恢复原绑定…（已完成）")
                else:
                    recover.setText("转为受管 Git 工程…")
                if project is None:
                    recover.setEnabled(bool(entry.text().strip()))
                    detail.setText("选择只更新预览。核对编号和目录后，点「进入工程」切换。")
                    spec_detail.setPlainText("选择工程后核验适用规范。")
                    handoff_detail.setPlainText("选择工程后读取原账本。")
                    return
                if recovery == "原登记待恢复":
                    detail.setText("可恢复原绑定，不修改工程文件、Git 或原账本。")
                    spec_detail.setPlainText("规范未核验。请先恢复原绑定。")
                    handoff_detail.setPlainText("交接状态未核验。请先恢复原绑定。")
                    return
                if recovery == "原绑定不可用":
                    detail.setText("当前工程或 Git 身份无法核验。原登记和记录已保留。")
                    spec_detail.setPlainText("规范未核验。请核对原工程。")
                    handoff_detail.setPlainText("交接状态未核验。请核对原工程。")
                    return
                if recovery == "绑定已恢复，仍未接管":
                    detail.setText("原记录保留。此时不会打开工程，Agent 也不能入门。")
                    spec_detail.setPlainText("规范未核验。请再次确认重新接管。")
                    handoff_detail.setPlainText("交接状态未核验。请再次确认重新接管。")
                    return
                try:
                    git_status = project.git_status
                    detail.setText(f"{project.status}  ·  {git_status}")
                except (OSError, RuntimeError, ValueError):
                    detail.setText("Git 状态未核验。")
                if not active or project.project_id.startswith("LOCAL-") and (project.root / REGISTRY).is_file():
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
                    read_report.setEnabled(self._current(project))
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
                project = selected()
                if project and self._current(project) and preview_report:
                    self._show_report(dialog, project, preview_report)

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
                except SpecVaultError:
                    status.setText("规范库无法绑定。请检查所选目录是否有可读的 spec_registry.json。")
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
                        status.setText("Git 绑定已恢复，请使用「打开已有工程／接管…」。")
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

            def submit_folder(example: bool = False) -> None:
                try:
                    if example:
                        self.prepare_demo()
                        self.open_folder(self.demo)
                    else:
                        selected_folder = Path(entry.text())
                        if self.examples is not None and is_archived_example(selected_folder, self.examples):
                            self.open_folder(selected_folder)
                        else:
                            require_owner_session()
                            project = center_project_for_path(selected_folder)
                            if project and resume_detached_root(project):
                                return
                            preview = preview_takeover(selected_folder)
                            vault = {"ready": "规范库可读，待按工程核验", "unconfigured": "未绑定规范库"}.get(
                                preview.vault_status, "规范库不可读",
                            )
                            identity = preview.detected_id or "未检测到工程内编号，将使用本机登记编号"
                            records = ("确认后打开原工程，读取原记录。取消不改变当前登记状态。"
                                       if preview.resumes else "待只读体检核对交接记录。")
                            first = preview.registration is None and not preview.resumes
                            if first:
                                records = "确认后打开只读体检报告。不自动建库、提交或开工。取消不登记。"
                            git_state = baseline_status(preview.folder)
                            if not _confirmed(
                                dialog, "重新接管此工程？" if preview.resumes else "确认打开已有工程",
                                f"{preview.name} · {preview.stack}\n{preview.folder}\n{identity}\n\n"
                                f"{git_state}。{vault}。{records}\n"
                                "在个人数据目录登记工程。工程文件、Git 和工单保持原样。",
                            ):
                                return
                            if (preview_takeover(selected_folder) != preview
                                    or baseline_status(preview.folder) != git_state):
                                raise ValueError("工程或规范来源在预览后改变，请重新预览。")
                            self.open_folder(preview.folder, reattach=preview.resumes, reload=preview.resumes)
                            if first:
                                self._show_report()
                except Exception as error:
                    show_project(selected())
                    status.setText(f"打开失败：{error}")
                    return
                dialog.accept()

            def new_project() -> None:
                parent = entry.text().strip()
                if initial is not None and parent == str(initial):
                    parent = str(initial.parent)
                created = self._new_project(dialog, parent)
                if created is not None:
                    entry.setText(str(created))
                    try:
                        self.open_folder(created)
                    except (OSError, RuntimeError, ValueError) as error:
                        status.setText(f"工程已创建，窗口尚未打开：{error}")
                        return
                    dialog.accept()

            def recover_project() -> None:
                try:
                    require_idle()
                    folder = Path(entry.text())
                    project = center_project_for_path(folder)
                    if project and recover_detached_git(project):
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
                refresh_projects()
                status.setText("已解除接管，工程和历史已保留。")

            picker.currentIndexChanged.connect(project_selected)
            entry.textChanged.connect(path_changed)
            bind_vault.clicked.connect(select_spec_vault)
            refresh_checks.clicked.connect(project_selected)
            read_report.clicked.connect(open_report)
            copy_entry.clicked.connect(copy_onboard)
            switch.clicked.connect(switch_project)
            detach.clicked.connect(detach_selected)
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
            browser.search.setFocus()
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
