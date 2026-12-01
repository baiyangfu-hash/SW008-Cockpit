import sqlite3
import stat
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event

import pytest

from auto_pm.domain.change import change_service, status_journal
from auto_pm.domain.change.change_service import ChangeService, CompletionReceiptError
from auto_pm.domain.change.constants import SpecViolationError, TransitionGuardError
from auto_pm.domain.change.generator import ChgGenerator
from auto_pm.domain.change.status_journal import TABLE, record_transition, transition_transaction
from auto_pm.domain.models.change import ChangeRequest

PROJECT = "SW-2099-901"
ORDER = "CHG-SCPT-2099-001"


def order(root, status="accepting"):
    folder = root / f"{PROJECT}_Synthetic" / "04_监控/01_变更管理/01_变更单/CHG-SCPT"
    folder.mkdir(parents=True)
    path = folder / f"{ORDER}.md"
    card = ChangeRequest(
        change_number=ORDER,
        project_id=PROJECT,
        project_name="合成",
        domain="SCPT",
        business_nature="REQ",
        applicant="测试员",
        status=status,
    )
    content = (
        ChgGenerator()
        .render(card)
        .replace(
            "| | | | | | | | |",
            "| 2 | 合成验证 | 可读取 | 测试值 | 测试值 | ☑通过 | 合成用户 | 2099-01-01 |",
            1,
        )
    )
    path.write_text(content, encoding="utf-8")
    return path


def complete(root, operator="合成用户"):
    return ChangeService(str(root)).transition_status_with_result(
        ORDER, "completed", approver=operator, project_id=PROJECT
    )


def receipts(root):
    with transition_transaction(root) as db:
        return db.execute(
            f"SELECT project_id,to_status,approver FROM {TABLE} ORDER BY id"
        ).fetchall()


def test_prior_completion_returns_original_receipt_and_does_not_change_any_file(tmp_path):
    card = order(tmp_path)
    first = complete(tmp_path)
    assert first.outcome == "changed" and first.change.status == "completed"
    assert first.receipt.project_id == PROJECT and first.receipt.change_number == ORDER
    assert first.receipt.from_status == "accepting" and first.receipt.to_status == "completed"
    completed = card.read_bytes()
    assert completed.decode("utf-8").count("实施完成验证") == 1
    mtime = card.stat().st_mtime_ns
    second = complete(tmp_path, operator="第二位用户")
    assert second.outcome == "already_completed" and second.receipt == first.receipt
    assert (
        ChangeService(str(tmp_path))
        .transition_status(ORDER, "completed", project_id=PROJECT)
        .status
        == "completed"
    )
    assert card.read_bytes() == completed and card.stat().st_mtime_ns == mtime
    assert receipts(tmp_path) == [(PROJECT, "completed", "合成用户")]


def test_two_independent_writers_finish_with_one_receipt(tmp_path, monkeypatch):
    card = order(tmp_path)
    barrier = Barrier(2)
    original = ChangeService._check_doc_sync

    def simultaneous(service, project_id, file_path):
        result = original(service, project_id, file_path)
        barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(ChangeService, "_check_doc_sync", simultaneous)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda operator: complete(tmp_path, operator), ("甲", "乙")))
    assert Counter(result.outcome for result in results) == {"changed": 1, "already_completed": 1}
    assert results[0].receipt == results[1].receipt
    assert receipts(tmp_path) == [(PROJECT, "completed", results[0].receipt.approver)]
    assert card.read_text(encoding="utf-8").count("实施完成验证") == 1


