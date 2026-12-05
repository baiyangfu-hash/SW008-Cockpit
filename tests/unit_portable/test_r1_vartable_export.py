"""Exercise the installed variable-table CLI against disposable engineering folders."""
import json

import pytest

from test_m1_hooks import add_team_projects, open_personal, root as root, workspace_cli


def source(project):
    path = project / "io_points.csv"
    path.write_text("station,signal_type,address,tag,signal_name,device,comment\n"
                    "SIM,DI,I0.0,FixtureFlag,Sample,Fixture,Synthetic row\n", encoding="utf-8")
    return path


def convert(root, table, *options):
    return workspace_cli(root, "vartable", "convert", str(table), "--output-format", "json", *options)


@pytest.mark.parametrize("personal", [True, False])
def test_export_belongs_to_selected_engineering_project(root, personal):
    if personal:
        open_personal(root)
        project = root
    else:
        add_team_projects(root, "SW-2099-901", "SW-2099-902")
        project = root / "SW-2099-902_Synthetic"
    table = source(project)
    original = table.read_bytes()
    target = project / "result.json"
    result = convert(root, table, "--output", str(target))
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(target.read_bytes())["entries"][0]["tag"] == "FixtureFlag"
    assert table.read_bytes() == original


def test_export_rejects_unowned_and_other_projects_and_wrong_checkout(root, tmp_path):
    add_team_projects(root, "SW-2099-901", "SW-2099-902")
    project = root / "SW-2099-901_Synthetic"
    table = source(project)
    for path in (root / "unowned.json", tmp_path / "outside.json", root / "SW-2099-902_Synthetic/result.json"):
        path.write_bytes(b"original")
        result = convert(root, table, "--output", str(path))
        assert result.exit_code and path.read_bytes() == b"original", result.output
    path = project / "result.json"
    result = workspace_cli(tmp_path, "--control-root", str(root), "vartable", "convert", str(table), "--output", str(path))
    assert result.exit_code and "原控制根" in result.output and not path.exists()


def test_stdout_needs_no_registration(root):
    result = convert(root, source(root))
    assert result.exit_code == 0 and json.loads(result.output)["entries"][0]["tag"] == "FixtureFlag"


def test_external_input_and_replacing_a_previous_export(root, tmp_path):
    open_personal(root)
    table = source(tmp_path)
    target = root / "prior.json"
    target.write_bytes(b"old export")
    result = convert(root, table, "--output", str(target))
    assert result.exit_code == 0 and json.loads(target.read_bytes())["entries"][0]["tag"] == "FixtureFlag"


def test_same_file_hard_link_and_git_metadata_preserved(root):
    open_personal(root)
    table = source(root)
    old = table.read_bytes()
    linked = root / "alias.json"
    linked.hardlink_to(table)
    config = root / ".git" / "config"
    config_before = config.read_bytes()
    for target in (table, linked, config):
        result = convert(root, table, "--output", str(target))
        assert result.exit_code and table.read_bytes() == linked.read_bytes() == old
        assert config.read_bytes() == config_before


def test_read_only_output_preserves_platform_overwrite_rules_and_cleans_staging(root):
    import os
    import stat

    open_personal(root)
    table = source(root)
    target = root / "prior.json"
    target.write_bytes(b"prior export")
    target.chmod(stat.S_IREAD)
    before = set(root.iterdir())
    try:
        result = convert(root, table, "--output", str(target))
        if os.name == "nt":
            assert result.exit_code and "无法导出变量表" in result.output, result.output
            assert target.read_bytes() == b"prior export"
        else:
            assert result.exit_code == 0, result.output
            assert json.loads(target.read_bytes())["entries"][0]["tag"] == "FixtureFlag"
        assert set(root.iterdir()) == before
        assert not target.stat().st_mode & stat.S_IWUSR
    finally:
        target.chmod(stat.S_IREAD | stat.S_IWRITE)
