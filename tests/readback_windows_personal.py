"""Check the published Windows kit itself against the wheel and desktop acceptance records."""

import argparse
import hashlib
import json
import zipfile
from pathlib import Path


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
    assert desktop["passed"] and desktop["readonly_install"] and len(desktop["visible"]) == 2
    assert desktop["invalid_switch_rejected"]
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
