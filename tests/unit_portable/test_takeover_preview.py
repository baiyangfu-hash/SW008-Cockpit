"""Synthetic review only. Never create an approver or grant a disposition."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from click.testing import CliRunner

from auto_pm.infrastructure.personal_workspace import TEAM_REGISTRY
from auto_pm.ui.cli.project import project_group

PID = "DJ-2099-701"
DOC = "01_需求与设计/13_软件方案/样例_REQ.md"


def _git(folder: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(folder), *args], text=True).strip()


def test_read_only_review(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q")
    rel = f"0100_PLC自动化/{PID}"
    doc = src / rel / DOC
    doc.parent.mkdir(parents=True)
    doc.write_bytes(b"example")
    secret = src / rel / "01_需求与设计/13_软件方案/credential_REQ.md"
    secret.write_bytes(b"excluded test marker")
    registry = src / TEAM_REGISTRY
    registry.parent.mkdir()
    cid = TEAM_REGISTRY.parent.name.split("_", 1)[0]
    row = {
        "project_id": PID,
        "project_root": rel,
        "development_root": rel,
        "control_project_id": cid,
        "control_pm_session": f"{TEAM_REGISTRY.parent.as_posix()}/PM_SESSION_{cid}.md",
        "runtime_root": "00_Infrastructure/auto_pm",
    }
    registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": [row]}))
    _git(src, "add", ".")
    _git(
        src,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "test-only",
    )
    commit = _git(src, "rev-parse", "HEAD")
    excluded = _git(src, "rev-parse", f"{commit}:{secret.relative_to(src).as_posix()}")
    doc.write_bytes(b"examplE")
    _git(
        src,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qam",
        "same path, changed design",
    )
    changed = _git(src, "rev-parse", "HEAD")
    bare = tmp_path / "copy.git"
    _git(src, "clone", "-q", "--bare", "--no-local", str(src), str(bare))
    target = tmp_path / "target"

    def state() -> dict[str, bytes]:
        return {
            str(p.relative_to(bare)): hashlib.sha256(p.read_bytes()).digest()
            for p in bare.rglob("*")
            if p.is_file()
        }

    before = state()

    def check(
        revision: str,
        destination: Path,
        name: str,
        expected: str,
        pin: str | None = None,
        review: str = "not_provided",
    ) -> str:
        result = CliRunner().invoke(
            project_group,
            [
                "takeover-preview",
                PID,
                "--source-git",
                str(bare),
                "--source-commit",
                revision,
                "--target",
                str(destination),
                "--business-file",
                name,
                *(["--expected-review-sha256", pin] if pin is not None else []),
                "--json",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "excluded test marker" not in result.output and excluded not in result.output
        report = json.loads(result.output)
        assert (
            report["status"] == expected
            and not report["takeover_allowed"]
            and not report["updated"]
        )
        if expected == "blocked":
            assert report["source"]["runtime"]["payload"] == "unverified"
            assert report["review_status"] == review
            assert report["reason"] == (
                "review_scope_mismatch"
                if review == "mismatch"
                else "governance_disposition_unverified"
            )
            assert report["new_identity"] is report["new_ledger"] is None
            assert not report["authority_inherited"]
            assert (
                report["proposal"]["files"][0]["sha256"]
                == hashlib.sha256(b"example" if revision == commit else b"examplE").hexdigest()
            )
        else:
            assert "proposal" not in report
        assert before == state() and not target.exists()

        return str(report.get("review_sha256", ""))

    pin = check(commit, target, DOC, "blocked")
    assert len(pin) == 64
    assert check(commit, target, DOC, "blocked", pin, "matched") == pin
    assert check(changed, target, DOC, "blocked", pin, "mismatch") != pin
    assert check(commit, tmp_path / "other", DOC, "blocked", pin, "mismatch") != pin
    check(commit, target, DOC, "blocked", "", "mismatch")
    check(commit, bare / "target", DOC, "unverified")
    check("0" * 40, target, DOC, "unverified")
    check(commit, target, secret.relative_to(src / rel).as_posix(), "unverified")
    check(commit, target, TEAM_REGISTRY.as_posix(), "unverified")
