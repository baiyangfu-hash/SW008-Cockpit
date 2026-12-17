"""Verify bundled generic PLC, industrial HMI, and PLC starter templates work from installed wheel."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core.constants import get_template_name
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.prototype_service import PrototypeService
from auto_pm.domain.plc.generator import ProcessMatrixParser, SclGenerator
from auto_pm.domain.plc.scl_linter import SclLinter
from auto_pm.ui.cli.__main__ import cli


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


def _register_project(workspace: Path, pid: str, *, stack: str = "plc") -> Path:
    project = workspace / f"{pid}_Synthetic"
    project.mkdir(parents=True, exist_ok=True)
    (project / ".copier-answers.yml").write_text(
        f"project_id: {pid}\nproject_name: Synthetic\nstack: {stack}\n",
        encoding="utf-8",
    )
    registry = workspace / REGISTRY
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [
                    {
                        "project_id": pid,
                        "project_root": project.name,
                        "development_root": project.name,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return project


def test_bundled_plc_scl_templates_generate_clean_tia_compatible_modules(tmp_path: Path) -> None:
    generator = SclGenerator()
    md = (
        "fb_number: FB_1001\n"
        "fb_name: FeederCtrl\n"
        "station_name: Station1\n\n"
        "| 步骤ID | 步骤名称 | 触发条件 | 动作输出 | 联锁/安全 | 下一步骤 |\n"
        "|---|---|---|---|---|---|\n"
        "| 10 | Feed | t_bInPos | io_stStation.stActuators.bMotorFwd := TRUE | t_bCylRetracted | 20 |\n"
        "| 20 | Clamp | t_bWorkPos | io_stStation.stActuators.bCylExtend := TRUE | - | 0 |\n"
    )
    matrix = ProcessMatrixParser.parse_markdown(md)
    fb_file, udt_file = generator.generate_module(matrix, tmp_path / "out")

    assert fb_file.name == "FB_1001_FeederCtrl_Station1.scl"
    assert udt_file.name == "ST_1001_Station1.scl"
    fb_text = fb_file.read_text(encoding="utf-8")
    udt_text = udt_file.read_text(encoding="utf-8")
    assert "{ S7_Optimized_Block := 'TRUE' }" in fb_text
    assert "io_stStation : ST_1001_Station1;" in fb_text
    assert "离线生成起步样例" in fb_text and "离线生成起步样例" in udt_text
    assert "dCycleMs" in udt_text and "s_dStepTimer := s_dStepTimer + t_dCycleMs;" in fb_text
    assert "s_dStepTimer + 10" not in fb_text
    assert "CASE s_iStep OF" in fb_text and "ELSE // 防死锁兜底分支" in fb_text
    assert fb_text.index("END_CASE;") < fb_text.index("io_stStation.stActuators.bMotorFwd   := FALSE;")
    assert "TYPE ST_1001_Station1 :" in udt_text

    linter = SclLinter()
    for generated in (fb_file, udt_file):
        report = linter.lint_file(generated)
        assert report.is_clean and report.errors_count == 0 and report.warnings_count == 0, [
            (v.line_number, v.rule_id, v.severity, v.message) for v in report.violations
        ]

    with pytest.raises(FileNotFoundError):
        SclGenerator(template_dir=tmp_path / "missing-templates")


def test_bundled_industrial_hmi_template_passes_init_check_bundle_and_archive(
    isolated_env: Path,
) -> None:
    runner = CliRunner()
    pid = "DJ-2099-941"
    project = _register_project(isolated_env, pid, stack="plc")

    init_res = runner.invoke(
        cli, ["-w", str(isolated_env), "prototype", "init", "--pid", pid, "--template", "industrial-hmi"]
    )
    assert init_res.exit_code == 0, init_res.output

    hmi_dir = project / "03_HMI设计" / "原型" / "files"
    html_file = hmi_dir / "HMI原型设计.html"
    css_file = hmi_dir / "styles.css"
    js_file = hmi_dir / "script.js"
    mapping_file = project / "03_HMI设计" / "hmi_tag_mapping.json"
    for expected in (html_file, css_file, js_file, mapping_file):
        assert expected.is_file(), f"Expected HMI template output missing: {expected}"

    original_html = html_file.read_bytes()
    html_text = original_html.decode("utf-8")
    assert 'id="page-alarm"' in html_text and 'id="page-comm"' in html_text
    mapping_payload = json.loads(mapping_file.read_text(encoding="utf-8"))
    assert "mappings" in mapping_payload and "X0" in mapping_payload["mappings"]
    assert "Y0" in mapping_payload["mappings"]

    check_result = PrototypeService(str(isolated_env)).check(str(project))
    assert check_result.passed is True, check_result.errors
    assert check_result.errors == []
    assert check_result.warnings == []

    cli_check = runner.invoke(cli, ["-w", str(isolated_env), "prototype", "check", "--pid", pid])
    assert cli_check.exit_code == 0, cli_check.output

    bundled = runner.invoke(cli, ["-w", str(isolated_env), "prototype", "bundle", "--pid", pid])
    assert bundled.exit_code == 0, bundled.output
    archived = runner.invoke(
        cli, ["-w", str(isolated_env), "prototype", "archive", "--pid", pid, "--version", "v1"]
    )
    assert archived.exit_code == 0, archived.output

    bundle_out = project / "03_HMI设计" / "HMI原型设计.html"
    archive_out = project / "03_HMI设计" / "HMI原型设计_v1_历史备份.html"
    assert bundle_out.is_file() and archive_out.is_file()
    assert bundle_out.read_bytes() == archive_out.read_bytes()
    assert b"Inlined styles.css" in bundle_out.read_bytes()
    assert b"Inlined script.js" in bundle_out.read_bytes()
    assert html_file.read_bytes() == original_html

    # Negative check: re-initializing must refuse to overwrite existing prototype files.
    refused = runner.invoke(
        cli, ["-w", str(isolated_env), "prototype", "init", "--pid", pid, "--template", "industrial-hmi"]
    )
    assert refused.exit_code != 0
    assert html_file.read_bytes() == original_html


def test_bundled_plc_starter_respects_spec_vault_guard_and_generates_valid_assets(
    isolated_env: Path, tmp_path: Path
) -> None:
    runner = CliRunner()

    listed = runner.invoke(cli, ["-w", str(isolated_env), "template", "list"])
    assert listed.exit_code == 0, listed.output
    assert "plc-starter" in listed.output and "python-starter" in listed.output

    # Specialist modes, non-Siemens vendors, and `plc init` must not silently fall back to Siemens plc-starter.
    assert get_template_name("plc", "shared-library", available=["plc-starter"]) == "plc-shared-library"
    assert get_template_name("plc", "test-suite", available=["plc-starter"]) == "plc-test-suite"
    assert (
        get_template_name("plc", "standard-project", available=["plc-starter"], plc_vendor="Mitsubishi")
        == "plc-standard-project"
    )
    assert (
        get_template_name("plc", "standard-project", available=["plc-starter"], plc_vendor="Siemens")
        == "plc-starter"
    )
    specialist = runner.invoke(
        cli, ["-w", str(isolated_env), "plc", "init", "DJ-2099-942", "--name", "Specialist"]
    )
    assert specialist.exit_code != 0
    assert "plc-standard-project" in specialist.output

    # Guard preserved: without a readable external spec vault, `project create --stack plc` refuses.
    blocked = runner.invoke(
        cli,
        ["-w", str(isolated_env), "project", "create", "--stack", "plc", "--id", "DJ-2099-943", "--name", "NoVault"],
    )
    assert blocked.exit_code != 0
    assert "规范登记表" in blocked.output and "spec vault show" in blocked.output
    assert list(isolated_env.iterdir()) == []

    # Configure a read-only synthetic external spec vault and verify vendor guard + Siemens creation.
    vault = tmp_path / "synthetic-spec-vault"
    vault.mkdir()
    (vault / "905_scl.md").write_text("---\nversion: 1.0.0\n---\n# Synthetic SCL Spec\n", encoding="utf-8")
    (vault / "spec_registry.json").write_text(
        json.dumps(
            {
                "schema_version": "spec-registry.v1",
                "specs": {
                    "LSP-905": {
                        "spec_id": "LSP-905",
                        "domain": "plc",
                        "lifecycle": "stable",
                        "version": "1.0.0",
                        "canonical_path": "905_scl.md",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    set_vault = runner.invoke(cli, ["-w", str(isolated_env), "spec", "vault", "set", str(vault)])
    assert set_vault.exit_code == 0, set_vault.output

    # Negative check: non-Siemens vendor must NOT silently receive Siemens SCL plc-starter assets.
    non_siemens = runner.invoke(
        cli,
        [
            "-w",
            str(isolated_env),
            "project",
            "create",
            "--stack",
            "plc",
            "--id",
            "DJ-2099-944",
            "--name",
            "MitsuLine",
            "--plc-vendor",
            "Mitsubishi",
        ],
    )
    assert non_siemens.exit_code != 0
    assert "Mitsubishi" in non_siemens.output and "Siemens" in non_siemens.output
    assert list(isolated_env.iterdir()) == []

    created = runner.invoke(
        cli,
        [
            "-w",
            str(isolated_env),
            "project",
            "create",
            "--stack",
            "plc",
            "--id",
            "DJ-2099-943",
            "--name",
            "StarterLine",
            "--plc-vendor",
            "Siemens",
            "--plc-model",
            "S7-1500",
        ],
    )
    assert created.exit_code == 0, created.output

    shown = runner.invoke(cli, ["-w", str(isolated_env), "project", "show", "DJ-2099-943", "--json"])
    assert shown.exit_code == 0, shown.output
    project_info = json.loads(shown.output)
    project_path = Path(project_info["path"])
    assert project_info["stack"] == "plc"
    assert (project_path / ".copier-answers.yml").is_file()
    plc_meta = json.loads((project_path / ".plc.json").read_text(encoding="utf-8"))
    assert plc_meta["name"] == "DJ-2099-943" and plc_meta["libraries"] == []

    # Starter I/O table parses cleanly via installed vartable parser.
    io_csv = project_path / "02_PLC程序" / "工程资产" / "io_points.csv"
    parsed = runner.invoke(
        cli, ["-w", str(isolated_env), "vartable", "parse", "--output-format", "json", str(io_csv)]
    )
    assert parsed.exit_code == 0, parsed.output
    parse_payload = json.loads(parsed.output)
    assert parse_payload["success"] is True and parse_payload["entry_count"] == 4

    # Starter SCL files pass SclLinter with 0 errors and 0 warnings, and ship no dangling .scltest.
    assert list(project_path.rglob("*.scltest")) == []
    for generated_file in project_path.rglob("*"):
        if generated_file.is_file():
            assert "GlobalVars_" not in generated_file.read_text(encoding="utf-8")

    linter = SclLinter()
    scl_files = sorted((project_path / "02_PLC程序" / "PLC_ST").rglob("*.scl"))
    assert len(scl_files) == 2
    for scl in scl_files:
        report = linter.lint_file(scl)
        assert report.is_clean and report.errors_count == 0 and report.warnings_count == 0, [
            (v.line_number, v.rule_id, v.severity, v.message) for v in report.violations
        ]


def test_plc_and_hmi_templates_are_sanitized_and_bom_free() -> None:
    templates_root = Path(auto_pm.__file__).resolve().parent / "templates"
    groups = ("plc", "industrial_hmi", "plc-starter")
    forbidden = (
        "DJ-2026-005",
        "WorkSpacePM",
        "01_Project自动化项目管理",
        ".trae/",
        "C:\\Users\\",
        "码垛机",
        "边框来料",
        "隔纸放料",
        "打胶送料",
        "塑钢带",
    )
    checked = 0
    for group in groups:
        group_dir = templates_root / group
        assert group_dir.is_dir(), f"Bundled template directory missing: {group_dir}"
        for path in sorted(group_dir.rglob("*")):
            if not path.is_file():
                continue
            checked += 1
            raw = path.read_bytes()
            assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {path}"
            text = raw.decode("utf-8")
            for token in forbidden:
                assert token not in text, f"Forbidden legacy/private token {token!r} found in {path}"
    assert checked == 13
