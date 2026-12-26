"""Exercise the command lifetime boundary without starting a child process."""

import subprocess
from collections.abc import Iterator
from subprocess import TimeoutExpired
from threading import Event
from unittest.mock import Mock, call, patch

import pytest

from auto_pm.application.core import bounded_command as bounded


@pytest.fixture
def launch() -> Iterator[Mock]:
    with patch.object(subprocess, "Popen") as popen:
        yield popen


def test_preset_stop_prevents_launch(launch: Mock) -> None:
    stop = Event()
    stop.set()
    outcome = bounded.run_until_done_or_stopped(["synthetic"], {}, 60, stop)
    launch.assert_not_called()
    assert outcome == bounded.CommandOutcome(125, "stop")


@pytest.mark.parametrize("code", [0, 17, 124, 125])
def test_child_exit_preserves_own_status(launch: Mock, code: int) -> None:
    child = launch.return_value
    child.poll.return_value = child.returncode = code
    outcome = bounded.run_until_done_or_stopped(["synthetic", "arg"], {"A": "B"}, 60, Event())
    launch.assert_called_once_with(["synthetic", "arg"], env={"A": "B"})
    assert outcome == bounded.CommandOutcome(code)
    assert child.method_calls == [call.poll()]


def test_stop_during_wait_terminates_and_reaps(launch: Mock) -> None:
    stop = Event()
    child = launch.return_value
    child.poll.side_effect = [None, None]
    with patch.object(stop, "wait", side_effect=lambda timeout: stop.set()):
        outcome = bounded.run_until_done_or_stopped(["synthetic"], {}, 60, stop)
    assert outcome == bounded.CommandOutcome(125, "stop")
    assert child.method_calls == [call.poll(), call.poll(), call.terminate(), call.wait(timeout=10)]


def test_timeout_kills_and_reaps_after_grace_period(launch: Mock) -> None:
    child = launch.return_value
    child.poll.side_effect = [None]
    child.wait.side_effect = [TimeoutExpired("synthetic", 10), -9]
    with patch.object(bounded, "time") as clock:
        clock.monotonic.side_effect = [0, 61]
        outcome = bounded.run_until_done_or_stopped(["synthetic"], {}, 60, Event())
    assert outcome == bounded.CommandOutcome(124, "timeout")
    assert child.method_calls == [
        call.poll(),
        call.terminate(),
        call.wait(timeout=10),
        call.kill(),
        call.wait(),
    ]


def test_start_error_propagates_to_caller(launch: Mock) -> None:
    launch.side_effect = OSError("synthetic start failure")
    with pytest.raises(OSError, match="synthetic start failure"):
        bounded.run_until_done_or_stopped(["synthetic"], {}, 60, Event())
    launch.assert_called_once_with(["synthetic"], env={})
