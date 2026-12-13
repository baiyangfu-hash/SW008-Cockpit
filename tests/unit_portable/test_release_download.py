"""Loopback only. Product URL selection and redirect validation stay active."""

from __future__ import annotations

import hashlib
import http.client
import json
import socket
import statistics
import subprocess
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from auto_pm.application.core import github_integration
from auto_pm.application.core import release_download as dl

UNIT = 32768
BODY = bytes(range(256)) * (UNIT * 7 // 256) + b"end"
DIGEST = hashlib.sha256(BODY).hexdigest()
PAGE = dl.OFFICIAL_RELEASE_TAG_PREFIX + "v9.9.9"
SELECTED = dl.UpdateCheckResult(
    "update_available", "1.3.6", "9.9.9", True, "", PAGE, DIGEST, "", ""
)


class Fixture:
    def __init__(self, tmp_path):
        self.root = tmp_path / "project"
        self.dest = tmp_path / "chosen"
        self.root.mkdir()
        self.dest.mkdir()
        self.asset = dict(
            id=29,
            name=dl.PORTABLE_ZIP_NAME,
            digest="sha256:" + DIGEST,
            size=len(BODY),
            state="uploaded",
        )
        self.metadata = dict(
            id=18,
            tag_name="v9.9.9",
            html_url=PAGE,
            draft=False,
            prerelease=False,
            assets=[self.asset],
        )
        self.mode = "normal"
        self.reset()

    def reset(self):
        self.sent = []
        self.checks = []
        self.requests = []
        self.peak = self.active = 0
        self.once = True
        self.delay = 0.01
        self.lock = threading.Lock()
        self.first = threading.Event()
        self.release = threading.Event()

    def task(self, **kwargs):
        return dl.ReleaseDownload(
            self.root, self.dest, SELECTED, protected_roots=(self.root,), **kwargs
        )

    def handle(self, h):
        assert not h.headers.get("Cookie") and not h.headers.get("Authorization")
        assert h.headers["Accept-Encoding"] == "identity"
        if h.path in (dl._API + "/tags/v9.9.9", dl._API + "/latest"):
            self.checks.append(h.path)
            h.send_response(200)
            h.end_headers()
            h.wfile.write(json.dumps(self.metadata).encode())
            return
        assert h.path == dl._API + "/assets/29"
        requested = h.headers.get("Range")
        start, end = map(int, requested[6:].split("-")) if requested else (0, len(BODY) - 1)
        with self.lock:
            self.requests.append((start, h.headers.get("If-Range")))
            interrupt = start == UNIT and self.once
            if interrupt:
                self.once = False
        if self.mode == "redirect":
            h.send_response(302)
            h.send_header("Location", "https://untrusted.invalid/x?secret=CANARY")
            h.end_headers()
            return
        if self.mode == "rate" and interrupt:
            h.send_response(429)
            h.send_header("Retry-After", "1")
            h.end_headers()
            return
        if self.mode == "auth" or (start and self.mode == "416"):
            h.send_response(403 if self.mode == "auth" else 416)
            h.end_headers()
            return
        full = not requested or self.mode == "full" or (start and self.mode == "late200")
        if full:
            start, end = 0, len(BODY) - 1
        data = BODY[start : end + 1]
        if self.mode == "digest":
            data = b"Z" + data[1:]
        if start and self.mode == "extra":
            data += b"x"
        if self.mode == "hold" and start:
            self.first.set()
            self.release.wait(3)
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.mode in ("connection", "drop"):
                time.sleep(len(data) / (UNIT * 25))
            elif self.mode == "shared":
                time.sleep(0.01)
            else:
                time.sleep(self.delay * (2 if start == UNIT else 1))
            h.send_response(200 if full else 206)
            if not full:
                left = start + 1 if start and self.mode == "wrong" else start
                h.send_header("Content-Range", f"bytes {left}-{end}/{len(BODY)}")
                etag = '"changed"' if start and self.mode == "changed" else '"stable"'
                h.send_header("ETag", "W/" + etag if self.mode == "weak" else etag)
            if start and self.mode == "encoding":
                h.send_header("Content-Encoding", "gzip")
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            if (interrupt and self.mode == "drop") or (start and self.mode == "short"):
                data = data[: UNIT // 2]
            h.wfile.write(data)
            self.sent.append((start, len(data)))
        finally:
            with self.lock:
                self.active -= 1


@pytest.fixture
def local(tmp_path, monkeypatch):
    fixture = Fixture(tmp_path)
    monkeypatch.setattr(dl, "_CHUNK", UNIT)
    monkeypatch.setattr(
        github_integration, "get_config_file_path", lambda: str(tmp_path / "config.json")
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                fixture.handle(self)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fixture.port = server.server_port
    thread = threading.Thread(target=server.serve_forever, args=(0.02,))
    thread.start()

    def loopback(host, timeout):
        assert host == "api.github.com"
        return http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)

    monkeypatch.setattr(dl, "_connect", loopback)
    try:
        yield fixture
    finally:
        fixture.release.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("mode", ["normal", "weak", "full", "rate"])
def test_modes(local, mode):
    local.mode = mode
    result = local.task().run()
    assert result.path.read_bytes() == BODY
    assert list(local.dest.iterdir()) == [result.path]
    if mode in ("normal", "rate"):
        assert local.peak == 2
        assert local.requests.count((0, None)) == 1
        assert all(tag == '"stable"' for _, tag in local.requests[1:])
        assert result.retries == int(mode == "rate")
    else:
        assert result.mode.startswith("single")
        assert len(local.requests) == (2 if mode == "weak" else 1)


@pytest.mark.parametrize(
    "mode",
    [
        "auth",
        "redirect",
        "late200",
        "416",
        "wrong",
        "extra",
        "encoding",
        "changed",
        "digest",
        "short",
    ],
)
def test_refusal(local, mode):
    local.mode = mode
    task = local.task(retries=1)
    with pytest.raises(dl.DownloadError) as failure:
        task.run()
    assert not task.target.exists()
    assert "CANARY" not in str(failure.value)
    assert all(b"CANARY" not in p.read_bytes() for p in local.dest.rglob("*") if p.is_file())
    assert task.retries <= 1


@pytest.mark.parametrize("change", ["duplicate", "size", "digest", "draft", "prerelease", "state"])
def test_bad_metadata(local, change):
    if change == "duplicate":
        local.metadata["assets"].append(local.asset)
    elif change in ("draft", "prerelease"):
        local.metadata[change] = True
    else:
        local.asset[change] = 0 if change == "size" else "wrong"
    with pytest.raises(dl.DownloadError):
        local.task().run()
    assert not local.requests and not list(local.dest.iterdir())


@pytest.mark.parametrize("damage", ["none", "local", "identity", "link"])
def test_resume(local, damage):
    local.mode = "drop"
    with pytest.raises(dl.DownloadError, match="retry budget"):
        local.task(connections=1, retries=0).run()
    part = local.dest / ".sw008-download" / "archive.part"
    assert part.read_bytes() == BODY[:UNIT]
    local.reset()
    local.mode = "normal"
    if damage == "local":
        part.write_bytes(b"X" * UNIT)
    if damage == "identity":
        local.asset["id"] += 1
    if damage == "link":
        part.unlink()
        part.symlink_to(local.root / "outside")
    task = local.task()
    if damage in ("identity", "link"):
        with pytest.raises(dl.DownloadError):
            task.run(resume=True)
        assert not local.requests and not task.target.exists() and not list(local.root.iterdir())
        return
    result = task.run(resume=True)
    assert result.path.read_bytes() == BODY
    assert result.reused_bytes == (0 if damage == "local" else UNIT)
    assert (
        (0, '"stable"') in local.requests if damage == "local" else min(local.requests)[0] == UNIT
    )


def test_offline_and_unsafe(local, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("network attempt")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(dl, "_connect", forbidden)
    github_integration.save_github_enabled(local.root, False)
    with pytest.raises(dl.DownloadError, match="offline"):
        local.task().run()
    github_integration.save_github_enabled(local.root, True)
    original = local.dest
    link = original / "link"
    link.symlink_to(local.root, target_is_directory=True)
    for destination in (link, local.root, original / ".."):
        local.dest = destination
        with pytest.raises(dl.DownloadError):
            local.task().run()
    assert not list(local.root.iterdir()) and list(original.iterdir()) == [link]
    local.dest = original
    target = local.task().target
    target.write_bytes(b"old")
    with pytest.raises(dl.DownloadError):
        local.task().run()
    assert target.read_bytes() == b"old"


@pytest.mark.parametrize("action", ["cancel", "offline", "replace", "collision"])
def test_active_stop(local, action):
    local.mode = "hold"
    task = local.task()
    errors = []

    def worker():
        try:
            task.run()
        except dl.DownloadError as error:
            errors.append(error)

    thread = threading.Thread(target=worker)
    thread.start()
    assert local.first.wait(3)
    with pytest.raises(dl.DownloadError, match="busy"):
        local.task().run()
    if action == "cancel":
        task.cancel()
    elif action == "offline":
        github_integration.save_github_enabled(local.root, False)
    elif action == "replace":
        part = local.dest / ".sw008-download" / "archive.part"
        part.rename(part.with_suffix(".old"))
        part.write_bytes(b"unrelated")
    else:
        task.target.write_bytes(b"old")
    local.release.set()
    thread.join(5)
    assert errors and not thread.is_alive()
    if action == "cancel":
        assert not list(local.dest.iterdir())
    if action == "replace":
        assert part.read_bytes() == b"unrelated"
    if action == "collision":
        assert task.target.read_bytes() == b"old"
    else:
        assert not task.target.exists()


@pytest.mark.parametrize("scenario", ["connection", "shared", "drop"])
def test_paired(local, scenario):
    results = {1: [], 2: []}
    for order in ((1, 2), (2, 1), (1, 2), (2, 1)):
        for count in order:
            local.reset()
            local.mode = scenario
            rate = UNIT * 14 if scenario == "shared" else 0
            task = local.task(connections=count, bytes_per_second=rate, retries=1, timeout=5)
            start = time.monotonic()
            result = task.run()
            elapsed = time.monotonic() - start
            assert result.path.read_bytes() == BODY and elapsed < 5
            if rate:
                assert elapsed >= len(BODY) / rate
            covered = 0
            sent = 0
            for left, length in sorted(local.sent):
                assert left <= covered
                covered = max(covered, left + length)
                sent += length
            assert covered == len(BODY)
            repeated = sent - covered
            assert repeated == (UNIT // 2 if scenario == "drop" else 0)
            assert local.peak == count
            results[count].append(elapsed)
            result.path.unlink()
    for count, times in results.items():
        print(scenario, count, len(times), round(statistics.median(times), 3), repeated)


def test_space(local, monkeypatch):
    usage = dl.shutil.disk_usage(local.dest)
    monkeypatch.setattr(dl.shutil, "disk_usage", lambda path: usage._replace(free=0))
    with pytest.raises(dl.DownloadError, match="insufficient space"):
        local.task().run()
    assert not local.requests and not list(local.dest.iterdir())


def test_signed_redirect_in_memory_only(local, monkeypatch):
    connect = dl._connect

    def redirected(host, timeout):
        assert host in ("api.github.com", "release-assets.githubusercontent.com")
        return connect("api.github.com", timeout)

    monkeypatch.setattr(dl, "_connect", redirected)
    original = local.handle

    def handler(h):
        if h.path == dl._API + "/assets/29":
            h.send_response(302)
            h.send_header(
                "Location",
                "https://release-assets.githubusercontent.com/github-production-release-asset/42/abc-def?sig=CANARY",
            )
            h.end_headers()
            return
        if h.path.endswith("?sig=CANARY"):
            h.path = dl._API + "/assets/29"
        original(h)

    local.handle = handler
    local.mode = "drop"
    with pytest.raises(dl.DownloadError, match="retry budget") as failure:
        local.task(connections=1, retries=0).run()
    assert "CANARY" not in str(failure.value)
    assert not any(
        b"CANARY" in path.read_bytes() for path in local.dest.rglob("*") if path.is_file()
    )
    assert local.task().run(resume=True).path.read_bytes() == BODY


def test_restart_with_default_piece_size(local, monkeypatch):
    unit = 4 * 1024 * 1024
    payload = bytes(range(256)) * (3 * unit // 256) + b"end"
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(sys.modules[__name__], "BODY", payload)
    monkeypatch.setattr(sys.modules[__name__], "UNIT", unit)
    monkeypatch.setattr(dl, "_CHUNK", unit)
    local.asset.update(size=len(payload), digest="sha256:" + digest)
    selection = replace(SELECTED, zip_sha256=digest)
    local.mode = "drop"
    first = dl.ReleaseDownload(
        local.root, local.dest, selection, protected_roots=(local.root,), connections=1, retries=0
    )
    with pytest.raises(dl.DownloadError, match="retry budget"):
        first.run()
    local.reset()
    local.mode = "normal"
    script = """
import http.client
import json
import sys
from pathlib import Path
from auto_pm.application.core import github_integration
from auto_pm.application.core import release_download as dl
root,dest,port,selected=sys.argv[1:]
github_integration.get_config_file_path=lambda: str(Path(root).parent/"config.json")
dl._connect=lambda host,timeout: http.client.HTTPConnection("127.0.0.1",int(port),timeout=timeout)
task=dl.ReleaseDownload(Path(root),Path(dest),dl.UpdateCheckResult(**json.loads(selected)),protected_roots=(Path(root),))
result=task.run(resume=True)
assert result.reused_bytes==4*1024*1024
"""
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            script,
            str(local.root),
            str(local.dest),
            str(local.port),
            json.dumps(vars(selection)),
        ],
        check=True,
        timeout=15,
    )
    assert first.target.read_bytes() == payload
    assert sorted(local.requests) == [(i * unit, '"stable"') for i in range(1, 4)]


def test_cancel_after_interruption(local):
    local.mode = "drop"
    task = local.task(connections=1, retries=0)
    with pytest.raises(dl.DownloadError, match="retry budget"):
        task.run()
    task.cancel()
    assert not list(local.dest.iterdir())


def _interrupted(local):
    local.mode = "drop"
    task = local.task(connections=1, retries=0)
    with pytest.raises(dl.DownloadError, match="retry budget"):
        task.run()
    local.mode = "normal"
    return task


def _checkpoint(local):
    scratch = local.dest / ".sw008-download"
    return ((scratch / "archive.part").read_bytes(), (scratch / "state.json").read_bytes())


@pytest.mark.skipif(sys.platform != "linux", reason="independent Linux flock handles")
@pytest.mark.parametrize("paused_owner", [False, True])
def test_cancel_does_not_remove_locked_checkpoint(local, paused_owner):
    import fcntl

    owner = _interrupted(local)
    before = _checkpoint(local)
    with (local.dest / ".sw008-download" / "archive.part").open("r+b") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if paused_owner:
            contender = owner
        else:
            contender = local.task()
            with pytest.raises(dl.DownloadError, match="download unavailable"):
                contender.run(resume=True)
        contender.cancel()
        contender.cancel()
        assert _checkpoint(local) == before
        assert dl.os.fstat(holder.fileno()).st_nlink == 1
    continuing = local.task() if paused_owner else owner
    result = continuing.run(resume=True)
    assert result.reused_bytes == UNIT and result.path.read_bytes() == BODY


def test_cancel_after_changed_asset_is_inert(local):
    owner = _interrupted(local)
    before = _checkpoint(local)
    local.asset["id"] = 30
    rejected = local.task()
    with pytest.raises(dl.DownloadError, match="asset changed"):
        rejected.run(resume=True)
    rejected.cancel()
    rejected.cancel()
    assert _checkpoint(local) == before
    local.asset["id"] = 29
    assert owner.run(resume=True).reused_bytes == UNIT


def test_space_disappears_after_creation(local, monkeypatch):
    usage = dl.shutil.disk_usage(local.dest)
    values = iter([usage, usage._replace(free=0)])
    with monkeypatch.context() as patch:
        patch.setattr(dl.shutil, "disk_usage", lambda path: next(values))
        task = local.task()
        with pytest.raises(dl.DownloadError, match="insufficient space"):
            task.run()
        assert not list(local.dest.iterdir())
        task.cancel()
    assert local.task().run().path.read_bytes() == BODY


def test_pause_before_dispatch_requires_explicit_continue(local, monkeypatch):
    task = local.task()
    task.pause()
    with monkeypatch.context() as patch:
        patch.setattr(dl, "_connect", lambda *args: pytest.fail("unexpected connection"))
        patch.setattr(socket, "getaddrinfo", lambda *args: pytest.fail("unexpected DNS"))
        for _ in range(2):
            with pytest.raises(dl.DownloadError, match="stopped"):
                task.run()
        assert not local.requests and not list(local.dest.iterdir())
    assert task.run(resume=True).path.read_bytes() == BODY


def test_stale_owner_cannot_discard_new_generation(local):
    old = _interrupted(local)
    local.reset()
    local.mode = "drop"
    current = local.task(connections=1, retries=0)
    with pytest.raises(dl.DownloadError, match="retry budget"):
        current.run(resume=True)
    before = _checkpoint(local)
    old.cancel()
    assert _checkpoint(local) == before
    assert current.run(resume=True).reused_bytes == UNIT


def test_cancel_rechecks_generation_even_when_inode_is_unchanged(local):
    task = _interrupted(local)
    path = local.dest / ".sw008-download" / "state.json"
    record = json.loads(path.read_bytes())
    record["generation"] = "different-generation"
    path.write_text(json.dumps(record), encoding="ascii")
    before = _checkpoint(local)
    task.cancel()
    assert _checkpoint(local) == before


def test_failed_prepare_leaves_nonempty_file_alone(local, monkeypatch):
    part = local.dest / ".sw008-download" / "archive.part"
    usage = dl.shutil.disk_usage(local.dest)

    def usage_after_creation(path):
        if not part.exists():
            return usage
        part.write_bytes(b"foreign content")
        return usage._replace(free=0)

    monkeypatch.setattr(dl.shutil, "disk_usage", usage_after_creation)
    task = local.task()
    with pytest.raises(dl.DownloadError, match="insufficient space"):
        task.run()
    task.cancel()
    assert part.read_bytes() == b"foreign content"


DIRECT = PAGE.replace("/tag/", "/download/") + "/" + dl.PORTABLE_ZIP_NAME


def selected_asset(local):
    from auto_pm.application.core.update_check_service import check_for_updates

    return check_for_updates(
        local.root,
        current_version="1.3.7",
        allow_test_endpoint=True,
        endpoint_url=f"http://127.0.0.1:{local.port}{dl._API}/latest",
    )


@pytest.mark.parametrize("field", ["id", "release_id", "size", "digest", "name", "tag", "final"])
def test_checked_asset_binding(local, field):
    local.asset["browser_download_url"] = DIRECT
    selected = selected_asset(local)
    assert selected.asset and selected.direct_link_verified
    assert set(selected.to_dict()) == set(SELECTED.to_dict())
    if field == "final":
        original = local.handle

        def changed(h):
            if local.requests:
                local.metadata["id"] += 1
            original(h)

        local.handle = changed
    elif field == "release_id":
        local.metadata["id"] += 1
    elif field == "tag":
        local.metadata["tag_name"] = "v9.9.8"
    else:
        local.asset[field] = dict(size=9, id=31, digest="sha256:" + "0" * 64, name="other")[field]
    task = dl.ReleaseDownload(local.root, local.dest, selected, protected_roots=())
    with pytest.raises(dl.DownloadError, match="asset changed"):
        task.run()
    assert not task.target.exists()
    if field != "final":
        assert not local.requests and not list(local.dest.iterdir())


@pytest.mark.parametrize("failure", ["changed", "full", "wrong", "damaged"])
def test_resume_requires_verified_local_and_live_evidence(local, failure):
    selected = selected_asset(local)

    def task():
        return dl.ReleaseDownload(
            local.root, local.dest, selected, protected_roots=(), connections=1, retries=0
        )

    local.mode = "drop"
    with pytest.raises(dl.DownloadError, match="retry budget"):
        task().run()
    part = local.dest / ".sw008-download" / "archive.part"
    assert task().inspect_checkpoint() == UNIT
    local.reset()
    if failure == "damaged":
        part.write_bytes(b"z" * UNIT)
        with pytest.raises(dl.DownloadError, match="checkpoint damaged"):
            task().inspect_checkpoint()
    else:
        original = local.handle

        def change_probe(h):
            if h.headers.get("Range") == "bytes=0-0":
                h.send_response(200 if failure == "full" else 206)
                h.send_header("ETag", '"new"' if failure == "changed" else '"stable"')
                h.send_header("Content-Range", f"bytes {int(failure == 'wrong')}-0/{len(BODY)}")
                h.end_headers()
                h.wfile.write(b"0")
                return
            original(h)

        local.handle = change_probe
    before = {p: p.read_bytes() for p in part.parent.iterdir()}
    with pytest.raises(dl.DownloadError):
        task().run(resume=True)
    assert not local.requests and not task().target.exists()
    assert before == {p: p.read_bytes() for p in part.parent.iterdir()}


@pytest.fixture
def qt_download(local, tmp_path, monkeypatch):
    for name in (
        "HOME",
        "USERPROFILE",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "APPDATA",
        "LOCALAPPDATA",
    ):
        monkeypatch.setenv(name, str(tmp_path / "profile"))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("QT_QUICK_BACKEND", "software")
    from PySide6.QtWidgets import QApplication

    from auto_pm.ui.qml.bridges.update_check_bridge import UpdateCheckBridge

    app = QApplication.instance() or QApplication(["synthetic-update"])
    local.asset["browser_download_url"] = DIRECT
    bridge = UpdateCheckBridge(
        str(local.root),
        current_version="1.3.7",
        endpoint_url=f"http://127.0.0.1:{local.port}{dl._API}/latest",
        allow_test_endpoint=True,
    )
    try:
        yield app, bridge
    finally:
        local.release.set()
        bridge.close()


def until(check, controller):
    from PySide6.QtTest import QTest

    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        QTest.qWait(12)
        time.sleep(0.005)
        if check():
            return
    pytest.fail(str(controller.info))


@pytest.mark.parametrize("action", ["resume", "cancel", "switch", "exit"])
def test_update_qml_user_path(local, qt_download, monkeypatch, action):
    from pathlib import Path

    from PySide6.QtCore import QObject, Qt, QUrl
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    from auto_pm.ui import boss_qml_window as gui

    app, bridge = qt_download
    download = bridge.download
    opened = []
    monkeypatch.setattr(
        QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True
    )
    engine = QQmlApplicationEngine()
    cockpit = gui.build_cockpit_bridge(str(local.root))
    engine.rootContext().setContextProperty("pmCockpitBridge", cockpit)
    engine.rootContext().setContextProperty("updateCheckBridge", bridge)
    snapshots = []
    cockpit.snapshotFinished.connect(snapshots.append)
    engine.load(QUrl.fromLocalFile(str(Path(gui.__file__).parent / "qml" / "boss_main.qml")))
    window = engine.rootObjects()[0]

    def find(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            hit = find(child, name)
            if hit is not None:
                return hit
        return None

    def click(name):
        QTest.qWait(70)
        button = find(window.contentItem(), name)
        assert isinstance(button, QQuickItem) and button.isVisible() and button.isEnabled(), name
        pos = button.mapToScene(button.boundingRect().center()).toPoint()
        assert 0 < pos.x() < window.width() and 0 < pos.y() < window.height()
        QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pos)

    try:
        window.resize(900, 600)
        assert not local.checks
        if action == "switch":
            # Wait for the initial empty workspace response before supplying synthetic cards.
            until(lambda: bool(snapshots), download)
            cockpit.stopSnapshotRefresh()
            window.setProperty(
                "snapshot",
                dict(
                    projects=[
                        {
                            "project_id": "SW-2099-001",
                            "project_name": "A",
                            "mission_id": "MIS-SYN-1",
                        },
                        {
                            "project_id": "SW-2099-002",
                            "project_name": "B",
                            "mission_id": "MIS-SYN-2",
                        },
                    ],
                    activities=[],
                    notices=[],
                ),
            )
            assert window.property("currentProjectId") == "SW-2099-001"
        click("checkUpdateButton")
        until(lambda: download.available, download)
        click("copyReleaseUrlButton")
        assert app.clipboard().text() == DIRECT
        click("openReleasePageButton")
        assert opened == [PAGE] and not local.requests
        local.mode = "hold"
        # Supply the synthetic selection instead of controlling the OS directory picker.
        folder = window.findChild(QObject, "updateDownloadFolder")
        click("downloadLocalButton")
        assert folder.property("visible")
        url = QUrl.fromLocalFile(str(local.dest))
        folder.setProperty("selectedFolder", url)
        assert folder.property("selectedFolder") == url
        folder.accept()
        click("confirmDownloadButton")
        until(lambda: local.first.is_set() and download.info["stage"] == "transfer", download)
        assert 0 < download.info["fraction"] < 1
        if action == "cancel":
            click("cancelDownloadButton")
            click("confirmCancelButton")
            until(lambda: download.info["stage"] == "cancelled", download)
            assert not list(local.dest.iterdir()) and "已清理" in download.info["text"]
            return
        click("closeUpdateDialogButton")
        assert download.retained
        if action in ("switch", "exit"):
            worker = download._thread
            if action == "switch":
                assert window.property("currentProjectId") == "SW-2099-001"
                assert worker.is_alive()
                window.selectRegisteredProject("SW-2099-002")
                assert window.property("currentProjectId") == "SW-2099-002"
            else:
                assert window.close()
            assert not worker.is_alive() and download.info["stage"] == "paused"
            assert (local.dest / ".sw008-download" / "state.json").is_file()
            return
        click("checkUpdateButton")
        assert local.checks.count(dl._API + "/latest") == 1
        click("pauseDownloadButton")
        until(lambda: download.info["stage"] == "paused", download)
        local.release.set()
        assert download._thread is None
        local.mode = "normal"
        click("resumeDownloadButton")
        until(lambda: download.info["stage"] == "saved", download)
        assert (
            download.task.reused == UNIT
            and (local.dest / dl.PORTABLE_ZIP_NAME).read_bytes() == BODY
        )
        assert local.peak >= 2
    finally:
        local.release.set()
        assert gui.shutdown_cockpit(engine, cockpit)


def launch(local, bridge):
    from PySide6.QtCore import QUrl

    bridge.checkForUpdates()
    until(lambda: not bridge.checking, bridge.download)
    assert bridge.download.available
    bridge.download.start(QUrl.fromLocalFile(str(local.dest)))
    return bridge.download


@pytest.mark.parametrize(
    "bad",
    [
        "",
        DIRECT + "?sig=CANARY",
        DIRECT.replace("github.com", "user:CANARY@github.com"),
        "file:///CANARY",
        DIRECT.replace("v9.9.9", "latest"),
        "https://release-assets.githubusercontent.com/file?foo=CANARY",
    ],
)
def test_copy_only_canonical_version_url(local, qt_download, bad):
    app, bridge = qt_download
    local.asset["browser_download_url"] = bad
    bridge.checkForUpdates()
    until(lambda: not bridge.checking, bridge.download)
    assert bridge.copyOfficialReleasesUrl()
    assert app.clipboard().text() == PAGE and "发布页" in bridge.copyStatus
    assert not local.requests and not list(local.dest.iterdir())


@pytest.mark.parametrize("action", ["cancel", "residual", "close", "switch", "drift"])
def test_task_shutdown_and_cleanup(local, qt_download, action):
    from auto_pm.ui.qml.bridges.update_check_bridge import UpdateCheckBridge

    _, bridge = qt_download
    local.mode = "hold"
    d = launch(local, bridge)
    until(local.first.is_set, d)
    worker = d._thread
    scratch = local.dest / ".sw008-download"
    if action in ("cancel", "residual"):
        if action == "residual":
            (scratch / "foreign").write_bytes(b"unrelated")
        d.cancel()
        assert d.info["stage"] == "cancelling" and "已清理" not in d.info["text"]
        until(lambda: d.info["stage"] == "cancelled", d)
        if action == "residual":
            assert "残留" in d.info["text"] and "原文件未改动" in d.info["text"]
            assert (scratch / "foreign").read_bytes() == b"unrelated"
        else:
            assert "已清理" in d.info["text"] and not scratch.exists()
    else:
        if action == "close":
            bridge.close()
        else:
            bridge.stop_download()
        assert d.info["stage"] == "paused"
        assert (scratch / "state.json").is_file()
        requests = len(local.checks)
        other = UpdateCheckBridge(str(local.root.parent / "other"))
        assert other.download.info["stage"] == "idle" and not other.pending()
        assert len(local.checks) == requests
        other.close()
        if action == "drift":
            before = (scratch / "state.json").read_bytes()
            local.asset["id"] += 1
            d.continueTask()
            until(lambda: d.info["stage"] == "failed", d)
            assert "变化" in d.info["text"]
            assert bridge.copyOfficialReleasesUrl() and qt_download[0].clipboard().text() == PAGE
            assert (scratch / "state.json").read_bytes() == before
    assert not worker.is_alive() and not d.task.target.exists()


@pytest.mark.parametrize("mode", ["full", "weak", "digest", "normal"])
def test_feedback_and_race(local, qt_download, mode, monkeypatch):
    from PySide6.QtGui import QDesktopServices

    _, bridge = qt_download
    local.mode = mode
    original = local.handle

    def observe(h):
        if h.path.endswith("/tags/v9.9.9") and local.requests:
            time.sleep(0.2)
        original(h)

    local.handle = observe
    d = launch(local, bridge)
    if mode == "digest":
        until(lambda: d.info["stage"] == "failed", d)
        assert "未保存可用" in d.info["text"] and not d.task.target.exists()
        monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: url.toString() == PAGE)
        assert bridge.openReleasePage()
        return
    until(lambda: d.info["stage"] == "verifying", d)
    assert "已保存" not in d.info["text"]
    if mode == "normal":
        d._thread.join(3)
        assert not d._thread.is_alive()
        d.cancel()  # final link won before the GUI poll
    until(lambda: d.info["stage"] == "saved", d)
    assert d.task.target.read_bytes() == BODY
    assert ("单连接" in d.info["text"]) == (mode != "normal")


def test_no_checkpoint_requires_explicit_restart(local, qt_download):
    _, bridge = qt_download
    local.mode = "full"
    local.delay = 0.55
    d = launch(local, bridge)
    until(lambda: bool(local.requests), d)
    d.pause()
    until(lambda: d.info["stage"] == "restart", d)
    assert "从头" in d.info["text"] and not list(local.dest.iterdir())
    assert len(local.requests) == 1
    local.delay = 0.01
    d.continueTask()
    until(lambda: d.info["stage"] == "saved", d)
    assert len(local.requests) == 2 and d.task.reused == 0


def test_check_offline_and_protected_destinations(local, qt_download, monkeypatch):
    from PySide6.QtCore import QUrl

    from auto_pm.ui.qml.bridges import update_download as ui

    _, bridge = qt_download
    d = bridge.download
    github_integration.save_github_enabled(local.root, False)
    bridge.checkForUpdates()
    until(lambda: not bridge.checking, d)
    assert bridge.state == "offline" and not d.available and not local.checks
    github_integration.save_github_enabled(local.root, True)
    bridge.checkForUpdates()
    until(lambda: d.available, d)
    other = local.root.parent / "other"
    other.mkdir()
    monkeypatch.setattr(ui, "registered_personal_roots", lambda: ((other, other, "已接管"),))
    for path in (other, local.root):
        d.start(QUrl.fromLocalFile(str(path)))
        until(lambda: not d.retained, d)
        assert d.info["stage"] == "failed" and not list(path.iterdir())
    github_integration.save_github_enabled(local.root, False)
    d.start(QUrl.fromLocalFile(str(local.dest)))
    until(lambda: not d.retained, d)
    assert not list(local.dest.iterdir()) and local.checks == [dl._API + "/latest"]
    assert not local.requests


def test_reopen_needs_explicit_choice_and_keeps_unclaimed_data(local, qt_download):
    from auto_pm.ui.qml.bridges.update_check_bridge import UpdateCheckBridge

    _, bridge = qt_download
    local.mode = "hold"
    d = launch(local, bridge)
    until(local.first.is_set, d)
    bridge.close()
    local.release.set()
    scratch = local.dest / ".sw008-download"
    before = {p: p.read_bytes() for p in scratch.iterdir()}
    local.reset()
    local.mode = "normal"

    def open_again():
        fresh = UpdateCheckBridge(
            str(local.root),
            current_version="1.3.7",
            endpoint_url=f"http://127.0.0.1:{local.port}{dl._API}/latest",
            allow_test_endpoint=True,
        )
        assert not fresh.pending() and fresh.download.info["stage"] == "idle"
        observed = launch(local, fresh)
        until(lambda: observed.info["stage"] == "paused", observed)
        assert not local.requests and {p: p.read_bytes() for p in scratch.iterdir()} == before
        return fresh

    new = open_again()
    try:
        new.download.cancel()
        assert new.download.retained
        until(lambda: new.download.info["stage"] == "cancelled", new.download)
        assert "残留" in new.download.info["text"]
        assert before == {p: p.read_bytes() for p in scratch.iterdir()}
    finally:
        new.close()
    again = open_again()
    try:
        again.download.continueTask()
        until(lambda: again.download.info["stage"] == "saved", again.download)
        assert (
            again.download.task.reused == UNIT and again.download.task.target.read_bytes() == BODY
        )
        assert local.requests[0] == (0, '"stable"') and len(local.requests) == 8
    finally:
        again.close()


def test_old_zip_and_incomplete_metadata(local, qt_download):
    app, bridge = qt_download
    old = local.dest / dl.PORTABLE_ZIP_NAME
    old.write_bytes(b"keep me")
    d = launch(local, bridge)
    until(lambda: d.info["stage"] == "failed", d)
    assert "未覆盖" in d.info["text"] and old.read_bytes() == b"keep me"
    local.asset.pop("digest")
    bridge.checkForUpdates()
    until(lambda: not bridge.checking, d)
    assert not d.available and bridge.copyOfficialReleasesUrl()
    assert (
        app.clipboard().text() == PAGE
        and not local.requests
        and list(local.dest.iterdir()) == [old]
    )
