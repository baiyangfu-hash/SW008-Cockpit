"""Locate existing portable examples without moving them or importing their ledgers."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.infrastructure.ledger_binding import BINDING_FILE

PROJECT_ID = "SW-2099-903"
PROJECT = PROJECT_ID + "_驾驶舱示例工程"


def is_archived_example(folder: Path, examples: Path) -> bool:
    """Earlier bundles created one workspace beneath a hash of the installation path."""
    return (
        folder.parent.parent == examples
        and Path(folder.name) == Path("Demo Workspace")
        and re.fullmatch(r"[a-f0-9]{24}", folder.parent.name) is not None
    )


def previous_examples(examples: Path, current: Path) -> list[Path]:
    try:
        slots = sorted(examples.iterdir())
    except FileNotFoundError:
        return []
    choices = []
    for slot in slots:
        folder = slot / "Demo Workspace"
        if folder != current and is_archived_example(folder, examples) and os.path.lexists(folder):
            choices.append(folder)
    return choices


def validate_example(folder: Path, *, require_ledger: bool = True) -> None:
    """Only the launcher's own sample layout may use its original embedded ledger."""
    root = require_safe_workspace_path(folder.anchor, folder, label="示例目录")
    registry = Path("SYS-2026-001_WorkspaceGovernance/workspace_registry.json")
    required = [Path(".git/HEAD"), Path(PROJECT) / ".copier-answers.yml", registry]
    if require_ledger:
        required.append(Path(".auto-pm/continuity.db"))
    for relative in required:
        file = require_safe_workspace_path(root, root / relative, label="示例记录")
        if not file.is_file():
            raise ValueError(f"示例缺少原有文件 {relative}。请保留原目录，使用原版本核对。")
    if os.path.lexists(root / BINDING_FILE):
        raise ValueError("示例有外部账本绑定。请保留原目录，使用原版本核对。")
    with (root / PROJECT / ".copier-answers.yml").open(encoding="utf-8") as stream:
        metadata = json.load(stream)
    if not isinstance(metadata, dict) or metadata.get("project_id") != PROJECT_ID:
        raise ValueError("原示例的工程身份无法核实。请保留原目录，使用原版本核对。")
    with (root / registry).open(encoding="utf-8") as stream:
        records = json.load(stream)
    projects = records.get("projects") if isinstance(records, dict) else None
    if not isinstance(projects, list) or not any(
        isinstance(item, dict) and item.get("project_id") == PROJECT_ID and item.get("project_root") == PROJECT
        for item in projects
    ):
        raise ValueError("示例工程与原登记目录不一致。请保留原目录，使用原版本核对。")
