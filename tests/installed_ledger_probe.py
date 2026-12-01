"""Fixture setup and assertions executed by the wheel's isolated interpreter."""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from auto_pm.application.core.mission_service import MissionService
from auto_pm.contracts.mission import AuthorityEnvelope
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreBindingError

PROJECT_ID = "SW-2099-905"
PROJECT_NAME = "同名工程"
MISSION_ID = "MISSION-905"


def seed_database(source: Path, destination: Path, title: str) -> None:
    """Populate only the disposable Git fixture through the normal governed writer."""
    source.mkdir()
    subprocess.run(["git", "init", "--quiet", str(source)], check=True)
    store = ContinuityStore(source)
    service = MissionService(source, store=store)
    service.initialize("fixture")
    now = datetime.now(UTC)
    authority = AuthorityEnvelope.model_validate({
        "envelope_id": "SYNTHETIC-905",
        "subject_project_id": PROJECT_ID,
        "change_id": "CHG-905",
        "decision_id": "DEC-905",
        "scope_paths": ["sample.txt"],
        "valid_from": now - timedelta(days=1),
        "expires_at": now + timedelta(days=7),
        "audit": {"created_by": "fixture", "created_at": now, "approved_by": "fixture",
                  "approved_at": now, "source_fingerprint": "sha256:" + "0" * 64},
    })
    service.create(mission_id=MISSION_ID, subject_project_id=PROJECT_ID, title=title,
                   objective="合成隔离验证", acceptance_criteria=["核对归属"], authority=authority,
                   created_by="fixture", idempotency_key="synthetic-" + title)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Capture a consistent SQLite database including any committed WAL pages.
    with sqlite3.connect(store.db_path) as original, sqlite3.connect(destination) as copy:
        original.backup(copy)


def prepare(root: Path, manifest: Path) -> None:
    root.mkdir()
    cases = []
    watched = []
    user_data = []
    read_only = {}
    for name, title in (("a", "甲的合成记录"), ("b", "乙的合成记录"),
                        ("legacy", "旧工程的合成记录"), ("bound", "旧绑定的合成记录"),
                        ("mismatch", "")):
        workspace = root / f"工作空间 {name}"
        project = workspace / f"{PROJECT_ID}_{PROJECT_NAME}"
        project.mkdir(parents=True)
        (project / ".copier-answers.yml").write_text(json.dumps({
            "project_id": PROJECT_ID, "project_name": PROJECT_NAME,
            "stack": "python", "business_line": "SW",
        }, ensure_ascii=False), encoding="utf-8")
        watched.append(workspace)
        if name in ("a", "b"):
            database = ContinuityStore(workspace).db_path
            user_data.append(database.parent)
            watched.append(database.parent)
            assert not database.is_relative_to(root)
            assert not database.is_relative_to(Path(sys.prefix))
        elif name == "legacy":
            database = workspace / ".auto-pm" / "continuity.db"
        else:
            state = root / "历史外置数据" / str(uuid4())
            state.mkdir(parents=True)
            watched.append(state)
            database = state / "continuity.db"
            binding = workspace / ".auto-pm" / "ledger-binding.json"
            binding.parent.mkdir()
            binding.write_text(json.dumps({"workspace_id": state.name, "state_root": str(state)}),
                               encoding="utf-8")
            identity_workspace = workspace if name == "bound" else root / "工作空间 bound"
            (state / "workspace-identity.json").write_text(json.dumps({
                "workspace_id": state.name, "workspace_root": str(identity_workspace),
            }), encoding="utf-8")
        seed_database(root / f"合成数据源 {name}", database, title or "不应读到的记录")
        if name in ("legacy", "bound"):
            read_only[name] = str(database.parent)
        assert not (workspace / ".git").exists()
        cases.append({"name": name, "workspace": str(workspace), "title": title})
    assert len(set(user_data)) == 2, "Same-named projects share the same user data location"
    manifest.write_text(json.dumps({
        "cases": cases, "watched": list(map(str, watched)), "read_only": read_only,
        "project_id": PROJECT_ID,
        "project_name": PROJECT_NAME, "mission_id": MISSION_ID,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def read_cli(console: Path, manifest: Path, name: str) -> None:
    case = next(item for item in json.loads(manifest.read_text(encoding="utf-8"))["cases"]
                if item["name"] == name)
    workspace = case["workspace"]
    proc = subprocess.run(
        [str(console), "--workspace", workspace, "continuity", "mission", "show",
         "--mission-id", MISSION_ID],
        capture_output=True, text=True, encoding="utf-8", errors="strict", timeout=60,
    )
    print(proc.stdout, end="")
    print(proc.stderr, file=sys.stderr, end="")
    if name == "mismatch":
        assert proc.returncode != 0
        assert "绑定" in proc.stderr and "身份" in proc.stderr and "Traceback" not in proc.stderr
        assert "不应读到的记录" not in proc.stdout
        return
    assert proc.returncode == 0, proc.stderr
    mission = json.loads(proc.stdout)
    assert mission["title"] == case["title"]
    assert mission["mission_id"] == MISSION_ID and mission["subject_project_id"] == PROJECT_ID
    if name in ("legacy", "bound"):
        database = ContinuityStore(workspace).db_path
        try:
            with database.open("r+b"):
                pass
        except PermissionError:
            pass
        else:
            raise AssertionError(f"Test process can open legacy ledger for writing: {database}")
        try:
            ContinuityStore(workspace).initialize(datetime.now(UTC).isoformat(), "fixture")
        except ContinuityStoreBindingError as exc:
            assert "只读" in str(exc) or "仅可读取" in str(exc), str(exc)
        else:
            raise AssertionError("Expected read-only legacy ledger to refuse writes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    setup = commands.add_parser("prepare")
    setup.add_argument("root", type=Path)
    setup.add_argument("manifest", type=Path)
    read = commands.add_parser("read")
    read.add_argument("console", type=Path)
    read.add_argument("manifest", type=Path)
    read.add_argument("name")
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.root, args.manifest)
    else:
        read_cli(args.console, args.manifest, args.name)
