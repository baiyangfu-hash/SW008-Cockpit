"""Unit tests for the unified Linux cloud dev environment bootstrap & check entrypoint."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.linux_dev_env import (
    LOCKFILE_BY_PROFILE,
    MYPY_GUI_EXTRA_TARGETS,
    DevEnvError,
    evaluate_pip_check_output,
    parse_lockfile,
    resolve_check_targets,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_linux_lockfiles_use_exact_pins_and_match_windows_pyside6_version() -> None:
    cli_pins = parse_lockfile(REPO_ROOT / LOCKFILE_BY_PROFILE["cli"])
    gui_pins = parse_lockfile(REPO_ROOT / LOCKFILE_BY_PROFILE["gui"])
    win_pins = parse_lockfile(REPO_ROOT / "requirements" / "windows-py312.txt")

    assert "pyside6" not in cli_pins
    for required in (
        "pytest",
        "ruff",
        "mypy",
        "pydantic",
        "click",
        "pyyaml",
        "types-pyyaml",
        "hatchling",
        "editables",
    ):
        assert required in cli_pins
        assert gui_pins[required] == cli_pins[required]

    assert gui_pins["pyside6"] == win_pins["pyside6"]
    assert gui_pins["pyside6-essentials"] == win_pins["pyside6-essentials"]
    assert gui_pins["pyside6-addons"] == win_pins["pyside6-addons"]
    assert gui_pins["shiboken6"] == win_pins["shiboken6"]


def test_source_extends_gui_without_overriding_existing_pins() -> None:
    gui = parse_lockfile(REPO_ROOT / LOCKFILE_BY_PROFILE["gui"])
    source = parse_lockfile(REPO_ROOT / LOCKFILE_BY_PROFILE["source"])
    assert gui.items() <= source.items()
    assert {"pydantic-core", "jinja2", "markdown-it-py", "platformdirs"} <= source.keys()


@pytest.mark.skipif(sys.platform != "linux" or sys.version_info[:2] != (3, 12), reason="Linux CPython 3.12")
def test_source_missing_or_foreign_directory_stops_without_installing(tmp_path: Path) -> None:
    target = tmp_path / "empty"
    args = [sys.executable, "-I", "-B", str(REPO_ROOT / "scripts/linux_dev_env.py"), "source", "--venv", str(target)]
    missing = subprocess.run(args, capture_output=True, text=True, check=False)
    assert missing.returncode == 1 and json.loads(missing.stdout)["ok"] is False
    assert not target.exists()
    target.mkdir()
    marker = target / "keep"
    marker.write_bytes(b"existing")
    foreign = subprocess.run([*args, "--setup"], capture_output=True, text=True, check=False)
    assert foreign.returncode == 1 and json.loads(foreign.stdout)["ok"] is False
    assert list(target.iterdir()) == [marker] and marker.read_bytes() == b"existing"


def test_parse_lockfile_rejects_unpinned_specifiers(tmp_path: Path) -> None:
    bad = tmp_path / "bad.txt"
    bad.write_text("mypy>=1,<3\n", encoding="utf-8")
    with pytest.raises(DevEnvError, match="仅允许精确版本锁定"):
        parse_lockfile(bad)


def test_evaluate_pip_check_output_enforces_cli_and_gui_boundaries() -> None:
    only_qt_missing = "auto-pm 1.3.4 requires PySide6, which is not installed.\n"
    assert evaluate_pip_check_output(only_qt_missing, profile="cli") == []
    assert evaluate_pip_check_output(only_qt_missing, profile="gui") == [
        "auto-pm 1.3.4 requires PySide6, which is not installed."
    ]

    real_conflict = (
        "auto-pm 1.3.4 requires PySide6, which is not installed.\n"
        "auto-pm 1.3.4 requires pydantic>=2.10.6, but you have pydantic 1.10.0 which is incompatible.\n"
    )
    assert evaluate_pip_check_output(real_conflict, profile="cli") == [
        "auto-pm 1.3.4 requires pydantic>=2.10.6, but you have pydantic 1.10.0 which is incompatible."
    ]
    assert evaluate_pip_check_output("No broken requirements found.\n", profile="gui") == []


def test_resolve_check_targets_always_covers_three_qt_files_in_gui_profile_even_without_diff() -> None:
    ruff_gui, mypy_gui = resolve_check_targets(REPO_ROOT, profile="gui", changed_python=())
    for qt_file in MYPY_GUI_EXTRA_TARGETS:
        assert qt_file in ruff_gui
        assert qt_file in mypy_gui

    ruff_cli, mypy_cli = resolve_check_targets(
        REPO_ROOT,
        profile="cli",
        changed_python=("scripts/ci_hygiene_check.py", "auto_pm/ui/boss_qml_window.py"),
    )
    assert "scripts/ci_hygiene_check.py" in mypy_cli
    assert len(mypy_cli) == len(set(mypy_cli))
    assert len(ruff_cli) == len(set(ruff_cli))
    for qt_file in MYPY_GUI_EXTRA_TARGETS:
        assert qt_file not in mypy_cli


def test_cli_entrypoint_help_and_missing_venv_json_error(tmp_path: Path) -> None:
    """Invoke the real stdlib-only CLI entrypoint directly to catch parser/argument bugs."""
    script = str(REPO_ROOT / "scripts" / "linux_dev_env.py")
    for args in (["--help"], ["setup", "--help"], ["check", "--help"], ["source", "--help"]):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", script, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert proc.returncode == 0, f"args={args} stderr={proc.stderr}"

    missing_venv = tmp_path / "does-not-exist-venv"
    err_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            script,
            "check",
            "--profile",
            "cli",
            "--venv",
            str(missing_venv),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert err_proc.returncode == 1, err_proc.stdout + err_proc.stderr
    payload = json.loads(err_proc.stdout)
    assert payload["ok"] is False
    assert "不存在" in payload["error"]
