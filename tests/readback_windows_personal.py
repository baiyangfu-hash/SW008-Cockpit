"""Check the published Windows kit itself against the wheel and desktop acceptance records."""

import argparse
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path, PureWindowsPath


def readback_mission_quality(directory: Path, manifest_sha256: str) -> None:
    manifest_bytes = (directory / "manifest.json").read_bytes()
    assert hashlib.sha256(manifest_bytes).hexdigest() == manifest_sha256
    manifest = json.loads(manifest_bytes)
    assert manifest["schema_version"] == "synthetic-quality-evidence.v1"
    assert manifest["request_id"] == "REQ-SYNTHETIC-ONLY-901" and manifest["mission_state"] == "ACCEPTED"
    assert manifest["mission_id"].startswith("MISSION-") and manifest["work_id"].startswith("WORK-")
    names = {"failed.json", "passed.json", "checkpoint.json", "run.json"}
    assert set(manifest["sha256"]) == names
    records = {}
    for name in names:
        raw = (directory / name).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == manifest["sha256"][name], name
        records[name] = json.loads(raw)
    cp = records["checkpoint.json"]
    run = records["run.json"]
    run_id = manifest["run_id"]
    assert run["run_id"] == run_id and run["work_id"] == manifest["work_id"]
    assert set(cp["dirty_paths"]) == set(run["declared_dirty_paths"])
    assert cp["run_id"] == run_id and cp["checkpoint_id"] == manifest["checkpoint_id"] == f"CP-{run_id}-VERIFY"
    serialized, = cp["evidence"]
    envelope = json.loads(serialized)
    digest = envelope.pop("envelope_hash")
    canonical = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert hashlib.sha256(canonical).hexdigest() == digest
    quality, collection = envelope["quality_receipt"], envelope["collection"]
    assert quality["status"] == "PASS" and quality["evidence_current"]
    assert quality["run_id"] == collection["run_id"] == run_id
    assert quality["baseline_git_head"] == collection["baseline_git_head"] == cp["git_head"] == run["git_head"]
    assert quality["candidate_path"] == collection["worktree_path"] == run["worktree_path"]
    target = PureWindowsPath(collection["worktree_path"]) / "SW-2099-901_Rehearsal" / "io_points.csv"
    for name, passed, code in (("failed.json", False, 1), ("passed.json", True, 0)):
        report = records[name]
        assert report["schema_version"] == "acceptance-run.v1" and report["run_id"] == run_id
        assert report["all_passed"] is passed
        row, = report["checks"]
        assert row["command"] == manifest["approved_command"] and "{worktree}" in row["command"]
        assert row["argv"][1:-1] == ["-I", "-B", "-X", "utf8", "-m", "auto_pm", "vartable", "parse", "--output-format", "json"]
        assert PureWindowsPath(row["argv"][-1]) == target
        assert row["passed"] is passed and row["exit_code"] == code
        assert row["expected_exit_code"] == manifest["expected_exit_code"] == 0 and not row["error"]
        # The native receipt keeps only a normalized tail. Its full-stream hash is a producer assertion.
        assert row["output_tail"] and row["output_bytes"] >= len(row["output_tail"].encode("utf-8"))
        assert re.fullmatch(r"[0-9a-f]{64}", row["output_sha256"])
    failed, = records["failed.json"]["checks"]
    succeeded, = records["passed.json"]["checks"]
    assert json.loads(failed["output_tail"])["success"] is False
    assert failed["argv"] == succeeded["argv"] and failed["output_sha256"] != succeeded["output_sha256"]


def readback_checklist(archive: zipfile.ZipFile, prefix: str) -> None:
    name = "本机验收清单.md"
    member = prefix + name
    expected = (Path(__file__).resolve().parents[1] / "packaging" / "windows" / name).read_bytes()
    if not expected.decode("utf-8").strip():
        raise ValueError("Empty local acceptance checklist")
    matches = [path for path in archive.namelist() if PureWindowsPath(path) == PureWindowsPath(member)]
    if matches != [member] or archive.read(member) != expected:
        raise ValueError("Missing, duplicate or changed local acceptance checklist")


