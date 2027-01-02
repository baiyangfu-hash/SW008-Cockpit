"""Narrow QObject bridge for the safe, user-facing PM cockpit."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from pydantic import ValidationError
from PySide6.QtCore import Property, QObject, QRunnable, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QGuiApplication

from auto_pm.application.core.agent_onboard_service import AgentOnboardError
from auto_pm.application.core.approval_proof_service import ApprovalProofError, ApprovalProofService
from auto_pm.application.core.change_review import ChangeReviewError, review_change
from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.personal_studio import resume_personal_window
from auto_pm.application.core.pm_cockpit_service import (
    PmCockpitError,
    PmCockpitService,
    closure_failure_message,
)
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.project_specification import specification_summary
from auto_pm.application.core.studio_state_service import (
    attach_window,
    pause_on_close,
    require_owner_session,
    studio_operating_status,
    studio_registered,
    transition,
)
from auto_pm.application.core.workspace_context_service import WorkspaceContextError
from auto_pm.contracts.intake import IntakeKind
from auto_pm.contracts.pm_cockpit import (
    PmCockpitCompletionState,
    PmCockpitEvidence,
    PmCockpitSnapshot,
)
from auto_pm.contracts.pm_facade import PmIntent
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    personal_state_root,
    register_personal_stack,
    runtime_data_root,
)
from auto_pm.infrastructure.studio_journal import StudioStateError
from auto_pm.infrastructure.studio_window import StudioWindowSession
from auto_pm.ui.agent_handoff import installed_cli_argv
from auto_pm.ui.onboarding_wizard import (
    build_onboarding_report,
    build_onboarding_summary,
    unverified_onboarding_report,
    unverified_onboarding_summary,
)
from auto_pm.ui.qml.bridges.github_integration_bridge import GithubIntegrationBridge
from auto_pm.ui.studio_enrollment import MANUAL, enrollment_status, open_enrollment

log = logging.getLogger(__name__)

_CLOSE_RESULT_MISSING = "收尾失败：没有拿到收尾结果。验收记录已保存；请关闭驾驶舱窗口，再由主执行重试收口。"


class _StartWorker(QRunnable):
    """Run one approved Mission without retaining its GUI bridge in the pool."""

    def __init__(self, mission_id: str, bridge: PmCockpitBridge) -> None:
        super().__init__()
        self._mission_id = mission_id
        self._service = bridge._service
        self.setAutoDelete(False)
        self.result: tuple[bool, str] | None = None
        self.done = False

    def run(self) -> None:
        try:
            outcome = self._service.start_execution(self._mission_id)
            if outcome.verified:
                self.result = (True, outcome.message)
            elif outcome.receipt_status == "FAILED":
                self.result = (False, "任务启动失败，执行记录已保留。")
            elif outcome.receipt_status == "PENDING":
                self.result = (False, "无法确认任务已启动，已保留待核验状态。")
            else:
                self.result = (False, outcome.message)
        except PmCockpitError as error:
            self.result = (False, str(error) or "任务启动失败。")
        except Exception:  # noqa: BLE001 - worker must always release UI busy state
            log.exception("Mission start failed: %s", self._mission_id)
            self.result = (False, "任务启动失败，已保留现场。")
        finally:
            self.done = True


class _ScopeApprovalWorker(QRunnable):
    """Approve one exact scope off the QML thread. Dispatch is a separate action."""

    def __init__(
        self,
        request_id: str,
        plan_hash: str,
        service: PmCockpitService,
        approval_pin: str = "",
        *,
        focus_if_empty: bool = False,
    ) -> None:
        super().__init__()
        self._request_id = request_id
        self._plan_hash = plan_hash
        self._approval_pin = approval_pin
        self._focus_if_empty = focus_if_empty
        self._service = service
        self.setAutoDelete(False)
        self.result: tuple[bool, str] | None = None
        self.done = False

    def run(self) -> None:
        try:
            if self._focus_if_empty and hasattr(self._service, "approve_scope_with_focus"):
                _approved, focused, focus_note = self._service.approve_scope_with_focus(
                    self._request_id,
                    self._plan_hash,
                    approval_pin=self._approval_pin,
                    focus_if_empty=True,
                )
                if focused:
                    self.result = (True, "范围已批准并设为当前办理任务，请在看板核对领单条件。")
                elif focus_note:
                    self.result = (True, f"范围已批准。{focus_note}")
                else:
                    self.result = (True, "范围已批准。请在看板核对当前任务和领单条件。")
            else:
                self._service.approve_scope(
                    self._request_id, self._plan_hash,
                    **({"approval_pin": self._approval_pin} if self._approval_pin else {}),
                )
                self.result = (True, "范围已批准。请在看板核对当前任务和领单条件。")
        except PmCockpitError as error:
            self.result = (False, str(error) or "范围未能批准，已保留现场。")
        except Exception:
            log.exception("Scope approval failed: %s", self._request_id)
            self.result = (False, "未能确认范围批准结果，请查看原卡。")
        finally:
            self._approval_pin = ""
            self.done = True


class _CloseWorker(QRunnable):
    """Close one accepted Mission through the closure service, off the QML main thread."""

    def __init__(self, mission_id: str, service: PmCockpitService) -> None:
        super().__init__()
        self._mission_id = mission_id
        self._service = service
        self.setAutoDelete(False)
        self.result: tuple[bool, str] | None = None
        self.done = False

    def run(self) -> None:
        try:
            completion = self._service.close_accepted(self._mission_id)
            self.result = (
                completion.state is PmCockpitCompletionState.COMPLETED,
                completion.message,
            )
        except PmCockpitError as error:
            message = str(error) or "无法读取该需求，已保留现场。"
            self.result = (False, message if message.startswith("收尾失败") else f"收尾失败：{message}")
        except Exception as error:  # noqa: BLE001 - UI must never receive exception text or paths
            log.exception("Mission closure failed: %s", self._mission_id)
            self.result = (False, closure_failure_message(error))
        finally:
            self.done = True


class _SnapshotWorker(QRunnable):
    """Read one immutable cockpit snapshot away from the QML main thread."""

    def __init__(self, service: PmCockpitService, daily: DailyTriageService, project_id: str, revision: int) -> None:
        super().__init__()
        self._service = service
        self._daily = daily
        self.project_id = project_id
        self.revision = revision
        self.daily_queue: dict[str, Any] | None = None
        self.daily_error = ""
        self.setAutoDelete(False)
        self.result: PmCockpitSnapshot | None = None
        self.error = ""
        self.done = False

    def run(self) -> None:
        try:
            self.result = self._service.snapshot(detailed_approval=False)
            if self.project_id:
                try:
                    self.daily_queue = self._daily.queue(self.project_id)
                except (ValueError, RuntimeError, OSError) as error:
                    self.daily_error = str(error)
        except Exception as error:  # noqa: BLE001 - UI must retain its last verified snapshot
            log.exception("Cockpit snapshot refresh failed")
            self.error = str(error) or "无法读取驾驶舱状态。"
        finally:
            self.done = True


class _EvidenceWorker(QRunnable):
    """Read one project's evidence drawer data away from the QML main thread."""

    def __init__(self, service: PmCockpitService, project_id: str) -> None:
        super().__init__()
        self._service = service
        self.project_id = project_id
        self.setAutoDelete(False)
        self.result: PmCockpitEvidence | None = None
        self.error = ""
        self.done = False

    def run(self) -> None:
        try:
            self.result = self._service.evidence(self.project_id)
        except PmCockpitError as error:
            self.error = str(error) or "无法读取证据。"
        except Exception:  # noqa: BLE001 - UI must never receive exception text or paths
            log.exception("Cockpit evidence read failed: %s", self.project_id)
            self.error = "无法读取证据。"
        finally:
            self.done = True