def test_failed_file_write_rolls_back_uncommitted_receipt_and_retry_succeeds(tmp_path, monkeypatch):
    card = order(tmp_path)
    accepting = card.read_bytes()
    record_transition(
        tmp_path,
        change_number=ORDER,
        project_id=PROJECT,
        from_status="pending_acceptance",
        to_status="accepting",
    )

    def unavailable(*args, **kwargs):
        raise OSError("synthetic disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(change_service, "write_file", unavailable)
        with pytest.raises(TransitionGuardError, match="synthetic disk failure"):
            complete(tmp_path)
    assert card.read_bytes() == accepting
    assert receipts(tmp_path) == [(PROJECT, "accepting", "")]
    assert complete(tmp_path).outcome == "changed"
    assert [r[1] for r in receipts(tmp_path)] == ["accepting", "completed"]


@pytest.mark.parametrize(
    "prior_project,prior_status",
    [(None, None), ("SW-2099-902", "completed"), ("", "completed"), (PROJECT, "closed")],
)
def test_completed_file_requires_latest_exact_project_receipt(
    tmp_path, prior_project, prior_status
):
    card = order(tmp_path, "completed")
    if prior_project is not None:
        record_transition(
            tmp_path,
            change_number=ORDER,
            project_id=prior_project,
            from_status="accepting",
            to_status=prior_status,
        )
    files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(CompletionReceiptError, match="完工记录"):
        complete(tmp_path)
    assert card in files
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == files


def test_orphaned_old_journal_and_unrelated_illegal_transition_fail_closed(tmp_path):
    card = order(tmp_path)
    record_transition(
        tmp_path,
        change_number=ORDER,
        project_id=PROJECT,
        from_status="accepting",
        to_status="completed",
    )
    accepting = card.read_bytes()
    with pytest.raises(CompletionReceiptError, match="文件状态为 accepting"):
        complete(tmp_path)
    with pytest.raises(SpecViolationError):
        ChangeService(str(tmp_path)).transition_status(ORDER, "accepting", project_id=PROJECT)
    assert card.read_bytes() == accepting and len(receipts(tmp_path)) == 1


def test_retry_uses_read_only_journal_and_preserves_the_original_receipt(tmp_path, monkeypatch):
    order(tmp_path)
    first = complete(tmp_path)
    path = status_journal.journal_path(tmp_path)
    mode = path.stat().st_mode
    original_connect = sqlite3.connect
    uris = []

    def readonly(database, **kwargs):
        uris.append(database)
        assert database.endswith("?mode=ro") and kwargs["uri"]
        return original_connect(database, **kwargs)

    path.chmod(stat.S_IREAD)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(status_journal.sqlite3, "connect", readonly)
            result = complete(tmp_path)
    finally:
        path.chmod(mode)
    assert uris and result.receipt == first.receipt and result.outcome == "already_completed"


def test_interrupted_receipt_commit_is_reported_as_unverified_on_retry(tmp_path, monkeypatch):
    card = order(tmp_path)
    record_transition(
        tmp_path,
        change_number=ORDER,
        project_id=PROJECT,
        from_status="pending_acceptance",
        to_status="accepting",
    )

    @contextmanager
    def commit_fails(control_root):
        with transition_transaction(control_root) as conn:
            yield conn
            raise sqlite3.OperationalError("synthetic interruption before COMMIT")

    with monkeypatch.context() as patch:
        patch.setattr(change_service, "transition_transaction", commit_fails)
        with pytest.raises(TransitionGuardError, match="无法确认结果"):
            complete(tmp_path)
    written = card.read_bytes()
    assert "| 变更状态 | completed |" in written.decode("utf-8")
    with pytest.raises(CompletionReceiptError, match="请核对变更单"):
        complete(tmp_path)
    assert receipts(tmp_path) == [(PROJECT, "accepting", "")]
    assert card.read_bytes() == written


def test_read_only_retry_waits_for_writer_that_already_replaced_the_file(tmp_path, monkeypatch):
    order(tmp_path)
    replaced, reading = Event(), Event()
    write_card = change_service.write_file
    open_readonly = change_service.read_transition_journal

    def pause_after_replace(*args, **kwargs):
        write_card(*args, **kwargs)
        replaced.set()
        assert reading.wait(timeout=10)

    @contextmanager
    def read_existing(root):
        reading.set()
        with open_readonly(root) as conn:
            yield conn

    monkeypatch.setattr(change_service, "write_file", pause_after_replace)
    monkeypatch.setattr(change_service, "read_transition_journal", read_existing)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(complete, tmp_path, "甲")
        assert replaced.wait(timeout=10)
        second = executor.submit(complete, tmp_path, "乙")
        changed, replay = first.result(), second.result()
    assert (changed.outcome, replay.outcome) == ("changed", "already_completed")
    assert changed.receipt == replay.receipt
    assert receipts(tmp_path) == [(PROJECT, "completed", "甲")]
