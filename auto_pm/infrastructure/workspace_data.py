"""Per-user data location for a particular project directory."""

import os
import sys
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5


def workspace_data_root(workspace: Path) -> Path:
    root = workspace.resolve()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", ""))
        fallback = Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = fallback = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", ""))
        fallback = Path.home() / ".local" / "share"
    key = uuid5(NAMESPACE_URL, os.path.normcase(str(root)))
    target = (base if base.is_absolute() else fallback) / "auto-pm" / "workspaces" / str(key)
    if target.resolve().is_relative_to(root):
        raise ValueError("用户数据目录位于工程内，请选择独立的数据目录")
    return target
