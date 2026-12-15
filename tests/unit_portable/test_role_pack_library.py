"""Verify the repository's tool-neutral AGENTS.md and role pack library via RolePackService."""

from __future__ import annotations

import json
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from auto_pm.application.core.role_pack_service import RolePackService, bundled_roles_dir
from auto_pm.ui.cli.__main__ import cli

EXPECTED_ROLES = [
    "fullstack-engineer",
    "plc-electrical-engineer",
    "product-pm",
    "spec-governance",
    "test-engineer",
    "ui-designer",
]


def _repo_root() -> Path | None:
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "roles").is_dir() and (candidate / "AGENTS.md").is_file():
        return candidate
    return None


def test_workspace_role_packs_pass_all_checks_with_zero_findings() -> None:
    root = _repo_root()
    if root is None:
        pytest.skip("Repository roles/ directory is not present outside source checkout.")

    result = RolePackService(workspace_root=root).check()
    assert result.roles == EXPECTED_ROLES
    assert result.ok, [f"{f.code}({f.level}) {f.role}: {f.message}" for f in result.findings]
    assert result.findings == [], [f"{f.code}({f.level}) {f.role}: {f.message}" for f in result.findings]

    runner = CliRunner()
    listed = runner.invoke(cli, ["-w", str(root), "role", "list"])
    assert listed.exit_code == 0, listed.output
    assert listed.output.strip().splitlines() == EXPECTED_ROLES

    checked = runner.invoke(cli, ["-w", str(root), "role", "check", "--json"])
    assert checked.exit_code == 0, checked.output
    payload = json.loads(checked.output)
    assert payload["ok"] is True
    assert payload["roles"] == EXPECTED_ROLES
    assert payload["findings"] == []


def test_agents_entry_and_role_packs_contain_no_legacy_private_paths() -> None:
    root = _repo_root()
    if root is None:
        pytest.skip("Repository roles/ directory is not present outside source checkout.")

    forbidden = ("01_Project自动化项目管理", ".trae/skills", "WorkSpacePM", "C:\\Users\\")
    files = [root / "AGENTS.md", *(p for p in (root / "roles").rglob("*") if p.is_file())]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"Forbidden legacy/private token {token!r} found in {path}"


def _cli_command_exists(tokens: list[str]) -> bool:
    cmd: click.Command = cli
    ctx = click.Context(cli)
    for idx, token in enumerate(tokens):
        if isinstance(cmd, click.Group):
            nxt = cmd.get_command(ctx, token)
            if nxt is None:
                return False
            cmd = nxt
            ctx = click.Context(cmd, parent=ctx)
            continue
        remaining = tokens[idx:]
        positional = [param for param in cmd.params if isinstance(param, click.Argument)]
        if len(remaining) != 1 or not positional:
            return False
        arg_type = positional[0].type
        return isinstance(arg_type, click.Choice) and remaining[0] in arg_type.choices
    return True


def test_role_pack_cli_commands_exist_in_current_cli_tree() -> None:
    root = _repo_root()
    roles_root = (root / "roles") if root is not None else bundled_roles_dir()
    if not roles_root.is_dir():
        pytest.skip("Neither source roles/ nor bundled_roles/ is available in this environment.")

    for role_file in sorted(roles_root.glob("*/role.json")):
        data = json.loads(role_file.read_text(encoding="utf-8"))
        for field in ("allowed_commands", "gates"):
            for entry in data.get(field, []):
                tokens = [tok for tok in entry.split() if not tok.startswith("-")]
                if tokens and tokens[0] == "auto-pm":
                    assert _cli_command_exists(tokens[1:]), (
                        f"{role_file.parent.name}.{field} references unavailable CLI command: {entry!r}"
                    )


def test_role_cli_resolves_bundled_role_library_outside_source_tree(tmp_path: Path) -> None:
    if not bundled_roles_dir().is_dir():
        pytest.skip("Bundled roles are packaged into built wheels (auto_pm/bundled_roles).")

    empty_workspace = tmp_path / "plain-user-folder"
    empty_workspace.mkdir()
    runner = CliRunner()

    listed = runner.invoke(cli, ["-w", str(empty_workspace), "role", "list"])
    assert listed.exit_code == 0, listed.output
    assert listed.output.strip().splitlines() == EXPECTED_ROLES

    checked = runner.invoke(cli, ["-w", str(empty_workspace), "role", "check", "--json"])
    assert checked.exit_code == 0, checked.output
    payload = json.loads(checked.output)
    assert payload["ok"] is True
    assert payload["roles"] == EXPECTED_ROLES
    assert payload["findings"] == []
    # Must never copy role packs or rule files into the user's folder.
    assert list(empty_workspace.iterdir()) == []
