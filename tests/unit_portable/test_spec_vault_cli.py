"""The CLI selects one shared vault and keeps its documents read-only."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner, Result

from auto_pm.domain.spec.core.vault import LEGACY_VAULT_DIR
from auto_pm.ui.cli.spec import spec_group


def invoke(workspace: Path, *args: str) -> Result:
    return CliRunner().invoke(
        spec_group, list(args), obj=SimpleNamespace(workspace_root=str(workspace))
    )


def register(root: Path, spec_id: str) -> None:
    root.mkdir()
    (root / "规范.md").write_text(
        f"---\nspec_id: {spec_id}\ntitle: Example\nversion: '1.2'\nlifecycle: stable\n---\n测试正文。\n",
        encoding="utf-8",
    )
    registry = {
        "workspace_root": "X:/旧工程",
        "specs": {
            spec_id: {"canonical_path": "规范.md", "version": "1.2", "title": "Example"},
        },
    }
    (root / "spec_registry.json").write_text(
        json.dumps(registry, ensure_ascii=False), encoding="utf-8"
    )


@pytest.fixture
def locations(tmp_path, monkeypatch):
    home = tmp_path / "用户配置"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("APPDATA", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    a, b, vault = (tmp_path / name for name in ("工程甲", "工程乙", "Obsidian 规范"))
    a.mkdir()
    b.mkdir()
    register(vault, "SPEC-001")
    return a, b, vault


def test_select_read_report_clear(locations, tmp_path):
    a, b, vault = locations
    before = {p.name: p.read_bytes() for p in vault.iterdir()}
    assert invoke(a, "vault", "set", str(vault)).exit_code == 0
    for workspace in (a, b):
        status = invoke(workspace, "vault", "show", "--json")
        assert status.exit_code == 0, status.output
        assert json.loads(status.output)["root"] == str(vault)
        check = invoke(workspace, "check", "--check-id", "SHC-002", "--format", "json")
        assert check.exit_code == 0, check.output
        entry = json.loads(check.output)["check_results"][0]
        assert (
            entry["severity"] == "INFO"
            and "SPEC-001" in entry["message"]
            and "1.2" in entry["message"]
        )
        lint = invoke(workspace, "lint", "--format", "json")
        assert lint.exit_code == 0, lint.output
        assert json.loads(lint.output)["total"] == 0
        report = tmp_path / f"{workspace.name}-报告.json"
        result = invoke(workspace, "report", "--output", str(report), "--format", "json")
        assert result.exit_code == 0, result.output
        assert (
            json.loads(report.read_text(encoding="utf-8"))["specs"]["SPEC-001"]["version"] == "1.2"
        )
    no_output = invoke(b, "report")
    assert no_output.exit_code != 0 and "--output" in no_output.output
    inside = invoke(b, "report", "--output", str(vault / "report.md"))
    assert inside.exit_code != 0 and "规范库外" in inside.output, inside.output
    for args in (
        ("index",),
        ("frontmatter", "--fix"),
        ("check", "--fix"),
        ("sync",),
    ):
        result = invoke(b, *args)
        assert result.exit_code != 0 and "只读" in result.output, result.output
    assert {p.name: p.read_bytes() for p in vault.iterdir()} == before
    assert invoke(a, "vault", "clear").exit_code == 0
    status = invoke(b, "vault", "show", "--json")
    assert json.loads(status.output)["status"] == "unconfigured"


def test_explicit_config_registry_is_workspace_relative(locations, tmp_path):
    a, _, vault = locations
    assert invoke(a, "vault", "set", str(vault)).exit_code == 0
    custom = a / "custom"
    register(custom, "CUSTOM")
    config = tmp_path / "custom.yaml"
    config.write_text("registry_path: custom/spec_registry.json\n", encoding="utf-8")
    registry = custom / "spec_registry.json"
    data = json.loads(registry.read_text(encoding="utf-8"))
    data["specs"]["CUSTOM"]["canonical_path"] = "custom/missing.md"
    registry.write_text(json.dumps(data), encoding="utf-8")
    result = invoke(a, "lint", "--config", str(config), "-r", "path_drift", "--format", "json")
    assert result.exit_code == 1, result.output
    assert "CUSTOM" in json.loads(result.output)["lint_results"][0]["message"]


def test_legacy_report_requires_output_outside_library(locations):
    workspace, _, _ = locations
    library = workspace / LEGACY_VAULT_DIR
    register(library, "LEGACY")
    original = {p.name: p.read_bytes() for p in library.iterdir()}
    for args in ((), ("--output", str(library / "report.md"))):
        result = invoke(workspace, "report", *args)
        assert result.exit_code != 0 and "--output" in result.output
    assert {p.name: p.read_bytes() for p in library.iterdir()} == original
    output = workspace / "report.json"
    result = invoke(workspace, "report", "--format", "json", "--output", str(output))
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text(encoding="utf-8"))["specs"]["LEGACY"]["version"] == "1.2"


def test_orphan_lint_only_reports_shared_spec_candidates(locations):
    workspace, _, vault = locations
    assert invoke(workspace, "vault", "set", str(vault)).exit_code == 0
    (vault / "用户笔记.md").write_text("# 我的笔记\nspec_id: EXAMPLE", encoding="utf-8")
    hidden = vault / ".obsidian"
    hidden.mkdir()
    (hidden / "LSP-783.md").write_text("# 配置笔记", encoding="utf-8")
    domain = vault / "03_PLC自动化域"
    domain.mkdir()
    candidates = [domain / "旧规范.md", vault / "LSP-712.md", vault / "新规范.md"]
    for path in candidates[:2]:
        path.write_text("# 规范草稿", encoding="utf-8")
    candidates[2].write_text("---\nspec_id: CUSTOM\n---\n正文", encoding="utf-8")
    result = invoke(workspace, "lint", "--rule", "orphan_file", "--format", "json")
    rows = json.loads(result.output)["lint_results"]
    assert {Path(row["detail"]) for row in rows} == {p.relative_to(vault) for p in candidates}


def test_orphan_lint_skips_outside_link(locations, monkeypatch):
    workspace, _, vault = locations
    assert invoke(workspace, "vault", "set", str(vault)).exit_code == 0
    external = workspace / "outside.md"
    external.write_text("---\nspec_id: OUTSIDE\n---\n# 合成", encoding="utf-8")
    try:
        (vault / "LSP-887.md").symlink_to(external)
    except OSError as exc:
        pytest.skip(f"此环境未允许创建符号链接：{exc}")
    from auto_pm.domain.spec.core.scanner import SpecScanner

    read = SpecScanner.extract_frontmatter

    def read_inside(scanner, path):
        assert path.resolve().is_relative_to(vault)
        return read(scanner, path)

    monkeypatch.setattr(SpecScanner, "extract_frontmatter", read_inside)
    result = invoke(workspace, "lint", "--rule", "orphan_file", "--format", "json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["lint_results"] == []
