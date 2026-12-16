"""WBS-11 tests: separated external template library, legacy entrypoints, and project numbering."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.template_library import (
    TemplateLibraryError,
    bind_template_library,
    clear_template_library,
    configured_template_library,
)
from auto_pm.application.core.template_service import (
    TemplateService,
    TemplateUpdateUnavailableError,
    resolve_template_service,
)
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.ui.cli.__main__ import cli


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setattr(Path, "home", lambda: profile)
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.setenv(key, str(profile))
    monkeypatch.delenv("AUTO_PM_TEMPLATES_DIR", raising=False)
    monkeypatch.delenv("AUTO_PM_SPEC_VAULT", raising=False)
    return tmp_path


def _bind_synthetic_spec_vault(
    base: Path, *, plc_lifecycle: str = "stable", plc_version: str = "1.0",
) -> Path:
    vault = base / "synthetic_specs"
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "PLC-SYNTH.md").write_text("---\nspec_id: PLC-SYNTH\nversion: '1.0'\n---\nsynth\n", encoding="utf-8", newline="\n")
    (vault / "PY-SYNTH.md").write_text("---\nspec_id: PY-SYNTH\nversion: '1.0'\n---\nsynth\n", encoding="utf-8", newline="\n")
    (vault / "spec_registry.json").write_text(
        json.dumps(
            {
                "specs": {
                    "PLC-SYNTH": {
                        "domain": "plc",
                        "lifecycle": plc_lifecycle,
                        "version": plc_version,
                        "canonical_path": "PLC-SYNTH.md",
                    },
                    "PY-SYNTH": {
                        "domain": "python",
                        "lifecycle": "stable",
                        "version": "1.0",
                        "canonical_path": "PY-SYNTH.md",
                    },
                }
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    bind_spec_vault(vault)
    return vault


def _write_copier_template(root: Path, name: str, copier_cfg: dict[str, object], files: dict[str, str]) -> Path:
    tpl = root / name
    tpl_body = tpl / "template"
    tpl_body.mkdir(parents=True, exist_ok=True)
    cfg = {
        "_subdirectory": "template",
        "_answers_file": ".copier-answers.yml",
        "_exclude": ["copier.yml", "README.md"],
        **copier_cfg,
    }
    (tpl / "copier.yml").write_text(
        yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
        newline="\n",
    )
    for rel, content in files.items():
        target = tpl_body / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    return tpl


def _build_legacy_style_template_library(base: Path) -> Path:
    lib = base / "separated_legacy_templates"
    common = {
        "project_id": {"type": "str"},
        "project_name": {"type": "str"},
        "description": {"type": "str", "default": "{{ project_name }}"},
        "version": {"type": "str", "default": "V1.0.0"},
        "stack": {"type": "str", "default": "plc", "when": False},
        "mode": {"type": "str", "default": "standard-project", "when": False},
        "business_line": {"type": "str", "default": "DJ", "when": False},
        "phase": {"type": "str", "default": "initiating", "when": False},
    }
    _write_copier_template(
        lib,
        "plc-standard-project",
        {
            **common,
            "project_type": {"type": "str", "default": "single_machine", "when": False},
            "equipment_type": {"type": "str", "default": "", "when": False},
            "plc_vendor": {"type": "str", "default": "Siemens", "when": False},
            "plc_model": {"type": "str", "default": "", "when": False},
            "station_instances": {"type": "yaml", "default": "[Station1]", "when": False},
        },
        {
            ".copier-answers.yml.jinja": (
                "project_id: {{ project_id | tojson }}\n"
                "project_name: {{ project_name | tojson }}\n"
                "stack: {{ stack | tojson }}\n"
                "mode: {{ mode | tojson }}\n"
                "business_line: {{ business_line | tojson }}\n"
                "plc_vendor: {{ plc_vendor | tojson }}\n"
                "station_instances: {{ station_instances | tojson }}\n"
            ),
            "04_监控/01_变更管理/02_变更记录/.gitkeep": "",
            "02_PLC程序/{{ project_id }}_info.txt.jinja": "vendor={{ plc_vendor }} stations={{ station_instances | join(',') }}\n",
        },
    )
    _write_copier_template(
        lib,
        "plc-shared-library",
        {
            **common,
            "library_name": {"type": "str", "default": "DemoLib"},
            "project_type": {"type": "str", "default": "shared_library", "when": False},
        },
        {
            "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers | to_nice_yaml }}",
            "01_启动/{{ library_name }}.txt.jinja": "lib={{ library_name }}\n",
        },
    )
    _write_copier_template(
        lib,
        "plc-test-suite",
        {
            **common,
            "project_type": {"type": "str", "default": "test_suite", "when": False},
        },
        {
            "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers | to_nice_yaml }}",
            "01_启动/suite.txt.jinja": "suite={{ project_id }}\n",
        },
    )
    _write_copier_template(
        lib,
        "python-tool",
        {
            **common,
            "stack": {"type": "str", "default": "python", "when": False},
            "business_line": {"type": "str", "default": "SW", "when": False},
            "package_name": {"type": "str", "default": "{{ project_id | replace('-', '_') | lower }}"},
            "cli_command": {"type": "str", "default": "{{ package_name | replace('_', '-') }}"},
        },
        {
            "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers | to_nice_yaml }}",
            "pyproject.toml.jinja": "[project]\nname = \"{{ cli_command }}\"\n",
        },
    )
    return lib


def test_auto_id_defaults_by_stack_and_never_reuses_deleted_registry_codes(
    isolated_env: Path,
) -> None:
    workspace = isolated_env / "workspace"
    workspace.mkdir()
    year = datetime.date.today().year
    runner = CliRunner()

    plc_dry = runner.invoke(
        cli,
        ["-w", str(workspace), "project", "create", "--stack", "plc", "--auto-id", "--name", "PlcLine", "--dry-run"],
    )
    assert plc_dry.exit_code == 0, plc_dry.output
    assert f"DJ-{year}-001" in plc_dry.output

    py_dry = runner.invoke(
        cli,
        ["-w", str(workspace), "project", "create", "--stack", "python", "--auto-id", "--name", "PyTool", "--dry-run"],
    )
    assert py_dry.exit_code == 0, py_dry.output
    assert f"SW-{year}-001" in py_dry.output

    zd_dry = runner.invoke(
        cli,
        [
            "-w",
            str(workspace),
            "project",
            "create",
            "--stack",
            "plc",
            "--business-line",
            "ZD",
            "--auto-id",
            "--name",
            "LineAuto",
            "--dry-run",
        ],
    )
    assert zd_dry.exit_code == 0, zd_dry.output
    assert f"ZD-{year}-001" in zd_dry.output

    # Deleted / missing-on-disk project numbers reserved in workspace_registry.json must not be reused.
    reg_file = workspace / REGISTRY
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [
                    {
                        "project_id": f"DJ-{year}-005",
                        "project_root": f"0100_PLC自动化/DJ-{year}-005_Removed",
                        "development_root": f"0100_PLC自动化/DJ-{year}-005_Removed",
                        "status": "deleted",
                        "status_before_delete": "active",
                    }
                ],
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    assert ProjectService(str(workspace)).generate_project_code("DJ") == f"DJ-{year}-006"
    next_plc_dry = runner.invoke(
        cli,
        ["-w", str(workspace), "project", "create", "--stack", "plc", "--auto-id", "--name", "NextPlc", "--dry-run"],
    )
    assert next_plc_dry.exit_code == 0, next_plc_dry.output
    assert f"DJ-{year}-006" in next_plc_dry.output

    # Unknown business-line prefixes are rejected before creating anything.
    bad_bl = runner.invoke(
        cli,
        ["-w", str(workspace), "project", "create", "--stack", "python", "--id", f"ZZ-{year}-001", "--name", "Invalid"],
    )
    assert bad_bl.exit_code != 0 and "不是合法业务线" in bad_bl.output


def test_separated_external_template_library_supports_legacy_modes_without_copying_workspace(
    isolated_env: Path,
) -> None:
    workspace = isolated_env / "workspace"
    (workspace / "01_Project自动化项目管理" / "Python自动化项目总库" / "02_在研项目").mkdir(parents=True)
    _bind_synthetic_spec_vault(isolated_env)
    year = datetime.date.today().year
    runner = CliRunner()

    empty_dir = isolated_env / "empty_templates"
    empty_dir.mkdir()
    with pytest.raises(TemplateLibraryError, match="copier.yml"):
        bind_template_library(empty_dir)

    # Binding an entire workspace root that owns a workspace registry must be refused.
    whole_ws = isolated_env / "legacy_whole_workspace"
    (whole_ws / REGISTRY).parent.mkdir(parents=True, exist_ok=True)
    (whole_ws / REGISTRY).write_text('{"schema_version":"workspace-registry.v1","projects":[]}', encoding="utf-8")
    (whole_ws / "plc-standard-project").mkdir()
    (whole_ws / "plc-standard-project" / "copier.yml").write_text("_subdirectory: template\n", encoding="utf-8")
    bad_cli = runner.invoke(cli, ["-w", str(workspace), "template", "library", "set", str(whole_ws)])
    assert bad_cli.exit_code != 0 and "整座工作空间" in bad_cli.output

    ext_lib = _build_legacy_style_template_library(isolated_env)
    before_lib = {
        p.relative_to(ext_lib): p.read_bytes()
        for p in sorted(ext_lib.rglob("*"))
        if p.is_file()
    }

    set_res = runner.invoke(cli, ["-w", str(workspace), "template", "library", "set", str(ext_lib)])
    assert set_res.exit_code == 0, set_res.output
    assert configured_template_library() == ext_lib.resolve()

    show_res = runner.invoke(cli, ["-w", str(workspace), "template", "library", "show"])
    assert show_res.exit_code == 0, show_res.output
    assert "plc-standard-project" in show_res.output and "python-tool" in show_res.output

    list_res = runner.invoke(cli, ["-w", str(workspace), "template", "list"])
    assert list_res.exit_code == 0, list_res.output
    assert "外部模板仓" in list_res.output and "plc-shared-library" in list_res.output

    # 1. Legacy standard PLC project with Mitsubishi vendor & multi-station list
    res_std = runner.invoke(
        cli,
        [
            "-w",
            str(workspace),
            "project",
            "create",
            "--stack",
            "plc",
            "--mode",
            "standard-project",
            "--plc-vendor",
            "Mitsubishi",
            "--station",
            "Station1",
            "--station",
            "Station2",
            "--auto-id",
            "--name",
            "BenchMachine",
        ],
    )
    assert res_std.exit_code == 0, res_std.output
    std_dir = workspace / "0100_PLC自动化" / f"DJ-{year}-001_BenchMachine"
    assert std_dir.is_dir()
    std_answers = yaml.safe_load((std_dir / ".copier-answers.yml").read_text(encoding="utf-8"))
    assert std_answers["plc_vendor"] == "Mitsubishi"
    assert std_answers["station_instances"] == ["Station1", "Station2"]
    assert (
        (std_dir / "02_PLC程序" / f"DJ-{year}-001_info.txt").read_text(encoding="utf-8").strip()
        == "vendor=Mitsubishi stations=Station1,Station2"
    )

    # 2. Legacy PLC shared library
    res_lib = runner.invoke(
        cli,
        [
            "-w",
            str(workspace),
            "project",
            "create",
            "--stack",
            "plc",
            "--mode",
            "shared-library",
            "--library-name",
            "BenchLib",
            "--auto-id",
            "--name",
            "CommonLib",
        ],
    )
    assert res_lib.exit_code == 0, res_lib.output
    assert (workspace / "0100_PLC自动化" / f"DJ-{year}-002_CommonLib" / "01_启动" / "BenchLib.txt").is_file()

    # 3. Legacy PLC test suite
    res_suite = runner.invoke(
        cli,
        [
            "-w",
            str(workspace),
            "project",
            "create",
            "--stack",
            "plc",
            "--mode",
            "test-suite",
            "--auto-id",
            "--name",
            "LibSuite",
        ],
    )
    assert res_suite.exit_code == 0, res_suite.output
    assert (workspace / "0100_PLC自动化" / f"DJ-{year}-003_LibSuite" / "01_启动" / "suite.txt").is_file()

    # 4. Legacy Python tool lands inside workspace research directory
    res_py = runner.invoke(
        cli,
        ["-w", str(workspace), "project", "create", "--stack", "python", "--auto-id", "--name", "BenchPy"],
    )
    assert res_py.exit_code == 0, res_py.output
    py_dir = (
        workspace
        / "01_Project自动化项目管理"
        / "Python自动化项目总库"
        / "02_在研项目"
        / f"SW-{year}-001_BenchPy"
    )
    assert (py_dir / "pyproject.toml").is_file()
    assert f'name = "sw-{year}-001"' in (py_dir / "pyproject.toml").read_text(encoding="utf-8")

    # External template library stays byte-for-byte read-only.
    after_lib = {
        p.relative_to(ext_lib): p.read_bytes()
        for p in sorted(ext_lib.rglob("*"))
        if p.is_file()
    }
    assert after_lib == before_lib

    # Clearing reverts to bundled starters only (vendor guard & missing specialist checks return).
    clear_res = runner.invoke(cli, ["-w", str(workspace), "template", "library", "clear"])
    assert clear_res.exit_code == 0, clear_res.output
    assert configured_template_library() is None
    blocked_vendor = runner.invoke(
        cli,
        [
            "-w",
            str(workspace),
            "project",
            "create",
            "--stack",
            "plc",
            "--plc-vendor",
            "Mitsubishi",
            "--auto-id",
            "--name",
            "VendorBlocked",
        ],
    )
    assert blocked_vendor.exit_code != 0 and "Mitsubishi" in blocked_vendor.output


@pytest.mark.parametrize(("lifecycle", "version"), [("draft", "1.0"), ("stable", "2.0")])
def test_plc_creation_requires_verified_coverage_without_consuming_a_number(
    isolated_env: Path, lifecycle: str, version: str,
) -> None:
    workspace = isolated_env / "workspace"
    workspace.mkdir()
    vault = _bind_synthetic_spec_vault(isolated_env, plc_lifecycle=lifecycle, plc_version=version)
    bind_template_library(_build_legacy_style_template_library(isolated_env))
    original = _snapshot(vault)
    runner = CliRunner()
    root = ["-w", str(workspace)]
    create = [*root, "project", "create", "--stack", "plc", "--auto-id", "--name", "Fixture"]
    number = ProjectService(str(workspace)).generate_project_code("DJ")
    preview = runner.invoke(cli, [*create, "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert number in preview.output and "不占号" in preview.output and "当前不能创建" in preview.output
    assert not list(workspace.iterdir())
    for command in (create, [*root, "plc", "init", number, "--name", "Fixture"]):
        refused = runner.invoke(cli, command)
        assert refused.exit_code == 1, refused.output
        assert "未核验" in refused.output and "spec vault show" in refused.output
        assert not list(workspace.iterdir())
        assert ProjectService(str(workspace)).generate_project_code("DJ") == number
        assert _snapshot(vault) == original


def test_bundled_starters_generate_valid_synthetic_python_and_plc_projects(
    isolated_env: Path,
) -> None:
    clear_template_library()
    workspace = isolated_env / "workspace"
    workspace.mkdir()
    _bind_synthetic_spec_vault(isolated_env)
    year = datetime.date.today().year
    runner = CliRunner()

    py_res = runner.invoke(
        cli,
        ["-w", str(workspace), "project", "create", "--stack", "python", "--auto-id", "--name", "StarterPy"],
    )
    assert py_res.exit_code == 0, py_res.output
    py_dir = workspace / "0100_项目" / f"SW-{year}-001_StarterPy"
    assert (py_dir / ".copier-answers.yml").is_file()
    py_answers = yaml.safe_load((py_dir / ".copier-answers.yml").read_text(encoding="utf-8"))
    assert py_answers["project_id"] == f"SW-{year}-001"
    assert py_answers["business_line"] == "SW"

    plc_res = runner.invoke(
        cli,
        ["-w", str(workspace), "project", "create", "--stack", "plc", "--auto-id", "--name", "StarterPlc"],
    )
    assert plc_res.exit_code == 0, plc_res.output
    plc_dir = workspace / "0100_PLC自动化" / f"DJ-{year}-001_StarterPlc"
    assert (plc_dir / ".copier-answers.yml").is_file()
    plc_answers = yaml.safe_load((plc_dir / ".copier-answers.yml").read_text(encoding="utf-8"))
    assert plc_answers["project_id"] == f"DJ-{year}-001"
    assert plc_answers["business_line"] == "DJ"


def test_mixed_symlink_library_is_rejected_by_validator_and_template_service(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_template_library()
    outside = isolated_env / "outside-template"
    outside.mkdir()
    (outside / "copier.yml").write_text("_subdirectory: tpl\n", encoding="utf-8")

    ext_lib = isolated_env / "mixed-lib"
    ext_lib.mkdir()
    valid_tpl = ext_lib / "other-template"
    valid_tpl.mkdir()
    (valid_tpl / "copier.yml").write_text("_subdirectory: tpl\n", encoding="utf-8")

    symlinked_dir = ext_lib / "python-starter"
    symlinked_manifest_tpl = ext_lib / "bad-manifest"
    symlinked_manifest_tpl.mkdir()
    try:
        symlinked_dir.symlink_to(outside, target_is_directory=True)
        (symlinked_manifest_tpl / "copier.yml").symlink_to(outside / "copier.yml")
    except (OSError, NotImplementedError):
        # Windows without symlink privilege: preserve identical production logic via islink predicates.
        symlinked_dir.mkdir()
        (symlinked_dir / "copier.yml").write_text("_subdirectory: tpl\n", encoding="utf-8")
        (symlinked_manifest_tpl / "copier.yml").write_text("_subdirectory: tpl\n", encoding="utf-8")
        orig_path_is_symlink = Path.is_symlink
        orig_os_islink = os.path.islink

        def _fake_path_symlink(self: Path) -> bool:
            if self.resolve() in (symlinked_dir.resolve(), (symlinked_manifest_tpl / "copier.yml").resolve()):
                return True
            return orig_path_is_symlink(self)

        def _fake_os_islink(path: object) -> bool:
            try:
                p = Path(str(path)).resolve()
            except OSError:
                return False
            if p in (symlinked_dir.resolve(), (symlinked_manifest_tpl / "copier.yml").resolve()):
                return True
            return orig_os_islink(path)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "is_symlink", _fake_path_symlink)
        monkeypatch.setattr(os.path, "islink", _fake_os_islink)

    with pytest.raises(TemplateLibraryError, match="符号链接"):
        bind_template_library(ext_lib)

    bundled = isolated_env / "bundled"
    (bundled / "python-starter").mkdir(parents=True)
    (bundled / "python-starter" / "copier.yml").write_text("_subdirectory: tpl\n", encoding="utf-8")

    svc = TemplateService(str(ext_lib), extra_dirs=[bundled])
    entries = dict(svc.list_template_entries())
    assert "other-template" in entries
    assert "bad-manifest" not in entries
    assert Path(svc.get_template_path("python-starter")).resolve() == (bundled / "python-starter").resolve()


def test_update_blocker_validates_recorded_local_source_before_bound_library(
    isolated_env: Path,
) -> None:
    clear_template_library()
    # Real recorded git repo template source on disk
    recorded_src = isolated_env / "origin-lib" / "python-tool"
    recorded_src.mkdir(parents=True)
    (recorded_src / "copier.yml").write_text("_subdirectory: tpl\n", encoding="utf-8")
    (recorded_src / "tpl").mkdir()
    (recorded_src / "tpl" / "README.md").write_text("ok\n", encoding="utf-8")
    for args in (
        ["init"],
        ["config", "user.name", "Tester"],
        ["config", "user.email", "tester@example.com"],
        ["add", "."],
        ["commit", "-m", "init"],
        ["tag", "v1.0.0"],
    ):
        proc = subprocess.run(["git", "-C", str(recorded_src), *args], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr

    # Newly bound external library contains a non-git same-named `python-tool`.
    ext_lib = isolated_env / "bound-lib"
    ext_tpl = ext_lib / "python-tool"
    ext_tpl.mkdir(parents=True)
    (ext_tpl / "copier.yml").write_text("_subdirectory: tpl\n", encoding="utf-8")
    bind_template_library(ext_lib)

    answers = {"_src_path": str(recorded_src), "_commit": "v1.0.0"}
    svc = resolve_template_service()
    assert Path(svc._template_dir(answers)).resolve() == recorded_src.resolve()
    assert svc._update_blocker(answers) == ""


def test_generate_project_code_stops_fail_closed_when_registry_or_scan_unreadable(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = isolated_env / "workspace"
    reg = workspace / REGISTRY
    reg.parent.mkdir(parents=True)

    reg.write_text("{invalid json", encoding="utf-8")
    with pytest.raises(ValueError, match="自动发号"):
        ProjectService(str(workspace)).generate_project_code("DJ")

    reg.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": [{"name": "no-id"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="自动发号"):
        ProjectService(str(workspace)).generate_project_code("DJ")

    reg.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": []}), encoding="utf-8")
    svc = ProjectService(str(workspace))
    monkeypatch.setattr(svc, "list_projects", lambda: (_ for _ in ()).throw(OSError("scan failed")))
    with pytest.raises(ValueError, match="自动发号"):
        svc.generate_project_code("DJ")


def _git(folder: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=Tester", "-c", "user.email=tester@example.com", *args],
        check=True, capture_output=True,
    )


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(folder).parts
    }


def _versioned_template(root: Path, label: str) -> Path:
    source = _write_copier_template(
        root, "python-tool", {"project_id": {"type": "str"}},
        {".copier-answers.yml.jinja": "{{ _copier_answers | to_nice_yaml }}\n", "note.txt": label},
    )
    _git(source, "init")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "initial")
    _git(source, "tag", "v1.0.0")
    return source


def test_update_uses_original_git_source_after_library_change(isolated_env: Path) -> None:
    source = _versioned_template(isolated_env / "original", "original")
    other = _versioned_template(isolated_env / "other", "unrelated")
    target = isolated_env / "projects" / "Example"
    TemplateService(str(source.parent)).copy_template(source.name, str(target), {"project_id": "SW-2099-111"})
    _git(target, "init")
    _git(target, "add", ".")
    _git(target, "commit", "-m", "created")
    (source / "template" / "note.txt").write_text("updated", encoding="utf-8")
    _git(source, "commit", "-am", "second")
    _git(source, "tag", "v2.0.0")
    bind_template_library(other.parent)
    registry = target.parent / REGISTRY
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({
        "schema_version": "workspace-registry.v1",
        "projects": [{"project_id": "SW-2099-111", "project_root": target.name, "development_root": target.name}],
    }), encoding="utf-8")
    result = CliRunner().invoke(
        cli, ["-w", str(target.parent), "template", "update", "SW-2099-111", "--overwrite"],
    )
    assert result.exit_code == 0 and "模板更新成功" in result.output, result.output
    assert (target / "note.txt").read_text(encoding="utf-8") == "updated"
    answers = yaml.safe_load((target / ".copier-answers.yml").read_text(encoding="utf-8"))
    assert Path(answers["_src_path"]).resolve() == source.resolve()
    assert answers["_commit"] == "v2.0.0"


@pytest.mark.parametrize("reason", ["moved", "unavailable-version", "unreadable-manifest", "relative"])
def test_update_refuses_unverified_source_without_changing_project(isolated_env: Path, reason: str) -> None:
    other = _versioned_template(isolated_env / "other", "unrelated")
    bind_template_library(other.parent)
    original = isolated_env / "original" / "python-tool"
    target = isolated_env / "projects" / "Example"
    target.mkdir(parents=True)
    if reason in ("unavailable-version", "unreadable-manifest"):
        _versioned_template(original.parent, "original")
    if reason == "unreadable-manifest":
        (original / "copier.yml").write_text("questions: [", encoding="utf-8")
    answers = {
        "_src_path": original.name if reason == "relative" else str(original),
        "_commit": "v0.9.0" if reason == "unavailable-version" else "v1.0.0",
        "project_id": "SW-2099-111",
    }
    (target / ".copier-answers.yml").write_text(yaml.safe_dump(answers), encoding="utf-8")
    (target / "note.txt").write_text("original", encoding="utf-8")
    before = _snapshot(target)
    service = resolve_template_service()
    if reason in ("moved", "relative"):
        assert not service._template_dir(answers)
    with pytest.raises(TemplateUpdateUnavailableError, match="停止更新"):
        service.update_template(str(target), overwrite=True)
    assert _snapshot(target) == before


def _auto_id(workspace: Path) -> tuple[int, str]:
    result = CliRunner().invoke(
        cli, ["-w", str(workspace), "project", "create", "--stack", "python", "--name", "Example", "--auto-id", "--dry-run"],
    )
    return result.exit_code, result.output


@pytest.mark.parametrize("issue", ["directory", "answers", "plc", "invalid-fields", "depth", "sessions", "root"])
def test_incomplete_history_allows_browsing_but_not_numbering(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, issue: str,
) -> None:
    root = isolated_env / "workspace"
    good = root / "visible"
    good.mkdir(parents=True)
    year = datetime.date.today().year
    pid = f"SW-{year}-019"
    (good / ".copier-answers.yml").write_text(f"project_id: {pid}\n", encoding="utf-8")
    partial = root / "partial"
    partial.mkdir()
    if issue == "directory":
        listdir = os.listdir

        def incomplete(path: str | Path) -> list[str]:
            if Path(path) == partial:
                raise OSError("synthetic unavailable directory")
            return listdir(path)

        monkeypatch.setattr(os, "listdir", incomplete)
    elif issue == "depth":
        nested = partial / "a" / "b" / "c" / "d" / "e"
        nested.mkdir(parents=True)
        (nested / ".copier-answers.yml").write_text(f"project_id: SW-{year}-025\n", encoding="utf-8")
    elif issue == "sessions":
        for number in ("003", "025"):
            (partial / f"PM_SESSION_SW-{year}-{number}.md").touch()
    elif issue == "root":
        (root / ".copier-answers.yml").write_text(f"project_id: SW-{year}-025\nstack: invalid\n", encoding="utf-8")
    elif issue == "plc":
        (partial / ".plc.json").write_text("{", encoding="utf-8")
    else:
        text = "project_id: [" if issue == "answers" else f"project_id: SW-{year}-025\nstack: invalid\n"
        (partial / ".copier-answers.yml").write_text(text, encoding="utf-8")
    service = ProjectService(str(root))
    before = _snapshot(root)
    assert pid in {p.project_id for p in service.list_projects()}
    with pytest.raises(ValueError, match="自动发号"):
        service.generate_project_code("SW")
    code, message = _auto_id(root)
    assert code != 0 and "自动发号" in message
    assert _snapshot(root) == before
    if issue == "directory":
        monkeypatch.setattr(os, "listdir", listdir)
        assert service.generate_project_code("SW") == f"SW-{year}-020"


@pytest.mark.parametrize("source", ["disk", "deleted"])
@pytest.mark.parametrize("serial", ["pending", "005-extra", "007-008", "1000", "999", "998"])
def test_only_valid_three_digit_history_allows_numbering(isolated_env: Path, source: str, serial: str) -> None:
    root = isolated_env / "workspace"
    root.mkdir()
    year = datetime.date.today().year
    pid = f"SW-{year}-{serial}"
    registry = root / REGISTRY
    registry.parent.mkdir(parents=True)
    entries = [{"project_id": f"DJ-{year}-999"}, {"project_id": f"SW-{year - 1}-999"}]
    if source == "deleted":
        entries.append({"project_id": pid, "status": "deleted"})
    else:
        folder = root / "Example"
        folder.mkdir()
        (folder / ".copier-answers.yml").write_text(f"project_id: {pid}\n", encoding="utf-8")
    registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": entries}), encoding="utf-8")
    before = _snapshot(root)
    code, message = _auto_id(root)
    if serial == "998":
        assert code == 0 and f"SW-{year}-999" in message
    else:
        assert code != 0 and "自动发号" in message
    assert _snapshot(root) == before
