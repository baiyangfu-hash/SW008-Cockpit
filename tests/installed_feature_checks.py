"""Behavioral acceptance for independent cockpit features using only an installed product."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable
from pathlib import Path

import auto_pm

# The workspace-wide CLI resolves this canonical ID before writing. Its directory,
# registry, history and data below are entirely synthetic.
PID = "SW-2026-008"
PROJECT = PID + "_SyntheticFeatures"


class Fixture:
    def __init__(self, base: Path, *, personal: bool = True):
        self.root = base / "workspace"
        self.root.mkdir(parents=True)
        self.project = self.root / PROJECT
        self.project.mkdir()
        profile = base / "profile"
        profile.mkdir()
        self.env = {
            key: value for key, value in os.environ.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP",
                               "TMPDIR", "LANG", "LC_ALL", "SYSTEMDRIVE"}
        }
        self.env.update(HOME=str(profile), USERPROFILE=str(profile), XDG_DATA_HOME=str(profile / "data"),
                        XDG_CONFIG_HOME=str(profile / "config"), LOCALAPPDATA=str(profile / "local"),
                        APPDATA=str(profile / "roaming"), GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file",
                        GIT_TERMINAL_PROMPT="0", AUTO_PM_AGENT="codex:synthetic", PYTHONUTF8="1",
                        NO_COLOR="1", COLUMNS="160")
        (profile / ".gitconfig").write_text(
            '[user]\n name = Fixture\n email = fixture@example.invalid\n'
            '[protocol]\n allow = never\n[protocol "file"]\n allow = always\n', encoding="utf-8"
        )
        registry = self.root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": [{
            "project_id": PID, "project_root": PROJECT, "development_root": PROJECT
        }]}), encoding="utf-8")
        (self.project / ".copier-answers.yml").write_text(
            json.dumps({"project_id": PID, "project_name": "SyntheticFeatures",
                        "business_line": "SW", "stack": "python"}), encoding="utf-8"
        )
        self.run(["git", "init", "-q", "-b", "main"])
        self.run(["git", "add", "--", PROJECT, registry.relative_to(self.root).as_posix()])
        self.run(["git", "commit", "-qm", "Synthetic sample only"])
        # The actual desktop folder picker is covered by the dedicated Windows exe test.
        self.records = Path(self.run([sys.executable, "-I", "-X", "utf8", "-c",
            "from auto_pm.infrastructure.personal_workspace import register_personal_workspace; "
            "from pathlib import Path; print(register_personal_workspace(Path.cwd()))"]).strip()) if personal else self.root

    def run(self, args: list[str], expected: int = 0) -> str:
        result = subprocess.run(args, cwd=self.root, env=self.env, capture_output=True,
                                encoding="utf-8", errors="replace", timeout=90)
        if result.returncode != expected:
            raise AssertionError(f"{args[1:]} exited {result.returncode}, expected {expected}: "
                                 f"{(result.stdout + result.stderr)[-1800:]}")
        return result.stdout if expected == 0 else result.stdout + result.stderr

    def cli(self, *args: str, expected: int = 0) -> str:
        return self.run([sys.executable, "-I", "-X", "utf8", "-m", "auto_pm", "-w", str(self.root),
                         "--control-root", str(self.root), *args], expected)

    def data(self, *args: str) -> dict | list:
        return json.loads(self.cli(*args))

    def note(self):
        return self.data("pm", "inbox", "note", "--project-id", PID, "--request-id", "SYNTHETIC-NOTE-1",
                         "--title", "Synthetic review note", "--original-words", "Check the sample drawing")


def catalog(f: Fixture) -> dict:
    commands = f.data("pm", "catalog")["commands"]
    paths = {tuple(row["path"]) for row in commands}
    assert len(paths) == len(commands) and {("pm", "orient"), ("pm", "plan"), ("workflow", "run")} <= paths
    scope = f.data("pm", "catalog", "pm", "plan")
    command, = scope["commands"]
    params = {p["name"]: p for p in command["parameters"]}
    assert params["scope_paths"]["repeatable"] and "--request-id" in params["request_id"]["flags"]
    assert scope["state_query"] == ["pm", "orient", "--json"]
    return {"public_nodes": len(paths), "top_level": sorted(path[0] for path in paths if len(path) == 1),
            "scope_repeatable": True, "state_query": scope["state_query"]}


def project_context(f: Fixture) -> dict:
    nested = f.project / "drawings"
    nested.mkdir()
    by_path = f.data("context", "resolve", "--path", str(nested))
    by_id = f.data("context", "resolve", "--project-id", PID)
    assert by_path["resolution_source"] == "directory" and by_id["resolution_source"] == "explicit"
    assert by_path["subject"] == by_id["subject"] and by_path["subject_project_id"] == PID
    assert f.root.samefile(by_path["execution_root"]), (f.root, by_path["execution_root"])
    assert by_path["development_root"] == PROJECT, by_path["development_root"]
    assert by_path["evidence_id"] == by_id["evidence_id"] and not by_path["conflicts"]
    for item in by_path["read_set"]:
        assert hashlib.sha256((f.root / item["path"]).read_bytes()).hexdigest() == item["sha256"]
    assert {Path(item["path"]).name for item in by_path["read_set"]} >= {"workspace_registry.json", ".copier-answers.yml"}
    return {"subject": PID, "subdirectory_and_explicit_id_agree": True, "context_evidence": by_path["evidence_id"]}


def explicit_change(f: Fixture) -> dict:
    args = ("change", "create", "--pid", PID, "--domain", "SCPT", "--nature", "OPT", "--scope", "MODULE",
            "--applicant", "FixtureOperator", "--necessity", "Identify the drawing", "--background")
    team = Fixture(f.root.parent / "team-compatibility", personal=False)
    shared = team.cli(*args, "Existing shared diagram")
    team.run(["git", "add", "--", PROJECT])
    team.run(["git", "commit", "-qm", "Share the synthetic change explicitly"])
    # A colleague's already-shared change is part of this checkout before any private draft.
    shutil.copytree(team.project, f.project, dirs_exist_ok=True)
    f.run(["git", "add", "--", PROJECT])
    f.run(["git", "commit", "-qm", "Receive shared synthetic change"])
    background = "Synthetic diagram needs a label"
    created = f.cli(*args, background)
    match = re.search(r"CHG-SCPT-\d{4}-\d+", created)
    assert match, created
    number = match.group()
    assert number in shared and "Existing shared diagram" in team.cli("change", "show", number, "--pid", PID)
    assert number in f.cli("change", "list", PID, "--status", "draft")
    shown = f.cli("change", "show", number)
    assert all(value in shown for value in (PID, number, background, "FixtureOperator", "草稿"))
    shared_show = f.cli("change", "--shared", "show", number, "--pid", PID)
    assert "Existing shared diagram" in shared_show and background not in shared_show
    moved = f.cli("change", "transition", number, "--to", "submitted")
    assert number in moved and "已提交" in moved
    assert number not in f.cli("change", "list", PID, "--status", "draft")
    assert number in f.cli("change", "list", PID, "--status", "submitted")
    assert "已提交" in f.cli("change", "show", number, "--pid", PID)
    assert number in f.cli("change", "--shared", "list", PID, "--status", "draft")
    assert f.cli("change", "--shared", "show", number, "--pid", PID) == shared_show
    assert not f.run(["git", "status", "--porcelain", "--untracked-files=all"]).strip()
    change_file, = f.records.rglob(f"{number}.md")
    assert background in change_file.read_text(encoding="utf-8")
    return {"change_id": number, "source": "explicit CLI creation", "created_state": "draft",
            "read_back_state": "submitted", "shared_namesake_unchanged": True, "checkout_clean": True}


def spec_registry(f: Fixture) -> dict:
    directory = f.root / "00_Obsidian_Base全局规范文件仓库"
    directory.mkdir()
    expected = directory / "PM-999.md"
    rel = expected.relative_to(f.root).as_posix()
    registry = directory / "spec_registry.json"
    registry.write_text(json.dumps({"workspace_root": str(f.root), "specs": {"PM-999": {"canonical_path": rel}}}),
                        encoding="utf-8")
    args = ("spec", "lint", "--rule", "path_drift", "--format", "json")
    broken = json.loads(f.cli(*args, expected=1))
    issue, = broken["lint_results"]
    assert issue["rule"] == "LINT-003/path_drift" and issue["detail"] == rel and "PM-999" in issue["message"]
    expected.write_text("# Synthetic procedure\n", encoding="utf-8")
    fixed = f.data(*args)
    assert fixed == {"lint_results": [], "total": 0}
    return {"spec": "PM-999", "missing_canonical_path_detected": True, "findings_after_file_restored": fixed["total"]}


def agent_guard(f: Fixture) -> dict:
    before = f.data("agent", "list", "--json")
    assert "codex" in {item["name"] for item in before["builtin"]}
    denied = f.cli("agent", "register", "fixtureworker", expected=1)
    assert "本人" in denied and f.data("agent", "list", "--all", "--json") == before
    return {"agent_registration_refused": True, "roster_unchanged": True}


def inbox_replay(f: Fixture) -> dict:
    first, replay = f.note(), f.note()
    assert first["created"] and not replay["created"]
    assert first["note"]["note_id"] == replay["note"]["note_id"]
    rows = f.data("pm", "inbox", "list", "--project-id", PID, "--notes-only")
    assert rows["notes"] == [first["note"]] and not rows["items"]
    return {"note_id": first["note"]["note_id"], "replayed_notes": len(rows["notes"])}


def ledger_backup(f: Fixture) -> dict:
    f.note()
    live = f.data("continuity", "verify-backup", "--json")
    saved = f.data("continuity", "backup", "--json")
    backup = Path(saved["path"])
    assert backup.is_relative_to(f.records) and backup.is_file() and live["ok"] and saved["ok"]
    reread = f.data("continuity", "verify-backup", str(backup), "--json")
    assert reread["ok"] and reread["events"] == saved["events"] == live["events"] > 0
    assert reread["head_event_hash"] == saved["head_event_hash"] == live["head_event_hash"]
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == saved["sha256"] == reread["sha256"]
    return {"events": live["events"], "same_head": True, "backup_sha256": saved["sha256"]}


def file_workflow(f: Fixture) -> dict:
    target = f.project / "sample.txt"
    target.write_text("Synthetic note\n", encoding="utf-8")
    assert "file-modify" in f.cli("workflow", "list")
    f.cli("workflow", "run", "file-modify", "--file", str(target))
    row, = f.data("workflow", "history", "--json")
    assert row["workflow_name"] == "file-modify" and row["status"] == "success" and row["steps_completed"] == 2
    assert all("PASS" in message for message in row["step_logs"])
    status = f.cli("workflow", "status", row["run_id"])
    assert row["run_id"] in status and "Step 2/2" in status and "success" in status
    assert target.read_text(encoding="utf-8") == "Synthetic note\n"
    assert not (f.root / ".auto-pm" / "constraint").exists(), "file workflow left private history in the checkout"
    private_records = f.records / ".auto-pm" / "constraint"
    assert json.loads((private_records / "workflow_runs.json").read_text(encoding="utf-8")) == [row]

    team = Fixture(f.root.parent / "team-compatibility", personal=False)
    team_input = team.project / "team.txt"
    team_input.write_text("Synthetic shared fixture\n", encoding="utf-8")
    team.cli("workflow", "run", "file-modify", "--file", str(team_input))
    team_records = team.root / ".auto-pm" / "constraint"
    team_row, = json.loads((team_records / "workflow_runs.json").read_text(encoding="utf-8"))
    snapshot, = json.loads((team_records / "guard_snapshots.json").read_text(encoding="utf-8"))
    assert team.data("workflow", "history", "--json") == [team_row]
    assert team_row["status"] == "success", team_row
    assert team_input.samefile(snapshot["file_path"]), (team_input, snapshot["file_path"])
    return {"run_id": row["run_id"], "steps": row["step_logs"], "checkout_history_absent": True,
            "legacy_team_history_and_snapshot_read_back": True}


def file_guard(f: Fixture) -> dict:
    target = f.project / "guarded.txt"
    target.write_text("Synthetic baseline\n", encoding="utf-8")
    f.cli("constraint", "guard", str(target))
    f.cli("constraint", "verify", str(target))
    target.write_text("Synthetic changed contents\n", encoding="utf-8")
    refused = f.cli("constraint", "verify", str(target), expected=1)
    assert "hash_changed: True" in refused
    assert not (f.root / ".auto-pm" / "constraint").exists(), "guard snapshot remained in the checkout"
    rows = json.loads((f.records / ".auto-pm" / "constraint" / "guard_snapshots.json").read_text(encoding="utf-8"))
    snapshot, = rows
    assert target.samefile(snapshot["file_path"]), (target, snapshot["file_path"])
    return {"unchanged_hash_accepted": True, "changed_hash_refused": True, "checkout_snapshot_absent": True}


def document_links(f: Fixture) -> dict:
    index = f.project / "handbook.md"
    index.write_text("# Sample\n[drawing](drawing.md)\n", encoding="utf-8")
    rejected = f.cli("doc", "check", "--project", PID, expected=1)
    assert "handbook.md:2" in rejected and "drawing.md" in rejected
    (f.project / "drawing.md").write_text("# Drawing\n", encoding="utf-8")
    checked = f.cli("doc", "check", "--project", PID)
    assert PID in checked and "2 份" in checked
    return {"broken_line_reported": 2, "repaired_documents_checked": 2}


def variable_table(f: Fixture) -> dict:
    source = f.project / "io_points.csv"
    source.write_text("station,signal_type,address,tag,signal_name,device,comment\n"
                      "SIM,DI,I0.0,SampleFlag,示例,Fixture,Synthetic row\n", encoding="utf-8")
    found = f.data("vartable", "detect-format", "--format", "json", str(source))
    parsed = f.data("vartable", "parse", "--output-format", "json", str(source))
    converted = f.data("vartable", "convert", "--output-format", "json", str(source))
    assert found["format"] == "io_points_csv" and parsed["success"] and parsed["entry_count"] == 1
    entry, = converted["entries"]
    assert parsed["var_table"]["entries"] == [entry] and entry["tag"] == "SampleFlag" and entry["address"] == "I0.0"
    return {"detected": found["format"], "exported_rows": len(converted["entries"]), "tag": entry["tag"]}


def role_pack(f: Fixture) -> dict:
    pack = f.root / "roles" / "fixture-reviewer"
    pack.mkdir(parents=True)
    assert f.cli("role", "list").strip() == pack.name
    bad = json.loads(f.cli("role", "check", "--json", expected=1))
    assert not bad["ok"] and any(row["code"] == "RP-001" for row in bad["findings"])
    (pack / "SKILL.md").write_text("---\nname: fixture-reviewer\ndescription: Review local drawings\n---\n",
                                   encoding="utf-8")
    (pack / "role.json").write_text(json.dumps({
        "schema_version": "role-pack.v1", "id": pack.name, "title": "Sample reviewer", "kind": "review",
        "legacy_names": [], "required_specs": [], "allowed_commands": [], "gates": [],
        "receipt_fields": [], "owned_paths_patterns": [], "enforcement": "report",
    }), encoding="utf-8")
    verdict = f.data("role", "check", "--json")
    assert verdict["ok"] and verdict["roles"] == [pack.name] and verdict["findings"] == []
    return {"incomplete_pack_rejected": True, "validated_roles": verdict["roles"]}


CHECKS: tuple[tuple[str, str, Callable, str], ...] = (
    ("discover-catalog", "Discover current command signatures and the state query", catalog, "Discovery does not execute the listed operations."),
    ("project-context", "Resolve the same registered project by subfolder and project ID and hash the evidence", project_context, "One synthetic registered project."),
    ("explicit-change", "Explicitly create a change, list and read it, submit and reopen it", explicit_change, "Draft to submitted only. The independent pm plan scenario covers scope-derived changes."),
    ("spec-registry", "Read a registered specification path and detect then clear actual drift", spec_registry, "Read-only path drift lint on synthetic registry."),
    ("agent-guard", "Attempt agent-only self-registration and inspect the roster", agent_guard, "Human registration is outside this scenario."),
    ("inbox-replay", "Record the same note twice and reread it in a new process", inbox_replay, "Untriaged inbox notes only."),
    ("ledger-backup", "Back up a nonempty personal ledger and verify the archive against the original", ledger_backup, "Restore and external backup are separate."),
    ("file-workflow", "Run the bundled two-step file-modify workflow and read its history", file_workflow, "No user-supplied shell workflow."),
    ("file-guard", "Verify a known file hash and detect a real content change", file_guard, "Single synthetic text file."),
    ("document-links", "Locate a missing relative link and pass after adding the referenced file", document_links, "Project Markdown links only."),
    ("vartable-io", "Detect, parse and export an in-memory I/O list with a synthetic point", variable_table, "CSV input, JSON output, offline only."),
    ("role-pack", "Reject missing role assets and accept a complete synthetic role", role_pack, "No external skill installation or model call."),
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-dir", type=Path, required=True)
    output = parser.parse_args().evidence_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    package = Path(auto_pm.__file__).resolve()
    if not package.is_relative_to(Path(sys.prefix).resolve()):
        raise SystemExit(f"Expected installed cockpit from interpreter prefix, found {package}")
    rows = []
    with tempfile.TemporaryDirectory(prefix="sw008-feature-") as tmp:
        for name, criterion, check, limit in CHECKS:
            row = {"id": name, "criterion": criterion, "limit": limit}
            try:
                row["observed"] = check(Fixture(Path(tmp) / name))
                row["status"] = "PASS"
            except (OSError, ValueError, KeyError, TypeError, AssertionError, subprocess.SubprocessError) as error:
                failure = traceback.extract_tb(error.__traceback__)[-1]
                row.update(status="FAIL", error=f"{type(error).__name__}: {error}",
                           source=f"{Path(failure.filename).name}:{failure.lineno} {failure.line}")
            rows.append(row)
    passed = all(row["status"] == "PASS" for row in rows)
    report = {"schema": "installed-feature-checks.v1", "package": str(package), "synthetic": True,
              "status": "PASS" if passed else "FAIL", "checks": rows}
    (output / "feature-checks.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