def readback_spec_identity(
    directory: Path, archive: zipfile.ZipFile, prefix: str, head: str, expected_site: str
) -> None:
    """Bind all three CLI outcomes to the downloaded kit, not just a version string."""
    evidence = directory / "acceptance"
    proof = json.loads((evidence / "spec-identity.json").read_bytes())
    build = json.loads(archive.read(prefix + "build.json"))
    wheel = archive.read(prefix + "wheel/" + build["wheel"])
    assert proof["commit"] == build["packaging_commit"] == head
    assert proof["wheel_sha256"] == build["wheel_sha256"] == hashlib.sha256(wheel).hexdigest()
    assert proof["trial_cli_sha256"] == hashlib.sha256(archive.read(prefix + "trial_cli.py")).hexdigest()
    assert proof["site"] == expected_site
    version = proof["version"]
    assert version == build["product_version"]
    rel = f"auto_pm-{version}.dist-info/extra_metadata/product.json"
    with zipfile.ZipFile(io.BytesIO(wheel)) as embedded:
        identity = embedded.read(rel)
    assert archive.read(prefix + proof["site"] + "/" + rel) == identity
    assert proof["identity_sha256"] == hashlib.sha256(identity).hexdigest()
    assert json.loads(identity) == {"product": "SW008-Cockpit", "version": version, "commit": head}
    rows = proof["cases"]
    assert [row["case"] for row in rows] == ["matching", "wrong_commit", "missing_identity"]
    assert rows[0]["manifest_sha256"] == rows[2]["manifest_sha256"] != rows[1]["manifest_sha256"]
    assert re.fullmatch("[a-f0-9]{64}", rows[0]["before"])
    assert re.fullmatch("[a-f0-9]{16}", proof["source_id"])
    assert re.fullmatch("[a-f0-9]{64}", proof["preference_sha256"])
    assert rows[1]["target"][:-1] == head[:-1]
    for row, status in zip(rows, ("passed", "target_mismatch", "unverified"), strict=True):
        raw = (evidence / f"spec-{row['case']}.stdout").read_bytes()
        assert hashlib.sha256(raw).hexdigest() == row["stdout_sha256"]
        report = json.loads(raw)
        assert re.fullmatch("[a-f0-9]{40}", row["target"])
        assert (row["target"] != head) == (status == "target_mismatch")
        assert row["before"] == row["after"] == rows[0]["before"]
        assert row["exit"] == (0 if status == "passed" else 1)
        assert row["status"] == report["status"] == status
        assert report["target_status"] == ("verified" if status == "passed" else status)
        assert report["product_version"] == "v" + version
        manifest = (evidence / f"spec-{row['case']}.manifest.json").read_bytes()
        assert hashlib.sha256(manifest).hexdigest() == report["manifest_sha256"] == row["manifest_sha256"]
        assert json.loads(manifest)["target"] == {
            "product": "SW008-Cockpit", "version": "v" + version, "commit": row["target"],
        }
        assert report["source_id"] == proof["source_id"] and report["project_id"] == proof["project_id"]
        assert report["content_status"] == report["project_status"] == "verified"
        assert report["dry_run"] and not report["updated"] and not report["adoption_allowed"]
        assert report["approval_status"] == "not_granted"


