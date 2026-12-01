import json
from pathlib import Path

from click.testing import CliRunner

from auto_pm.ui.cli.__main__ import cli


def test_location_reports_paths_without_creating_data(tmp_path: Path) -> None:
    workspace = tmp_path / "独立 工程"
    workspace.mkdir()
    locations = CliRunner().invoke(
        cli, ["-w", str(workspace), "continuity", "location"],
        env={"LOCALAPPDATA": str(tmp_path / "data"), "XDG_DATA_HOME": str(tmp_path / "data"),
             "HOME": str(tmp_path / "home")},
    )
    assert locations.exit_code == 0, locations.output
    result = json.loads(locations.stdout)
    assert result["workspace"] == result["control_root"] == str(workspace)
    for name in ("ledger", "index"):
        path = Path(result[name])
        assert path.is_relative_to(tmp_path)
        assert not path.is_relative_to(workspace)
        assert not path.parent.exists()
    assert list(workspace.iterdir()) == []
