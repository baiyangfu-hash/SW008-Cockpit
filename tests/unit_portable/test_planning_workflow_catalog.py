from __future__ import annotations

import json

from click.testing import CliRunner

from auto_pm.ui.cli.__main__ import cli


def test_catalog_discovers_live_cli_syntax_without_running_target() -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        response = runner.invoke(cli, ["pm", "catalog", "pm", "plan"])
        assert response.exit_code == 0, response.output
        catalog = json.loads(response.stdout)
        assert catalog["schema_version"] == "cli-syntax-catalog.v1"
        assert catalog["state_query"] == ["pm", "orient", "--json"]
        command, = catalog["commands"]
        assert command["path"] == ["pm", "plan"]
        params = {param["name"]: param for param in command["parameters"]}
        assert params["request_id"]["flags"] == ["--request-id"]
        assert params["scope_paths"]["repeatable"]
        assert params["adapter"]["choices"] == ["codex", "trae", "manual"]
        assert not params["dry_run"]["takes_value"]


def test_catalog_full_tree_and_unknown_path() -> None:
    runner = CliRunner()
    response = runner.invoke(cli, ["pm", "catalog"])
    assert response.exit_code == 0, response.output
    commands = json.loads(response.stdout)["commands"]
    paths = {tuple(command["path"]) for command in commands}
    assert len(paths) == len(commands)
    assert {("gui",), ("pm", "orient"), ("pm", "inbox", "add"), ("plc",), ("release",)} <= paths
    assert runner.invoke(cli, ["pm", "catalog", "not-a-command"]).exit_code != 0
