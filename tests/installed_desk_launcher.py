"""Verify that the actual portable handoff authenticates the same registered Agent."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.ui.agent_handoff import installed_cli_argv


def verify(directory):
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        base = Path(scratch)
        for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
            os.environ[key] = str(base / "account")
        root = base / "synthetic-workspace"
        root.mkdir()
        def git(*args):
            subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
        git("init", "-q")
        git("config", "user.name", "Synthetic test")
        git("config", "user.email", "test@example.invalid")
        pin = "synthetic-launcher-owner"
        ApprovalProofService(root).write_working_keys([make_key("Fixture", pin, n=1024)])
        git("add", ".")
        git("commit", "-qm", "Synthetic governance")
        ContinuityStore(root).initialize("2026-01-01T00:00:00Z", "fixture")
        AgentRegistryService(root).register("gemini")
        credential = base / "gemini.key"
        DeskCredentialStore(root).issue_to_file("gemini", pin=pin, destination=credential)
        prefix = installed_cli_argv(str(root), str(root))
        assert str(Path(sys.executable).parent.parent / "trial_cli.py") in prefix
        args = [*prefix, "agent", "desk", "orient", "--project-id", "SW-2099-550", "--request-id", "EMPTY-ORDER"]
        env = {**os.environ, "AUTO_PM_AGENT": "gemini"}
        env.pop("AUTO_PM_DESK_CREDENTIAL", None)
        env.pop("AUTO_PM_DESK_CREDENTIAL_FILE", None)
        def reason():
            result = subprocess.run(args, cwd=root, env=env, capture_output=True, check=False, timeout=45)
            assert result.returncode != 0
            payload = json.loads(result.stdout)
            assert payload["ok"] is False
            return payload["reason"]
        assert "凭据" in reason()
        env["AUTO_PM_DESK_CREDENTIAL_FILE"] = str(credential)
        # Now the same bundle reaches its work-order check for this synthetic, absent order.
        assert reason() == "本工程没有这张已批准的工单"
        from auto_pm.application.core.acceptance_runner import execution_environment
        sanitized = execution_environment({**env, "AUTO_PM_DESK_CREDENTIAL": "synthetic-only"})
        subprocess.run(
            [sys.executable, "-I", "-c",
             "import os,sys; sys.exit(any(k.startswith('AUTO_PM_DESK_CREDENTIAL') for k in os.environ))"],
            env=sanitized, cwd=root, check=True, timeout=30,
        )
        return {"authenticated_handoff": True, "unknown_order_refused": True, "checks_receive_credential": False}


if __name__ == "__main__":
    print(json.dumps(verify(sys.argv[1])))
