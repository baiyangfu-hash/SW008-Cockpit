"""Exercise a real parked Mission across two side-by-side portable installations.

Only synthetic workspaces, reviewer credentials and project files are created. A
separate installed interpreter is launched for each old/new/reopened observation.
The report describes manual side-by-side replacement, not an automatic updater.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

HERE = Path(__file__).resolve()
OLD_DRAFT = "Keep the other project's unfinished drawing note"
HALT = 83


def invoke(argv, *, stdin=None, cwd=None, env=None, expected=0, timeout=180):
    proc = subprocess.run(
        list(map(str, argv)), cwd=cwd, env=env, input=stdin, capture_output=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    if proc.returncode != expected:
        raise RuntimeError(f"{Path(argv[0]).name} exited {proc.returncode}: {proc.stdout[-4000:]}\n{proc.stderr[-6000:]}")
    return proc.stdout


def hash_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def instrument(python: str, stage: str, payload: dict):
    runtime = Path(python).parent
    env = dict(os.environ)
    if "profile" in payload:
        for key in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "LOCALAPPDATA", "APPDATA", "HOME", "USERPROFILE"):
            env[key] = payload["profile"]
    paths = [runtime.parent / "git" / "cmd", runtime]
    env["PATH"] = os.pathsep.join([*(str(p) for p in paths if p.exists()), env["PATH"]])
    result = invoke([python, "-I", "-B", "-X", "utf8", HERE, "--stage", stage],
                    stdin=json.dumps(payload), cwd=payload["base"], env=env, timeout=480)
    return json.loads(result)


def cli(root: Path, *args):
    return json.loads(invoke([sys.executable, "-I", "-B", "-X", "utf8", "-m", "auto_pm",
                              "-w", root, *args], cwd=root))


def installed():
    import auto_pm
    from importlib.metadata import version
    package = Path(auto_pm.__file__).resolve()
    assert package.is_relative_to(Path(sys.prefix).resolve()), package
    assert auto_pm.__version__ == version("auto-pm")
    return auto_pm.__version__


def read_state(data):
    """Read both workspaces using installed CLI commands and content-address real checkpoints."""
    from auto_pm.infrastructure.continuity_store import ContinuityStore
    from auto_pm.infrastructure.continuity_backup import ContinuityBackupService

    root, other = Path(data["root"]), Path(data["other"])
    project = data["project"]
    a, b = ContinuityStore(root), ContinuityStore(other)
    assert a.db_path != b.db_path and a.db_path.is_file() and b.db_path.is_file()
    mission = cli(root, "continuity", "mission", "show", "--mission-id", data["mission"])
    assert (mission["mission_id"], mission["root_work_id"]) == (data["mission"], data["work"])
    run, = a.list_runs(data["work"], include_terminal=True)
    assert run.run_id == data["run"]
    assert not b.list_missions(project, include_terminal=True)
    a_drafts = cli(root, "pm", "drafts", "--project-id", project)["drafts"]
    b_drafts = cli(other, "pm", "drafts", "--project-id", project)["drafts"]
    assert {d["draft"]["request_id"] for d in a_drafts} == {data["request"]}
    other_draft, = b_drafts
    assert other_draft["draft"]["request_id"] == data["other_request"] != data["request"]
    assert other_draft["draft"]["objective"] == OLD_DRAFT and other_draft["draft"]["state"] == "PRE_AUTH"
    history = cli(root, "pm", "orient", project, "--work-id", data["work"], "--run-id", run.run_id, "--json")
    assert history["work"]["work_id"] == data["work"] and history["run"]["run_id"] == run.run_id
    checkpoints = {}
    for key in ("verify_checkpoint", "park_checkpoint", "candidate_checkpoint"):
        if key in data:
            row = a.get_checkpoint(data[key])
            assert row.run_id == run.run_id
            payload = json.dumps(row.model_dump(mode="json"), sort_keys=True).encode()
            checkpoints[row.checkpoint_id] = hashlib.sha256(payload).hexdigest()
    file = Path(run.worktree_path) / (project + "_Rehearsal") / "display.md"
    assert file.read_text(encoding="utf-8") == "RESULT = 43\n"
    assert (other / file.parent.name / file.name).read_text(encoding="utf-8") == "RESULT = 42\n"
    chain = ContinuityBackupService(root).verify_live()
    assert chain.ok, chain.findings
    return {"mission_id": mission["mission_id"], "work_id": run.work_id, "run_id": run.run_id,
            "mission_state": mission["state"], "run_state": run.state.value,
            "latest_checkpoint": a.latest_checkpoint(run.run_id).checkpoint_id,
            "project_b_draft": data["other_request"], "checkpoint_hashes": checkpoints,
            "candidate_file_sha256": hash_file(file), "ledger_events": chain.events,
            "ledger_head": chain.head_event_hash}


def resume_candidate(data):
    from auto_pm.application.core.lease_handover_service import LeaseHandoverService
    from auto_pm.application.core.mission_switch_service import MissionSwitchService
    from auto_pm.application.core.pm_facade_service import PmFacadeService
    from auto_pm.infrastructure.continuity_store import ContinuityStore
    from auto_pm.infrastructure.personal_workspace import runtime_data_root
    from installed_workflow_approval_probe import resumed_studio

    root, pin = Path(data["root"]), data["pin"]
    before = read_state(data)
    assert before["mission_state"] == "PARKED" and before["latest_checkpoint"] == data["park_checkpoint"]
    with resumed_studio(root, pin, Path(data["base"])):
        result = MissionSwitchService(root).unpark(
            mission_id=data["mission"], as_owner=data["owner"], approval_pin=pin, approval_evidence_ref="",
        )
        assert result.park.run_id == data["run"] and result.park.checkpoint_id == data["park_checkpoint"]
        progress = cli(root, "pm", "resume", data["project"], "--json")
        assert progress["run"]["run_id"] == data["run"] and progress["next_legal_action"] == "VERIFY_RUN"
        lease = LeaseHandoverService(root).token_for(data["run"], data["owner"])
        check, reason = PmFacadeService(root).verify_for_acceptance_with_reason(data["mission"], lease_token=lease)
        assert check.verified and check.run_id == data["run"] and "1/1" in reason, reason
    after = read_state(dict(data, candidate_checkpoint=check.checkpoint_id))
    assert after["mission_state"] == "ACCEPTANCE_PENDING" and after["latest_checkpoint"] == check.checkpoint_id
    assert before["ledger_head"] != after["ledger_head"] and before["ledger_events"] < after["ledger_events"]
    assert before["checkpoint_hashes"].items() <= after["checkpoint_hashes"].items()
    report, = (runtime_data_root(root) / "reports" / "acceptance").glob(f"{data['run']}-*.json")
    native = json.loads(report.read_text(encoding="utf-8"))
    assert native["run_id"] == data["run"] and native["all_passed"]
    assert len(native["checks"]) == 1 and native["checks"][0]["exit_code"] == 0
    assert ContinuityStore(root).get_checkpoint(check.checkpoint_id).evidence
    return {"before": before, "after": after, "acceptance_exit_code": native["checks"][0]["exit_code"],
            "acceptance_report_sha256": hash_file(report)}


def seed(data):
    from installed_workflow_approval_probe import run
    from auto_pm.infrastructure.personal_workspace import register_personal_workspace
    from auto_pm.infrastructure.continuity_backup import ContinuityBackupService

    base = Path(data["base"])
    result = {}
    def cross(root, pin, ids):
        other = base / "second-project"
        invoke(["git", "clone", "--quiet", "--no-local", root, other])
        register_personal_workspace(other)
        output = invoke([sys.executable, "-I", "-X", "utf8", HERE.with_name("installed_workflow_qt_probe.py"),
                         other, ids["project"], OLD_DRAFT, "Review this note later"], cwd=other)
        assert "GUI_DRAFT_SAVED" in output
        draft, = cli(other, "pm", "drafts", "--project-id", ids["project"])["drafts"]
        ids["other_request"] = draft["draft"]["request_id"]
        backups = {}
        for name, project in (("a", root), ("b", other)):
            backup, report = ContinuityBackupService(project).backup()
            assert report.ok and backup.is_file()
            backups[name] = {"sha256": report.sha256, "events": report.events}
        result.update(ids=ids, root=str(root), other=str(other), pin=pin, backups=backups,
                      profile=os.environ["LOCALAPPDATA"])
    run(base, "personal-resume", on_parked=cross)
    assert result
    return result


def exercise(old_bundle, old_python, data):
    # The old GUI and its interpreter exit before this neutral parent can move the installation.
    seeded = instrument(old_python, "seed", data)
    ids = seeded.pop("ids")
    backups = seeded.pop("backups")
    payload = dict(data, **ids, **seeded)
    start = instrument(old_python, "read", payload)
    assert start["latest_checkpoint"] == ids["park_checkpoint"] and start["mission_state"] == "PARKED"
    # A separate extractor really exits after writing one incomplete file into a new directory.
    partial_input = {"base": data["base"], "new_zip": data["new_zip"]}
    invoke([sys.executable, "-I", HERE, "--stage", "interrupt-extraction"], stdin=json.dumps(partial_input),
           cwd=data["base"], expected=HALT)
    partial = Path(data["base"]) / "interrupted-install" / "runtime" / "python312.dll"
    assert partial.stat().st_size == 8192
    previous = instrument(old_python, "read", payload)
    assert previous == start
    inactive = old_bundle.with_name(old_bundle.name + ".temporarily-unavailable")
    assert not inactive.exists()
    old_bundle.rename(inactive)
    try:
        assert not Path(old_python).exists() and not old_bundle.exists()
        candidate = instrument(data["new_python"], "resume", payload)
        assert not Path(old_python).exists() and not old_bundle.exists()
    finally:
        inactive.rename(old_bundle)
    assert candidate["before"] == start
    payload["candidate_checkpoint"] = candidate["after"]["latest_checkpoint"]
    rollback = instrument(old_python, "read", payload)
    retry = instrument(data["new_python"], "read", payload)
    assert rollback == candidate["after"] == retry
    return {"identities": {k: v for k, v in ids.items() if k != "owner"},
            "installed_versions": {"previous": data["old_version"], "candidate": data["new_version"]},
            "checks": {"old_saved_and_parked": start, "old_backup_verified": backups,
                       "interrupted_unpack_old_reopened": previous, "candidate_resumed": candidate,
                       "old_install_unavailable_during_resume": True,
                       "old_reopened_after_new_write": rollback, "candidate_reopened_after_rollback": retry}}


def worker(stage):
    data = json.load(sys.stdin)
    if stage == "interrupt-extraction":
        path = Path(data["base"]) / "interrupted-install" / "runtime" / "python312.dll"
        path.parent.mkdir(parents=True)
        with ZipFile(data["new_zip"]) as archive, archive.open("SW008-Cockpit-Trial/runtime/python312.dll") as src:
            assert archive.getinfo("SW008-Cockpit-Trial/runtime/python312.dll").file_size > 8192
            with path.open("xb") as dst:
                dst.write(src.read(8192))
                dst.flush()
                os.fsync(dst.fileno())
        os._exit(HALT)
    version = installed()
    # Isolated mode excludes the scripts directory. Import the product first, then allow test helpers.
    sys.path.append(str(HERE.parent))
    if stage == "seed":
        assert version == data["old_version"]
        return seed(data)
    if stage == "resume":
        assert version == data["new_version"]
        return resume_candidate(data)
    if stage == "read":
        return read_state(data)
    raise ValueError(stage)


def trial(args):
    base = args.scratch.resolve()
    base.mkdir(exist_ok=True, parents=True)
    if any(base.iterdir()) or any((p / ".git").exists() for p in (base, *base.parents)):
        raise ValueError("The upgrade trial requires a fresh scratch directory outside Git worktrees")
    for key in list(os.environ):
        if key.startswith(("AUTO_PM_", "CODEX_", "GEMINI_")) or key in {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT"}:
            del os.environ[key]
    os.environ.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software", QML_DISABLE_DISK_CACHE="1",
                      GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    builds = []
    for bundle, zip_path in ((args.old_bundle, args.old_zip), (args.new_bundle, args.new_zip)):
        bundle = bundle.resolve(strict=True)
        python = bundle / "runtime" / "python.exe"
        assert python.is_file()
        with ZipFile(zip_path) as archive:
            prefix = "SW008-Cockpit-Trial/"
            raw = archive.read(prefix + "build.json")
            assert raw == (bundle / "build.json").read_bytes()
            manifest = json.loads(raw.decode("utf-8-sig"))
            wheel = bundle / "wheel" / manifest["wheel"]
            assert hash_file(wheel) == manifest["wheel_sha256"]
            assert archive.read(prefix + "wheel/" + wheel.name) == wheel.read_bytes()
        version = manifest["python_product_pyside_versions"].split()[1]
        builds.append((manifest["packaging_commit"], version, str(python), hash_file(zip_path)))
    old, new = builds
    assert old[0] != new[0] and old[1] != new[1] and old[2] != new[2] and old[3] != new[3], builds
    data = {"base": str(base), "new_zip": str(args.new_zip.resolve()), "old_version": old[1],
            "new_version": new[1], "new_python": new[2]}
    evidence = exercise(args.old_bundle.resolve(), old[2], data)
    sys.path.append(str(HERE.parent))
    from windows_previous_examples import exercise_previous_example
    evidence["checks"]["previous_example"] = exercise_previous_example(
        args.old_bundle.resolve(), args.new_bundle.resolve(), base / "previous-example",
    )
    return {"schema": "windows-cross-version.v1", "passed": True, "product_commit": new[0],
            "previous_commit": old[0], "previous_zip_sha256": old[3], "candidate_zip_sha256": new[3], **evidence}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--stage":
        print(json.dumps(worker(sys.argv[2]), ensure_ascii=True))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        for option in ("old-bundle", "new-bundle", "old-zip", "new-zip", "scratch", "report"):
            parser.add_argument("--" + option, required=True, type=Path)
        opts = parser.parse_args()
        opts.report.parent.mkdir(parents=True, exist_ok=True)
        try:
            output = trial(opts)
        except Exception as error:
            opts.report.write_text(json.dumps({"schema": "windows-cross-version.v1", "passed": False,
                                                "error": str(error)}, ensure_ascii=False), encoding="utf-8")
            raise
        opts.report.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