class _OnboardingWorker(QRunnable):
    """Run one read-only onboarding summary or report away from the QML main thread."""

    def __init__(
        self,
        kind: str,
        project_id: str,
        seq: int,
        workspace_root: Path,
        control_root: Path,
        read_handoff: Any,
    ) -> None:
        super().__init__()
        self.kind = kind
        self.project_id = project_id
        self.seq = seq
        self._workspace_root = workspace_root
        self._control_root = control_root
        self._read_handoff = read_handoff
        self.setAutoDelete(False)
        self.result: dict[str, Any] | None = None
        self.done = False

    def run(self) -> None:
        try:
            if self.kind == "report":
                self.result = build_onboarding_report(
                    self.project_id,
                    workspace_root=self._workspace_root,
                    control_root=self._control_root,
                    read_handoff=self._read_handoff,
                )
            else:
                self.result = build_onboarding_summary(
                    self.project_id,
                    workspace_root=self._workspace_root,
                    control_root=self._control_root,
                    read_handoff=self._read_handoff,
                )
        except Exception:  # noqa: BLE001 - UI must never receive raw exceptions or paths
            log.exception("Onboarding %s read failed: %s", self.kind, self.project_id)
            if self.kind == "report":
                self.result = unverified_onboarding_report(
                    self.project_id, "当前工程身份或原账本无法核验"
                )
            else:
                self.result = unverified_onboarding_summary(
                    self.project_id, "当前工程身份或原账本未核验，请前往工程中心重新核对。"
                )
        finally:
            self.done = True


