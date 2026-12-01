"""Exercise receipt recovery exclusively against synthetic checkpoint and release evidence."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from auto_pm.application.core.release_ledger import (
    DeployPlan,
    LedgerError,
    original_checkpoint_checks,
    verify_receipt,
    write_receipt,
)

CHANGE = "CHG-SCPT-2099-103"
ENTRY = "7" * 64
ORIGINAL = "a" * 64
LATER = "b" * 64


@pytest.fixture
def evidence(tmp_path):
    plan = DeployPlan(
        release_id="1.2.3-abcdef1",
        old_release="1.2.2-1111111",
        commit="abcdef1" + "0" * 33,
        confirm_ref="user-confirmation:fixture-review-111",
        approver="合成批准人",
        paths=("合成指针",),
        station=tmp_path / "合成工位",
        evidence_dir=tmp_path / "发布证据",
    )
    plan.evidence_dir.mkdir()
    backup = str(plan.evidence_dir / "备份")
    state = {
        "release": plan.release_id,
        "commit": plan.commit,
        "old_release": plan.old_release,
        "change_id": CHANGE,
        "decision_id": plan.decision_id,
        "confirmation": plan.confirm_ref,
        "approval_confirmation": plan.confirm_ref,
        "approver": plan.approver,
        "backup": backup,
    }
    plan.state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    checkpoint = SimpleNamespace(
        checkpoint_id=plan.checkpoint_id,
        run_id=plan.run_id,
        evidence=(
            f"release={plan.release_id} commit={plan.commit} manifest_entry_sha256={ENTRY}",
            f"post_checks sha256={ORIGINAL}",
            f"confirmation {plan.confirm_ref}",
        ),
    )
    fields = dict(
        change_id=CHANGE,
        backup=backup,
        entry_sha256=ENTRY,
        checks_sha256=ORIGINAL,
        rollback_command=f"main.py release rollback {backup}",
    )
    return plan, checkpoint, fields


def test_retry_after_receipt_publish_failure_keeps_original_checkpoint(evidence, monkeypatch):
    plan, checkpoint, fields = evidence
    import auto_pm.application.core.release_ledger as ledger

    def unavailable(*args):
        raise OSError("合成文件系统故障")

    with monkeypatch.context() as context:
        context.setattr(ledger.os, "rename" if os.name == "nt" else "link", unavailable)
        with pytest.raises(OSError):
            write_receipt(plan, **fields)
    assert set(plan.evidence_dir.iterdir()) == {plan.state_file}
    original = original_checkpoint_checks(plan, checkpoint, entry_sha256=ENTRY)
    fields["checks_sha256"] = original
    receipt = write_receipt(plan, **fields)
    assert json.loads(receipt.read_text(encoding="utf-8"))["post_checks_sha256"] == ORIGINAL
    payload = receipt.read_bytes()
    os.utime(receipt, (1_000_000, 1_000_000))  # Even a byte-for-byte rewrite must be detectable.
    mtime = receipt.stat().st_mtime_ns
    assert verify_receipt(plan, **fields) == write_receipt(plan, **fields) == receipt
    with pytest.raises(LedgerError):
        write_receipt(plan, **{**fields, "checks_sha256": LATER})
    assert (receipt.read_bytes(), receipt.stat().st_mtime_ns) == (payload, mtime)


def test_checkpoint_must_match_run_manifest_and_approval(evidence):
    plan, checkpoint, _ = evidence
    assert original_checkpoint_checks(plan, checkpoint, entry_sha256=ENTRY) == ORIGINAL
    for replacement in (
        None,
        SimpleNamespace(**{**vars(checkpoint), "checkpoint_id": "another"}),
        SimpleNamespace(**{**vars(checkpoint), "run_id": "another"}),
        *[
            SimpleNamespace(**{**vars(checkpoint), "evidence": list(lines)})
            for lines in (
                checkpoint.evidence[:-1],
                (*checkpoint.evidence, f"post_checks sha256={LATER}"),
                (checkpoint.evidence[0], "post_checks sha256=junk", checkpoint.evidence[2]),
                (
                    checkpoint.evidence[0],
                    checkpoint.evidence[1],
                    "confirmation user-confirmation:other-approval-222",
                ),
            )
        ],
    ):
        with pytest.raises(LedgerError):
            original_checkpoint_checks(plan, replacement, entry_sha256=ENTRY)
    with pytest.raises(LedgerError):
        original_checkpoint_checks(plan, checkpoint, entry_sha256=LATER)


def test_wrong_receipt_and_changed_state_remain_intact(evidence):
    plan, _, fields = evidence
    receipt = write_receipt(plan, **fields)
    valid = receipt.read_bytes()
    data = json.loads(valid)
    for key in data:
        wrong = {**data, key: "invalid"}
        receipt.write_text(json.dumps(wrong, ensure_ascii=False), encoding="utf-8")
        content = receipt.read_bytes()
        with pytest.raises(LedgerError):
            write_receipt(plan, **fields)
        assert receipt.read_bytes() == content
    receipt.write_bytes(valid)
    state = json.loads(plan.state_file.read_text(encoding="utf-8"))
    changed = {**state, "approver": "其他批准人"}
    plan.state_file.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(LedgerError):
        verify_receipt(plan, **fields)
    assert receipt.read_bytes() == valid


def test_concurrent_first_publication_has_one_receipt(evidence):
    plan, _, fields = evidence
    with ThreadPoolExecutor(max_workers=3) as pool:
        paths = list(pool.map(lambda _: write_receipt(plan, **fields), range(6)))
    assert len(set(paths)) == 1
    assert set(plan.evidence_dir.iterdir()) == {paths[0], plan.state_file}
    assert verify_receipt(plan, **fields) == paths[0]
