"""Per-user data location for a particular workspace. Resolution creates no files."""

import os
import sys
import sysconfig
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5


def workspace_data_root(workspace: Path) -> Path:
    root = workspace.resolve()
    if sys.platform == "win32":
        data_home = Path(os.environ.get("LOCALAPPDATA", ""))
        if not data_home.is_absolute():
            data_home = Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        data_home = Path.home() / "Library" / "Application Support"
    else:
        data_home = Path(os.environ.get("XDG_DATA_HOME", ""))
        if not data_home.is_absolute():
            data_home = Path.home() / ".local" / "share"

    key = uuid5(NAMESPACE_URL, os.path.normcase(str(root)))
    target = data_home / "auto-pm" / "workspaces" / str(key)
    actual = target.resolve()
    installation = Path(sys.prefix if sys.prefix != sys.base_prefix else sysconfig.get_path("purelib"))
    if actual.is_relative_to(root) or root.is_relative_to(actual):
        raise ValueError("用户数据目录与工程目录重叠，请选择独立的数据目录")
    if actual.is_relative_to(installation.resolve()):
        raise ValueError("用户数据目录位于安装目录内，请选择独立的数据目录")
    return target
