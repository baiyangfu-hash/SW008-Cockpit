"""Ship reads one exact hosted run. All GitHub responses and artifacts here are synthetic."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from auto_pm.application.core import release_ship as ship

COMMIT = "a" * 40
RELEASE = "1.0.0-" + COMMIT[:7]


def verdict(**changes):
    return {
        "commit": COMMIT, "commit_end": COMMIT, "verdict": "PASS", "complete": True, "tier": "L3",
        "git_dirty": False, "git_dirty_end": False, "manifest_sha256": "b" * 64,
        "results": {group.name: {"verdict": "PASS"} for group in ship.check.GROUPS},
        "plugin_result": "success", "reasons": [], **changes,
    }


class SyntheticGitHub:
    def __init__(self):
        self.current = {"id": 45, "attempt": 1, "status": "completed", "conclusion": "success",
                        "url": "https://example.invalid/runs/45", "commit": COMMIT}
        self.runs = [self.current]
        self.payload = json.dumps(verdict()).encode()
        self.downloads = []
        self.lookup_error = None
        self.download_error = None

    def gate_runs(self, commit):
        assert commit == COMMIT
        if self.lookup_error:
            raise self.lookup_error
        return [dict(run) for run in self.runs]

    def download_verdict(self, run_id, commit, dest, *, attempt=1):
        assert (run_id, commit, attempt) == (self.current["id"], COMMIT, self.current["attempt"])
        self.downloads.append(dest)
        path = dest / "gate_summary.json"
        path.write_bytes(self.payload)
        if self.download_error:
            raise self.download_error
        return path


def test_timeout_retains_cache_and_retry_publishes_verified_bytes(tmp_path):
    gh = SyntheticGitHub()
    folder = ship.candidate_dir(tmp_path, RELEASE)
    result, old = ship._gate(tmp_path, COMMIT, RELEASE, gh)
    assert result["state"] == "pass" and old.is_file()
    alias, marker = folder / "gate_verdict.json", folder / "gate_verdict.run"
    old_bytes = old.read_bytes()
    before = alias.read_bytes(), marker.read_bytes()
    gh.current["attempt"] = 2
    gh.payload = json.dumps(verdict(reasons=[]), indent=2).encode()
    gh.download_error = subprocess.TimeoutExpired(["gh", "run", "download"], 120)
    stale = folder / ("_download_gate-verdict-" + COMMIT[:12]) / "gate_summary.json"
    stale.parent.mkdir()
    stale.write_bytes(old_bytes)
    result, path = ship._gate(tmp_path, COMMIT, RELEASE, gh)
    assert path is None and result["state"] == "error" and "超时" in result["detail"]
    assert "--check-only" in result["next_step"]
    assert before == (alias.read_bytes(), marker.read_bytes())
    assert not any(area.exists() for area in gh.downloads)
    assert stale.read_bytes() == old_bytes

    gh.download_error = None
    result, current = ship._gate(tmp_path, COMMIT, RELEASE, gh)
    assert result["state"] == "pass" and result["run_attempt"] == 2
    assert current != old and current.read_bytes() == alias.read_bytes() == gh.payload
    assert old.read_bytes() == old_bytes
    assert len(set(gh.downloads)) == 3
    assert ship._gate(tmp_path, COMMIT, RELEASE, gh)[1] == current
    assert len(gh.downloads) == 3

    gh.lookup_error = OSError("synthetic offline")
    assert ship._gate(tmp_path, COMMIT, RELEASE, gh)[1] is None
    gh.lookup_error = None
    gh.runs = []
    assert ship._gate(tmp_path, COMMIT, RELEASE, gh)[0]["state"] == "missing"


@pytest.mark.parametrize("run_patch", [
    {"status": "in_progress"}, {"conclusion": "cancelled"}, {"commit": "d" * 40},
    {"attempt": 0}, {"conclusion": None},
])
def test_current_run_required_even_with_a_pass(tmp_path, run_patch):
    gh = SyntheticGitHub()
    _, original = ship._gate(tmp_path, COMMIT, RELEASE, gh)
    gh.current.update(run_patch)
    result, path = ship._gate(tmp_path, COMMIT, RELEASE, gh)
    assert path is None and result["state"] != "pass"
    assert len(gh.downloads) == 1 and original.read_bytes() == gh.payload


def test_invalid_verdict_and_legacy_numeric_marker_never_authorize(tmp_path):
    gh = SyntheticGitHub()
    folder = ship.candidate_dir(tmp_path, RELEASE)
    folder.mkdir(parents=True)
    raw = json.dumps(verdict()).encode()
    (folder / "gate_verdict.json").write_bytes(raw)
    (folder / "gate_verdict.run").write_text(str(gh.current["id"]), encoding="utf-8")
    gh.payload = json.dumps(verdict(results={})).encode()
    result, path = ship._gate(tmp_path, COMMIT, RELEASE, gh)
    assert path is None and result["state"] == "fail"
    assert (folder / "gate_verdict.json").read_bytes() == raw
    assert (folder / "gate_verdict.run").read_text(encoding="utf-8") == "45"
    gh.payload = json.dumps(verdict(commit_end="d" * 40)).encode()
    assert ship._gate(tmp_path, COMMIT, RELEASE, gh)[1] is None
    gh.payload = raw
    assert ship._gate(tmp_path, COMMIT, RELEASE, gh)[0]["verdict_sha256"] == hashlib.sha256(raw).hexdigest()


def test_interruption_before_alias_publish_repairs_from_same_run(tmp_path, monkeypatch):
    gh = SyntheticGitHub()
    folder = ship.candidate_dir(tmp_path, RELEASE)
    alias = folder / "gate_verdict.json"
    folder.mkdir(parents=True)
    alias.write_bytes(b"previous bytes")
    replace = os.replace

    def interrupt(source, dest):
        if dest == alias:
            raise OSError("synthetic interruption")
        return replace(source, dest)

    with monkeypatch.context() as patch:
        patch.setattr(ship.os, "replace", interrupt)
        assert ship._gate(tmp_path, COMMIT, RELEASE, gh)[1] is None
    assert alias.read_bytes() == b"previous bytes"
    result, path = ship._gate(tmp_path, COMMIT, RELEASE, gh)
    assert result["state"] == "pass" and path.read_bytes() == alias.read_bytes() == gh.payload
    assert len(gh.downloads) == 1


def test_run_changes_during_download(tmp_path):
    class Rerun(SyntheticGitHub):
        def download_verdict(self, *args, **kwargs):
            path = super().download_verdict(*args, **kwargs)
            self.current["attempt"] += 1
            return path

    result, path = ship._gate(tmp_path, COMMIT, RELEASE, Rerun())
    assert path is None and result["state"] == "error"
    assert not (ship.candidate_dir(tmp_path, RELEASE) / "gate_verdict.json").exists()


def test_gh_rerun_filters_old_same_name_artifacts(tmp_path):
    downloads = []

    def fake_run(argv, **kwargs):
        if "api" in argv and "attempts/2" in argv[-1]:
            data = {"id": 45, "head_sha": COMMIT, "run_attempt": 2, "run_started_at": "2026-11-25T12:00:00Z"}
        elif "api" in argv:
            data = [{"artifacts": [
                {"name": "gate-verdict-" + COMMIT[:12], "expired": False, "created_at": "2026-11-25T11:59:59Z"},
                {"name": "gate-verdict", "expired": False, "created_at": "2026-11-25T12:05:00Z"},
            ]}]
        else:
            downloads.append(argv[argv.index("-n") + 1])
            (Path(argv[-1]) / "gate_summary.json").write_text(json.dumps(verdict()), encoding="utf-8")
            data = {}
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

    gh = ship.GhCli(tmp_path, run=fake_run)
    downloaded = gh.download_verdict(45, COMMIT, tmp_path / "private", attempt=2)
    assert downloaded is not None and downloads == ["gate-verdict"]


def test_an_adapter_cannot_supply_a_previous_download(tmp_path):
    class Stale(SyntheticGitHub):
        def download_verdict(self, run_id, commit, dest):
            return tmp_path / "previous" / "gate_summary.json"

    stale = tmp_path / "previous"
    stale.mkdir()
    (stale / "gate_summary.json").write_text(json.dumps(verdict()), encoding="utf-8")
    result, path = ship._gate(tmp_path, COMMIT, RELEASE, Stale())
    assert path is None and result["state"] == "error"


def test_gh_does_not_use_legacy_name_when_current_artifact_is_incomplete(tmp_path):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    gh = ship.GhCli(tmp_path, run=fake_run)
    with pytest.raises(ValueError, match="gate_summary.json"):
        gh.download_verdict(45, COMMIT, tmp_path / "download")
    assert len(calls) == 1