class PmCockpitBridge(QObject):
    """Expose the planning draft and explicit user confirmations to QML."""

    studioChanged = Signal()
    dailyQueueChanged = Signal(str, cast(type[object], "QVariant"))
    startFinished = Signal(str, bool, str)
    snapshotFinished = Signal(cast(type[object], "QVariant"))
    evidenceFinished = Signal(cast(type[object], "QVariant"))
    closureFinished = Signal(str, bool, str)
    scopeApprovalFinished = Signal(str, bool, str)
    onboardingSummaryFinished = Signal(str, cast(type[object], "QVariant"))
    onboardingReportFinished = Signal(str, cast(type[object], "QVariant"))

    def __init__(
        self,
        workspace_root: str,
        *,
        service: PmCockpitService | None = None,
        facade: PmFacadeService | None = None,
        thread_pool: QThreadPool | None = None,
        snapshot_interval_ms: int = 5_000,
        parent: QObject | None = None,
        control_root: str | None = None,
    ) -> None:
        if type(snapshot_interval_ms) is not int or not 1_000 <= snapshot_interval_ms <= 60_000:
            raise ValueError("snapshot_interval_ms 必须在 1000 到 60000 之间")
        super().__init__(parent)
        self._workspace_root = Path(workspace_root)
        self._studio_root = Path(control_root or workspace_root)
        self._github = GithubIntegrationBridge(str(self._studio_root), self)
        self._window_session: StudioWindowSession | None = None
        self._studio_identity: tuple[int, int] | None = None
        self._enrollment: subprocess.Popen[bytes] | None = None
        self._cli_argv = installed_cli_argv(workspace_root, control_root or workspace_root)
        self._service = service or PmCockpitService(workspace_root, control_root=control_root)
        self._facade = facade or (
            PmFacadeService(control_root, execution_root=workspace_root)
            if control_root
            else PmFacadeService(workspace_root)
        )
        self._daily = DailyTriageService(self._studio_root, workspace_root=workspace_root)
        self._daily_project = ""
        self._daily_revision = 0
        self._note_key: tuple[str, str, str] | None = None
        self._note_request = ""
        self._planning_input: tuple[str, str, tuple[str, ...], str] | None = None
        self._planning_request_id: str | None = None
        self._owns_thread_pool = thread_pool is None
        self._thread_pool = QThreadPool(self) if thread_pool is None else thread_pool
        self._start_workers: dict[str, _StartWorker] = {}
        self._start_poll_timer = QTimer(self)
        self._start_poll_timer.setInterval(50)
        self._start_poll_timer.timeout.connect(self._poll_start_workers)
        self._snapshot_worker: _SnapshotWorker | None = None
        self._snapshot_delivery_enabled = True
        self._closing = False
        self._close_workers: dict[str, _CloseWorker] = {}
        self._close_poll_timer = QTimer(self)
        self._close_poll_timer.setInterval(50)
        self._close_poll_timer.timeout.connect(self._poll_close_workers)
        self._approve_workers: dict[str, _ScopeApprovalWorker] = {}
        self._approve_poll_timer = QTimer(self)
        self._approve_poll_timer.setInterval(50)
        self._approve_poll_timer.timeout.connect(self._poll_approve_workers)
        self._evidence_worker: _EvidenceWorker | None = None
        self._evidence_poll_timer = QTimer(self)
        self._evidence_poll_timer.setInterval(50)
        self._evidence_poll_timer.timeout.connect(self._poll_evidence_worker)
        self._onboarding_workers: list[_OnboardingWorker] = []
        self._onboarding_summary_seq = 0
        self._onboarding_report_seq = 0
        self._onboarding_poll_timer = QTimer(self)
        self._onboarding_poll_timer.setInterval(40)
        self._onboarding_poll_timer.timeout.connect(self._poll_onboarding_workers)
        self._snapshot_poll_timer = QTimer(self)
        self._snapshot_poll_timer.setInterval(50)
        self._snapshot_poll_timer.timeout.connect(self._poll_snapshot_worker)
        self._snapshot_refresh_timer = QTimer(self)
        self._snapshot_refresh_timer.setInterval(snapshot_interval_ms)
        self._snapshot_refresh_timer.timeout.connect(self.requestSnapshot)
        self.destroyed.connect(self._disable_snapshot_delivery)

    @Property(QObject, constant=True)
    def githubIntegration(self) -> QObject:
        return self._github

    def open_studio_window(self) -> None:
        """Bind only a successfully loaded daily window in a registered workspace."""
        if self._closing or self._window_session is not None or not studio_registered(self._studio_root):
            return
        window = StudioWindowSession(runtime_data_root(self._studio_root))
        try:
            identity = self._studio_root.stat()
            attach_window(self._studio_root, window.token)
            self._studio_identity = identity.st_dev, identity.st_ino
        except BaseException:
            window.close()
            raise
        self._window_session = window
        self.studioChanged.emit()

    @Slot(result="QVariant")
    def studioInfo(self) -> dict[str, str]:
        if self._window_session is None:
            return {"mode": ""}
        try:
            status = studio_operating_status(self._studio_root)
            state = {"mode": status["mode"]}
            if status["recovery_pending"]:
                state.update(recoveryHint=status["next_action"])
            if not (self._studio_root / ".git").exists():
                state["workspaceHint"] = (
                    "可在这里登记工程、保存私人草稿。需暂停工作室、本人维修或让 Agent 领单时，"
                    "请切换到已提交工程名册和批准人登记的 Git 工作空间。"
                )
            return state
        except (OSError, RuntimeError, ValueError) as error:
            return {"mode": "ERROR", "message": str(error)}

    @Slot(result=str)
    def studioResumeProblem(self) -> str:
        """Only prompt for a PIN when this workspace has a verifiable enrolled person."""
        try:
            ApprovalProofService(self._studio_root).committed_studio_owner()
        except ApprovalProofError as error:
            if not (self._studio_root / ".git").exists():
                return (f"{error} 普通文件夹仍可保存私人草稿；办理正式任务时请打开已登记的 Git 工程。")
            return str(error)
        return ""

    def _current_studio_root(self, project_id: str) -> Path | None:
        if (self._closing or self._window_session is None or not project_id
                or project_id != self._daily_project or not self._studio_root.is_absolute()):
            return None
        try:
            root = self._studio_root.resolve(strict=True)
            identity = root.stat()
            if (identity.st_dev, identity.st_ino) != self._studio_identity:
                return None
        except (OSError, RuntimeError):
            return None
        return root

    @Slot(str, result="QVariant")
    def resumePersonalStudio(self, project_id: str) -> dict[str, Any]:
        root = self._current_studio_root(project_id)
        if root is None or self._window_session is None:
            return {"message": "窗口或所选工程已变化，请重新打开原工作室。"}
        try:
            if not resume_personal_window(root, project_id, self._window_session.token):
                return {"needsProof": True}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            return {"message": str(error)}
        self.studioChanged.emit()
        return {"success": True}

    @Slot(str, result="QVariant")
    def studioEnrollment(self, project_id: str) -> dict[str, Any]:
        root = self._current_studio_root(project_id)
        if root is None:
            return {"kind": "blocked", "canEnroll": False, "ready": False,
                    "message": "窗口或所选工程已变化，请重新打开原工作室。"}
        result = enrollment_status(root, project_id)
        result["root"] = str(root)
        if self._enrollment is not None and self._enrollment.poll() is None:
            result.update(canEnroll=False, message="本人登记终端仍在运行。结束后请重新检查。")
        return result

    @Slot(str, str, result=str)
    def startStudioEnrollment(self, project_id: str, name: str) -> str:
        state = self.studioEnrollment(project_id)
        if not state["canEnroll"]:
            return str(state["message"])
        if not name.strip() or not name.strip().isprintable() or name.strip().startswith("-"):
            return "请核对本人姓名。"
        try:
            self._enrollment = open_enrollment(Path(state["root"]), name)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return MANUAL
        return "已打开本人登记终端。结束后请重新检查登记状态。"

    @Slot(str, str, str, result="QVariant")
    def setStudioMode(self, project_id: str, action: str, pin: str) -> dict[str, Any]:
        if self._closing or self._window_session is None or action not in ("pause", "resume"):
            return {"success": False, "message": "当前窗口不能切换工作室状态。"}
        try:
            result = transition(self._studio_root, project_id=project_id, action=action, pin=pin,
                                reason="本人在日常窗口操作")
        except (OSError, RuntimeError, ValueError) as error:
            return {"success": False, "message": str(error)}
        self.studioChanged.emit()
        return {"success": True, "mode": result["mode"]}

    @Slot(result="QVariant")
    def loadSnapshot(self) -> dict[str, Any]:
        """Load the default screen without initializing any application state."""
        snapshot = self._service.snapshot()
        return {"success": True, "snapshot": snapshot.model_dump(mode="json")}

    @Slot(result="QVariant")
    def requestSnapshot(self) -> dict[str, Any]:
        """Queue at most one read-only snapshot task."""
        if not self._snapshot_delivery_enabled:
            return {"accepted": False, "busy": False, "message": "驾驶舱正在关闭。"}
        if self._snapshot_worker is not None:
            return {"accepted": False, "busy": True, "message": "状态刷新正在进行。"}
        worker = _SnapshotWorker(self._service, self._daily, self._daily_project, self._daily_revision)
        self._snapshot_worker = worker
        try:
            self._thread_pool.start(worker)
        except RuntimeError as error:
            self._snapshot_worker = None
            return {
                "accepted": False,
                "busy": False,
                "message": f"状态刷新未能进入后台：{error}",
            }
        if not self._snapshot_poll_timer.isActive():
            self._snapshot_poll_timer.start()
        return {"accepted": True, "busy": True, "message": "正在刷新状态。"}

    @Slot(result="QVariant")
    def startSnapshotRefresh(self) -> dict[str, Any]:
        """Start bounded periodic refresh and queue the first snapshot."""
        if self._closing:
            return {"accepted": False, "busy": False, "message": "驾驶舱正在关闭。"}
        self._snapshot_delivery_enabled = True
        if not self._snapshot_refresh_timer.isActive():
            self._snapshot_refresh_timer.start()
        return self.requestSnapshot()

    @Slot()
    def stopSnapshotRefresh(self) -> None:
        """Pause: stop future refreshes and suppress any late worker result (a paused view may start again)."""
        self._snapshot_delivery_enabled = False
        self._snapshot_refresh_timer.stop()
        self._snapshot_poll_timer.stop()

    @Slot()
    def beginShutdown(self) -> None:
        """Seal the cockpit for good: no new work from any entry and no start again; never waits, never deletes anything, safe to repeat."""
        self._closing = True
        self._github.close()
        self._disable_snapshot_delivery()
        window = self._window_session
        if window is not None:
            self._window_session = None
            try:
                pause_on_close(self._studio_root, window.token)
            except (OSError, RuntimeError, ValueError):
                log.exception("无法记录正常关窗，工作室将按窗口锁已释放处理")
            finally:
                window.close()


    @Slot(str, result="QVariant")
    def requestEvidence(self, project_id: str) -> dict[str, Any]:
        """Queue at most one read-only evidence task; the result arrives via evidenceFinished."""
        project_id = project_id.strip()
        if not project_id:
            return {"accepted": False, "busy": False, "message": "未找到要查看证据的项目。"}
        if not self._snapshot_delivery_enabled:
            return {"accepted": False, "busy": False, "message": "驾驶舱正在关闭。"}
        if self._evidence_worker is not None:
            return {"accepted": False, "busy": True, "message": "证据正在读取，请稍候。"}
        worker = _EvidenceWorker(self._service, project_id)
        self._evidence_worker = worker
        try:
            self._thread_pool.start(worker)
        except RuntimeError as error:
            self._evidence_worker = None
            return {
                "accepted": False,
                "busy": False,
                "message": f"证据读取未能进入后台：{error}",
            }
        if not self._evidence_poll_timer.isActive():
            self._evidence_poll_timer.start()
        return {"accepted": True, "busy": True, "message": "正在读取证据。"}

    @Slot(str, result="QVariant")
    def loadEvidence(self, project_id: str) -> dict[str, Any]:
        """Synchronous legacy API for non-QML callers; QML must use requestEvidence."""
        try:
            evidence = self._service.evidence(project_id)
        except PmCockpitError as error:
            return {"success": False, "message": str(error), "evidence": {}}
        return {"success": True, "evidence": evidence.model_dump(mode="json")}

    @Slot(str)
    def watchDailyQueue(self, project_id: str) -> None:
        if project_id != self._daily_project and not self._closing:
            self._daily_project = project_id
            self._refresh_daily()

    def _refresh_daily(self, *, emit_now: bool = False, project_id: str = "") -> None:
        self._daily_revision += 1
        target = project_id or self._daily_project
        if (
            emit_now
            and target
            and target == self._daily_project
            and self._snapshot_delivery_enabled
            and not self._closing
        ):
            try:
                queue = self._daily.queue(target)
                self.dailyQueueChanged.emit(
                    target,
                    {"success": True, "queue": queue, "message": ""},
                )
            except (ValueError, RuntimeError, OSError) as error:
                self.dailyQueueChanged.emit(
                    target,
                    {"success": False, "queue": None, "message": str(error)},
                )
        self.requestSnapshot()

    @Slot(str, str, str, str, str, str, str, str, str, str, result="QVariant")
    def captureDailyNote(
        self, project_id: str, original: str, kind: str, note_id: str, route: str,
        files: str, acceptance: str, domain: str, change_action: str, urgent: str,
    ) -> dict[str, Any]:
        """Keep original words even if the proposal needs more information or the studio is paused."""
        if self._closing or not project_id:
            return {"success": False, "message": "请先打开工程。"}
        try:
            if not note_id:
                key = (project_id, original, kind)
                if self._note_key != key:
                    self._note_key = key
                    self._note_request = f"REQ-COCKPIT-{uuid4().hex.upper()}"
                note = self._daily.record(project_id, original, request_id=self._note_request,
                                          kind=kind or "ITERATION")
                note_id = note["note_id"]
            item = self._daily.propose(
                project_id, note_id, route=route, files=tuple(s.strip() for s in files.splitlines() if s.strip()),
                acceptance=tuple(s.strip() for s in acceptance.splitlines() if s.strip()),
                change_action=change_action, domain=domain.strip(), urgent_criterion=urgent,
            )
        except (RuntimeError, ValueError, OSError) as error:
            if note_id:
                self._refresh_daily(emit_now=True, project_id=project_id)
            return {"success": False, "note_id": note_id, "message": str(error)}
        self._note_key = None
        self._refresh_daily(emit_now=True, project_id=project_id)
        return {"success": True, "item": item, "note_id": note_id}

    @Slot(str, str, str, str, bool, result="QVariant")
    def decideDailyItem(self, project_id: str, item_id: str, ticket_hash: str, pin: str, reject: bool) -> dict[str, Any]:
        if self._closing:
            return {"success": False, "message": "驾驶舱正在关闭。"}
        try:
            item = self._daily.decide(project_id, item_id, ticket_hash, pin=pin, reject=reject)
        except (RuntimeError, ValueError, OSError) as error:
            return {"success": False, "message": str(error)}
        self._refresh_daily(emit_now=True, project_id=project_id)
        return {"success": True, "item": item}

    @Slot(str, str, result="QVariant")
    def dailyScope(self, project_id: str, item_id: str) -> dict[str, Any]:
        try:
            scope = self._daily.prefill(project_id, item_id)
            report = self._facade.project_specification_status(project_id)
            scope["spec_sources"] = [(item["spec_id"], item["version"]) for item in report["applicable"]]
            scope["specifications"] = report
            scope["spec_problem"] = (
                f"{specification_summary(report)}。缺项 {'、'.join(report['missing'])}。"
                if report["missing"] else ""
            )
            return {"success": True, "scope": scope}
        except (ValueError, RuntimeError, OSError) as error:
            return {"success": False, "message": str(error)}

    @Slot(str, str, str, "QVariantMap", result="QVariant")
    def submitDailyScope(self, project_id: str, item_id: str, ticket_hash: str, fields: dict[str, Any]) -> dict[str, Any]:
        if self._closing:
            return {"success": False, "message": "驾驶舱正在关闭。"}
        try:
            card = self._daily.submit_scope(project_id, item_id, ticket_hash, fields)
        except (ValueError, RuntimeError, OSError) as error:
            return {"success": False, "message": str(error)}
        self._refresh_daily(emit_now=True, project_id=project_id)
        return {"success": True, "card": card}

    @Slot(str, str, result="QVariant")
    def copyDeskHandoff(self, project_id: str, mission_id: str) -> dict[str, Any]:
        try:
            handoff = self._daily.desk_handoff(project_id, mission_id)
        except (ValueError, RuntimeError, OSError) as error:
            return {"success": False, "message": str(error)}
        clipboard: Any = QGuiApplication.clipboard()
        if clipboard is None:
            return {"success": False, "message": "本机剪贴板不可用。"}
        clipboard.setText(json.dumps(handoff, ensure_ascii=False, indent=2))
        return {"success": True, "message": f"已复制 {handoff['request_id']} 的只读领单入口。"}

    @Slot(str, str, result="QVariant")
    def copyDailyScope(self, project_id: str, item_id: str) -> dict[str, Any]:
        result = self.dailyScope(project_id, item_id)
        if not result["success"]:
            return result
        clipboard: Any = QGuiApplication.clipboard()
        if clipboard is None:
            return {"success": False, "message": "本机剪贴板不可用。"}
        scope = result["scope"]
        clipboard.setText(json.dumps(scope, ensure_ascii=False, indent=2))
        return {"success": True, "message": "已复制本卡的已知范围、七栏缺项及交接入口。"}

    @Slot(str, str, str, result="QVariant")
    def readChangeReview(self, project_id: str, number: str, selection: str) -> dict[str, Any]:
        if self._closing or not project_id or project_id != self._daily_project:
            return {"problem": "当前工程与选择不符，未核验。请重新选择工程。"}
        try:
            return review_change(project_id, number, selection, self.project_handoff, self._facade)
        except ChangeReviewError as error:
            return {"problem": str(error)}
        except (RuntimeError, OSError, ValueError, sqlite3.Error, KeyError, TypeError):
            return {"problem": "变更来源或单据未核验，请核对原登记和文件。"}

    @Slot(str)
    def requestOnboardingSummary(self, project_id: str) -> None:
        """Queue one read-only onboarding summary inspection off the QML main thread."""
        pid = project_id.strip()
        self._onboarding_summary_seq += 1
        seq = self._onboarding_summary_seq
        if self._closing or not self._snapshot_delivery_enabled:
            return
        if not pid or (self._daily_project and pid != self._daily_project):
            self.onboardingSummaryFinished.emit(
                pid, unverified_onboarding_summary(pid, "当前工程与选择不符，未核验。请重新选择工程。")
            )
            return
        self._start_onboarding_worker("summary", pid, seq)

    @Slot(str)
    def requestOnboardingReport(self, project_id: str) -> None:
        """Queue one read-only Markdown onboarding report off the QML main thread."""
        pid = project_id.strip()
        self._onboarding_report_seq += 1
        seq = self._onboarding_report_seq
        if self._closing or not self._snapshot_delivery_enabled:
            return
        if not pid or (self._daily_project and pid != self._daily_project):
            self.onboardingReportFinished.emit(
                pid, unverified_onboarding_report(pid, "当前工程与选择不符，未核验")
            )
            return
        self._start_onboarding_worker("report", pid, seq)

    def _start_onboarding_worker(self, kind: str, project_id: str, seq: int) -> None:
        worker = _OnboardingWorker(
            kind,
            project_id,
            seq,
            self._workspace_root,
            self._studio_root,
            self.project_handoff,
        )
        self._onboarding_workers.append(worker)
        try:
            self._thread_pool.start(worker)
        except RuntimeError:
            self._onboarding_workers.remove(worker)
            if kind == "report":
                self.onboardingReportFinished.emit(
                    project_id, unverified_onboarding_report(project_id, "体检任务未能进入后台")
                )
            else:
                self.onboardingSummaryFinished.emit(
                    project_id, unverified_onboarding_summary(project_id, "体检任务未能进入后台，请重试。")
                )
            return
        if not self._onboarding_poll_timer.isActive():
            self._onboarding_poll_timer.start()

    @Slot(str, result="QVariant")
    def readOnboardingSummary(self, project_id: str) -> dict[str, Any]:
        """Return a read-only onboarding summary aligned with ``auto-pm agent onboard``."""
        pid = project_id.strip()
        if self._closing or not pid or (self._daily_project and pid != self._daily_project):
            return unverified_onboarding_summary(pid, "当前工程与选择不符，未核验。请重新选择工程。")
        return build_onboarding_summary(
            pid,
            workspace_root=self._workspace_root,
            control_root=self._studio_root,
            read_handoff=self.project_handoff,
        )

    @Slot(str, result="QVariant")
    def readOnboardingReport(self, project_id: str) -> dict[str, Any]:
        """Return the read-only Markdown onboarding report for the selected project."""
        pid = project_id.strip()
        if self._closing or not pid or (self._daily_project and pid != self._daily_project):
            return unverified_onboarding_report(pid, "当前工程与选择不符，未核验")
        return build_onboarding_report(
            pid,
            workspace_root=self._workspace_root,
            control_root=self._studio_root,
            read_handoff=self.project_handoff,
        )

    @Slot(str, str, result="QVariant")
    def confirmPersonalStack(self, project_id: str, stack: str) -> dict[str, Any]:
        """Explicitly record the personal workspace stack (python/plc) outside the checkout."""
        if self._closing or not self._snapshot_delivery_enabled:
            return {"success": False, "message": "驾驶舱正在关闭。"}
        pid = project_id.strip()
        if not pid or (self._daily_project and pid != self._daily_project):
            return {"success": False, "message": "当前工程与选择不符，未核验。请重新选择工程。"}
        if self._studio_root.resolve() != self._workspace_root.resolve():
            return {"success": False, "message": "请从原工程根目录确认技术栈。"}
        try:
            require_owner_session()
            if os.path.lexists(self._studio_root / REGISTRY):
                raise PersonalWorkspaceError(
                    "团队受管工作空间请在原团队名册中核对工程技术栈，不通过个人工作区入口覆盖。"
                )
            slot = personal_state_root(self._studio_root)
            if slot is None or pid != f"LOCAL-{slot.name[:16].upper()}":
                raise PersonalWorkspaceError(
                    "当前工程不是已绑定的个人工作区根工程，暂不支持在此确认技术栈。"
                )
            normalized = register_personal_stack(self._studio_root, stack)
        except (
            StudioStateError,
            PersonalWorkspaceError,
            WorkspaceContextError,
            OSError,
            ValueError,
        ) as error:
            return {"success": False, "message": str(error)}
        self.requestSnapshot()
        return {
            "success": True,
            "project_id": pid,
            "stack": normalized,
            "message": f"已确认当前个人工程技术栈为 {normalized}（仅登记在个人工作区，原工程目录未改动）。",
        }

    def project_handoff(self, project_id: str) -> dict[str, Any]:
        """Read the original window binding without accessing the clipboard."""
        return self._service.build_agent_handoff(project_id, cli_argv=self._cli_argv)

    @Slot(str, result="QVariant")
    def copyProjectOnboardHandoff(self, project_id: str) -> dict[str, Any]:
        """Copy an explicit, tamper-evident single-project onboarding handoff without global snapshots."""
        if self._closing:
            return {"success": False, "message": "驾驶舱正在关闭。"}
        try:
            handoff = self.project_handoff(project_id)
        except (AgentOnboardError, OSError, ValueError) as error:
            return {"success": False, "message": str(error)}
        clipboard: Any = QGuiApplication.clipboard()
        if clipboard is None:
            return {"success": False, "message": "本机剪贴板不可用。"}
        clipboard.setText(handoff["clipboard_text"])
        return {
            "success": True,
            "message": f"已复制项目 {handoff['project_id']} 的只读入门入口，直接粘贴给本机 Agent 即可体检并等您提需求。",
            "handoff": handoff,
        }

    @Slot(str, str, result=str)
    def copyPlanningHandoff(self, project_id: str, request_id: str) -> str:
        """Copy a read-only entry point; the agent discovers the live stage after opening it."""
        query = [*self._cli_argv, "pm", "orient", project_id, "--json"]
        message = (
            f"请在本机接手已有需求 {request_id}。按下面的参数数组运行一次只读查询。"
            "在 agent_handoffs 中只处理此任务号，按 required_inputs 和 conditional_inputs 准备并提交范围，"
            "之后交我在驾驶舱审阅。如果当前没有该任务的交接项，请报告最新状态。\n"
            + json.dumps(query, ensure_ascii=False)
        )
        clipboard: Any = QGuiApplication.clipboard()
        if clipboard is None:
            return "本机剪贴板不可用。"
        clipboard.setText(message)
        return "已复制。粘贴到本机 Agent 对话即可继续这张卡。"

    @Slot(str, str, str, str, result="QVariant")
    def createPlanningDraft(
        self, project_id: str, objective: str, acceptance_text: str, kind: str
    ) -> dict[str, Any]:
        """Return the saved identity of the validated, classified PRE_AUTH draft."""
        if self._closing:
            return {"success": False, "message": "驾驶舱正在关闭。"}
        project_id = project_id.strip()
        objective = objective.strip()
        criteria = tuple(line.strip() for line in acceptance_text.splitlines() if line.strip())
        if not project_id or not objective or not criteria:
            return {"success": False, "message": "请选择项目，并填写目标和明确验收。"}
        try:
            intake_kind = IntakeKind(kind.strip().upper())
        except ValueError:
            return {"success": False, "message": "请先选择这件事的类型：迭代、缺陷、紧急或技术债。"}
        try:
            projects = self._service.snapshot().projects
            if project_id not in {card.project_id for card in projects}:
                return {"success": False, "message": "所选项目不在工作空间项目清单中。"}
            current_input = (project_id, objective, criteria, intake_kind.value)
            request_id = self._planning_request_id
            if current_input != self._planning_input or request_id is None:
                request_id = f"REQ-COCKPIT-{uuid4().hex.upper()}"
            intent = PmIntent(
                request_id=request_id,
                subject_project_id=project_id,
                objective=objective,
                acceptance_criteria=criteria,
            )
            self._planning_input = current_input
            self._planning_request_id = request_id
            draft = self._facade.create_classified_planning_draft(intent, intake_kind)
        except sqlite3.Error as error:
            return {"success": False, "message": f"无法确认草稿写入，请核对账本：{error}"}
        except (PmCockpitError, PmFacadeError, ValidationError, OSError, ValueError) as error:
            return {"success": False, "message": f"草稿未保存：{error}"}
        return {
            "success": True,
            "message": "规划草稿已保存，范围待规划。",
            "draft": {
                "request_id": draft.request_id,
                "project_id": draft.subject_project_id,
                "objective": draft.objective,
                "acceptance_criteria": list(draft.acceptance_criteria),
                "state": draft.state,
                "scope_status": "范围待规划",
            },
        }

    @Slot(str, result="QVariant")
    def confirmStart(self, mission_id: str) -> dict[str, Any]:
        """Retain the legacy synchronous confirmation API for non-QML callers."""
        if self._closing:
            return {"success": False, "message": "驾驶舱正在关闭。"}
        return self._confirmation_result("start", mission_id)

    @Slot(str, result="QVariant")
    def startExecution(self, mission_id: str) -> dict[str, Any]:
        """Queue one genuine foreground start and reject same-Mission replays."""
        mission_id = mission_id.strip()
        if not mission_id:
            return {
                "accepted": False,
                "busy": False,
                "message": "未找到可启动的需求。",
            }
        if self._closing:
            return {"accepted": False, "busy": False, "message": "驾驶舱正在关闭。"}
        if mission_id in self._start_workers:
            return {
                "accepted": False,
                "busy": True,
                "message": "该任务正在启动，请勿重复操作。",
            }

        if self._approve_workers:
            return {"accepted": False, "busy": True, "message": "正在办理范围批准，请勿重复操作。"}
        worker = _StartWorker(mission_id, self)
        self._start_workers[mission_id] = worker
        try:
            self._thread_pool.start(worker)
        except RuntimeError as error:
            del self._start_workers[mission_id]
            return {
                "accepted": False,
                "busy": False,
                "message": f"任务未能进入后台执行：{error}",
            }
        if not self._start_poll_timer.isActive():
            self._start_poll_timer.start()
        return {
            "accepted": True,
            "busy": True,
            "message": "已提交启动请求，正在后台执行。",
        }

    @Slot(str, str, result="QVariant")
    @Slot(str, str, str, result="QVariant")
    @Slot(str, str, str, bool, result="QVariant")
    def approveScope(
        self, request_id: str, plan_hash: str, approval_pin: str = "", focus_if_empty: bool = False
    ) -> dict[str, Any]:
        """Queue the user's scope decision. No executor is started here."""
        request_id, plan_hash = request_id.strip(), plan_hash.strip()
        if not request_id or not plan_hash:
            return {"accepted": False, "busy": False, "message": "未找到要批准的范围卡。"}
        if not self._snapshot_delivery_enabled:
            return {"accepted": False, "busy": False, "message": "驾驶舱正在关闭。"}
        if self._approve_workers:
            return {"accepted": False, "busy": True, "message": "正在办理范围批准，请勿重复操作。"}
        worker = _ScopeApprovalWorker(
            request_id, plan_hash, self._service, approval_pin, focus_if_empty=bool(focus_if_empty)
        )
        self._approve_workers[request_id] = worker
        try:
            self._thread_pool.start(worker)
        except RuntimeError as error:
            del self._approve_workers[request_id]
            return {"accepted": False, "busy": False, "message": f"批准未能进入后台：{error}"}
        if not self._approve_poll_timer.isActive():
            self._approve_poll_timer.start()
        return {"accepted": True, "busy": True, "message": "已提交批准，正在后台核验范围。"}

    @Slot(str, str, int, str, int, str, str, result="QVariant")
    def focusManualTicket(
        self, project_id: str, mission_id: str, version: int, active_id: str, active_version: int,
        summary: str, pin: str,
    ) -> dict[str, Any]:
        if self._closing or not self._snapshot_delivery_enabled:
            return {"success": False, "message": "驾驶舱正在关闭。"}
        try:
            note = self._service.focus_manual_ticket(project_id, mission_id, version, active_id, active_version, summary, pin)
        except (PmCockpitError, ValueError) as error:
            return {"success": False, "message": str(error)}
        return {"success": True, "message": note}

    @Slot(str, result="QVariant")
    @Slot(str, str, result="QVariant")
    def confirmAcceptance(self, mission_id: str, approval_pin: str = "") -> dict[str, Any]:
        """Apply one explicit final acceptance, then close it out in the background."""
        if self._closing or not self._snapshot_delivery_enabled:
            return {"success": False, "message": "驾驶舱正在关闭。", "closing": False}
        result = self._confirmation_result("acceptance", mission_id, approval_pin=approval_pin)
        queued = result["success"] and bool(self._queue_closure(mission_id.strip())["accepted"])
        return {**result, "closing": queued}

    @Slot(str, result="QVariant")
    def retryClosure(self, mission_id: str) -> dict[str, Any]:
        """Queue one more closure attempt for an accepted Mission; replays are idempotent."""
        return self._queue_closure(mission_id.strip())

    def _queue_closure(self, mission_id: str) -> dict[str, Any]:
        if not mission_id:
            return {"accepted": False, "busy": False, "message": "未找到可同步的需求。"}
        if not self._snapshot_delivery_enabled:
            return {"accepted": False, "busy": False, "message": "驾驶舱正在关闭。"}
        if mission_id in self._close_workers:
            return {"accepted": False, "busy": True, "message": "该需求正在同步，请勿重复操作。"}
        worker = _CloseWorker(mission_id, self._service)
        self._close_workers[mission_id] = worker
        try:
            self._thread_pool.start(worker)
        except RuntimeError as error:
            del self._close_workers[mission_id]
            return {
                "accepted": False,
                "busy": False,
                "message": f"收尾未能进入后台：{error}",
            }
        if not self._close_poll_timer.isActive():
            self._close_poll_timer.start()
        return {"accepted": True, "busy": True, "message": "已提交收尾请求，正在后台同步。"}

    def _confirmation_result(self, action: str, mission_id: str, *, approval_pin: str = "") -> dict[str, Any]:
        if not mission_id.strip():
            return {"success": False, "message": "未找到可确认的需求。"}
        try:
            card = (
                self._service.confirm_start(mission_id)
                if action == "start"
                else self._service.confirm_acceptance(mission_id, **({"approval_pin": approval_pin} if approval_pin else {}))
            )
        except PmCockpitError as error:
            return {"success": False, "message": str(error)}
        return {
            "success": True,
            "message": card.summary,
            "confirmation": card.model_dump(mode="json"),
        }

    def _poll_start_workers(self) -> None:
        completed = tuple(
            mission_id
            for mission_id, worker in self._start_workers.items()
            if worker.done
        )
        for mission_id in completed:
            worker = self._start_workers.pop(mission_id)
            if not self._snapshot_delivery_enabled:
                continue
            success, message = worker.result or (False, "任务启动结果不可用。")
            self.startFinished.emit(mission_id, success, message)
        if not self._start_workers:
            self._start_poll_timer.stop()

    def _poll_close_workers(self) -> None:
        completed = tuple(
            mission_id for mission_id, worker in self._close_workers.items() if worker.done
        )
        for mission_id in completed:
            worker = self._close_workers.pop(mission_id)
            if not self._snapshot_delivery_enabled:
                continue
            completed_ok, message = worker.result or (False, _CLOSE_RESULT_MISSING)
            self.closureFinished.emit(mission_id, completed_ok, message)
        if not self._close_workers:
            self._close_poll_timer.stop()

    def _poll_approve_workers(self) -> None:
        completed = tuple(
            request_id for request_id, worker in self._approve_workers.items() if worker.done
        )
        for request_id in completed:
            worker = self._approve_workers.pop(request_id)
            if not self._snapshot_delivery_enabled:
                continue
            success, message = worker.result or (False, "批准结果不可用，已保留现场。")
            self.scopeApprovalFinished.emit(request_id, success, message)
        if not self._approve_workers:
            self._approve_poll_timer.stop()

    def _poll_snapshot_worker(self) -> None:
        worker = self._snapshot_worker
        if worker is None or not worker.done:
            return
        self._snapshot_worker = None
        self._snapshot_poll_timer.stop()
        if not self._snapshot_delivery_enabled:
            return
        if worker.result is None:
            self.snapshotFinished.emit({
                "success": False,
                "snapshot": {},
                "message": worker.error or "无法读取驾驶舱状态。",
            })
            return
        if worker.revision != self._daily_revision:
            self.requestSnapshot()
        elif worker.project_id:
            self.dailyQueueChanged.emit(worker.project_id, {
                "success": worker.daily_queue is not None, "queue": worker.daily_queue, "message": worker.daily_error,
            })
        self.snapshotFinished.emit({
            "success": True,
            "snapshot": worker.result.model_dump(mode="json"),
            "message": "",
        })

    def _poll_evidence_worker(self) -> None:
        worker = self._evidence_worker
        if worker is None or not worker.done:
            return
        self._evidence_worker = None
        self._evidence_poll_timer.stop()
        if not self._snapshot_delivery_enabled:
            return
        if worker.result is None:
            self.evidenceFinished.emit({
                "success": False,
                "project_id": worker.project_id,
                "evidence": {},
                "message": worker.error or "无法读取证据。",
            })
            return
        self.evidenceFinished.emit({
            "success": True,
            "project_id": worker.project_id,
            "evidence": worker.result.model_dump(mode="json"),
            "message": "",
        })

    def _poll_onboarding_workers(self) -> None:
        still_running: list[_OnboardingWorker] = []
        for worker in self._onboarding_workers:
            if not worker.done:
                still_running.append(worker)
                continue
            if not self._snapshot_delivery_enabled or self._closing:
                continue
            if self._daily_project and worker.project_id != self._daily_project:
                continue
            if worker.kind == "report":
                if worker.seq == self._onboarding_report_seq and worker.result is not None:
                    self.onboardingReportFinished.emit(worker.project_id, worker.result)
            elif worker.seq == self._onboarding_summary_seq and worker.result is not None:
                self.onboardingSummaryFinished.emit(worker.project_id, worker.result)
        self._onboarding_workers = still_running
        if not self._onboarding_workers:
            self._onboarding_poll_timer.stop()

    def pending_tasks(self) -> tuple[str, ...]:
        """Names of the background tasks that have been started and have not finished."""
        workers: list[_StartWorker | _CloseWorker | _ScopeApprovalWorker | _SnapshotWorker | _EvidenceWorker | None] = [
            *self._start_workers.values(),
            *self._close_workers.values(),
            *self._approve_workers.values(),
            self._snapshot_worker,
            self._evidence_worker,
        ]
        return tuple(type(worker).__name__ for worker in workers if worker is not None and not worker.done)

    def shutdown(self, timeout_ms: int = 60_000) -> bool:
        """Refuse new work, then wait (bounded) for the tasks already running; never touches the shared pool."""
        deadline = time.monotonic() + timeout_ms / 1000
        self.beginShutdown()
        if self._owns_thread_pool:
            # A runnable publishes its result before Qt returns from its native
            # callback. Join this window's pool before destroying the engine/bridge.
            if not self._thread_pool.waitForDone(timeout_ms):
                return False
        else:
            while self.pending_tasks() or any(not w.done for w in self._onboarding_workers):
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)
        self._onboarding_workers.clear()
        # Reap the cancelled optional GitHub probe child without blocking normal local operations.
        while self._github.pending():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        self._disable_snapshot_delivery()
        return True

    def _disable_snapshot_delivery(self, *_args: object) -> None:
        self._start_poll_timer.stop()
        self._evidence_poll_timer.stop()
        self._onboarding_poll_timer.stop()
        self._close_poll_timer.stop()
        self._approve_poll_timer.stop()
        self.stopSnapshotRefresh()
