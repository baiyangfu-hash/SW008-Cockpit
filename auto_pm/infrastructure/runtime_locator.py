"""Account-local installation locator for the active cockpit executable.

Strictly separates *which installed runtime* is active from *which project* a user
selected: this file NEVER stores workspace paths, project IDs, or recent-project memory.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auto_pm import __version__
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    personal_data_directory,
)

SCHEMA_VERSION = "runtime-locator.v1"
LOCATOR_FILENAME = "runtime-locator.json"


class RuntimeLocatorError(RuntimeError):
    """Raised when the account-local runtime locator is missing, corrupt, or points to a moved binary."""


def installed_cli_prefix() -> tuple[str, ...]:
    """Return the executable prefix for this installation without any workspace/project arguments."""
    interpreter = Path(sys.executable)
    if interpreter.name.casefold() == "pythonw.exe":
        interpreter = interpreter.with_name("python.exe")
    args = [str(interpreter), "-I", "-B", "-X", "utf8"]
    bundle_cli = interpreter.parent.parent / "trial_cli.py"
    if (
        sys.platform == "win32"
        and interpreter.parent.name == "runtime"
        and (interpreter.parent / "python312._pth").is_file()
        and bundle_cli.is_file()
    ):
        args.append(str(bundle_cli))
    else:
        args.extend(("-m", "auto_pm"))
    return tuple(args)


def locator_path() -> Path:
    """Return the account-local locator path without creating any directories."""
    return personal_data_directory() / LOCATOR_FILENAME


def record_runtime_locator(
    *,
    cli_prefix: tuple[str, ...] | None = None,
    product_version: str = "",
) -> Path:
    """Atomically record the active installation runtime outside all engineering workspaces."""
    prefix = cli_prefix or installed_cli_prefix()
    if not prefix:
        raise RuntimeLocatorError("无法确定当前驾驶舱可执行入口。")
    executable = str(Path(prefix[0]))
    payload = {
        "schema_version": SCHEMA_VERSION,
        "product_version": (product_version or __version__).strip(),
        "executable": executable,
        "cli_prefix": list(prefix),
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    target = locator_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode()
    fd, tmp_name = tempfile.mkstemp(prefix=".runtime-locator-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(tmp_name, target)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def read_runtime_locator(*, path: Path | None = None) -> dict[str, Any]:
    """Read and verify the account-local runtime locator; fail closed if missing or stale."""
    try:
        target = path if path is not None else locator_path()
    except PersonalWorkspaceError as error:
        raise RuntimeLocatorError(str(error)) from error
    if not target.is_file():
        raise RuntimeLocatorError(
            "未找到本机驾驶舱运行时定位指针，请先打开已安装的 SW008 驾驶舱程序。"
        )
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RuntimeLocatorError(
            f"本机驾驶舱运行时定位指针损坏（{error}），请重新打开已安装的驾驶舱程序。"
        ) from error
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise RuntimeLocatorError("本机驾驶舱运行时定位指针格式无效，请重新打开已安装的驾驶舱程序。")
    if any(forbidden in data for forbidden in ("workspace_root", "project_id", "last_workspace")):
        raise RuntimeLocatorError("运行时定位指针包含越界项目字段，已拒绝信任。")
    cli_prefix = data.get("cli_prefix")
    executable = data.get("executable")
    version = data.get("product_version")
    if (
        not isinstance(cli_prefix, list)
        or not cli_prefix
        or not all(isinstance(item, str) and item.strip() for item in cli_prefix)
        or not isinstance(executable, str)
        or not executable.strip()
        or not isinstance(version, str)
        or not version.strip()
    ):
        raise RuntimeLocatorError("运行时定位指针缺少必要入口字段，请重新打开已安装的驾驶舱程序。")
    exe_path = Path(executable)
    if not exe_path.is_file():
        raise RuntimeLocatorError(
            f"运行时定位指针指向的驾驶舱解释器已不存在（{executable}），请重新打开新目录中的驾驶舱程序。"
        )
    for token in cli_prefix[1:]:
        if token.lower().endswith(".py") and not Path(token).is_file():
            raise RuntimeLocatorError(
                f"运行时定位指针指向的便携入口已不存在（{token}），请重新打开新目录中的驾驶舱程序。"
            )
    return data
