import json
import subprocess
from pathlib import Path

from click.testing import CliRunner

from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.ui.cli.__main__ import cli


def test_readiness_distinguishes_legacy_pin_and_untrusted_state(tmp_path: Path, monkeypatch) -> None:
    service = ApprovalProofService(tmp_path)
    key = make_key("Synthetic Reviewer", "synthetic-only-secret")
    monkeypatch.setattr(service, "_read_policy", lambda: (None, "", False))
    assert service.cockpit_readiness().status == "LEGACY_CONFIRMATION"

    monkeypatch.setattr(service, "_read_policy", lambda: ([key], "", False))
    state = service.cockpit_readiness()
    assert state.status == "PIN_REQUIRED"
    assert "本人" in state.reason
    assert key.verifier not in state.model_dump_json()

    monkeypatch.setattr(service, "_read_policy", lambda: (None, "sensitive diagnostic", False))
    state = service.cockpit_readiness()
    assert state.status == "BLOCKED"
    assert state.issue == "LOCAL_POLICY"
    assert "sensitive diagnostic" not in state.model_dump_json()


def test_same_scope_card_recovers_after_parent_policy_becomes_readable(tmp_path: Path, monkeypatch) -> None:
    """Read the real CLI and GUI projections while an enclosing repository is temporarily unavailable."""
    parent = tmp_path / "enclosing"
    root = parent / "checkout"
    project = "SW-2099-901"
    sample = root / project
    sample.mkdir(parents=True)
    monkeypatch.chdir(root)

    def git(folder: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(folder), "-c", "user.name=Synthetic",
                        "-c", "user.email=synthetic@example.invalid", *args], check=True, capture_output=True)

    git(parent, "init", "--quiet")
    git(parent, "commit", "--allow-empty", "-m", "Synthetic parent only")
    git(root, "init", "--quiet")
    (sample / ".copier-answers.yml").write_text(
        f"project_id: {project}\nproject_name: Synthetic\nstack: python\nbusiness_line: SW\n", encoding="utf-8"
    )
    file = f"{project}/sample.py"
    (root / file).write_text("value = 1\n", encoding="utf-8")
    service = ApprovalProofService(root)
    service.write_working_keys([make_key("Synthetic Reviewer", "synthetic-fixture-pass")])
    (service.registry_path.parent / "workspace_registry.json").write_text(
        json.dumps({"schema_version": "workspace-registry.v1", "projects": [
            {"project_id": project, "project_root": project, "development_root": project}
        ]}), encoding="utf-8"
    )
    specs = root / "00_Obsidian_Base全局规范文件仓库"
    specs.mkdir()
    (specs / "standard.md").write_text("# Synthetic standard", encoding="utf-8")
    (specs / "spec_registry.json").write_text(
        json.dumps({"specs": {"TEST-001": {"domain": "python", "version": "1.0.0", "lifecycle": "stable",
                                            "canonical_path": f"{specs.name}/standard.md"}}}), encoding="utf-8"
    )
    git(root, "add", ".")
    git(root, "commit", "-m", "Synthetic scope fixture")

    # This synthetic parent's own committed policy is the top of the fixture.
    # A CI host may itself mount a reserved .git above pytest's temporary directory.
    read_policy = ApprovalProofService.committed_state

    def fixture_policy(self):
        return self._local_committed_state() if self._root == parent else read_policy(self)

    monkeypatch.setattr(ApprovalProofService, "committed_state", fixture_policy)

    def invoke(*args: str) -> str:
        result = CliRunner().invoke(cli, ["-w", str(root), "pm", *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    invoke(
        "plan", "--project-id", project, "--request-id", "REQ-SYNTHETIC-901", "--objective", "Update sample",
        "--acceptance", "sample is readable", "--kind", "iteration", "--scope", file, "--declared-dirty", file,
        "--risk", "sample only", "--non-goal", "no devices", "--adapter", "manual", "--approved-model", "manual",
        "--original-request", "Update sample", "--safety-circuit", "否",
        "--check", "git -C {worktree} diff --check => 0", "--rollback", "discard synthetic changes",
    )
    cockpit = PmCockpitService(root)
    before, = cockpit.snapshot().pending_cards
    assert before.can_approve and before.approval_pin_required
    real_git = ApprovalProofService._git

    def temporarily_unreadable(self, *args):
        if self._root == parent and args == ("rev-parse", "--show-toplevel"):
            return subprocess.CompletedProcess(["git", *args], 1, b"", b"Private diagnostic")
        return real_git(self, *args)

    with monkeypatch.context() as outage:
        outage.setattr(ApprovalProofService, "_git", temporarily_unreadable)
        answer = json.loads(invoke("orient", project, "--json"))
        assert answer["next_legal_action"] == "RESTORE_APPROVAL_POLICY"
        assert answer["agent_handoffs"] == {}
        assert answer["human_proof"]["issue"] == "ENCLOSING_POLICY"
        assert not answer["mission"] and not answer["run"]
        snapshot = cockpit.snapshot()
        card, = snapshot.pending_cards
        item, = snapshot.planning_workflow
        assert card.needs_policy_repair and not card.can_approve
        assert snapshot.projects[0].current_owner == "环境维护者"
        assert (item.next_action, item.actor) == ("RESTORE_APPROVAL_POLICY", "maintainer")
        assert answer["planning_workflow"][0] == item.model_dump(mode="json")
        assert card.approve_blocked_reason == answer["human_proof"]["reason"]
        assert "Private diagnostic" not in snapshot.model_dump_json()
        assert (card.request_id, card.revision, card.plan_hash) == (before.request_id, before.revision, before.plan_hash)

    restored, = cockpit.snapshot().pending_cards
    assert restored == before
    answer = json.loads(invoke("orient", project, "--json"))
    assert answer["next_legal_action"] == "AWAIT_HUMAN_SCOPE_REVIEW"
    assert answer["agent_handoffs"] == {}
    assert answer["human_proof"]["status"] == "PIN_REQUIRED"
    assert not answer["mission"] and not answer["run"]
