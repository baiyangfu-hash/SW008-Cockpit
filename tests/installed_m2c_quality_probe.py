"""Negative evidence for one synthetic, properly authorized Mission in the installed wheel."""
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

from auto_pm.application.core.acceptance_runner import REPORT_DIRECTORY
from auto_pm.application.core.candidate_merge_back_service import (
    CandidateMergeBackError,
    CandidateMergeBackService,
)
from auto_pm.application.core.pm_facade_service import PmFacadeError


def refuse_bad_candidates(facade, store, root, mission_id, run_id, lease_token, table):
    def verify():
        outcome, reason = facade.verify_for_acceptance_with_reason(mission_id, lease_token=lease_token)
        assert not outcome.verified and outcome.mission_state.value == "ACTIVE", (outcome, reason)
        return reason

    mission = store.get_mission(mission_id)
    proof = root / ".auto-pm" / "decisions" / f"{mission.authority.decision_id}.json"
    original = proof.read_bytes()
    candidate = Path(store.get_run(run_id).worktree_path) / table
    assert candidate != root / table
    try:
        proof.unlink()
        assert "批准凭据无法核验" in verify()
        proof.write_bytes(b"{}")
        assert "批准凭据无法核验" in verify()
        changed = json.loads(original)
        changed["metadata"]["planning_approval"]["execution_grant"].pop("plan_checklist")
        proof.write_text(json.dumps(changed), encoding="utf-8")
        assert "原始记录不符" in verify()
    finally:
        proof.write_bytes(original)
    assert "验收命令未通过" in verify()
    reports = list(root.joinpath(*REPORT_DIRECTORY).glob(f"{run_id}-*.json"))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    assert report["run_id"] == run_id and not report["all_passed"]
    failed, = [row for row in report["checks"] if not row["passed"]]
    assert failed["exit_code"] == 1 and not json.loads(failed["output_tail"])["success"]
    assert failed["output_sha256"] and Path(failed["argv"][-1]) == candidate
    for form in ("table", "json"):
        process = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-m", "auto_pm", "vartable", "parse", "--output-format", form, str(candidate)],
            cwd=root, capture_output=True, text=True, encoding="utf-8",
        )
        assert process.returncode == 1, (process.stdout, process.stderr)
    assert store.latest_checkpoint(run_id) is None
    candidate.write_text((root / table).read_text(encoding="utf-8").replace("Initial", "Checked"), encoding="utf-8")
    extra = candidate.parent / "unplanned.txt"
    extra.write_text("synthetic mismatch", encoding="utf-8")
    try:
        assert "unplanned.txt" in verify()
    finally:
        extra.unlink()
    candidate_test = candidate.parent / "test_sample.py"
    modified_test = candidate_test.read_bytes()
    candidate_test.write_bytes((root / table).with_name(candidate_test.name).read_bytes())
    try:
        reason = verify()
        assert "声明了却未改动" in reason and candidate_test.name in reason, reason
    finally:
        candidate_test.write_bytes(modified_test)
    return reports[0]


def export_receipts(directory, store, root, card, mission_id, run_id, checkpoint_id, failed_path):
    """Copy the two native command reports without reserializing them; the PIN and ledger stay in the fixture."""
    mission = store.get_mission(mission_id)
    run = store.get_run(run_id)
    checkpoint = store.latest_checkpoint(run_id)
    assert mission.state.value == "ACCEPTED" and mission.root_work_id == run.work_id
    assert checkpoint.run_id == run_id and checkpoint.checkpoint_id == checkpoint_id
    reports = set(root.joinpath(*REPORT_DIRECTORY).glob(f"{run_id}-*.json"))
    assert failed_path in reports and len(reports) == 2, reports
    passed_path, = reports - {failed_path}
    directory.mkdir(parents=True, exist_ok=True)
    for name, source in (("failed.json", failed_path), ("passed.json", passed_path)):
        shutil.copyfile(source, directory / name)
    (directory / "checkpoint.json").write_bytes(checkpoint.model_dump_json().encode("utf-8"))
    (directory / "run.json").write_bytes(run.model_dump_json().encode("utf-8"))
    check, = card.execution_grant.plan_checklist.acceptance_checks
    manifest = {
        "schema_version": "synthetic-quality-evidence.v1", "request_id": card.request_id,
        "mission_id": mission.mission_id, "mission_state": mission.state.value,
        "work_id": run.work_id, "run_id": run.run_id, "checkpoint_id": checkpoint.checkpoint_id,
        "approved_command": check.command, "expected_exit_code": check.expected_exit_code,
        "output_evidence": "The native reports retain a normalized output tail and the producer's SHA-256 and byte count for the full output. The full output stream is not archived.",
        "sha256": {name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
                   for name in ("failed.json", "passed.json", "run.json", "checkpoint.json")},
    }
    (directory / "manifest.json").write_bytes(json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))


def refuse_changed_delivery(facade, store, root, mission_id, run_id, table, pin):
    run = store.get_run(run_id)
    checkpoint = store.latest_checkpoint(run_id)
    assert checkpoint is not None
    candidate = Path(run.worktree_path) / table
    verified = candidate.read_bytes()
    original = (root / table).read_bytes()
    mission = store.get_mission(mission_id)
    proof = root / ".auto-pm" / "decisions" / f"{mission.authority.decision_id}.json"
    saved_proof = proof.read_bytes()
    try:
        proof.unlink()
        try:
            facade.accept(mission_id, approval_pin=pin)
        except PmFacadeError as error:
            assert "批准凭据" in str(error), error
        else:
            raise AssertionError("After verification the missing approval still permitted acceptance")
    finally:
        proof.write_bytes(saved_proof)
    candidate.write_bytes(verified + b"unverified edit\n")
    try:
        try:
            facade.accept(mission_id, approval_pin=pin)
        except PmFacadeError:
            pass
        else:
            raise AssertionError("Accepted modified file after verification")
        try:
            CandidateMergeBackService(root).merge_back(run, checkpoint)
        except CandidateMergeBackError as error:
            assert "改动" in str(error), error
        else:
            raise AssertionError("Wrote back a file changed after verification")
        assert (root / table).read_bytes() == original
        assert store.get_mission(mission_id).state.value == "ACCEPTANCE_PENDING"
    finally:
        candidate.write_bytes(verified)
