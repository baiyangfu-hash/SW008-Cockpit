"""Exercise the installed studio command from outside the checkout, with synthetic accounts."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.studio_state_service import transition
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace


@pytest.fixture
def account(tmp_path, monkeypatch):
    home = tmp_path / "local account"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(home))
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return tmp_path


def make_project(parent: Path, name: str, *, owner_pin: str = "") -> tuple[Path, str]:
    root = parent / name
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True, timeout=30)
    (root / "notes.txt").write_text(f"{name}\n", encoding="utf-8")
    if owner_pin:
        key = make_key("Synthetic owner", owner_pin, n=2**10)
        ApprovalProofService(root).write_working_keys([key])
    subprocess.run(["git", "-C", str(root), "add", "."], check=True, timeout=30)
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-qm", "Synthetic initial state"],
        check=True, timeout=30,
    )
    register_personal_workspace(root)
    project_id, = WorkspaceContextService(str(root)).registered_project_ids()
    return root, project_id


def studio(root: Path, *args: str, agent: bool = False) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if agent:
        env["AUTO_PM_AGENT"] = "gemini"
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-m", "auto_pm.ui.cli", "-w", str(root), "studio", *args],
        cwd=root.parent, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
        timeout=45, env=env,
    )


def studio_json(root: Path, command: str):
    result = studio(root, command)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_installed_cli_refuses_agent_and_unsigned_workspace(account):
    key = secrets.token_urlsafe(32)
    signed, signed_id = make_project(account, "signed", owner_pin=key)
    unsigned, unsigned_id = make_project(account, "unsigned")

    for root, project_id, marked in ((signed, signed_id, True), (unsigned, unsigned_id, False)):
        initial = studio_json(root, "status")
        audit = studio_json(root, "history")
        refused = studio(root, "enter-maintenance", "--project", project_id, "--reason", "synthetic",
                         "--condition", "synthetic ledger readable", "--target", "ledger", agent=marked)
        assert refused.returncode != 0
        assert "Traceback" not in refused.stderr and "Usage:" not in refused.stderr
        if marked:
            assert "agent" in refused.stderr.lower()
        else:
            assert not initial["owner"]["ready"]
            assert "登记" in initial["owner"]["reason"] and initial["owner"]["reason"] in refused.stderr
        assert studio_json(root, "status")["mode"] == initial["mode"]
        afterwards = studio_json(root, "history")
        assert afterwards[:len(audit)] == audit
        assert all(entry["action"] != "enter-maintenance" for entry in afterwards[len(audit):])
        assert not (root / ".auto-pm" / "continuity.db").exists()


def test_installed_cli_reads_same_maintenance_session_with_damaged_ledger(account):
    key = secrets.token_urlsafe(32)
    project, project_id = make_project(account, "engineering A", owner_pin=key)
    other, other_id = make_project(account, "engineering B")
    assert other_id != project_id
    original_b = studio_json(other, "status")
    other_history = studio_json(other, "history")
    source_a = (project / "notes.txt").read_bytes()
    source_b = (other / "notes.txt").read_bytes()
    ledger = Path(ContinuityStore(project).db_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    broken = b"synthetic unreadable business ledger\x00"
    ledger.write_bytes(broken)

    # Only this fixture uses its disposable verifier. The CLI always keeps stdin closed.
    transition(project, project_id=project_id, action="enter-maintenance", pin=key,
               reason="synthetic ledger investigation", condition="ledger can be read", target="ledger")
    active = studio_json(project, "status")
    assert active["mode"] == "MAINTENANCE"
    assert active["maintenance"]["project"] == project_id and active["maintenance"]["target"] == "ledger"
    history = studio_json(project, "history")
    assert history[-1]["action"] == "enter-maintenance" and history[-1]["owner"] == "Synthetic owner"
    encoded = json.dumps(history, ensure_ascii=False)
    assert "synthetic ledger investigation" in encoded and project_id in encoded and key not in encoded
    failed = studio(project, "end-maintenance", "--project", project_id)
    assert failed.returncode != 0
    assert "终端" in failed.stderr and "Traceback" not in failed.stderr
    assert studio_json(project, "status")["mode"] == "MAINTENANCE"
    assert studio_json(project, "history")[:len(history)] == history
    assert studio_json(other, "status")["mode"] == original_b["mode"]
    assert studio_json(other, "history") == other_history
    assert ledger.read_bytes() == broken
    assert (project / "notes.txt").read_bytes() == source_a
    assert (other / "notes.txt").read_bytes() == source_b
