"""One explicitly confirmed download owned by a single update dialog's window."""

from __future__ import annotations

import stat
import sys
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, QUrl, Signal, Slot

from auto_pm.application.core.paths import get_config_file_path
from auto_pm.application.core.release_download import DownloadError, DownloadResult, ReleaseDownload
from auto_pm.application.core.update_check_service import UpdateCheckResult
from auto_pm.infrastructure.personal_workspace import (
    personal_data_directory,
    registered_personal_roots,
)

_FAILURES = {
    "target exists": "已有同名文件，未覆盖。请选择其他目录。",
    "protected directory": "请选择程序、工程和个人数据目录以外的文件夹。",
    "offline": "处于离线模式，未继续下载。",
    "insufficient space": "可用空间不足，请检查保存目录。",
    "asset changed": "发布或资产信息已变化，请重新检查更新。",
    "validator changed": "服务器无法确认原分片，已停止续传。",
    "checkpoint damaged": "断点校验失败，未使用原分片。请选择其他空目录从头下载。",
    "digest mismatch": "校验失败。未保存可用的更新包，请勿使用本次数据。",
    "size mismatch": "大小校验失败。未保存可用的更新包，请勿使用本次数据。",
}


def _protected(workspace: Path, folder: Path) -> tuple[Path, ...]:
    exe = Path(sys.executable).parent
    bundle = exe.parent if exe.name.casefold() == "runtime" else exe
    if not folder.is_absolute() or folder.drive.startswith("\\\\"):
        raise DownloadError("unsafe directory")
    for parent in (folder, *folder.parents):
        if parent.name.casefold() in {".sw008-download", ".git", ".auto-pm"}:
            raise DownloadError("protected directory")
        marker = parent / ".git"
        try:
            info = marker.lstat()
        except FileNotFoundError:
            continue
        # Git worktree pointers and populated repositories are protected. An empty
        # directory alone does not establish a checkout. Registered roots always win.
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or any(marker.iterdir())
        ):
            raise DownloadError("protected directory")
    return (
        workspace,
        bundle,
        Path(get_config_file_path()).parent,
        personal_data_directory(),
        *(root for root, _, _ in registered_personal_roots()),
    )


@dataclass(frozen=True)
class _Stopped:
    reason: str
    checkpoint: int | None


def _stopped(task: ReleaseDownload, exc: Exception) -> _Stopped:
    # Rehash on the worker, never in the GUI event loop.
    reason = str(exc) if isinstance(exc, DownloadError) else "download unavailable"
    checkpoint = None
    if reason in {"retry budget", "download unavailable", "stopped", "offline", "timeout"}:
        try:
            probe = ReleaseDownload(
                task.root, task.destination, task.selected, protected_roots=task.protected
            )
            checkpoint = probe.inspect_checkpoint()
        except (
            DownloadError,
            OSError,
            ValueError,
            KeyError,
            AttributeError,
            TypeError,
            RecursionError,
        ):
            reason = "checkpoint damaged"
    return _Stopped(reason, checkpoint)


