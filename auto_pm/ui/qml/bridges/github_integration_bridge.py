"""Run the optional GitHub probe separately from local cockpit operations."""

from __future__ import annotations

from concurrent.futures import Future
from datetime import datetime
from threading import Thread

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from auto_pm.application.core.github_integration import (
    DISABLED,
    ProbeProcess,
    github_preference,
    probe_github,
    save_github_enabled,
)


class GithubIntegrationBridge(QObject):
    changed = Signal()

    def __init__(self, root: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._root = root
        self._enabled = github_preference(root) is not False
        self._message = "尚未检查 GitHub 连接。" if self._enabled else DISABLED
        self._state = "unchecked" if self._enabled else "disabled"
        self._job: Future[tuple[str, str]] | None = None
        self._process: ProbeProcess | None = None
        self._stale = False
        self._closed = False
        self._last_checked = ""
        self._retry = QTimer(self)
        self._retry.setInterval(90_000)
        self._retry.timeout.connect(self._refresh_automatically)
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._poll)

    @Property(bool, notify=changed)
    def active(self) -> bool:
        return self._enabled

    @Property(str, notify=changed)
    def state(self) -> str:
        return self._state

    @Property(str, notify=changed)
    def message(self) -> str:
        suffix = f"（最近检查 {self._last_checked}）" if self._last_checked else ""
        return self._message + suffix

    def _show(self, state: str, message: str) -> None:
        self._state, self._message = state, message
        self.changed.emit()

    @Slot(bool)
    def setActive(self, enabled: bool) -> None:
        if self._closed or self._enabled == enabled:
            return
        try:
            save_github_enabled(self._root, enabled)
        except (OSError, ValueError, RuntimeError):
            self._show(self._state, "无法保存 GitHub 设置；原设置未改变。")
            return
        self._enabled = enabled
        if not enabled:
            self._retry.stop()
            self._last_checked = ""
            self._stale = self._job is not None
            if self._process is not None:
                self._process.cancel()
            self._show("disabled", DISABLED)
        else:
            self.refresh()

    @Slot()
    def refresh(self) -> None:
        if self._closed or not self._enabled:
            return
        self._retry.start()
        self._start_probe(show_checking=True)

    def _refresh_automatically(self) -> None:
        self._start_probe(show_checking=False)

    def _start_probe(self, *, show_checking: bool) -> None:
        if self._closed or not self._enabled:
            return
        if show_checking:
            self._show("checking", "正在后台检查 GitHub 连接…")
        if self._job is not None:
            return
        job: Future[tuple[str, str]] = Future()
        self._job = job
        root = self._root
        process = self._process = ProbeProcess()

        def run() -> None:
            try:
                job.set_result(probe_github(root, process))
            except Exception:  # noqa: BLE001 - UI bridge must never raise out of daemon thread
                job.set_result(("unavailable", "离线模式：无法核对 GitHub 连接；本地功能照常（未核验远端门禁）。"))

        try:
            Thread(target=run, name="cockpit-github-check", daemon=True).start()
        except RuntimeError:
            self._job = self._process = None
            self._show("unavailable", "离线模式：无法启动 GitHub 连接检查；本地功能照常（未核验远端门禁）。")
            return
        self._timer.start()

    def _poll(self) -> None:
        if self._job is None or not self._job.done():
            return
        result = self._job.result()
        self._job = self._process = None
        self._timer.stop()
        stale, self._stale = self._stale, False
        if self._closed or not self._enabled:
            return
        if stale:
            self.refresh()
        else:
            if result[0] == "unconfigured":
                self._retry.stop()
            self._last_checked = datetime.now().strftime("%H:%M:%S")
            self._show(*result)

    def pending(self) -> bool:
        return self._job is not None and not self._job.done()

    def close(self) -> None:
        self._closed = True
        self._retry.stop()
        self._timer.stop()
        if self._process is not None:
            self._process.cancel()
