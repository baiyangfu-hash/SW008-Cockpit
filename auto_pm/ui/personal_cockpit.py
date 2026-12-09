"""Open the portable cockpit on a user-selected local workspace."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, QUrl, Slot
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
    QPushButton,
    QVBoxLayout,
)

from auto_pm.application.core.local_project_registration import local_member_for_path
from auto_pm.application.core.paths import read_workspace_preference, write_workspace_preference
from auto_pm.application.core.project_git_conversion import (
    preview_git_recovery,
    recover_git_binding,
)
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.workbench_use_cases import WorkbenchUseCases
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    enclosing_personal_workspace,
    personal_state_root,
    register_personal_workspace,
)
from auto_pm.infrastructure.runtime_locator import RuntimeLocatorError, record_runtime_locator
from auto_pm.ui.boss_qml_window import build_cockpit_bridge, shutdown_cockpit
from auto_pm.ui.factories import make_template_service
from auto_pm.ui.local_workspace_registration import LocalWorkspaceRegistration
from auto_pm.ui.portable_examples import is_archived_example, previous_examples, validate_example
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

    def open_folder(self, folder: Path, *, restore: bool = False, reload: bool = False) -> None:
        if not folder.is_absolute() or not folder.is_dir():
            raise ValueError(f"请选择存在的工程目录：{folder}")
        example = folder == self.demo or (self.examples is not None and is_archived_example(folder, self.examples))
        if example:
            validate_example(folder)
        folder = folder.resolve()
        project_id = ""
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
                register_personal_workspace(folder)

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
            bridge.open_studio_window()
        except Exception:
            shutdown_cockpit(engine, bridge)
            raise
        if self.engine is not None and self.bridge is not None:
            # No GUI events were dispatched between the pending-work check and this handoff.
            if not shutdown_cockpit(self.engine, self.bridge):
                shutdown_cockpit(engine, bridge)
                raise RuntimeError("原工程仍有任务在结束，请稍后重试。")
        self.engine, self.bridge, self.workspace = engine, bridge, folder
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

    def _new_python_project(self, parent: QDialog, initial_parent: str) -> Path | None:
        dialog = QDialog(parent)
        dialog.setWindowTitle("新建 Python 工程")
        dialog.setMinimumWidth(480)
        form = QFormLayout(dialog)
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

        def create_project() -> None:
            nonlocal created
            directory = Path(location.text().strip())
            project_name = name.text().strip()
            if not project_name or not directory.is_absolute() or not directory.is_dir():
                message.setText("请输入工程名称并选择已存在的存放目录。")
                return
            try:
                projects = ProjectService(str(directory))
                use_cases = WorkbenchUseCases(projects, template_service=make_template_service(str(directory)))
                code = projects.generate_project_code("SW")
                outcome = use_cases.create_project(code, project_name, "python", "", "SW", str(directory))
            except (OSError, ValueError, RuntimeError) as error:
                message.setText(str(error))
                return
            if not outcome.success or not outcome.payload:
                message.setText(outcome.message)
                return
            created = Path(outcome.payload["path"])
            dialog.accept()

        browse.clicked.connect(browse_parent)
        create.clicked.connect(create_project)
        name.setFocus()
        _exec_picker(dialog)
        return created

    def choose_folder(self, previous: Path | None = None, problem: str = "") -> bool:
        self._choosing = True
        try:
            dialog = QDialog()
            dialog.setWindowTitle("工程中心")
            dialog.setMinimumWidth(520)
            layout = QVBoxLayout(dialog)
            path_label = QLabel("工程目录")
            layout.addWidget(path_label)
            row = QHBoxLayout()
            entry = QLineEdit()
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
                    layout.addWidget(QLabel("已有版本的示例（选中后点“打开工程”）"))
                    chooser = QComboBox()
                    chooser.setAccessibleName("已有版本的示例")
                    chooser.addItem("选择已有示例…")
                    for folder in older:
                        chooser.addItem(str(folder), str(folder))
                    chooser.activated.connect(lambda index: entry.setText(chooser.itemData(index) or ""))
                    layout.addWidget(chooser)
            status = QLabel(problem)
            status.setWordWrap(True)
            layout.addWidget(status)
            actions = QHBoxLayout()
            demo = QPushButton("体验示例")
            actions.addWidget(demo)
            create = QPushButton("新建 Python 工程…")
            create.setObjectName("createPythonProject")
            actions.addWidget(create)
            recover = QPushButton("恢复 Git 绑定…")
            recover.setObjectName("recoverGitBinding")
            actions.addWidget(recover)
            actions.addStretch()
            cancel = QPushButton("取消")
            actions.addWidget(cancel)
            submit = QPushButton("打开工程")
            submit.setDefault(True)
            actions.addWidget(submit)
            layout.addLayout(actions)

            def select_directory() -> None:
                folder = QFileDialog.getExistingDirectory(dialog, "选择工程目录", entry.text())
                if folder:
                    entry.setText(folder)

            def submit_folder(example: bool = False) -> None:
                try:
                    if example:
                        self.prepare_demo()
                        self.open_folder(self.demo)
                    else:
                        self.open_folder(Path(entry.text()))
                except Exception as error:
                    status.setText(f"打开失败：{error}")
                    return
                dialog.accept()

            def new_project() -> None:
                parent = entry.text().strip()
                if initial is not None and parent == str(initial):
                    parent = str(initial.parent)
                created = self._new_python_project(dialog, parent)
                if created is not None:
                    entry.setText(str(created))
                    submit_folder()

            def recover_project() -> None:
                try:
                    if self.bridge and self.bridge.pending_tasks():
                        raise RuntimeError("当前工程仍在处理任务，请稍后再恢复绑定。")
                    plan = preview_git_recovery(Path(entry.text()))
                except (OSError, RuntimeError, ValueError) as error:
                    status.setText(f"无法预览恢复：{error}")
                    return
                answer = QMessageBox.question(
                    dialog,
                    "确认恢复 Git 绑定",
                    f"工程 {plan.project_id}\n{plan.root}\n\n"
                    "已核验原工程目录，检测到此目录内已有本地 Git。确认后仅在个人数据目录补记 Git 身份。"
                    "保留原草稿、工单、断点、历史以及 Git 历史、配置、远端和钩子。\n\n"
                    "取消会保留当前状态。若确认后中断，可在这里重新核验；恢复后请重新复制 Agent 入门入口。"
                    "批准口令仍需本人另行配置。",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
                try:
                    recover_git_binding(plan)
                except (OSError, RuntimeError, ValueError) as error:
                    status.setText(f"恢复未能确认：{error}")
                    return
                try:
                    self.open_folder(plan.root, restore=True, reload=True)
                except (OSError, RuntimeError, ValueError) as error:
                    status.setText(f"原绑定已恢复，窗口尚未打开。请重新打开本工程：{error}")
                    return
                dialog.accept()

            browse.clicked.connect(select_directory)
            create.clicked.connect(new_project)
            recover.clicked.connect(recover_project)
            submit.clicked.connect(lambda: submit_folder())
            demo.clicked.connect(lambda: submit_folder(True))
            cancel.clicked.connect(dialog.reject)
            entry.setFocus()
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