class UpdateDownload(QObject):
    changed = Signal()

    def __init__(self, root: str, workspace: str, parent: QObject):
        super().__init__(parent)
        self.root = Path(root)
        self.workspace = Path(workspace or root)
        self.selected: UpdateCheckResult | None = None
        self.task: ReleaseDownload | None = None
        self._thread: Thread | None = None
        self._outcome: Future[DownloadResult | _Stopped | None] = Future()
        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._poll)
        self._data: dict[str, Any] = {"stage": "idle", "text": "", "fraction": -1.0}
        self.closed = False

    @Property(dict, notify=changed)
    def info(self) -> dict[str, Any]:
        return self._data

    @Property(bool, notify=changed)
    def available(self) -> bool:
        return bool(
            not self.closed and self.selected and self.selected.has_update and self.selected.asset
        )

    @Property(bool, notify=changed)
    def retained(self) -> bool:
        return self._thread is not None or self._data["stage"] in (
            "paused",
            "restart",
            "cancelling",
        )

    def select(self, result: UpdateCheckResult | None) -> None:
        if not self.retained:
            self.task = None
            self.selected = result
            self._show("idle", "")

    def _show(self, stage: str, text: str, fraction: float = -1.0) -> None:
        self._data = dict(stage=stage, text=text, fraction=fraction)
        self.changed.emit()

    @Slot(QUrl)
    def start(self, url: QUrl) -> None:
        if not self.available or self.retained:
            return
        if not url.isLocalFile() or url.host() or url.hasQuery() or url.hasFragment():
            self._show("failed", "请选择本机目录。")
            return
        self._launch(Path(url.toLocalFile()), False)

    @Slot()
    def continueTask(self) -> None:
        if self.closed or self._thread or self.task is None:
            return
        stage = self._data["stage"]
        if stage in ("paused", "restart"):
            self._launch(self.task.destination, stage == "paused")

    def _launch(self, folder: Path, resume: bool) -> None:
        result = self.selected
        if result is None or result.asset is None or self.closed:
            return
        try:
            task = ReleaseDownload(
                self.root, folder, result, protected_roots=_protected(self.workspace, folder)
            )
        except (DownloadError, RuntimeError, ValueError, OSError) as error:
            self._show("failed", _FAILURES.get(str(error), "无法核验保存目录，已停止。"))
            return
        self.task = task
        outcome: Future[DownloadResult | _Stopped | None] = Future()
        self._outcome = outcome

        def worker() -> None:
            try:
                if not resume and task.inspect_checkpoint():
                    outcome.set_result(None)
                    return
                outcome.set_result(task.run(resume=resume))
            except Exception as exc:
                outcome.set_result(_stopped(task, exc))

        self._thread = Thread(target=worker, name="cockpit-release-download", daemon=False)
        try:
            self._thread.start()
        except RuntimeError:
            self._thread = None
            self._show("failed", "无法启动下载任务。")
            return
        self._show("metadata", "正在核对保存目录、断点和正式资产…")
        self._timer.start()

    @Slot()
    def pause(self) -> None:
        if self._thread and self.task and self._data["stage"] != "cancelling":
            self._show("pausing", "正在暂停…")
            self.task.pause()

    @Slot()
    def cancel(self) -> None:
        if self.task and self.retained and self._data["stage"] != "cancelling":
            self._show("cancelling", "正在取消…")
            self.task.pause()
            self._timer.start()

    def _cancelled(self, task: ReleaseDownload) -> None:
        task.cancel()
        status = task.cleanup_status()
        message = {
            "cleaned": "已取消，本次临时文件已清理。",
            "empty": "已取消，没有待清理的临时文件。",
            "residual": "已取消，仍有临时文件残留。原文件未改动。",
            "unknown": "已取消，无法确认清理结果，可能仍有临时文件。原文件未改动。",
        }
        self._show("cancelled", message[status])

    def _poll(self) -> None:
        task = self.task
        if task is None:
            return
        stage = self._data["stage"]
        if self._thread and self._thread.is_alive():
            if stage in ("pausing", "cancelling"):
                return
            p = task.progress
            if p.stage == "verifying":
                self._show("verifying", "正在校验大小、SHA-256 和资产身份…")
            elif p.stage == "transfer":
                label = (
                    "正在分片下载" if p.mode == "range" else "已降级为单连接，暂停后需要从头下载"
                )
                self._show(
                    "transfer",
                    f"{label} · {p.completed * 100 // p.total}%（已复用 {p.reused} 字节）",
                    p.completed / p.total,
                )
            return
        if self._thread:
            self._thread.join()
            self._thread = None
        self._timer.stop()
        result = self._outcome.result()
        if isinstance(result, DownloadResult):
            mode = "分片" if result.mode == "range" else "已降级为单连接"
            self._show(
                "saved", f"{mode} · 大小与 SHA-256 校验通过，已保存到 {result.path}。未安装。"
            )
        elif stage == "cancelling":
            self._cancelled(task)
        elif result is None or result.checkpoint:
            self._show("paused", "已暂停，已核实本地分片。继续时将核对服务器。")
        elif result.checkpoint == 0 and stage == "pausing":
            self._show("restart", "已暂停，没有有效断点，需要从头下载。")
        else:
            if result.reason in (
                "asset changed",
                "digest mismatch",
                "size mismatch",
                "validator changed",
                "range changed",
            ):
                self.selected = None
            self._show(
                "failed",
                _FAILURES.get(
                    result.reason, "下载未完成，未保存可用的更新包。可重新检查或打开官方发布页。"
                ),
            )

    @Slot()
    def stopForSwitch(self) -> None:
        if self._thread or self._data["stage"] == "cancelling":
            self.pause()
            if self._thread:
                self._thread.join()
            self._poll()

    def close(self) -> None:
        self.closed = True
        self.stopForSwitch()
        self._timer.stop()
