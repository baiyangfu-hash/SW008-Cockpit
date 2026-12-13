"""Manual release checks and separately confirmed downloads for SW008-Cockpit."""

from __future__ import annotations

from concurrent.futures import Future
from threading import Thread
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication

from auto_pm import __version__
from auto_pm.application.core.update_check_service import (
    DEFAULT_TIMEOUT_SECONDS,
    OFFICIAL_RELEASES_INDEX_URL,
    UpdateCheckResult,
    check_for_updates,
    is_trusted_release_url,
)
from auto_pm.ui.qml.bridges.update_download import UpdateDownload


class UpdateCheckBridge(QObject):
    """Expose manual, read-only update checks to QML with zero startup network activity."""

    changed = Signal()

    def __init__(
        self,
        root: str,
        parent: QObject | None = None,
        *,
        workspace: str = "",
        current_version: str = "",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        endpoint_url: str = "",
        allow_test_endpoint: bool = False,
    ) -> None:
        super().__init__(parent)
        self._root = root
        self._download = UpdateDownload(root, workspace, self)
        self._current_version = (current_version or __version__).strip()
        self._timeout_seconds = timeout_seconds
        self._endpoint_url = endpoint_url
        self._allow_test_endpoint = allow_test_endpoint
        self._state = "idle"
        self._checking = False
        self._has_update = False
        self._latest_version = ""
        self._message = "点击「检查更新」手动查询官方最新正式版（只读，不自动联网）。"
        self._release_url = ""
        self._zip_sha256 = ""
        self._notes_summary = ""
        self._checked_at = ""
        self._copy_status = ""
        self._job: Future[UpdateCheckResult] | None = None
        self._closed = False
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._poll)

    @Property(QObject, constant=True)
    def download(self) -> UpdateDownload:
        return self._download

    @Property(str, notify=changed)
    def state(self) -> str:
        return self._state

    @Property(bool, notify=changed)
    def checking(self) -> bool:
        return self._checking

    @Property(bool, notify=changed)
    def hasUpdate(self) -> bool:
        return self._has_update

    @Property(str, notify=changed)
    def currentVersion(self) -> str:
        return self._current_version

    @Property(str, notify=changed)
    def latestVersion(self) -> str:
        return self._latest_version

    @Property(str, notify=changed)
    def message(self) -> str:
        return self._message

    @Property(str, notify=changed)
    def releaseUrl(self) -> str:
        return self._release_url

    @Property(str, constant=True)
    def officialReleasesUrl(self) -> str:
        return OFFICIAL_RELEASES_INDEX_URL

    @Property(str, notify=changed)
    def actionUrl(self) -> str:
        return self._release_url or OFFICIAL_RELEASES_INDEX_URL

    @Property(str, notify=changed)
    def copyStatus(self) -> str:
        return self._copy_status

    @Property(str, notify=changed)
    def zipSha256(self) -> str:
        return self._zip_sha256

    @Property(str, notify=changed)
    def notesSummary(self) -> str:
        return self._notes_summary

    @Property(str, notify=changed)
    def checkedAt(self) -> str:
        return self._checked_at

    @Slot()
    def checkForUpdates(self) -> None:
        if self._closed or self._job is not None or self._download.retained:
            return
        self._download.select(None)
        self._release_url = ""
        self._notes_summary = self._zip_sha256 = self._latest_version = ""
        self._has_update = False
        self._state = "checking"
        self._checking = True
        self._copy_status = ""
        self._message = "正在检查官方最新正式版（只读）…"
        self.changed.emit()

        job: Future[UpdateCheckResult] = Future()
        self._job = job
        root = self._root
        current_version = self._current_version
        timeout_seconds = self._timeout_seconds
        endpoint_url = self._endpoint_url
        allow_test_endpoint = self._allow_test_endpoint

        def run() -> None:
            try:
                result = check_for_updates(
                    root,
                    current_version=current_version,
                    timeout_seconds=timeout_seconds,
                    endpoint_url=endpoint_url,
                    allow_test_endpoint=allow_test_endpoint,
                )
            except Exception:  # noqa: BLE001 - UI bridge must never raise out of daemon thread
                result = UpdateCheckResult(
                    status="unavailable",
                    current_version=current_version,
                    latest_version="",
                    has_update=False,
                    message="暂时无法检查更新；本地功能照常。",
                    release_url="",
                    zip_sha256="",
                    notes_summary="",
                    checked_at="",
                )
            job.set_result(result)

        try:
            Thread(target=run, name="cockpit-update-check", daemon=True).start()
        except RuntimeError:
            self._job = None
            self._checking = False
            self._state = "unavailable"
            self._message = "无法启动检查更新后台线程；本地功能照常。"
            self.changed.emit()
            return
        self._timer.start()

    def _poll(self) -> None:
        if self._job is None or not self._job.done():
            return
        result = self._job.result()
        self._job = None
        self._timer.stop()
        if self._closed:
            return
        self._state = result.status
        self._checking = False
        self._has_update = result.has_update
        self._current_version = result.current_version or self._current_version
        self._latest_version = result.latest_version
        self._download.select(result)
        self._message = result.message
        if self._download.available:
            self._message = (
                f"发现官方新版本 v{result.latest_version}。可选择下载到本地或打开官方发布页。"
            )

        self._release_url = result.release_url
        self._zip_sha256 = result.zip_sha256
        self._notes_summary = result.notes_summary
        self._checked_at = result.checked_at
        self.changed.emit()

    @Slot(result=bool)
    def openReleasePage(self) -> bool:
        target = self._release_url or OFFICIAL_RELEASES_INDEX_URL
        if self._closed or not is_trusted_release_url(target):
            return False
        return bool(QDesktopServices.openUrl(QUrl(target)))

    @Slot(result=bool)
    def copyOfficialReleasesUrl(self) -> bool:
        target = self._release_url or OFFICIAL_RELEASES_INDEX_URL
        if self._closed or not is_trusted_release_url(target):
            return False
        clipboard: Any = QGuiApplication.clipboard()
        if clipboard is None:
            return False
        result = self._download.selected
        if result and result.release_url == target and result.asset and result.direct_link_verified:
            target = result.asset.url
            self._copy_status = f"已复制官方固定版本下载地址：{target}"
        else:
            self._copy_status = f"已复制官方发布页地址：{target}"
        clipboard.setText(target)
        self.changed.emit()
        return True

    def stop_download(self) -> None:
        self._download.stopForSwitch()

    def pending(self) -> bool:
        return self._job is not None and not self._job.done()

    @Slot()
    def close(self) -> None:
        self._closed = True
        self._download.close()
        self._timer.stop()
