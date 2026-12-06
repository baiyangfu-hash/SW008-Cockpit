"""Installed CLI observation. Seed only synthetic records, without exercising any owner transition."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
from contextlib import closing
import subprocess
import sys

import pytest

from auto_pm.application.core.hook_repair_guidance import _binding
from auto_pm.application.core.project_service import _scoped_project_hook_script
from auto_pm.application.core.studio_state_service import _hook_snapshot
from auto_pm.infrastructure.git_hook_install import hook_launcher_argv, workspace_hook_scripts
from auto_pm.infrastructure.studio_journal import append, initial, journal


# Run the actual installed entry point. Observation hooks fail the test if preview launches
# Git or opens a writable SQLite connection; no product query or result is mocked.
PROBE = """
import json, os, runpy, sys
seen = []
def audit(event, args):
    if event == 'subprocess.Popen':
        seen.append([event, os.path.basename(str(args[0]))])
        if os.path.basename(str(args[0])).lower() not in ('stat',):
            raise AssertionError('Unexpected subprocess during preview')
    if event == 'sqlite3.connect':
        uri = str(args[0])
        seen.append([event, uri])
        if not uri.endswith('studio-state.sqlite?mode=ro&immutable=1'):
            raise AssertionError('Unexpected SQLite open during preview')
sys.addaudithook(audit)
try:
    runpy.run_module('auto_pm', run_name='__main__', alter_sys=True)
finally:
    print('OBSERVED '+json.dumps(seen), file=sys.stderr)
"""


def inventory(base):
    result = {}
    for path in sorted(base.rglob("*")):
        key = path.relative_to(base).as_posix()
        result[key] = 'directory' if path.is_dir() else [
            hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mode, path.stat().st_mtime_ns]
    return result


@pytest.mark.parametrize("case,expected", [
    ("single", "professional"), ("pair", "workspace_pair"), ("unknown", "preserve"),
    ("mixed", "preserve"), ("team", "preserve"), ("wrong-root", "原工作室控制根"),
    ("missing-record", "缺少当前维修记录"), ("missing-directory", "原工作室控制根"),
    ("old-record", "incomplete"), ("closed-history", "缺少当前维修记录"),
    ("wal-present", "旁文件"), ("wal-header-only", "维修日志格式或写入状态无法核实"), ("missing-hooks-directory", "preserve"), ("live-team-config", "preserve"),
    ("held", "workspace_pair"), ("wrong-project", "工程或目标"), ("configuration-changed", "incomplete"),
])
def test_readonly_hook_preview(tmp_path, monkeypatch, record_property, case, expected):
    root = tmp_path / "original"
    root.mkdir()
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    monkeypatch.setenv("AUTO_PM_AGENT", "synthetic-inspector")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    hooks = root / ".git/hooks"
    argv = hook_launcher_argv()
    if case != "old-record":
        # Synthetic journal models the original installation's ordinary launcher file.
        # POSIX development venvs often use symlinks, which are not accepted as original files.
        argv[0] = Path(argv[0]).resolve().as_posix()
    scripts = workspace_hook_scripts(shlex.join(argv))
    if case in ("single", "mixed"):
        scripts["pre-commit"] = _scoped_project_hook_script(str(root))
        if case == "single":
            del scripts["commit-msg"]
    if case in ("unknown", "mixed"):
        scripts["commit-msg"] = b"#!/bin/sh\n# synthetic team hook\n"
    for name, data in scripts.items():
        path = hooks / name
        path.write_bytes(data)
        path.chmod(0o755)
    if case == "team":
        subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", "team-hooks"], check=True)
    state = initial()
    repair = dict(project="Synthetic-A", project_path=str(root), target="hooks", owner_key="fixture-private",
                  before={"hooks": _hook_snapshot(root, root)})
    if case in ("pair", "held", "configuration-changed", "wrong-root", "wrong-project", "closed-history"):
        receipt = _binding(root, argv)
        receipt["files"] = {argv[0]: hashlib.sha256(Path(argv[0]).read_bytes()).hexdigest()}
        repair["hook_launcher"] = receipt
    state.update(mode="MAINTENANCE", maintenance=repair)
    if case not in ("missing-record", "missing-directory"):
        with journal(root / ".auto-pm", write=True) as conn:
            append(conn, dict(action="enter-maintenance", evidence="synthetic-private-reference", state=state))
            if case == "closed-history":
                append(conn, dict(action="end-maintenance", state=initial()))
            if case == "held":
                repair["awaiting_recovery"] = True
                append(conn, dict(action="abandon-maintenance", state=state))
    wal_header = None
    if case == "wal-header-only":
        db = root / ".auto-pm/studio-state.sqlite"
        with closing(sqlite3.connect(db)) as setup:
            assert setup.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        siblings = [Path(str(db) + suffix) for suffix in ("-wal", "-shm", "-journal")]
        wal_header = db.read_bytes()[18:20].hex()
        assert wal_header == "0202" and not any(path.exists() for path in siblings)
    if case == "wal-present":
        (root / ".auto-pm/studio-state.sqlite-wal").write_bytes(b"synthetic side file to preserve")
    if case == "missing-hooks-directory":
        hooks.rename(root / ".git/retired-hooks")
    if case == "live-team-config":
        subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", "team-hooks"], check=True)
    if case == "configuration-changed":
        subprocess.run(["git", "-C", str(root), "config", "user.name", "Other synthetic team"], check=True)
    checkout = tmp_path / "other" if case == "wrong-root" else root
    if case == "wrong-root":
        checkout.mkdir()
    if case == "missing-directory":
        root = checkout = tmp_path / "missing"
    before = inventory(tmp_path)
    project = "Synthetic-B" if case == "wrong-project" else "Synthetic-A"
    got = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", PROBE, "-w", str(checkout),
                          "--control-root", str(root), "studio", "preview-hooks", "--project", project],
                         cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=45)
    after = inventory(tmp_path)
    detail, audit = got.stderr.rsplit("OBSERVED ", 1)
    observations = json.loads(audit)
    assert "Traceback" not in detail and all(e[0] != "subprocess.Popen" or e[1] == "stat" for e in observations), detail
    if wal_header:
        assert not any(event == "sqlite3.connect" for event, _ in observations)
        assert not any(path.exists() for path in siblings)
        assert db.read_bytes()[18:20].hex() == wal_header
    assert before == after
    assert "fixture-private" not in got.stdout + detail and "synthetic-private-reference" not in got.stdout + detail
    output = json.loads(got.stdout) if got.stdout.strip() else None
    if output:
        assert output["classification"] == expected and not output["writes"], output
        assert output["project"] == project and output["record"] == 1
        assert output["limited_scope"] == (["pre-commit"] if case == "single" else [])
        assert output["recovery_pending"] == (case == "held")
        assert got.returncode == (1 if expected == "incomplete" else 0)
    else:
        assert got.returncode == 1 and expected in detail, detail
    record_property("observation", json.dumps(dict(case=case, output=output, stderr=detail, exit=got.returncode,
                    calls=observations, wal_header=wal_header, before=before, after=after), ensure_ascii=False))
