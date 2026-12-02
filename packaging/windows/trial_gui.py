"""Portable side-by-side trial. This launch path never selects an existing workspace."""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path


def seed(root: Path) -> None:
    from auto_pm import __version__
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    # Exclusive create: reopens never replace or reinitialize a user's trial data.
    folder = root / "试用工程"
    folder.mkdir(parents=True)
    (folder / ".copier-answers.yml").write_text(json.dumps({
        "project_id": "SW-2099-903", "project_name": "驾驶舱示例工程",
        "stack": "python", "business_line": "SW",
    }, ensure_ascii=False), encoding="utf-8")
    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"projects": [{
        "project_id": "SW-2099-903", "project_root": folder.name, "development_root": folder.name
    }]}, ensure_ascii=False), encoding="utf-8")
    ContinuityStore(root).initialize("2026-01-01T00:00:00Z", __version__)


def main() -> int:
    from PySide6.QtGui import QGuiApplication
    from auto_pm.ui.boss_qml_window import run_boss_cockpit

    data = Path(__file__).resolve().parent / "TrialData"
    if not all(Path(os.environ.get(key, "")).resolve() == data for key in (
        "APPDATA", "LOCALAPPDATA", "USERPROFILE",
    )):
        raise RuntimeError("Use the bundled SW008-Cockpit-Trial executable to start the trial")
    demo = data / "Demo Workspace"
    if not demo.exists():
        seed(demo)
    app = QGuiApplication(["SW008 Cockpit Trial"])
    app.setApplicationName("SW008 Cockpit Trial")
    return run_boss_cockpit(str(demo), debug=True, control_root=str(demo))


if __name__ == "__main__":
    path = Path(__file__).resolve().parent / "TrialData" / "startup.log"
    with path.open("a", encoding="utf-8") as log:
        sys.stdout = sys.stderr = log
        try:
            sys.exit(main())
        except Exception:
            traceback.print_exc(file=log)
            sys.exit(1)