def readback(directory: Path, expected_commit: str) -> None:
    def read(name: str) -> dict:
        return json.loads((directory / name).read_text(encoding="utf-8-sig"))

    package = read("provenance.json")
    wheel = read("wheel-acceptance.json")
    desktop = read("acceptance/report.json")
    sharing = read("acceptance/sharing.json")
    desk = read("acceptance/agent-desk.json")
    assert desk == {"authenticated_handoff": True, "unknown_order_refused": True, "checks_receive_credential": False}
    archive = directory / "SW008-Cockpit-Windows-x64.zip"
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    assert package["product_commit"] == package["packaging_commit"] == expected_commit
    assert digest == package["portable_zip_sha256"]
    assert archive.stat().st_size == package["portable_zip_bytes"]
    passed_stages = {step["stage"] for step in wheel["steps"] if step["result"] == "PASS"}
    assert {"08-personal-plain-drafts", "08-personal-scope-identity", "08-workflow-personal-resume",
            "08-project-data-protection", "08-quality-outcomes", "08-workflow-quality-cases"} <= passed_stages
    assert hashlib.sha256((directory / "project-data-checks.xml").read_bytes()).hexdigest() == wheel["project_data_checks_sha256"]
    assert hashlib.sha256((directory / "quality-outcomes.xml").read_bytes()).hexdigest() == wheel["quality_outcomes_sha256"]
    assert "08-release-and-upgrade-checks" in passed_stages
    assert hashlib.sha256((directory / "release-checks.xml").read_bytes()).hexdigest() == wheel["release_checks_sha256"]
    readback_mission_quality(directory / "mission-quality", wheel["mission_quality_manifest_sha256"])
    assert desktop["passed"] and desktop["readonly_install"] and len(desktop["visible"]) == 2
    assert desktop["invalid_switch_rejected"]
    handoff = desktop["agent_onboard"]
    assert handoff["argv_source"] == "packaged EXE clipboard"
    assert handoff["authorized_original"] == handoff["authorized_retry"] == 0
    assert handoff["zero_orders"] and handoff["managed_git"]
    assert handoff["wrong_profile"] == handoff["wrong_identity"] == 1
    assert handoff["redirected"] == {"exit": 1, "reason": "PERSONAL_REGISTRATION_UNAVAILABLE"}
    clarify = handoff["clarify"]
    assert clarify["authorized_original"] == 0 and clarify["read_only"] and clarify["original_binding"]
    assert clarify["validated_scope_paths"] == ["README.md"]
    assert clarify["wrong_profile"] == clarify["wrong_identity"] == 1
    assert clarify["redirected"] == handoff["redirected"]
    checks = {row["stage"]: row for row in desktop["checks"]}
    assert set(checks) == {"first-A", "first-B", "reopen-A", "reopen-B"}
    assert checks["first-A"]["request_id"] != checks["first-B"]["request_id"]
    for tag in "AB":
        assert checks["first-" + tag]["request_id"] == checks["reopen-" + tag]["request_id"]
    if desktop.get("schema_version") == "windows-personal-desktop.v2":
        created = desktop["created_project"]
        assert created["template"] == "python-starter" and created["starter_output"].endswith(" ready")
        assert created["visible"].startswith("reopen-New-")
        assert (directory / "acceptance" / created["visible"]).is_file()
        first, reopened = created["checks"]
        assert (first["stage"], reopened["stage"]) == ("first-New", "reopen-New")
        assert first["request_id"] == reopened["request_id"] and first["request_id"] not in {
            row["request_id"] for row in checks.values()
        }
        assert first["project"] == reopened["project"] and first["objective"] == reopened["objective"] == "Copper garden"
        checks.update({row["stage"]: row for row in created["checks"]})
    assert all(row["after_close"]["remaining"] == 0 and row["exit_code"] == 0 for row in checks.values())
    for stage, row in checks.items():
        assert row["studio_before_close"] == ("ACTIVE" if stage.startswith("first-") else "PAUSED")
        assert row["studio_after_close"] == "PAUSED"
    assert desktop["offline"]["Probes"] and all(p["before"] == 0 and p["during"] != 0 for p in desktop["offline"]["Probes"])
    assert desktop["shared_file"] == "Shared drawing.md"
    assert sharing["result"] == sharing["explicit_public_claim"] == "PASS"
    assert sharing["private_scope_survived_reopen"] and sharing["colleague_drafts"] == 0
    assert sharing["private_markers_in_remote_objects"] == 0
    assert sharing["explicit_change_private_after_pull"].startswith("CHG-SCPT-")
    with zipfile.ZipFile(archive) as z:
        assert z.testzip() is None
        prefix = "SW008-Cockpit-Trial/"
        readback_checklist(z, prefix)
        readback_spec_identity(directory, z, prefix, expected_commit, "runtime/Lib/site-packages")
        wheels = [name for name in z.namelist() if name.startswith(prefix + "wheel/") and name.endswith(".whl")]
        assert len(wheels) == 1
        assert hashlib.sha256(z.read(wheels[0])).hexdigest() == wheel["wheel_sha256"] == package["wheel_sha256"]
        exe_digest = hashlib.sha256(z.read(prefix + "SW008-Cockpit-Trial.exe")).hexdigest()
        assert all(row["executable_sha256"].lower() == exe_digest for row in checks.values())
        assert not any(name.startswith(prefix + "TrialData/") for name in z.namelist())
        build = json.loads(z.read(prefix + "build.json").decode("utf-8-sig"))
        assert build["packaging_commit"] == expected_commit and build["wheel_sha256"] == wheel["wheel_sha256"]
    print(f"Verified downloaded Windows x64 ZIP for {expected_commit}, SHA256 {digest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("kit", type=Path)
    parser.add_argument("commit")
    args = parser.parse_args()
    readback(args.kit, args.commit)
