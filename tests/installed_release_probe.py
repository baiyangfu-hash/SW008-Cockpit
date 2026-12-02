"""Exercise the installed release CLI against a disposable synthetic control checkout."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import traceback
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

FIXTURE = runpy.run_path(str(Path(__file__).with_name("release_recovery_fixture.py")))
STOPPED = 86


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hashes(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): digest(p)
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def invoke(root: Path, mode: str, args: list[str]) -> None:
    """Only the process inventory, network transport and designated crash point are injected."""
    root = root.resolve(strict=True)
    runpy.run_path(str(root / "main.py"))["select"]()
    from importlib.metadata import distribution

    from auto_pm.cli.__main__ import cli

    from auto_pm.application.core import release_deploy as deploy
    from auto_pm.application.core import release_deploy_check as check
    from auto_pm.application.core import release_ops as ops
    from auto_pm.application.core import release_ship as ship

    expected = Path(distribution("auto-pm").locate_file("auto_pm")).resolve()
    assert Path(deploy.__file__).resolve().is_relative_to(expected)
    gate = root / ".auto-pm" / "synthetic-gate.json"
    sha = read(gate)["commit"]

    def gh_run(argv, **kwargs):
        assert argv[0] == "gh" and root.samefile(kwargs["cwd"]), (root, kwargs["cwd"], argv)
        if argv[1:3] == ["run", "list"]:
            output = json.dumps(
                [
                    dict(
                        databaseId=41,
                        headSha=sha,
                        attempt=1,
                        status="completed",
                        conclusion="success",
                        url="https://example.invalid/runs/41",
                        createdAt="2099-01-01T00:00:00Z",
                    )
                ]
            )
        elif argv[1:3] == ["run", "download"]:
            if mode == "timeout":
                raise subprocess.TimeoutExpired(argv, 120)
            if mode == "missing":
                return subprocess.CompletedProcess(argv, 1, "", "no artifacts found")
            dest = Path(argv[argv.index("-D") + 1]).resolve(strict=True)
            assert dest.is_dir() and dest.is_relative_to(root), (root, dest)
            shutil.copyfile(gate, dest / "gate_summary.json")
            output = ""
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(argv, 0, output, "")

    def interrupt(*ignored_args, **ignored_kwargs):
        os._exit(STOPPED)

    def after_previous(path, data):
        atomic_bytes(path, data)
        if path.samefile(ops.container_of(root) / "previous_release.json"):
            interrupt()

    with ExitStack() as stack:
        # The fixture inventory is scoped to its fresh CLI process on a shared test host.
        stack.enter_context(
            patch.object(
                check,
                "_list_processes",
                return_value=([(os.getpid(), os.getppid(), sys.executable)], ""),
            )
        )
        real_gh = ship.GhCli
        stack.enter_context(
            patch.object(ship, "GhCli", side_effect=lambda base: real_gh(base, run=gh_run))
        )
        if mode == "prepared":
            stack.enter_context(patch.object(ops, "build", side_effect=interrupt))
        if mode == "installed":
            stack.enter_context(patch.object(ops, "switch", side_effect=interrupt))
        if mode == "partial":
            atomic_bytes = ops._atomic_bytes
            stack.enter_context(patch.object(ops, "_atomic_bytes", side_effect=after_previous))
        if mode == "before-receipt":
            stack.enter_context(patch.object(deploy, "write_receipt", side_effect=interrupt))
        cli(args=["--workspace", str(root), "--control-root", str(root), "release", *args])


def run(root: Path, console: Path, args: list, *, mode="", code=0, agent=False) -> str:
    cmd = (
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(Path(__file__).resolve()),
            "--invoke",
            root,
            mode,
        ]
        if mode
        else [console, "--workspace", root, "--control-root", root, "release"]
    )
    env = os.environ.copy()
    if agent:
        env["AI_AGENT"] = "1"
    proc = subprocess.run(
        [*cmd, *map(str, args)],
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=400,
    )
    assert proc.returncode == code, (
        mode,
        args,
        proc.returncode,
        proc.stdout[-3000:],
        proc.stderr[-1500:],
    )
    return proc.stdout


def rows(root: Path, change: str) -> dict:
    data = root / ".auto-pm"
    with closing(
        sqlite3.connect((data / "status_journal.db").as_uri() + "?mode=ro", uri=True)
    ) as conn:
        statuses = conn.execute(
            "SELECT to_status, COUNT(*) FROM status_journal WHERE project_id=? AND change_number=? GROUP BY to_status",
            (FIXTURE["PID"], change),
        ).fetchall()
    with closing(sqlite3.connect((data / "continuity.db").as_uri() + "?mode=ro", uri=True)) as conn:
        counts = {
            k: conn.execute(f"SELECT COUNT(*) FROM {k}").fetchone()[0]
            for k in ("work_items", "run_items", "checkpoints", "events")
        }
        event_rows = conn.execute(
            "SELECT event_id, event_hash, previous_hash, idempotency_key FROM events ORDER BY rowid"
        ).fetchall()
    audit = (
        (Path(os.environ["AUTO_PM_AUDIT_DIR"]) / "audit.log")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    approvals = [
        entry
        for entry in audit
        if "ACTION=change_transition " in entry and f"change_number={change}" in entry
    ]
    assert len(approvals) == sum(count for _, count in statuses), approvals
    from auto_pm.application.core.release_deploy_check import PROJECT_DIR

    cards = root / PROJECT_DIR / "04_监控" / "01_变更管理"
    documents = hashes(cards)
    assert any(change in name for name in documents), documents
    return {
        "journal": dict(statuses),
        "ledger": counts,
        "event_chain_sha256": hashlib.sha256(json.dumps(event_rows).encode()).hexdigest(),
        "transition_audit": approvals,
        "decisions": hashes(data / "decisions"),
        "change_documents": documents,
    }


def execute(console: Path, evidence: dict) -> None:
    from auto_pm.application.core import release_deploy_check as check
    from auto_pm.application.core.github_integration import save_github_enabled

    with tempfile.TemporaryDirectory(prefix="c6-") as scratch:
        f = FIXTURE["create_fixture"](Path(scratch) / "control")
        root = f["root"]
        save_github_enabled(root, True)
        container = root / check.CONTAINER
        os.environ["AUTO_PM_AUDIT_DIR"] = str(root / ".auto-pm" / "synthetic-audit")
        baseline = root / ".auto-pm" / "synthetic-baseline.json"
        FIXTURE["write_json"](
            baseline, {"smoke_projects": [FIXTURE["PID"]], "ledger_projects": [FIXTURE["PID"]]}
        )
        os.environ["AUTO_PM_RELEASE_BASELINE"] = str(baseline)
        evidence["candidate"] = {
            "commit": f["commit"],
            "release": f["release"],
            "old": f["old"],
            "older": f["older"],
        }
        prior = {
            slot: digest(container / slot)
            for slot in ("active_release.json", "previous_release.json")
        }
        reports = root / ".auto-pm" / "reports"
        folder = reports / ("release-deploy-" + f["release"])
        receipt = folder / "receipt.json"
        deploy_args = [
            "deploy",
            f["commit"],
            "--no-check-only",
            "--gate-verdict",
            f["gate"],
            "--audit-signoff",
            f["audit"],
            "--drill-script",
            f["drill"],
            "--approver",
            FIXTURE["APPROVER"],
            "--confirm-ref",
            FIXTURE["CONFIRMATION"],
        ]
        ship = ["ship", f["commit"], "--check-only", "--json"]
        bounds = evidence["observations"] = {}

        def observe(stage: str, active: str, previous: str) -> dict:
            status = json.loads(run(root, console, ["status", "--probe", "--json"]))
            identity = status["runtime_identity"]
            assert identity["status"] == "verified" and identity["source"] == "launcher", identity
            if stage == "before":
                passive = json.loads(run(root, console, ["status", "--json"]))
                assert (
                    passive["configured_active"] == active and not passive["effective_release"]
                ), passive
            assert (
                status["configured_active"] == active and status["configured_previous"] == previous
            ), status
            assert status["effective_release"] == active, status
            assert (
                identity["effective_release_id"] == identity["configured_release_id"] == active
            ), identity
            actual = root / identity["runtime_load_path"]
            assert actual.samefile(container / "releases" / active / "auto_pm" / "__init__.py")
            phases = {
                "prepared": "prepared",
                "after_install": "installed",
                "between_pointers": "partial_switch",
                "before_receipt": "switched",
                "completed_replay": "completed",
                "damaged_and_unauthorized_rollback_refused": "completed",
            }
            candidates, history = status["candidates"], status["historical_receipts"]
            if stage in phases:
                assert len(candidates) == 1 and not history, status
                candidate = candidates[0]
                assert (
                    candidate["phase"] == phases[stage] and candidate["release_id"] == f["release"]
                ), candidate
                assert candidate["rollback_target"] == f["old"] and candidate["verified"], candidate
                if phases[stage] != "completed":
                    assert (
                        candidate["can_resume"]
                        and f["commit"] in candidate["next_step"]
                        and "--check-only" in candidate["next_step"]
                    ), candidate
                    assert not candidate["receipt"], candidate
                else:
                    assert candidate["receipt"] and candidate["next_step"], candidate
            elif stage == "rolled_back":
                assert (
                    not candidates
                    and len(history) == 1
                    and history[0]["phase"] == "historical_receipt"
                ), status
                assert (
                    history[0]["rollback_target"] == f["old"]
                    and not history[0]["can_resume"]
                    and history[0]["next_step"]
                ), history
            else:
                assert not candidates and not history, status
            bounds[stage] = {
                "active": active,
                "previous": previous,
                "effective": active,
                "loaded_sha256": digest(actual),
                "candidates": candidates,
                "historical_receipts": history,
                "runtime_identity": identity,
            }
            return status

        observe("before", f["old"], f["older"])
        gate = {}
        for mode in ("timeout", "missing", "success"):
            value = json.loads(
                run(root, console, ship, mode=mode, code=0 if mode == "success" else 2)
            )
            assert value["can_switch"] == (mode == "success") and not value["deployed"], value
            info = value["gate"]
            assert (
                info["state"] == {"timeout": "error", "missing": "missing", "success": "pass"}[mode]
            ), info
            if mode != "success":
                assert (
                    info["next_step"]
                    and f["commit"] in info["next_step"]
                    and not info["verdict_path"]
                ), info
            gate[mode] = info
        evidence["gate"] = gate
        assert not folder.exists()
        run(root, console, ["deploy", f["commit"], "--no-check-only"], code=1)
        assert not folder.exists()
        run(root, console, deploy_args, mode="prepared", code=STOPPED)
        observe("prepared", f["old"], f["older"])
        assert not (container / "releases" / f["release"]).exists()
        prepared_state = read(folder / "state.json")
        run(root, console, deploy_args, mode="installed", code=STOPPED)
        observe("after_install", f["old"], f["older"])
        assert prior == {s: digest(container / s) for s in prior} and not receipt.exists()
        installed_manifest = digest(container / "deployment_manifest.json")
        state = read(folder / "state.json")
        assert (
            state["confirmation"] == FIXTURE["CONFIRMATION"]
            and state["change_id"] == prepared_state["change_id"]
        )
        # The retry is neither a new release nor an opportunity to supply a different approval.
        different = deploy_args[:-1] + ["user-confirmation:synthetic-unrelated-approval"]
        run(root, console, different, mode="normal", code=2)
        assert state == read(folder / "state.json")
        run(root, console, deploy_args, mode="partial", code=STOPPED)
        observe("between_pointers", f["old"], f["old"])
        backup = Path(read(folder / "state.json")["backup"]).resolve(strict=True)
        assert backup.parent.samefile(folder)
        original_backup = hashes(backup)
        assert prior == {s: original_backup[s] for s in prior}
        assert not receipt.exists()
        run(root, console, deploy_args, mode="before-receipt", code=STOPPED)
        observe("before_receipt", f["release"], f["old"])
        assert not receipt.exists() and hashes(backup) == original_backup
        settled = rows(root, state["change_id"])
        assert settled["journal"].get("completed") == 1 and all(
            count == 1 for count in settled["journal"].values()
        ), settled
        assert all(settled["ledger"][k] == 1 for k in ("work_items", "run_items", "checkpoints")), (
            settled
        )
        run(root, console, deploy_args, mode="normal")
        receipt_raw = receipt.read_bytes()
        record = read(receipt)
        assert record["change"] == state["change_id"] + " completed" and backup.samefile(
            record["pointer_backup"]
        ), record
        true_ship = [
            "ship",
            f["commit"],
            "--no-check-only",
            "--approver",
            FIXTURE["APPROVER"],
            "--confirm-ref",
            FIXTURE["CONFIRMATION"],
            "--json",
        ]
        shipped = json.loads(run(root, console, true_ship, mode="normal"))
        assert shipped["result"]["ok"] and receipt.samefile(shipped["result"]["receipt"]), shipped
        assert receipt.read_bytes() == receipt_raw and rows(root, state["change_id"]) == settled
        backups = list(folder.glob("pointer_backup_*"))
        assert (
            len(backups) == 1 and backups[0].samefile(backup) and hashes(backup) == original_backup
        )
        assert digest(container / "deployment_manifest.json") == installed_manifest
        observe("completed_replay", f["release"], f["old"])
        FIXTURE["write_json"](receipt, {**record, "post_checks_sha256": "a" * 64})
        refused = json.loads(run(root, console, true_ship, mode="normal", code=2))
        assert not refused["result"]["ok"] and not refused["deployed"], refused
        assert read(receipt)["post_checks_sha256"] == "a" * 64
        receipt.write_bytes(receipt_raw)
        sums = backup / "SHA256SUMS"
        intact = sums.read_bytes()
        sums.write_bytes(intact + b"corrupted\n")
        run(
            root,
            console,
            ["rollback", backup, "--approval-evidence-ref", FIXTURE["CONFIRMATION"]],
            code=1,
            agent=True,
        )
        sums.write_bytes(intact)
        run(root, console, ["rollback", backup], code=1, agent=True)
        observe("damaged_and_unauthorized_rollback_refused", f["release"], f["old"])
        result = json.loads(
            run(
                root,
                console,
                ["rollback", backup, "--approval-evidence-ref", FIXTURE["CONFIRMATION"], "--json"],
                mode="normal",
                agent=True,
            )
        )
        assert result["active"] == f["old"]
        observe("rolled_back", f["old"], f["older"])
        assert {s: digest(container / s) for s in prior} == prior
        assert (
            rows(root, state["change_id"]) == settled
            and digest(container / "deployment_manifest.json") == installed_manifest
        )
        assert hashes(backup) == original_backup and receipt.read_bytes() == receipt_raw
        evidence.update(
            backup=original_backup,
            manifest_sha256=installed_manifest,
            audit=settled,
            receipt_sha256=digest(receipt),
            receipt=record,
        )


def main() -> None:
    if sys.argv[1] == "--invoke":
        invoke(Path(sys.argv[2]), sys.argv[3], sys.argv[4:])
        return
    directory = Path(sys.argv[1]).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    evidence = {
        "scope": [
            "Installed CLI and services; local synthetic Git commits, package initializers, builder, tier classifier, hook and launcher",
            "GitHub transport, isolated process inventory and private drill are synthetic. No public payload was promoted.",
        ]
    }
    try:
        execute(Path(sys.argv[2]).resolve(), evidence)
        evidence["passed"] = True
    except Exception:
        evidence["error"] = traceback.format_exc()
        raise
    finally:
        FIXTURE["write_json"](directory / "release-recovery.json", evidence)


if __name__ == "__main__":
    main()
