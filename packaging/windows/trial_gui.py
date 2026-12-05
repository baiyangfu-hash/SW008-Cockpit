"""Open a local engineering directory or the optional bundled demonstration."""

from __future__ import annotations

import faulthandler
import json
import os
import subprocess
import sys
import tempfile
import traceback
from datetime import UTC, datetime
from pathlib import Path

from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.ui.portable_examples import PROJECT, PROJECT_ID, validate_example

DATA = Path(os.environ["LOCALAPPDATA"]) / "auto-pm" / "launcher"
DEMO = DATA / "examples" / "default" / "Demo Workspace"
_PENDING = Path(".auto-pm/new-example-pending")
_PENDING_FORMAT = b"auto-pm-example-setup.v1\n"


def seed_project(root: Path) -> None:
    """Prepare committed project files only. Ledger identity belongs to its final location."""
    def git(*args: str) -> None:
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        )
        if result.returncode:
            raise RuntimeError(f"Git setup failed ({result.returncode}): {result.stderr.strip()}")

    def write_json(path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    git("init", "--quiet", "-b", "main")
    (root / ".gitignore").write_text(".auto-pm/\n", encoding="ascii")
    write_json(root / PROJECT / ".copier-answers.yml", {
        "project_id": PROJECT_ID, "project_name": "驾驶舱示例工程", "stack": "python", "business_line": "SW",
    })
    write_json(root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json", {
        "schema_version": "workspace-registry.v1",
        "projects": [{"project_id": PROJECT_ID, "project_root": PROJECT, "development_root": PROJECT}],
    })
    git("add", "--", ".gitignore", PROJECT, "SYS-2026-001_WorkspaceGovernance")
    git("-c", "user.name=SW008 Trial", "-c", "user.email=trial@example.invalid", "commit", "--quiet", "-m", "Initialize demonstration workspace")


def ensure_demo() -> None:
    from PySide6.QtCore import QLockFile

    from auto_pm import __version__
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    require_safe_workspace_path(DEMO.anchor, DEMO, label="示例目录")
    DEMO.parent.mkdir(parents=True, exist_ok=True)
    lock_path = require_safe_workspace_path(DEMO.anchor, DEMO.parent / ".example-setup.lock", label="示例初始化锁")
    lock = QLockFile(str(lock_path))
    lock.setStaleLockTime(0)
    if not lock.tryLock(5000):
        raise RuntimeError("示例正在由另一个进程准备，或初始化锁不可用，请稍后重试。")
    try:
        if not DEMO.exists():
            with tempfile.TemporaryDirectory(prefix=".setup-", dir=DEMO.parent) as scratch:
                staging = Path(scratch) / "workspace"
                staging.mkdir()
                seed_project(staging)
                (staging / _PENDING).parent.mkdir()
                (staging / _PENDING).write_bytes(_PENDING_FORMAT)
                staging.rename(DEMO)
        pending = require_safe_workspace_path(DEMO, DEMO / _PENDING, label="示例初始化记录")
        if pending.exists():
            if pending.read_bytes() != _PENDING_FORMAT:
                raise RuntimeError("示例初始化记录无法识别，请保留该目录并核对。")
            validate_example(DEMO, require_ledger=False)
            store = ContinuityStore(DEMO)
            try:
                store.require_current_desktop_format()
                if not store.db_path.exists():
                    store.initialize(datetime.now(UTC).isoformat(), __version__)
            finally:
                store.close_read_snapshot()
            validate_example(DEMO)
            pending.unlink()
        else:
            validate_example(DEMO)
    finally:
        lock.unlock()


def main() -> int:
    from auto_pm.ui.personal_cockpit import run_personal_cockpit

    return run_personal_cockpit(DEMO, ensure_demo, examples=DATA / "examples")


if __name__ == "__main__":
    # Keep the native crash destination alive during Qt and interpreter teardown.
    log = (DATA / "startup.log").open("a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = log
    faulthandler.enable(file=log)
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc(file=log)
        sys.exit(1)
