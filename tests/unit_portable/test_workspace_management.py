"""Paused workspaces retain a per-user preference and discard stale watcher updates."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from auto_pm.infrastructure.workspace_management import (
    management_paused,
    pause_preference,
    set_management_paused,
)
from auto_pm.ui.qml.bridges.file_watcher_bridge import FileWatcherBridge


@pytest.fixture
def workspaces(tmp_path, monkeypatch):
    data = tmp_path / "user-data"
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "synthetic-home")
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("LOCALAPPDATA", str(data))
    first = tmp_path / "workspace-one"
    second = tmp_path / "workspace-two"
    first.mkdir()
    second.mkdir()
    return first, second


def test_pause_and_resume_preserve_user_files(workspaces):
    first, second = workspaces
    for _ in range(2):
        set_management_paused(first, True)
        assert management_paused(first)
        assert not management_paused(second)
    marker = pause_preference(first)
    assert not marker.is_relative_to(first)
    for _ in range(2):
        set_management_paused(first, False)
        assert not management_paused(first)
    marker.write_text("synthetic user content", encoding="utf-8")
    with pytest.raises(ValueError):
        set_management_paused(first, False)
    assert marker.read_text(encoding="utf-8") == "synthetic user content"
    assert not list(first.iterdir()) and not list(second.iterdir())


def test_running_watcher_uses_current_workspace_preference(workspaces, monkeypatch):
    first, second = workspaces
    app = QCoreApplication.instance() or QCoreApplication([])
    watcher = FileWatcherBridge(str(first))
    finished = []
    started = []
    monkeypatch.setattr(watcher, "_start_sync", lambda: started.append(True))
    watcher.syncFinished.connect(lambda *args: finished.append(args))
    watcher.rebuild(str(first))
    assert watcher.isWatcherEnabled()
    watcher._worker_generation = watcher._workspace_generation
    watcher._sync_in_progress = watcher._pending_sync = True
    # A second process pauses the current workspace during a sync.
    set_management_paused(first, True)
    watcher._on_debounce_timeout()
    assert not watcher.isWatcherEnabled()
    assert not watcher._pending_sync
    watcher._current_worker = SimpleNamespace(done=True, result=(1, 0, 1, ""))
    watcher._poll_worker()
    watcher.syncNow()
    assert not finished and not started and not watcher.watchedDirectoryCount()
    watcher.rebuild(str(second))
    watcher.syncNow()
    assert watcher.isWatcherEnabled() and started == [True]
    watcher.rebuild(str(first))
    assert not watcher.isWatcherEnabled() and not watcher.watchedDirectoryCount()
    watcher.toggleWatcher(True)
    assert watcher.isWatcherEnabled() and not management_paused(first)
    app.processEvents()
