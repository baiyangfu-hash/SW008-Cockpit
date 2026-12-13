"""Safe default QML entry: a read-only PM cockpit with no legacy startup side effects."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QTimer, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

from auto_pm.config.app_config import AutoPmConfig
from auto_pm.core.pm_cockpit_service import PmCockpitService
from auto_pm.infrastructure.personal_workspace import PersonalWorkspaceError
from auto_pm.infrastructure.runtime_locator import RuntimeLocatorError, record_runtime_locator
from auto_pm.ui.local_workspace_registration import LocalWorkspaceRegistration
from auto_pm.ui.qml.bridges.pm_cockpit_bridge import PmCockpitBridge
from auto_pm.ui.qml.bridges.update_check_bridge import UpdateCheckBridge


def build_cockpit_bridge(
    workspace_root: str, config: AutoPmConfig | None = None, *, control_root: str | None = None
) -> PmCockpitBridge:
    """Create the cockpit bridge with the configured approver (empty when unset or unreadable).

    ``control_root`` is the governed main root; ``workspace_root`` stays the root the GUI was started in.
    """

    try:
        approver = (config or AutoPmConfig()).cockpit_approver
    except ValueError:
        approver = ""
    return PmCockpitBridge(
        workspace_root,
        service=PmCockpitService(workspace_root, approver=approver, control_root=control_root),
        control_root=control_root,
    )


def shutdown_cockpit(engine: QQmlApplicationEngine, bridge: PmCockpitBridge, timeout_ms: int = 60_000) -> bool:
    """Close in order: refuse new work and wait for the running workers, delete the QML engine (its views still see the bridge), then the bridge.

    Returns False, deleting nothing, when a worker is still running after ``timeout_ms``: it is neither cancelled nor killed (that needs V04-R1).
    """

    update_bridge = engine.rootContext().contextProperty("updateCheckBridge")
    if isinstance(update_bridge, UpdateCheckBridge):
        update_bridge.stop_download()
    if not bridge.shutdown(timeout_ms):
        return False
    if isinstance(update_bridge, UpdateCheckBridge):
        update_bridge.close()
    engine.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    bridge.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    return True


def run_boss_cockpit(workspace_root: str, debug: bool = False, *, control_root: str | None = None) -> int:
    """Run the user-friendly default screen without constructing legacy services."""
    try:
        record_runtime_locator()
    except (OSError, RuntimeLocatorError, PersonalWorkspaceError):
        pass
    app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    QQuickStyle.setStyle("Basic")

    qml_path = Path(__file__).parent / "qml" / "boss_main.qml"
    if not qml_path.is_file():
        if debug:
            sys.stderr.write(f"[ERROR] boss_main.qml 不存在: {qml_path}\n")
        return 1

    while True:
        reload_window = False
        engine = QQmlApplicationEngine()
        bridge = build_cockpit_bridge(workspace_root, control_root=control_root)
        engine.rootContext().setContextProperty("pmCockpitBridge", bridge)
        selected = Path(workspace_root).resolve()
        register = LocalWorkspaceRegistration(
            selected, allowed=control_root is None or Path(control_root).resolve() == selected
        )
        engine.rootContext().setContextProperty("localWorkspaceRegistration", register)
        update_bridge = UpdateCheckBridge(str(control_root or workspace_root), engine, workspace=workspace_root)
        engine.rootContext().setContextProperty("updateCheckBridge", update_bridge)

        def rebind_after_registration() -> None:
            nonlocal reload_window
            reload_window = True
            QTimer.singleShot(0, app.quit)

        register.firstBinding.connect(rebind_after_registration)
        engine.load(QUrl.fromLocalFile(str(qml_path)))
        if not engine.rootObjects():
            if debug:
                sys.stderr.write("[ERROR] 老板驾驶舱 QML 加载失败\n")
            return 1
        try:
            bridge.open_studio_window()
        except (OSError, RuntimeError, ValueError) as error:
            sys.stderr.write(f"[ERROR] 无法核验工作室窗口：{error}\n")
            shutdown_cockpit(engine, bridge)
            return 1
        exit_code = app.exec()
        if not shutdown_cockpit(engine, bridge):
            sys.stderr.write("[WARN] 仍有后台任务未完成，已保留现场、没有强行结束（真正的取消要等运行回收能力 V04-R1）。\n")
            return exit_code or 3
        if not reload_window:
            return exit_code
