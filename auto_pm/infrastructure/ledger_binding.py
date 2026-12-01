"""Read-only binding of an explicit workspace to a detached Continuity ledger."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    require_safe_workspace_path,
)

BINDING_FILE = Path(".auto-pm/ledger-binding.json")
STATE_IDENTITY_FILE = "workspace-identity.json"
_LEDGER_FILE = "continuity.db"


class LedgerBindingError(RuntimeError):
    """The explicitly selected ledger cannot be safely identified."""


@dataclass(frozen=True)
class LedgerBinding:
    workspace_id: UUID
    state_root: Path

    @property
    def database(self) -> Path:
        return self.state_root / _LEDGER_FILE


def _metadata(root: Path, file: Path) -> object:
    path = require_safe_workspace_path(root, file, label=file.name)
    with path.open(encoding="utf-8") as stream:
        content = stream.read(16_385)
    if len(content) > 16_384:
        raise ValueError("配置文件过大")
    return json.loads(content)


def read_ledger_binding(workspace: Path) -> LedgerBinding | None:
    """Absent binding preserves the legacy layout; a broken binding never falls back."""
    link = workspace / BINDING_FILE
    try:
        link.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise LedgerBindingError(f"无法检查账本绑定文件：{link}") from error

    try:
        record = _metadata(workspace, link)
        if not isinstance(record, dict) or record.keys() != {"workspace_id", "state_root"}:
            raise ValueError("需要 workspace_id 和 state_root")
        workspace_id = UUID(str(record["workspace_id"]))
        raw_state = record["state_root"]
        if not isinstance(raw_state, str) or not Path(raw_state).is_absolute():
            raise ValueError("state_root 必须是绝对路径")
        state = require_safe_workspace_path(Path(Path(raw_state).anchor), raw_state, label="账本数据目录")
        if state.name != str(workspace_id) or state.is_relative_to(workspace) or workspace.is_relative_to(state):
            raise ValueError("账本目录须以工作空间编号命名，并且独立于项目文件夹")
        identity = _metadata(state, state / STATE_IDENTITY_FILE)
        if not isinstance(identity, dict) or identity.keys() != {"workspace_id", "workspace_root"}:
            raise ValueError("账本身份文件缺少工作空间身份")
        identity_root = identity["workspace_root"]
        if identity["workspace_id"] != str(workspace_id) or not isinstance(identity_root, str) or Path(identity_root) != workspace:
            raise ValueError("账本身份和当前工作空间不符")
        bound = LedgerBinding(workspace_id, state)
        database = require_safe_workspace_path(state, bound.database, label="外置账本")
        if not database.is_file():
            raise ValueError("外置账本缺失")
        legacy = workspace / ".auto-pm" / _LEDGER_FILE
        if any(Path(f"{legacy}{suffix}").exists() or Path(f"{legacy}{suffix}").is_symlink()
               for suffix in ("", "-wal", "-shm", "-journal")):
            raise ValueError("旧账本仍在，拒绝启用第二个账本位置")
        return bound
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise LedgerBindingError(f"账本绑定无效：{link}。{error}") from error
