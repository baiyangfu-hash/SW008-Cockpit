"""Portable & installed-wheel tests for Slice P2 read-only official Release update checks."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core import github_integration as integration
from auto_pm.application.core import paths as pm_paths
from auto_pm.application.core import update_check_service as updater
from auto_pm.ui.cli.__main__ import cli

SAMPLE_SHA256 = "a" * 64
OFFICIAL_V9_URL = f"{updater.OFFICIAL_RELEASE_TAG_PREFIX}v9.9.9"
OFFICIAL_V134_URL = f"{updater.OFFICIAL_RELEASE_TAG_PREFIX}v1.3.4"


class _ReleaseServer:
    """Local loopback HTTP stub returning configurable GitHub Release JSON payloads."""

    def __init__(self) -> None:
        self.status_code: int = 200
        self.headers: dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}
        self.body: bytes = b"{}"
        self.delay_seconds: float = 0.0
        self.on_request_event: Event | None = None
        self.release_event: Event | None = None
        self.requests: list[tuple[str, dict[str, str]]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parent.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                if parent.on_request_event is not None:
                    parent.on_request_event.set()
                if parent.release_event is not None:
                    parent.release_event.wait(5.0)
                if parent.delay_seconds > 0:
                    time.sleep(parent.delay_seconds)
                try:
                    self.send_response(parent.status_code)
                    for key, value in parent.headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(parent.body)
                except OSError:
                    return

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}/repos/{updater.OFFICIAL_REPO}/releases/latest"

    def set_json(self, payload: Any, *, status_code: int = 200) -> None:
        self.status_code = status_code
        self.headers = {"Content-Type": "application/json; charset=utf-8"}
        self.body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3.0)


@pytest.fixture
def release_server() -> Any:
    server = _ReleaseServer()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def isolated_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "plain-workspace"
    root.mkdir()
    config = tmp_path / "user-config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    return root


def test_manual_offline_makes_zero_http_requests_and_writes_nothing(
    isolated_workspace: Path, release_server: _ReleaseServer
) -> None:
    release_server.set_json(
        {
            "tag_name": "v9.9.9",
            "html_url": OFFICIAL_V9_URL,
            "draft": False,
            "prerelease": False,
            "body": "Should never be fetched while offline.",
        }
    )
    integration.save_github_enabled(isolated_workspace, False)

    result = updater.check_for_updates(
        isolated_workspace,
        current_version="1.3.4",
        endpoint_url=release_server.url,
        allow_test_endpoint=True,
    )
    assert result.status == "offline"
    assert result.has_update is False
    assert result.release_url == ""
    assert result.zip_sha256 == ""
    assert "离线模式" in result.message
    assert release_server.requests == []
    assert list(isolated_workspace.iterdir()) == []


def test_update_available_up_to_date_and_sha256_extraction(
    isolated_workspace: Path, release_server: _ReleaseServer
) -> None:
    release_server.set_json(
        {
            "tag_name": "v9.9.9",
            "html_url": OFFICIAL_V9_URL,
            "draft": False,
            "prerelease": False,
            "body": "Highlights:\r\n- Fix A\r\n\r\n\r\n\r\n- Fix B\x00",
            "assets": [
                {"name": "other.txt", "digest": "sha256:" + ("f" * 64)},
                {"name": updater.PORTABLE_ZIP_NAME, "digest": f"sha256:{SAMPLE_SHA256.upper()}"},
            ],
        }
    )
    newer = updater.check_for_updates(
        isolated_workspace,
        current_version="1.3.4",
        endpoint_url=release_server.url,
        allow_test_endpoint=True,
    )
    assert newer.status == "update_available"
    assert newer.has_update is True
    assert newer.current_version == "1.3.4"
    assert newer.latest_version == "9.9.9"
    assert newer.release_url == OFFICIAL_V9_URL
    assert newer.zip_sha256 == SAMPLE_SHA256
    assert "Fix A" in newer.notes_summary and "Fix B" in newer.notes_summary
    assert "\x00" not in newer.notes_summary
    assert "请勿原地覆盖" in newer.message
    assert len(release_server.requests) == 1
    assert release_server.requests[0][1].get("accept") == "application/vnd.github+json"
    assert list(isolated_workspace.iterdir()) == []

    # Same version and older remote version report up_to_date.
    release_server.set_json(
        {
            "tag_name": "v1.3.4",
            "html_url": OFFICIAL_V134_URL,
            "draft": False,
            "prerelease": False,
            "body": "Current release",
            "assets": [],
        }
    )
    same = updater.check_for_updates(
        isolated_workspace,
        current_version="v1.3.4",
        endpoint_url=release_server.url,
        allow_test_endpoint=True,
    )
    assert same.status == "up_to_date"
    assert same.has_update is False
    assert same.latest_version == "1.3.4"
    assert same.release_url == OFFICIAL_V134_URL

    older = updater.check_for_updates(
        isolated_workspace,
        current_version="2.0.0",
        endpoint_url=release_server.url,
        allow_test_endpoint=True,
    )
    assert older.status == "up_to_date"
    assert older.has_update is False


def test_refuses_untrusted_urls_redirects_drafts_prereleases_and_oversized(
    isolated_workspace: Path, release_server: _ReleaseServer
) -> None:
    # 1. Canonical official URL validation matrix (both Releases index and version tag URLs).
    assert updater.is_trusted_release_url(updater.OFFICIAL_RELEASES_INDEX_URL) is True
    assert updater.is_trusted_release_url(OFFICIAL_V9_URL) is True
    for bad_url in (
        "http://github.com/baiyangfu-hash/SW008-Cockpit/releases/tag/v9.9.9",
        "https://evil.example/baiyangfu-hash/SW008-Cockpit/releases/tag/v9.9.9",
        f"{OFFICIAL_V9_URL}?download=1",
        f"{OFFICIAL_V9_URL}#frag",
        f"{OFFICIAL_V9_URL}/extra",
        f"{updater.OFFICIAL_RELEASE_TAG_PREFIX}../v9.9.9",
        "file:///C:/Windows/System32/calc.exe",
    ):
        assert updater.is_trusted_release_url(bad_url) is False, bad_url

    # 2. Explicit untrusted endpoint refused when allow_test_endpoint=False without touching network.
    refused_endpoint = updater.check_for_updates(
        isolated_workspace,
        current_version="1.3.4",
        endpoint_url=release_server.url,
        allow_test_endpoint=False,
    )
    assert refused_endpoint.status == "unavailable"
    assert release_server.requests == []

    # 3. Draft & prerelease refused.
    for flag in ("draft", "prerelease"):
        release_server.set_json(
            {
                "tag_name": "v9.9.9",
                "html_url": OFFICIAL_V9_URL,
                "draft": flag == "draft",
                "prerelease": flag == "prerelease",
            }
        )
        res = updater.check_for_updates(
            isolated_workspace,
            current_version="1.3.4",
            endpoint_url=release_server.url,
            allow_test_endpoint=True,
        )
        assert res.status == "unavailable"
        assert res.release_url == ""

    # 4. Untrusted html_url or tag mismatch refused.
    for payload in (
        {"tag_name": "v9.9.9", "html_url": "https://evil.example/installer.exe", "draft": False, "prerelease": False},
        {"tag_name": "v9.9.9", "html_url": OFFICIAL_V134_URL, "draft": False, "prerelease": False},
    ):
        release_server.set_json(payload)
        res = updater.check_for_updates(
            isolated_workspace,
            current_version="1.3.4",
            endpoint_url=release_server.url,
            allow_test_endpoint=True,
        )
        assert res.status == "unavailable"
        assert res.release_url == ""

    # 5. Cross-host redirect refused by _TrustedRedirectHandler.
    release_server.status_code = 302
    release_server.headers = {"Location": "https://evil.example/releases/latest"}
    release_server.body = b""
    redirected = updater.check_for_updates(
        isolated_workspace,
        current_version="1.3.4",
        endpoint_url=release_server.url,
        allow_test_endpoint=True,
    )
    assert redirected.status == "unavailable"
    assert redirected.release_url == ""

    # 6. Oversized payload refused.
    release_server.status_code = 200
    release_server.headers = {"Content-Type": "application/json"}
    release_server.body = b"x" * (updater.MAX_RESPONSE_BYTES + 1024)
    oversized = updater.check_for_updates(
        isolated_workspace,
        current_version="1.3.4",
        endpoint_url=release_server.url,
        allow_test_endpoint=True,
    )
    assert oversized.status == "unavailable"


@pytest.mark.parametrize(
    ("headers", "body", "limited"),
    [
        ([], b"", False),
        ([], b'{"message":"Forbidden","detail":"private-body"}', False),
        ([("x-Ratelimit-Remaining", "0")], b"", True),
        ([("X-RateLimit-Remaining", "12")], b'{"message":"Forbidden"}', False),
        ([("X-RateLimit-Remaining", "0x0")], b"", False),
        ([("X-RateLimit-Remaining", "0"), ("x-ratelimit-remaining", "7")], b"", False),
        ([("Retry-After", "60")], b"", False),
        ([("X-RateLimit-Reset", "1800000000")], b"", False),
        ([], b'{"message":"You have exceeded a secondary rate limit."}', True),
        (
            [("X-RateLimit-Remaining", "12")],
            b'{"message":"You have exceeded a secondary rate limit. Please wait."}',
            True,
        ),
        ([], b'{"message":"You have not exceeded a secondary rate limit."}', False),
        ([], b'{"message":"Forbidden","message":"You have exceeded a secondary rate limit."}', False),
        ([], b"You have exceeded a secondary rate limit.", False),
        ([], b'{"message":"You have exceeded a secondary rate limit."}' + b" " * 8192, False),
    ],
    ids=[
        "empty", "forbidden", "exhausted", "positive", "malformed", "conflicting",
        "retry-only", "reset-only", "secondary", "secondary-positive", "negated",
        "duplicate-message", "plain-text", "too-large",
    ],
)
def test_check_update_403_needs_rate_limit_evidence(
    isolated_workspace: Path,
    caplog: pytest.LogCaptureFixture,
    headers: list[tuple[str, str]],
    body: bytes,
    limited: bool,
) -> None:
    fields = HTTPMessage()
    for name, value in headers:
        fields[name] = value
    if body:
        fields["X-Request-Info"] = "private-header"
    url = updater.OFFICIAL_LATEST_API_URL + "?private-query"
    with patch("urllib.request.build_opener") as build:
        build.return_value.open.side_effect = HTTPError(
            url, 403, "private-reason", fields, BytesIO(body)
        )
        args = ["-w", str(isolated_workspace), "release", "check-update", "--json"]
        result = CliRunner().invoke(cli, args)
        build.return_value.open.assert_called_once()

    assert result.exit_code == 0 and not result.stderr
    assert "private-" not in result.output + caplog.text
    data = json.loads(result.output)
    assert data["status"] == "unavailable" and data["has_update"] is False
    assert data["release_url"] == data["zip_sha256"] == data["notes_summary"] == ""
    assert ("频率受限" in data["message"]) is limited
    if not limited:
        assert "HTTP 403" in data["message"] and "访问被拒绝" in data["message"]
    assert "本地功能照常" in data["message"]
    assert not any(isolated_workspace.iterdir())


def test_timeout_http_errors_and_inflight_offline_toggle(
    isolated_workspace: Path, release_server: _ReleaseServer
) -> None:
    # 1. Bounded timeout without misleading whole-machine offline wording.
    release_server.set_json({"tag_name": "v9.9.9", "html_url": OFFICIAL_V9_URL})
    release_server.delay_seconds = 1.2
    started = time.monotonic()
    timed_out = updater.check_for_updates(
        isolated_workspace,
        current_version="1.3.4",
        timeout_seconds=0.25,
        endpoint_url=release_server.url,
        allow_test_endpoint=True,
    )
    elapsed = time.monotonic() - started
    assert timed_out.status == "unavailable"
    assert elapsed < 3.0
    assert "超时" in timed_out.message and "本地功能照常" in timed_out.message
    for misleading in ("整机断网", "电脑断网", "无网络"):
        assert misleading not in timed_out.message
    release_server.delay_seconds = 0.0

    # 2. HTTP 403 forbidden & 503 service unavailable.
    for code in (403, 503):
        release_server.set_json({"message": "error"}, status_code=code)
        res = updater.check_for_updates(
            isolated_workspace,
            current_version="1.3.4",
            endpoint_url=release_server.url,
            allow_test_endpoint=True,
        )
        assert res.status == "unavailable"
        assert "本地功能照常" in res.message

    # 3. Switching to manual offline while HTTP request is in-flight prevents stale online result.
    reached = Event()
    proceed = Event()
    release_server.on_request_event = reached
    release_server.release_event = proceed
    release_server.set_json(
        {"tag_name": "v9.9.9", "html_url": OFFICIAL_V9_URL, "draft": False, "prerelease": False}
    )

    def flip_offline() -> None:
        if reached.wait(3.0):
            integration.save_github_enabled(isolated_workspace, False)
            proceed.set()

    toggle = Thread(target=flip_offline, daemon=True)
    toggle.start()
    try:
        res = updater.check_for_updates(
            isolated_workspace,
            current_version="1.3.4",
            timeout_seconds=5.0,
            endpoint_url=release_server.url,
            allow_test_endpoint=True,
        )
    finally:
        proceed.set()
        toggle.join(timeout=3.0)
        release_server.on_request_event = None
        release_server.release_event = None
    assert res.status == "offline"
    assert res.release_url == ""


def test_truncated_chunked_response_returns_structured_unavailable_for_service_and_cli(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-stream HTTP disconnect (IncompleteRead) must degrade cleanly in both service and CLI."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    port = listener.getsockname()[1]
    stop = Event()

    def serve() -> None:
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _addr = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.recv(4096)
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Transfer-Encoding: chunked\r\n\r\n"
                        b"20\r\n{\"tag_name\":\"v9"
                    )
                except OSError:
                    pass

    thread = Thread(target=serve, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/repos/{updater.OFFICIAL_REPO}/releases/latest"
    try:
        res = updater.check_for_updates(
            isolated_workspace,
            current_version="1.3.4",
            timeout_seconds=3.0,
            endpoint_url=url,
            allow_test_endpoint=True,
        )
        assert res.status == "unavailable"
        assert res.has_update is False
        assert res.release_url == ""
        assert "已是最新" not in res.message
        assert res.to_dict()["official_releases_url"] == updater.OFFICIAL_RELEASES_INDEX_URL

        # Also verify CLI `release check-update --json` returns structured JSON (exit 0), never an unhandled traceback.
        real_check = updater.check_for_updates

        def check_loopback(root: str | Path, **kwargs: Any) -> updater.UpdateCheckResult:
            return real_check(root, endpoint_url=url, allow_test_endpoint=True, **kwargs)

        monkeypatch.setattr("auto_pm.ui.cli.release.check_for_updates", check_loopback)
        runner = CliRunner()
        cli_res = runner.invoke(cli, ["-w", str(isolated_workspace), "release", "check-update", "--json"])
        assert cli_res.exit_code == 0, cli_res.output
        parsed = json.loads(cli_res.output)
        assert parsed["status"] == "unavailable"
        assert parsed["official_releases_url"] == updater.OFFICIAL_RELEASES_INDEX_URL
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=3.0)


def test_cli_check_update_resolves_workspace_from_subdir_and_remembered_preference_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without -w, CLI must resolve the workspace root (subdir anchor or remembered preference)
    before checking manual offline mode, making ZERO network requests.
    """
    config = tmp_path / "user-config" / ".auto-pm-workspace"
    monkeypatch.setattr(pm_paths, "get_config_file_path", lambda: str(config))
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    for var in ("AUTO_PM_WORKSPACE", "AUTO_PM_CONTROL_ROOT", "AUTO_PM_CALLER_CWD"):
        monkeypatch.delenv(var, raising=False)

    def forbid_network(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Manual offline workspace must trigger zero network calls")

    monkeypatch.setattr("urllib.request.OpenerDirector.open", forbid_network)

    # Case 1: Invoked from a nested subdirectory of an offline workspace (discovered via .git anchor).
    ws_anchor = tmp_path / "anchored-ws"
    (ws_anchor / ".git").mkdir(parents=True)
    subdir = ws_anchor / "pkg" / "nested"
    subdir.mkdir(parents=True)
    integration.save_github_enabled(ws_anchor, False)

    runner = CliRunner()
    monkeypatch.chdir(subdir)
    res_sub = runner.invoke(cli, ["release", "check-update", "--json"])
    assert res_sub.exit_code == 0, res_sub.output
    data_sub = json.loads(res_sub.output)
    assert data_sub["status"] == "offline"
    assert data_sub["has_update"] is False

    # Case 2: Invoked from an unrelated cwd while remembered preference points to an offline workspace.
    ws_remembered = tmp_path / "remembered-ws"
    ws_remembered.mkdir()
    integration.save_github_enabled(ws_remembered, False)
    pm_paths.write_workspace_preference(str(ws_remembered))
    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    res_pref = runner.invoke(cli, ["release", "check-update", "--json"])
    assert res_pref.exit_code == 0, res_pref.output
    data_pref = json.loads(res_pref.output)
    assert data_pref["status"] == "offline"
    assert data_pref["has_update"] is False
    assert list(ws_remembered.iterdir()) == []


def test_cli_release_check_update_offline_skips_app_context_and_never_runs_gh(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration.save_github_enabled(isolated_workspace, False)

    def forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        pytest.fail(f"release check-update must never spawn subprocesses: {args!r}")

    monkeypatch.setattr(subprocess, "run", forbid_subprocess)
    monkeypatch.setattr(subprocess, "Popen", forbid_subprocess)

    runner = CliRunner()
    result = runner.invoke(cli, ["-w", str(isolated_workspace), "release", "check-update", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["schema_version"] == updater.SCHEMA_VERSION
    assert data["status"] == "offline"
    assert data["has_update"] is False
    assert data["release_url"] == ""
    assert list(isolated_workspace.iterdir()) == []


_GUI_UPDATE_PROBE = r"""
from __future__ import annotations

import importlib.metadata as md
import json
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from PySide6.QtCore import QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtQml import qmlContext
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest

from auto_pm.application.core import github_integration, update_check_service

workspace = Path(sys.argv[1])
report_path = Path(sys.argv[2])
SAMPLE_SHA = "b" * 64
OFFICIAL_URL = f"{update_check_service.OFFICIAL_RELEASE_TAG_PREFIX}v9.9.9"

app = QGuiApplication(["gui-update-check-probe"])
entry = next(
    e for e in md.distribution("auto-pm").entry_points
    if e.group == "console_scripts" and e.name == "auto-pm"
)

http_calls: list[str] = []
opened_urls: list[str] = []
errors: list[BaseException] = []
real_open = urllib.request.OpenerDirector.open
server_mode = {"fail_api": False}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        http_calls.append(self.path)
        if server_mode["fail_api"]:
            self.send_response(503)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"message":"api temporarily unavailable"}')
            return
        payload = json.dumps(
            {
                "tag_name": "v9.9.9",
                "html_url": OFFICIAL_URL,
                "draft": False,
                "prerelease": False,
                "body": "<b>Not HTML</b>\nLine 2 release summary",
                "assets": [
                    {
                        "name": update_check_service.PORTABLE_ZIP_NAME,
                        "digest": f"sha256:{SAMPLE_SHA}",
                    }
                ],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args) -> None:
        return


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
srv_thread = Thread(target=server.serve_forever, daemon=True)
srv_thread.start()
local_url = f"http://127.0.0.1:{port}/repos/{update_check_service.OFFICIAL_REPO}/releases/latest"

startup_opener_calls: list[str] = []


def spy_open(self, fullurl, *args, **kwargs):
    target = fullurl.full_url if hasattr(fullurl, "full_url") else str(fullurl)
    startup_opener_calls.append(target)
    return real_open(self, fullurl, *args, **kwargs)


def fake_open_url(qurl) -> bool:
    opened_urls.append(qurl.toString())
    return True


def exercise() -> None:
    try:
        (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
        ctx = qmlContext(window)
        update_bridge = ctx.contextProperty("updateCheckBridge")
        assert update_bridge is not None, "updateCheckBridge missing from QML rootContext"

        def wait_until(cond, timeout_s: float = 12.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if cond():
                    return
                QTest.qWait(25)
                time.sleep(0.01)
            raise AssertionError(
                f"Timeout waiting for condition; state={update_bridge.property('state')!r}, "
                f"msg={update_bridge.property('message')!r}"
            )

        def find_item(name: str) -> QQuickItem | None:
            item = window.findChild(QQuickItem, name)
            if item is not None:
                return item
            def walk(node: QQuickItem) -> QQuickItem | None:
                if node.objectName() == name:
                    return node
                for child in node.childItems():
                    hit = walk(child)
                    if hit is not None:
                        return hit
                return None
            return walk(window.contentItem())

        def click(name: str) -> None:
            wait_until(
                lambda: (b := find_item(name)) is not None
                and b.isVisible()
                and b.isEnabled()
                and b.width() > 0
                and b.height() > 0
            )
            QTest.qWait(60)
            button = find_item(name)
            assert button is not None
            pos = button.mapToScene(button.boundingRect().center())
            QTest.mouseClick(
                window,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
                QPoint(round(pos.x()), round(pos.y())),
            )

        # 1. Startup must make ZERO update-check HTTP calls and remain idle.
        QTest.qWait(250)
        assert update_bridge.property("state") == "idle"
        assert update_bridge.property("checking") is False
        assert startup_opener_calls == [], startup_opener_calls
        assert http_calls == []

        # 2. Manual offline mode: clicking checkUpdateButton makes ZERO HTTP requests.
        github_integration.save_github_enabled(workspace, False)
        update_bridge._endpoint_url = local_url
        update_bridge._allow_test_endpoint = True
        click("checkUpdateButton")
        dialog = window.findChild(QObject, "updateCheckDialog")
        assert dialog is not None
        wait_until(lambda: bool(dialog.property("opened")))
        wait_until(lambda: update_bridge.property("state") == "offline")
        assert startup_opener_calls == []
        assert http_calls == []
        assert update_bridge.property("actionUrl") == update_check_service.OFFICIAL_RELEASES_INDEX_URL

        # 3. API-only failure while browser remains available: must NOT claim up-to-date,
        #    must still allow copying and explicitly opening the fixed official Releases index URL.
        github_integration.save_github_enabled(workspace, True)
        server_mode["fail_api"] = True
        click("recheckUpdateButton")
        wait_until(lambda: update_bridge.property("state") == "unavailable")
        assert len(http_calls) == 1
        assert "已是最新" not in str(update_bridge.property("message"))
        assert update_bridge.property("releaseUrl") == ""
        assert update_bridge.property("actionUrl") == update_check_service.OFFICIAL_RELEASES_INDEX_URL
        click("copyReleaseUrlButton")
        wait_until(lambda: app.clipboard().text() == update_check_service.OFFICIAL_RELEASES_INDEX_URL)
        click("openReleasePageButton")
        wait_until(lambda: opened_urls == [update_check_service.OFFICIAL_RELEASES_INDEX_URL])

        # 4. API recovers returning v9.9.9: now shows SHA-256, plain-text notes, and opens tag URL.
        server_mode["fail_api"] = False
        click("recheckUpdateButton")
        wait_until(lambda: update_bridge.property("state") == "update_available")
        assert update_bridge.property("hasUpdate") is True
        assert update_bridge.property("latestVersion") == "9.9.9"
        assert update_bridge.property("zipSha256") == SAMPLE_SHA
        assert len(http_calls) == 2
        sha_label = find_item("updateCheckSha256")
        assert sha_label is not None and sha_label.isVisible() and SAMPLE_SHA in str(sha_label.property("text"))
        notes_label = find_item("updateCheckNotes")
        assert notes_label is not None and notes_label.isVisible()
        assert "<b>Not HTML</b>" in str(notes_label.property("text"))

        # 5. Clicking openReleasePageButton now opens the version-specific canonical tag URL.
        click("openReleasePageButton")
        wait_until(lambda: opened_urls == [update_check_service.OFFICIAL_RELEASES_INDEX_URL, OFFICIAL_URL])

        # 6. Clean window close stops timers and exits normally.
        assert window.close()
        assert not update_bridge._timer.isActive()
    except BaseException as exc:
        errors.append(exc)
        app.quit()


watchdog = QTimer()
watchdog.setSingleShot(True)
watchdog.timeout.connect(lambda: (errors.append(AssertionError("Update check GUI probe timed out")), app.quit()))

try:
    with (
        patch.object(urllib.request.OpenerDirector, "open", new=spy_open),
        patch.object(QDesktopServices, "openUrl", side_effect=fake_open_url),
    ):
        QTimer.singleShot(300, exercise)
        watchdog.start(35_000)
        result = entry.load().main(args=["--workspace", str(workspace), "gui", "--debug"], standalone_mode=False)
    assert result in (None, 0), result
    if errors:
        raise errors[0]
finally:
    watchdog.stop()
    server.shutdown()
    server.server_close()
    srv_thread.join(timeout=3.0)

report_path.write_text(
    json.dumps(
        {
            "http_calls": len(http_calls),
            "opened_urls": opened_urls,
        },
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
"""


def _child_env(tmp_path: Path) -> dict[str, str]:
    profile = tmp_path / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AUTO_PM_", "CODEX_", "PYTHONHOME"))
    }
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    env.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
    )
    pkg_path = Path(auto_pm.__file__).resolve()
    if not pkg_path.is_relative_to(Path(sys.prefix).resolve()):
        env["PYTHONPATH"] = str(pkg_path.parents[1])
    else:
        env.pop("PYTHONPATH", None)
    return env


def test_installed_gui_check_update_click_triggered_and_clean_close(tmp_path: Path) -> None:
    workspace = tmp_path / "gui-update-workspace"
    workspace.mkdir()
    script = tmp_path / "gui_update_probe.py"
    script.write_text(_GUI_UPDATE_PROBE, encoding="utf-8")
    report = tmp_path / "gui-update-report.json"

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(workspace), str(report)],
        env=_child_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    summary = json.loads(report.read_text(encoding="utf-8"))
    assert summary == {
        "http_calls": 2,
        "opened_urls": [updater.OFFICIAL_RELEASES_INDEX_URL, OFFICIAL_V9_URL],
    }
    assert list(workspace.iterdir()) == []
