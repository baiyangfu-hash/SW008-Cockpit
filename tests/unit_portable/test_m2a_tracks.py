"""The track advises from the reviewed file list; approval and verification enforce their own scope."""

import re
import subprocess
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_pm.application.core.personal_project import personal_project_mapping
from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.contracts.pm_facade import (
    PlanningDraft,
    PlanningExecutionGrant,
    PlanningScopeCard,
    PmIntent,
)
from auto_pm.domain.change.track_classifier import ChangeTrack, ChangeTrackClassifier
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli

RULE = "auto_pm/domain/constraint/definitions/sample.yaml"


@pytest.mark.parametrize(("files", "expected"), [
    (("docs/note.md",), ChangeTrack.QUICK),
    ((RULE,), ChangeTrack.FULL),
    ((r"line-A\auto_pm\domain\constraint\guard.py",), ChangeTrack.FULL),
    (("auto_pm/constraint/checker.py",), ChangeTrack.FULL),  # older repository layout
    (("line-A/.github/workflows/check.yml",), ChangeTrack.FULL),
    (("src/Auto_PM/Domain/Constraint/Checker.py",), ChangeTrack.FULL),
    (("docs/constraint-guide.md",), ChangeTrack.QUICK),
    ((), ChangeTrack.FULL),
])
def test_track_uses_declared_files(files, expected):
    assert ChangeTrackClassifier.classify("SCPT", "DEF", ["MODULE"], files) == expected


def test_cli_creates_reopens_and_reclassifies_persisted_file_list(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    for key in ("XDG_DATA_HOME", "LOCALAPPDATA", "HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(profile))
    root = tmp_path / "synthetic"
    root.mkdir()
    register_personal_workspace(root)
    pid = personal_project_mapping(root).project_id
    runner = CliRunner()

    def invoke(args, ok=True):
        result = runner.invoke(cli, ["-w", str(root), "change", *args])
        assert (result.exit_code == 0) is ok, (result.output, result.exception)
        return result.output

    create = ["create", "--pid", pid, "--domain", "SCPT", "--nature", "DEF", "--scope", "MODULE",
              "--applicant", "fixture", "--background", "Correct synthetic wording", "--necessity", "Check local change"]
    svc = planning_changes(root)
    assert "涉及文件" in invoke([*create, "--file", "../outside.txt"], ok=False)
    assert svc.list_change_requests(pid) == []
    paths = tmp_path / "affected.txt"
    paths.write_text(f"# sample\n{RULE}\n", encoding="utf-8-sig")
    first = invoke([*create, "--file", "docs/note.md", "--files-from", str(paths)])
    number = re.search(r"CHG-SCPT-\d+-\d+", first)[0]
    assert "Full Track" in first
    assert svc.read_change_files(number, project_id=pid) == ["docs/note.md", RULE]
    assert "Full Track" in invoke(["show", number, "--pid", pid])
    assert "Quick Track" in invoke(["edit", number, "--pid", pid, "--file", "docs/note.md"])
    assert "Quick Track" in invoke(["show", number, "--pid", pid])


def test_approval_independently_refuses_out_of_scope_declaration(tmp_path):
    facade = PmFacadeService(tmp_path)
    intent = PmIntent(request_id="REQ-SYNTHETIC-TRACK", subject_project_id="SW-2099-700",
                      objective="Sample change", acceptance_criteria=("Check result",))
    grant = PlanningExecutionGrant(adapter="manual", approved_model="manual", declared_dirty_paths=("docs/note.md",))
    reviewed = PlanningScopeCard.from_draft(
        PlanningDraft.from_intent(intent), change_id="CHG-SCPT-2099-007", scope_paths=("docs/note.md",),
        non_goals=("No external effects",), risks=("Sample conflict",), spec_sources=(), execution_grant=grant,
    )
    # Public SDK models may arrive directly from a serialized card, outside the plan factory.
    received = reviewed.model_dump()
    received["execution_grant"]["declared_dirty_paths"] = (RULE,)
    card = PlanningScopeCard.model_validate(received)
    with pytest.raises(PmFacadeError, match="plan_hash"):
        facade.approve_planning_scope_card(card, expected_plan_hash=card.plan_hash, approver="", approval_evidence_ref="")
    # A client can compute a matching digest. It still cannot declare a file outside the reviewed scope.
    card = card.model_copy(update={"plan_hash": facade._planning_scope_card_hash(card)})
    with pytest.raises(PmFacadeError, match="可改范围未逐项点名"):
        facade.approve_planning_scope_card(card, expected_plan_hash=card.plan_hash, approver="", approval_evidence_ref="")
    assert not any(tmp_path.rglob("DEC-*.md"))


def test_verifier_reads_real_git_diff_and_requires_named_protected_file(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    rule = tmp_path / RULE
    rule.parent.mkdir(parents=True)
    rule.write_text("synthetic: original\n", encoding="utf-8")
    git("add", "--", RULE)
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Synthetic rule")
    start = git("rev-parse", "HEAD")
    rule.write_text("synthetic: changed\n", encoding="utf-8")
    run = SimpleNamespace(worktree_path=tmp_path, git_head=start, run_id="RUN-TRACK",
                          created_at="2099-01-01T00:00:00+00:00", owned_paths=("auto_pm/domain/constraint",))
    service = PmFacadeService(tmp_path)
    message, blocks = service._protected_file_note(run)
    assert blocks and RULE in message
    run.owned_paths = (RULE,)
    assert service._protected_file_note(run) == ("", False)
