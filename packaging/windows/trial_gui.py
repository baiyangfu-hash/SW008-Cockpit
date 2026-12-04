"""Open a local engineering directory or the optional bundled demonstration."""

from __future__ import annotations

import faulthandler
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import traceback
from datetime import UTC, datetime
from pathlib import Path

BUNDLE = Path(__file__).resolve().parent
DATA = Path(os.environ["LOCALAPPDATA"]) / "auto-pm" / "launcher"
# An explicitly chosen example may have records from the previous portable release.
_old_demo = BUNDLE / "TrialData" / "Demo Workspace"
_bundle_id = hashlib.sha256(os.path.normcase(str(BUNDLE)).encode("utf-8")).hexdigest()[:24]
DEMO = _old_demo if _old_demo.exists() else DATA / "examples" / _bundle_id / "Demo Workspace"
PROJECT_ID = "SW-2099-903"
PROJECT = PROJECT_ID + "_驾驶舱示例工程"


def seed(root: Path) -> None:
    from auto_pm import __version__
    from auto_pm.infrastructure.continuity_store import ContinuityStore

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
    ContinuityStore(root).initialize(datetime.now(UTC).isoformat(), __version__)


def ensure_demo() -> None:
    if not DEMO.exists():
        # Only publish a fully initialized workspace. A failed first launch can be retried.
        DEMO.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".setup-", dir=DEMO.parent) as scratch:
            staging = Path(scratch) / "workspace"
            staging.mkdir()
            seed(staging)
            try:
                staging.rename(DEMO)
            except OSError:
                if not DEMO.is_dir():
                    raise
    if not (DEMO / ".git").is_dir() or not (DEMO / ".auto-pm" / "continuity.db").is_file():
        raise RuntimeError("示例目录缺少原有 Git 管理目录或账本，请保留该目录并选择其他工程。")


def main() -> int:
    from auto_pm.ui.personal_cockpit import run_personal_cockpit

    return run_personal_cockpit(DEMO, ensure_demo)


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
