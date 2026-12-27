"""Deterministic lease polling with in-memory storage and no command or heartbeat writes."""

import threading
from datetime import UTC, datetime
from unittest.mock import Mock, call, patch

import pytest

from auto_pm.application.core import lease_keepalive
from auto_pm.application.core.continuity_execution_service import (
    ContinuityExecutionService,
)
from auto_pm.application.core.lease_keepalive import LeaseKeepAlive, LeaseKeepAliveError
from auto_pm.contracts.continuity import LeaseItem
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _lease(expiry: str) -> LeaseItem:
    return LeaseItem(
        run_id="example",
        owner_id="fixture",
        lease_token="",
        version=3,
        updated_at=NOW.isoformat(),
        expires_at=expiry,
    )


def _keeper(store: Mock, stop: Mock) -> LeaseKeepAlive:
    service = ContinuityExecutionService(".", store=store, now=lambda: NOW)
    return LeaseKeepAlive(service, run_id="example", owner_id="fixture", token="", on_give_up=stop)


@pytest.mark.parametrize(
    "reread",
    [
        _lease("invalid"),
        _lease("2026-01-01T00:10:00"),
        _lease("2026-01-01T00:00:59Z"),
        _lease("2025-12-31T23:59:59Z"),
        ContinuityStoreError("unreadable"),
    ],
    ids=["malformed", "naive", "near-expiry", "expired", "unreadable"],
)
def test_failed_renewal_without_safe_margin_notifies_once(
    reread: LeaseItem | ContinuityStoreError,
) -> None:
    store, stop = Mock(spec=ContinuityStore), Mock()
    store.get_lease.side_effect = [_lease("2026-01-01T00:05:00Z"), reread]
    store.renew_lease.side_effect = ContinuityStoreError("renewal refused")
    keeper = _keeper(store, stop)
    with (
        patch.object(keeper._stop, "wait", side_effect=[False]) as wait,
        patch.object(lease_keepalive, "touch_session_heartbeat") as heartbeat,
    ):
        keeper._renew_until_stopped()
    wait.assert_called_once_with(300)
    store.renew_lease.assert_called_once()
    assert store.get_lease.call_count == 2
    stop.assert_called_once_with()
    heartbeat.assert_not_called()
    assert keeper.error == "renewal refused" and keeper.renewals == 0


@pytest.mark.parametrize("expiry", ["2026-01-01T00:01:00Z", "2026-01-01T08:05:00+08:00"])
def test_reliable_margin_retries_then_resumes_normal_interval(expiry: str) -> None:
    store, stop = Mock(spec=ContinuityStore), Mock()
    store.get_lease.return_value = _lease(expiry)
    store.renew_lease.side_effect = [ContinuityStoreError("busy"), _lease("2026-01-01T00:15:00Z")]
    keeper = _keeper(store, stop)
    with (
        patch.object(keeper._stop, "wait", side_effect=[False, False, True]) as wait,
        patch.object(lease_keepalive, "touch_session_heartbeat") as heartbeat,
    ):
        keeper._renew_until_stopped()
    assert wait.call_args_list == [call(300), call(10), call(300)]
    assert store.renew_lease.call_count == 2
    heartbeat.assert_called_once()
    stop.assert_not_called()
    assert not keeper.error and keeper.renewals == 1


def test_long_lease_not_shortened_and_clean_exit_does_not_signal() -> None:
    store, stop = Mock(spec=ContinuityStore), Mock()
    store.get_lease.return_value = _lease("2026-01-01T00:30:00Z")
    with patch.object(threading, "Thread") as worker:
        with _keeper(store, stop) as keeper:
            assert not keeper.error and keeper.renewals == 0
        worker.return_value.start.assert_called_once_with()
        worker.return_value.join.assert_called_once_with(timeout=30)
        assert keeper._stop.is_set()
    store.renew_lease.assert_not_called()
    stop.assert_not_called()


def test_initial_refusal_at_hold_cap_still_blocks_entry() -> None:
    store, stop = Mock(spec=ContinuityStore), Mock()
    store.get_lease.return_value = _lease("2026-01-01T00:01:00Z")
    store.renew_lease.side_effect = ContinuityStoreError("hold cap")
    with patch.object(threading, "Thread") as worker:
        with pytest.raises(LeaseKeepAliveError, match="hold cap"), _keeper(store, stop):
            pytest.fail("strict first renewal refused")
        worker.assert_not_called()
    store.renew_lease.assert_called_once()
    stop.assert_not_called()
