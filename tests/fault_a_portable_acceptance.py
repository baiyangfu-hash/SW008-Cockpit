"""Real Windows portable-bundle Fault (a) acceptance harness (zero product/gh/git/Qt mocks).

Proves on an unpacked Windows portable bundle (`SW008-Cockpit-Trial/runtime/python.exe`):
  Phase 1 (Online): real external HTTPS + real GitHub (`gh api`) -> GUI shows `connected` (remote gates unverified).
  Phase 2 (Fault a): selective local HTTP CONNECT proxy drops ONLY `github.com` / `*.github.com` while forwarding
    all other external HTTPS to the real public internet (`200 OK`):
    - GUI transitions to `unavailable` (never misreports whole-machine offline, explicitly states remote gate unverified)
    - Live GUI snapshot + planning draft remain unblocked (`GithubIntegration` not in `pending_tasks`)
    - Same synthetic work order runs `agent desk orient` (bundled role, no source repo) -> `claim` -> `submit` (real QC)
      -> owner `accept` end-to-end via the portable `trial_cli.py`
    - Default `worktree open` (no manual offline, no `--no-fetch`) runs real bundled `git fetch origin main`, fails
      boundedly (<=10s), and degrades to verifiable local `main` baseline with explicit warning
    - Remote gates (`release ship --json`, `GitHubGateExecutor.launch`) stay fail-closed (never report passed)
  Phase 3 (Recovery): proxy restores GitHub -> GUI recovers visibly to `connected`, clean window close exits 0.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as md
import json
import os
import socket
import socketserver
import subprocess
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

ZIP_NAME = "SW008-Cockpit-Windows-x64.zip"
FAULT_SCOPE = "github_only_unreachable_public_internet_reachable"


def _is_github_host(host: str) -> bool:
    lowered = host.strip().lower().strip("[]")
    return lowered == "github.com" or lowered.endswith(".github.com")


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def summarize_and_verify_proxy_events(events: list[dict[str, Any]]) -> dict[str, int]:
    """Prove from raw proxy logs that online/recovery allowed GitHub,
    Fault (a) actually blocked GitHub, and non-GitHub public HTTPS stayed allowed during Fault (a).
    """
    counts = {
        "phase1_online_github_allowed": 0,
        "phase2_fault_a_github_blocked": 0,
        "phase2_fault_a_non_github_allowed": 0,
        "phase3_recovered_github_allowed": 0,
    }
    for event in events:
        if not isinstance(event, dict):
            continue
        phase = str(event.get("phase", ""))
        host = str(event.get("host", ""))
        action = str(event.get("action", ""))
        is_gh = _is_github_host(host)
        if phase == "phase1_online" and is_gh and action == "allowed":
            counts["phase1_online_github_allowed"] += 1
        elif phase == "phase2_fault_a" and is_gh and action == "blocked":
            counts["phase2_fault_a_github_blocked"] += 1
        elif phase == "phase2_fault_a" and not is_gh and action == "allowed":
            counts["phase2_fault_a_non_github_allowed"] += 1
        elif phase == "phase3_recovered" and is_gh and action == "allowed":
            counts["phase3_recovered_github_allowed"] += 1

    missing = [key for key, value in counts.items() if value < 1]
    if missing:
        raise ValueError(f"Fault (a) proxy proof incomplete; missing required events: {', '.join(missing)}")
    return counts


def readback_fault_a_receipt(kit_dir: Path, expected_commit: str) -> dict[str, Any]:
    """Independently verify downloaded ZIP SHA-256, commit binding, GUI states, and raw proxy logs."""
    kit_root = kit_dir.resolve()
    zip_path = kit_root / ZIP_NAME
    if not zip_path.is_file():
        raise ValueError(f"Missing downloaded portable ZIP for Fault (a) readback: {zip_path}")
    receipt_path = kit_root / "acceptance" / "fault-a-report.json"
    if not receipt_path.is_file():
        raise ValueError(f"Missing Fault (a) acceptance receipt: {receipt_path}")

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if receipt.get("ok") is not True:
        raise ValueError("Fault (a) receipt does not report ok=True")
    if receipt.get("fault_scope") != FAULT_SCOPE:
        raise ValueError(f"Unexpected fault_scope in Fault (a) receipt: {receipt.get('fault_scope')!r}")

    recorded_sha = str(receipt.get("zip_sha256", "")).strip().lower()
    actual_sha = _sha256_file(zip_path)
    if not recorded_sha or recorded_sha != actual_sha:
        raise ValueError(
            f"Downloaded ZIP SHA-256 {actual_sha} does not match Fault (a) receipt zip_sha256 {recorded_sha!r}"
        )

    build = receipt.get("bundle_build")
    if not isinstance(build, dict) or build.get("packaging_commit") != expected_commit:
        raise ValueError(
            f"Fault (a) receipt commit {build.get('packaging_commit') if isinstance(build, dict) else None!r} "
            f"does not match expected commit {expected_commit}"
        )

    phases = receipt.get("phases")
    if not isinstance(phases, dict):
        raise ValueError("Fault (a) receipt missing phases payload")
    p1 = phases.get("phase1_online") or {}
    p2 = phases.get("phase2_fault_a") or {}
    p3 = phases.get("phase3_recovered") or {}
    if p1.get("gui_state") != "connected":
        raise ValueError(f"Phase 1 online GUI state must be 'connected', got {p1.get('gui_state')!r}")
    if p2.get("gui_state") != "unavailable":
        raise ValueError(f"Phase 2 Fault (a) GUI state must be 'unavailable', got {p2.get('gui_state')!r}")
    if not isinstance(p2.get("external_https"), dict) or p2["external_https"].get("ok") is not True:
        raise ValueError("Phase 2 Fault (a) must prove non-GitHub public HTTPS stayed reachable")
    p2_msg = str(p2.get("gui_message", ""))
    for misleading in ("整机断网", "电脑断网", "无网络"):
        if misleading in p2_msg:
            raise ValueError(f"Phase 2 GUI message conflates GitHub isolation with offline host: {p2_msg!r}")
    if p3.get("gui_state") != "connected":
        raise ValueError(f"Phase 3 recovery GUI state must be 'connected', got {p3.get('gui_state')!r}")

    events = receipt.get("proxy_events")
    if not isinstance(events, list):
        raise ValueError("Fault (a) receipt missing proxy_events list")
    proof = summarize_and_verify_proxy_events(events)
    return {
        "zip_sha256": actual_sha,
        "packaging_commit": expected_commit,
        "fault_scope": FAULT_SCOPE,
        "proxy_proof": proof,
    }


class _SelectiveConnectProxy(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.block_github = False
        self.phase = "init"
        self.events: list[dict[str, Any]] = []
        super().__init__(("127.0.0.1", 0), _ConnectHandler)

    def set_phase(self, phase: str, *, block_github: bool) -> None:
        with self.lock:
            self.phase = phase
            self.block_github = block_github

    def should_block(self, host: str) -> tuple[bool, str]:
        lowered = host.strip().lower().strip("[]")
        with self.lock:
            blocked = self.block_github and (lowered == "github.com" or lowered.endswith(".github.com"))
            phase = self.phase
            self.events.append({"phase": phase, "host": lowered, "action": "blocked" if blocked else "allowed"})
            return blocked, phase


class _ConnectHandler(socketserver.StreamRequestHandler):
    server: _SelectiveConnectProxy

    def handle(self) -> None:
        self.connection.settimeout(20.0)
        try:
            raw = b""
            while b"\r\n\r\n" not in raw and len(raw) < 16384:
                chunk = self.connection.recv(4096)
                if not chunk:
                    return
                raw += chunk
        except OSError:
            return
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1", errors="replace")
        first_line = head.splitlines()[0] if head else ""
        parts = first_line.split()
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            try:
                self.connection.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        target = parts[1]
        if ":" in target:
            host, port_s = target.rsplit(":", 1)
            port = int(port_s)
        else:
            host, port = target, 443
        blocked, _phase = self.server.should_block(host)
        if blocked:
            try:
                self.connection.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        try:
            upstream = socket.create_connection((host, port), timeout=15.0)
        except OSError:
            try:
                self.connection.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        try:
            self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self._relay(self.connection, upstream)
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    @staticmethod
    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        src.settimeout(30.0)
        dst.settimeout(30.0)
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    @classmethod
    def _relay(cls, client: socket.socket, upstream: socket.socket) -> None:
        t1 = threading.Thread(target=cls._pipe, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=cls._pipe, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=35.0)
        t2.join(timeout=35.0)


def _probe_external_https(proxy_url: str, urls: tuple[str, ...]) -> dict[str, Any]:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy_url, "http": proxy_url})
    )
    last_err = ""
    for url in urls:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "sw008-fault-a-acceptance"})
        t0 = time.monotonic()
        try:
            with opener.open(req, timeout=15) as resp:
                return {
                    "ok": True,
                    "url": url,
                    "status": int(resp.status),
                    "seconds": round(time.monotonic() - t0, 3),
                }
        except Exception as exc:  # noqa: BLE001
            last_err = f"{url}: {exc!r}"
    return {"ok": False, "error": last_err}


def _write_lf(path: Path, text: str) -> None:
    """Write UTF-8 text with strict LF endings (no BOM, no CRLF) so `git diff --check` stays clean on Windows."""
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


def _git(repo: Path, git_exe: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"}
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        [git_exe, "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--readback-kit", type=Path, default=None)
    parser.add_argument("--expected-commit", type=str, default="")
    parser.add_argument("--bundle", type=Path, default=None)
    parser.add_argument("--zip", dest="zip_path", type=Path, default=None)
    parser.add_argument("--expected-zip-sha256", type=str, default="")
    parser.add_argument("--gh-bin", type=Path, default=None)
    parser.add_argument("--work-root", type=Path, default=None)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args()

    if args.readback_kit is not None:
        if not args.expected_commit.strip():
            parser.error("--readback-kit requires --expected-commit")
        verified = readback_fault_a_receipt(args.readback_kit, args.expected_commit.strip())
        print(json.dumps({"ok": True, **verified}, ensure_ascii=False, indent=2))
        return 0

    if not all((args.bundle, args.zip_path, args.gh_bin, args.work_root, args.report)):
        parser.error("Run mode requires --bundle, --zip, --gh-bin, --work-root, and --report")

    zip_path = args.zip_path.resolve()
    assert zip_path.is_file(), f"Portable ZIP not found: {zip_path}"
    zip_sha256 = _sha256_file(zip_path)
    if args.expected_zip_sha256.strip():
        assert zip_sha256 == args.expected_zip_sha256.strip().lower(), (
            f"Portable ZIP SHA-256 drifted between pre-extract ({args.expected_zip_sha256}) and test ({zip_sha256})"
        )

    bundle = args.bundle.resolve()
    gh_bin = args.gh_bin.resolve()
    work_root = args.work_root.resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    evidence_dir = args.report.resolve().parent
    evidence_dir.mkdir(parents=True, exist_ok=True)

    # Confirm 100% of product code comes from the extracted Windows portable bundle.
    import auto_pm

    pkg_path = Path(auto_pm.__file__).resolve()
    assert pkg_path.is_relative_to(bundle), f"auto_pm imported outside bundle: {pkg_path} vs {bundle}"

    bundle_python = bundle / "runtime" / "python.exe"
    bundle_cli = bundle / "trial_cli.py"
    bundle_git_cmd = bundle / "git" / "cmd"
    bundle_git_exe = bundle_git_cmd / "git.exe"
    gh_exe = gh_bin / "gh.exe"
    build_meta = json.loads((bundle / "build.json").read_text(encoding="utf-8"))
    with zipfile.ZipFile(zip_path) as archive:
        zip_build_meta = json.loads(archive.read("SW008-Cockpit-Trial/build.json").decode("utf-8-sig"))
    assert zip_build_meta == build_meta, "Unpacked bundle build.json differs from the recorded ZIP"
    assert bundle_python.is_file() and bundle_cli.is_file() and bundle_git_exe.is_file() and gh_exe.is_file()

    # Isolate user profile and configure PATH + selective proxy for ALL child & in-process calls.
    profile = work_root / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        os.environ[key] = str(profile)
    os.environ["PATH"] = f"{gh_bin};{bundle_git_cmd};{os.environ.get('PATH', '')}"
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["QT_QUICK_BACKEND"] = "software"
    for marker in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT", "CODEX_SANDBOX", "GEMINI_CLI"):
        os.environ.pop(marker, None)

    proxy = _SelectiveConnectProxy()
    proxy_port = proxy.server_address[1]
    proxy_url = f"http://127.0.0.1:{proxy_port}"
    proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    proxy_thread.start()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        os.environ[key] = proxy_url
    os.environ["NO_PROXY"] = ""
    os.environ["no_proxy"] = ""

    from PySide6.QtCore import QPoint, Qt, QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import qmlContext
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    from auto_pm.application.core import github_integration
    from auto_pm.application.core.agent_registry import AgentRegistryService
    from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
    from auto_pm.application.core.desk_access import DeskCredentialStore
    from auto_pm.application.core.gate_task_service import GateCandidate, GitHubGateExecutor
    from auto_pm.application.core.mission_switch_service import MissionSwitchService
    from auto_pm.application.core.pm_facade_service import PmFacadeService
    from auto_pm.domain.spec.core.vault import bind_spec_vault
    from auto_pm.infrastructure.continuity_store import ContinuityStore
    from auto_pm.infrastructure.gate_task_store import GateAttempt

    # Build completely synthetic workspace pointing origin to public read-only SW008-Cockpit repo.
    pid = "SW-2099-961"
    req_id = "REQ-REAL-FAULT-A-001"
    pin = "RealFaultAPin01"
    workspace = work_root / "synthetic-fault-a-workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    _git(workspace, str(bundle_git_exe), "init", "-q", "-b", "main")
    _git(workspace, str(bundle_git_exe), "config", "core.autocrlf", "false")
    _git(workspace, str(bundle_git_exe), "config", "user.name", "Synthetic Owner")
    _git(workspace, str(bundle_git_exe), "config", "user.email", "owner@example.invalid")
    _write_lf(workspace / ".gitignore", ".auto-pm/\n")

    proj_dir = workspace / pid
    proj_dir.mkdir(parents=True, exist_ok=True)
    _write_lf(
        proj_dir / ".copier-answers.yml",
        json.dumps(
            {"project_id": pid, "project_name": "合成故障A验收工程", "stack": "python", "business_line": "SW"},
            ensure_ascii=False,
        )
        + "\n",
    )
    _write_lf(proj_dir / "pyproject.toml", '[project]\nname = "demo"\nversion = "0.1.0"\n')
    _write_lf(proj_dir / "app.py", "VALUE = 1\n")
    _write_lf(
        proj_dir / "test_app.py",
        "from app import VALUE\n\n\ndef test_value() -> None:\n    assert VALUE == 2\n",
    )
    ApprovalProofService(workspace).write_working_keys([make_key("SyntheticOwner", pin, n=1024)])
    reg = workspace / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    _write_lf(
        reg,
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": pid, "project_root": pid, "development_root": pid}],
            },
            ensure_ascii=False,
        )
        + "\n",
    )
    _git(workspace, str(bundle_git_exe), "add", ".")
    _git(workspace, str(bundle_git_exe), "commit", "-qm", "init synthetic fault-a workspace")
    _git(workspace, str(bundle_git_exe), "remote", "add", "origin", "https://github.com/baiyangfu-hash/SW008-Cockpit.git")

    # Bind synthetic read-only spec vault.
    vault = work_root / "synthetic-spec-vault"
    vault.mkdir(parents=True, exist_ok=True)
    _write_lf(vault / "PY-101.md", "---\nspec_id: PY-101\nversion: '1.0'\n---\n# Synthetic Python Spec\n")
    _write_lf(vault / "PLC-101.md", "---\nspec_id: PLC-101\nversion: '1.0'\n---\n# Synthetic PLC Spec\n")
    _write_lf(
        vault / "spec_registry.json",
        json.dumps(
            {
                "schema_version": "spec-registry.v1",
                "specs": {
                    "PY-101": {"domain": "python", "lifecycle": "active", "canonical_path": "PY-101.md", "version": "1.0"},
                    "PLC-101": {"domain": "plc", "lifecycle": "active", "canonical_path": "PLC-101.md", "version": "1.0"},
                },
            },
            ensure_ascii=False,
        )
        + "\n",
    )
    bind_spec_vault(vault)

    product_version = str(build_meta.get("product_version") or "1.3.4")
    ContinuityStore(workspace).initialize("2026-12-08T00:00:00Z", product_version)
    AgentRegistryService(workspace).register("deepseek")
    cred_file = work_root / "deepseek.key"
    DeskCredentialStore(workspace).issue_to_file("deepseek", pin=pin, destination=cred_file)

    def run_bundle_cli(
        cli_args: list[str],
        *,
        extra_env: dict[str, str] | None = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(bundle_python), "-I", "-B", "-X", "utf8", str(bundle_cli), *cli_args],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    planned = run_bundle_cli(
        [
            "-w",
            str(workspace),
            "pm",
            "plan",
            "--project-id",
            pid,
            "--request-id",
            req_id,
            "--objective",
            "在仅 GitHub 不可达期间完成合成 Python 模块更新与验收",
            "--acceptance",
            "app.py 中 VALUE 等于 2 且独立质量门通过",
            "--kind",
            "iteration",
            "--scope",
            f"{pid}/app.py",
            "--scope",
            f"{pid}/test_app.py",
            "--declared-dirty",
            f"{pid}/app.py",
            "--risk",
            "合成验收风险",
            "--non-goal",
            "不改外部文件",
            "--allowed-provider",
            "deepseek",
            "--original-request",
            "在仅 GitHub 不可达期间完成合成 Python 模块更新与验收",
            "--safety-circuit",
            "否",
            "--check",
            "git -C {worktree} diff --check => 0",
            "--rollback",
            "恢复原文件",
        ]
    )
    assert planned.returncode == 0, planned.stdout + planned.stderr
    plan_hash = json.loads(planned.stdout)["plan_hash"]
    approved = PmFacadeService(workspace).approve_pending_planning_scope_card(
        req_id,
        expected_plan_hash=plan_hash,
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    MissionSwitchService(workspace).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="开始真实故障 (a) 同工单验收",
        summary="首次聚焦",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    assert github_integration.github_preference(workspace) is None
    assert github_integration.github_enabled(workspace) is True

    external_urls = ("https://www.python.org/", "https://pypi.org/simple/", "https://example.com/")
    report: dict[str, Any] = {
        "schema": "windows-fault-a-acceptance.v1",
        "bundle_build": {
            "packaging_commit": build_meta.get("packaging_commit"),
            "wheel": build_meta.get("wheel"),
            "wheel_sha256": build_meta.get("wheel_sha256"),
            "product_version": build_meta.get("product_version"),
            "python_product_pyside_versions": build_meta.get("python_product_pyside_versions"),
        },
        "imported_inside_portable_bundle": True,
        "gh_version": subprocess.run(
            [str(gh_exe), "--version"], capture_output=True, text=True, check=True
        ).stdout.splitlines()[0],
        "isolation_mechanism": (
            "Per-process local HTTP CONNECT proxy rejecting only github.com / *.github.com "
            "while forwarding all other external HTTPS traffic to the public internet "
            "(zero mocks on auto_pm/gh/git/Qt)."
        ),
        "project_id": pid,
        "request_id": req_id,
        "mission_id": approved.mission_id,
        "default_auto_mode": True,
        "phases": {},
    }

    proxy.set_phase("phase1_online", block_github=False)
    phase1_ext = _probe_external_https(proxy_url, external_urls)
    assert phase1_ext["ok"], f"Phase 1 external HTTPS probe failed: {phase1_ext}"

    app = QGuiApplication(["real-fault-a-acceptance"])
    entry = next(
        e for e in md.distribution("auto-pm").entry_points
        if e.group == "console_scripts" and e.name == "auto-pm"
    )
    errors: list[BaseException] = []

    def exercise() -> None:
        try:
            (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
            bridge = qmlContext(window).contextProperty("pmCockpitBridge")
            github = bridge.githubIntegration

            def wait_until(cond: Any, timeout_s: float = 25.0) -> None:
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    if cond():
                        return
                    QTest.qWait(25)
                    time.sleep(0.01)
                raise AssertionError(
                    f"Timeout waiting condition: state={github.property('state')!r} "
                    f"msg={github.property('message')!r} pending={bridge.pending_tasks()!r}"
                )

            def find_item(name: str) -> QQuickItem | None:
                hit = window.findChild(QQuickItem, name)
                if hit is not None:
                    return hit

                def visit(item: QQuickItem) -> QQuickItem | None:
                    if item.objectName() == name:
                        return item
                    for child in item.childItems():
                        res = visit(child)
                        if res is not None:
                            return res
                    return None

                return visit(window.contentItem())

            def click(name: str) -> None:
                wait_until(
                    lambda: (b := find_item(name)) is not None
                    and b.isEnabled()
                    and b.isVisible()
                    and b.width() > 0
                    and b.height() > 0
                )
                btn = find_item(name)
                assert btn is not None
                pos = btn.mapToScene(btn.boundingRect().center())
                QTest.mouseClick(
                    window,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                    QPoint(round(pos.x()), round(pos.y())),
                )

            # Phase 1: Baseline Online (real GitHub + real external HTTPS)
            wait_until(lambda: github.property("state") == "connected")
            p1_msg = str(github.property("message"))
            status_lbl = find_item("githubConnectionStatus")
            assert status_lbl is not None and status_lbl.property("text") == p1_msg
            assert "baiyangfu-hash/SW008-Cockpit" in p1_msg and "未核验远端门禁" in p1_msg
            report["phases"]["phase1_online"] = {
                "external_https": phase1_ext,
                "gui_state": github.property("state"),
                "gui_message": p1_msg,
            }

            # Phase 2: Fault (a) — ONLY GitHub isolated, real external HTTPS still works
            proxy.set_phase("phase2_fault_a", block_github=True)
            p2_ext = _probe_external_https(proxy_url, external_urls)
            assert p2_ext["ok"], f"Phase 2 external non-GitHub HTTPS must still succeed: {p2_ext}"

            click("githubGoOnlineButton")
            wait_until(lambda: github.property("state") == "unavailable")
            p2_msg = str(github.property("message"))
            assert status_lbl.property("text") == p2_msg
            assert "GitHub" in p2_msg and "本地功能照常" in p2_msg and "未核验远端门禁" in p2_msg
            for misleading in ("整机断网", "电脑断网", "无网络"):
                assert misleading not in p2_msg

            # Live GUI local operations unblocked during Fault (a)
            assert "GithubIntegration" not in bridge.pending_tasks()
            snap = bridge.loadSnapshot()
            assert [c["project_id"] for c in snap["snapshot"]["projects"]] == [pid]
            draft = bridge.createPlanningDraft(pid, "故障A期间保存本地草稿", "本地保存成功", "ITERATION")
            assert draft["success"], draft

            # Same synthetic work order end-to-end (orient bundled role -> claim -> submit -> owner accept)
            agent_env = {
                "AUTO_PM_AGENT": "deepseek",
                "AUTO_PM_DESK_CREDENTIAL_FILE": str(cred_file),
            }
            orient1 = run_bundle_cli(
                ["-w", str(workspace), "agent", "desk", "orient", "--project-id", pid, "--request-id", req_id],
                extra_env=agent_env,
            )
            assert orient1.returncode == 0, orient1.stdout + orient1.stderr
            orient1_json = json.loads(orient1.stdout)
            assert orient1_json["role"]["status"] == "resolved"
            assert orient1_json["role"]["role_id"] == "fullstack-engineer"
            assert orient1_json["role"]["source"] == "bundled"
            assert Path(orient1_json["role"]["skill_path"]).resolve().is_relative_to(bundle)

            claimed = run_bundle_cli(
                ["-w", str(workspace), "agent", "desk", "claim", "--project-id", pid, "--request-id", req_id],
                extra_env=agent_env,
            )
            assert claimed.returncode == 0, claimed.stdout + claimed.stderr
            claimed_json = json.loads(claimed.stdout)
            station_path = Path(claimed_json["workstation"])
            _write_lf(station_path / pid / "app.py", "VALUE = 2\n")

            submitted = run_bundle_cli(
                ["-w", str(workspace), "agent", "desk", "submit", "--project-id", pid, "--request-id", req_id],
                extra_env=agent_env,
                timeout=120,
            )
            assert submitted.returncode == 0, submitted.stdout + submitted.stderr
            submitted_json = json.loads(submitted.stdout)
            assert submitted_json["mission_state"] == "ACCEPTANCE_PENDING"
            assert submitted_json["next_action"] == "AWAIT_HUMAN_ACCEPTANCE"

            accepted = PmFacadeService(workspace).accept(approved.mission_id, approval_pin=pin)
            assert accepted.mission_state.value in {"ACCEPTED", "CLOSED"}

            orient_final = run_bundle_cli(
                ["-w", str(workspace), "agent", "desk", "orient", "--project-id", pid, "--request-id", req_id],
                extra_env=agent_env,
            )
            assert orient_final.returncode == 0, orient_final.stdout + orient_final.stderr
            orient_final_json = json.loads(orient_final.stdout)
            assert orient_final_json["mission_state"] in {"ACCEPTED", "CLOSED"}

            # Default `worktree open` (NO manual offline, NO --no-fetch) degrades boundedly to local main
            t_wt = time.monotonic()
            wt_open = run_bundle_cli(["-w", str(workspace), "worktree", "open", "codex", "961"], timeout=30)
            wt_elapsed = round(time.monotonic() - t_wt, 3)
            wt_compact = "".join(wt_open.stdout.splitlines())
            assert wt_open.returncode == 0, wt_open.stdout + wt_open.stderr
            assert "已开工位" in wt_compact and "未同步远端" in wt_compact and "未核验远端门禁" in wt_compact
            assert wt_elapsed < 15.0

            # Remote gate / release checks MUST fail closed (never claim passed) during Fault (a)
            ship_res = run_bundle_cli(["-w", str(workspace), "release", "ship", "HEAD", "--json"])
            assert ship_res.returncode == 2, ship_res.stdout + ship_res.stderr
            ship_json = json.loads(ship_res.stdout)
            assert ship_json["can_switch"] is False and ship_json["deployed"] is False
            assert ship_json["gate"]["state"] != "pass"

            head_sha = _git(workspace, str(bundle_git_exe), "rev-parse", "HEAD").stdout.strip()
            tree_sha = _git(workspace, str(bundle_git_exe), "rev-parse", "HEAD^{tree}").stdout.strip()
            gate_obs = GitHubGateExecutor(workspace).launch(
                GateAttempt(
                    id="ATT-FAULT-A",
                    key="KEY-FAULT-A",
                    number=1,
                    backend="github",
                    state="queued",
                    handle="",
                    detail="",
                    approval="",
                ),
                GateCandidate(
                    commit=head_sha,
                    tree=tree_sha,
                    base=head_sha,
                    manifest="0" * 64,
                    policy="gate-full-v1",
                ),
            )
            assert gate_obs.state in {"unavailable", "failed"}, gate_obs
            assert gate_obs.state != "passed"

            report["phases"]["phase2_fault_a"] = {
                "external_https": p2_ext,
                "gui_state": github.property("state"),
                "gui_message": p2_msg,
                "gui_draft_saved": draft["draft"]["request_id"],
                "work_order": {
                    "request_id": req_id,
                    "mission_id": approved.mission_id,
                    "run_id": claimed_json["run_id"],
                    "role_id": orient1_json["role"]["role_id"],
                    "role_source": orient1_json["role"]["source"],
                    "submit_state": submitted_json["mission_state"],
                    "accepted_state": orient_final_json["mission_state"],
                },
                "default_worktree_open": {
                    "returncode": wt_open.returncode,
                    "elapsed_seconds": wt_elapsed,
                    "degraded_to_local_baseline": True,
                    "remote_gate_unverified_notice": True,
                },
                "remote_gates_fail_closed": {
                    "release_ship_exit": ship_res.returncode,
                    "release_ship_can_switch": ship_json["can_switch"],
                    "release_ship_gate_state": ship_json["gate"]["state"],
                    "github_gate_launch_state": gate_obs.state,
                    "github_gate_launch_detail": gate_obs.detail,
                },
            }

            # Phase 3: Real GitHub Recovery visible in the SAME live GUI
            proxy.set_phase("phase3_recovered", block_github=False)
            click("githubGoOnlineButton")
            wait_until(lambda: github.property("state") == "connected")
            p3_msg = str(github.property("message"))
            assert status_lbl.property("text") == p3_msg
            assert "baiyangfu-hash/SW008-Cockpit" in p3_msg and "未核验远端门禁" in p3_msg
            report["phases"]["phase3_recovered"] = {
                "gui_state": github.property("state"),
                "gui_message": p3_msg,
            }

            assert window.close(), "Normal window close failed"
        except BaseException as exc:
            errors.append(exc)
            app.quit()

    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(
        lambda: (errors.append(AssertionError("Real Fault (a) GUI acceptance timed out")), app.quit())
    )
    try:
        QTimer.singleShot(500, exercise)
        watchdog.start(180_000)
        rc = entry.load().main(args=["--workspace", str(workspace), "gui", "--debug"], standalone_mode=False)
        assert rc in (None, 0), rc
        if errors:
            raise errors[0]
    finally:
        watchdog.stop()
        proxy.shutdown()
        proxy.server_close()

    with proxy.lock:
        proxy_events = list(proxy.events)
    proxy_proof = summarize_and_verify_proxy_events(proxy_events)
    report["zip_sha256"] = zip_sha256
    report["fault_scope"] = FAULT_SCOPE
    report["proxy_proof"] = proxy_proof
    report["proxy_events"] = proxy_events
    report["ok"] = True
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
