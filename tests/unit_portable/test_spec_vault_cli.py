"""The CLI selects one shared vault and keeps its documents read-only."""

import hashlib
import json
import os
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


def browse(workspace: Path, *args: str) -> Result:
    """Invoke the registered command and check the whole isolated profile, vault and workspace."""
    from auto_pm.ui.cli.__main__ import cli

    def snapshot():
        return {
            p.relative_to(workspace.parent): (
                p.lstat().st_mtime_ns,
                p.readlink() if p.is_symlink() else p.read_bytes() if p.is_file() else None,
            )
            for p in workspace.parent.rglob("*")
        }

    before = snapshot()
    result = CliRunner().invoke(cli, ["-w", str(workspace), "spec", "vault", "read", *args])
    assert snapshot() == before
    return result


def test_read_selected_markdown_by_id_across_workspaces(locations, monkeypatch):
    from auto_pm.app_context import AppContext

    a, b, vault = locations
    original = b"\xef\xbb\xbf---\r\nspec_id: SPEC-001\r\nversion: 19.10\r\n---\r\n"
    original += ("# 合成规则\r\n\r\n" + "[red]按原文显示[/red]\t" * 300 + "\r\n末行").encode()
    (vault / "规范.md").write_bytes(original)
    entry = {"spec_id": "SPEC-001", "version": "V19.10", "canonical_path": "规范.md"}
    (vault / "spec_registry.json").write_text(json.dumps({"specs": [entry]}), encoding="utf-8")
    assert invoke(a, "vault", "set", str(vault)).exit_code == 0
    source = hashlib.sha256(os.fsencode(os.path.normcase(str(vault.resolve())))).hexdigest()[:16]
    digest = hashlib.sha256(original).hexdigest()
    text = original.decode("utf-8-sig")

    def unexpected_context(*args, **kwargs):
        pytest.fail("Library browsing must not initialize the application or its ledger")

    monkeypatch.setattr(AppContext, "__init__", unexpected_context)
    plain = browse(a, "SPEC-001")
    assert plain.exit_code == 0 and not plain.stderr, plain.output
    assert plain.stdout.endswith(text.replace("\r\n", "\n"))
    for part in ("SPEC-001", "V19.10", source, "规范.md", digest, "未判断工程适用性", "不构成正式采用或工单授权"):
        assert part in plain.stdout
    structured = browse(b, "SPEC-001", "--json")
    assert structured.exit_code == 0 and not structured.stderr, structured.output
    assert json.loads(structured.stdout) == {
        "spec_id": "SPEC-001", "version": "V19.10", "document_version": "19.10",
        "source": "external", "source_id": source, "relative_path": "规范.md",
        "sha256": digest, "text": text, "read_only": True,
        "project_applicability": "not_evaluated", "adoption_granted": False, "execution_granted": False,
    }


def test_read_requires_selected_source_and_does_not_cache(locations):
    a, b, vault = locations
    register(a / LEGACY_VAULT_DIR, "SPEC-001")
    missing = browse(a, "SPEC-001")
    assert missing.exit_code == 1 and not missing.stdout and "spec vault set" in missing.stderr
    assert invoke(a, "vault", "set", str(vault)).exit_code == 0
    first = json.loads(browse(a, "SPEC-001", "--json").stdout)
    other = b / "另一份"
    register(other, "SPEC-001")
    assert invoke(a, "vault", "set", str(other)).exit_code == 0
    second = json.loads(browse(a, "SPEC-001", "--json").stdout)
    assert first["sha256"] == second["sha256"] and first["source_id"] != second["source_id"]
    (other / "规范.md").write_text("只有登记表记录版本的旧正文。", encoding="utf-8")
    changed = json.loads(browse(a, "SPEC-001", "--json").stdout)
    assert changed["document_version"] is None and changed["version"] == "1.2"
    assert changed["sha256"] != second["sha256"] and changed["text"] == "只有登记表记录版本的旧正文。"
    other.rename(b / "已移走")
    offline = browse(a, "SPEC-001", "--json")
    assert offline.exit_code == 1 and not offline.stdout and "登记表" in offline.stderr


@pytest.mark.parametrize("redirect", ["root", "registry"])
def test_read_never_follows_a_redirected_library_or_external_registry(locations, redirect):
    a, b, vault = locations
    assert invoke(a, "vault", "set", str(vault)).exit_code == 0
    replacement = b / "其他规范库"
    register(replacement, "SPEC-001")
    target = vault if redirect == "root" else vault / "spec_registry.json"
    target.rename(target.with_name("原件"))
    try:
        if redirect == "root":
            target.symlink_to(replacement, target_is_directory=True)
        else:
            target.symlink_to(replacement / "spec_registry.json")
    except OSError as exc:
        pytest.skip(f"此环境未允许创建符号链接：{exc}")
    result = browse(a, "SPEC-001")
    assert result.exit_code == 1 and not result.stdout_bytes
    assert ("重定向" if redirect == "root" else "登记表") in result.stderr


@pytest.mark.parametrize(("case", "reason"), [
    ("unknown", "未登记"), ("filename", "未登记"), ("missing", "缺失"),
    ("no-version", "版本"), ("mismatch", "版本与登记表不符"), ("wrong-id", "编号与登记表不符"),
    ("duplicate", "登记表"), ("duplicate-version", "格式"), ("bad-header", "格式"),
    ("empty", "正文为空"), ("invalid-utf8", "编码"), ("control", "控制字符"),
    ("outside", "路径越界"), ("link", "路径越界"), ("not-markdown", "Markdown"),
])
def test_read_rejects_invalid_sources_without_partial_output(locations, case, reason):
    a, _, vault = locations
    assert invoke(a, "vault", "set", str(vault)).exit_code == 0
    path = vault / "规范.md"
    registry = vault / "spec_registry.json"
    entry = {"spec_id": "SPEC-001", "version": "1.2", "canonical_path": path.name}
    key = {"unknown": "SPEC-00", "filename": path.name}.get(case, "SPEC-001")
    if case == "missing":
        path.unlink()
    elif case == "no-version":
        del entry["version"]
    elif case == "mismatch":
        path.write_bytes(b"---\nversion: 1.20\n---\nSECRET")
    elif case == "wrong-id":
        path.write_bytes(b"---\nid: OTHER\n---\nSECRET")
    elif case == "duplicate-version":
        path.write_bytes(b"---\nversion: 9.9\nversion: 1.2\n---\nSECRET")
    elif case == "bad-header":
        path.write_bytes(b"---\nspec_id: SPEC-001\nSECRET")
    elif case == "empty":
        path.write_bytes(b"---\nversion: 1.2\n---\n  ")
    elif case == "invalid-utf8":
        path.write_bytes(b"SECRET\xff")
    elif case == "control":
        path.write_bytes(b"SECRET\x1b[2J")
    elif case in ("outside", "link"):
        outside = a / "outside.md"
        outside.write_bytes(b"SECRET")
        if case == "link":
            path.unlink()
            try:
                path.symlink_to(outside)
            except OSError as exc:
                pytest.skip(f"此环境未允许创建符号链接：{exc}")
        else:
            entry["canonical_path"] = "../" + a.name + "/outside.md"
    elif case == "not-markdown":
        entry["canonical_path"] = "extra.txt"
        (vault / "extra.txt").write_bytes(b"SECRET")
    entries = [entry, entry] if case == "duplicate" else [entry]
    registry.write_text(json.dumps({"specs": entries}), encoding="utf-8")
    result = browse(a, key, "--json")
    assert result.exit_code == 1 and not result.stdout_bytes, result.output
    assert reason in result.stderr and "SECRET" not in result.stderr and "测试正文" not in result.stderr


@pytest.mark.parametrize(("style", "marker", "end"), [
    pytest.param("|", "---", "...", id="literal-dashes"),
    pytest.param(">-", "...", "---", id="folded-dots"),
])
@pytest.mark.parametrize(("spec_id", "version", "error"), [
    pytest.param("SPEC-001", "1.2", "", id="matching"),
    pytest.param("OTHER", "1.2", "正文编号与登记表不符", id="id-conflict"),
    pytest.param("SPEC-001", "1.20", "正文版本与登记表不符", id="version-conflict"),
])
def test_read_indented_frontmatter_markers(locations, style, marker, end, spec_id, version, error):
    workspace, _, vault = locations
    text = (
        f"---\ndescription: {style}\n  第一行\n  {marker}\n  末行\n"
        f"spec_id: {spec_id}\nversion: '{version}'\n{end}  \n# 合成正文\n"
    )
    (vault / "规范.md").write_bytes(text.encode())
    assert invoke(workspace, "vault", "set", str(vault)).exit_code == 0
    result = browse(workspace, "SPEC-001", "--json")
    if error:
        assert result.exit_code == 1 and not result.stdout_bytes
        assert error in result.stderr and "合成正文" not in result.stderr
        return
    assert result.exit_code == 0 and not result.stderr, result.output
    data = json.loads(result.stdout)
    assert data["spec_id"] == spec_id and data["document_version"] == data["version"] == version
    assert data["text"] == text and data["sha256"] == hashlib.sha256(text.encode()).hexdigest()


@pytest.mark.parametrize("header", ["", "---\nspec_id: SPEC-001\n---\n"], ids=["plain", "id-only"])
def test_read_registry_version_without_document_version(locations, header):
    workspace, _, vault = locations
    text = header + "# 仅登记表记录版本\n"
    (vault / "规范.md").write_bytes(text.encode())
    assert invoke(workspace, "vault", "set", str(vault)).exit_code == 0
    result = browse(workspace, "SPEC-001", "--json")
    assert result.exit_code == 0 and not result.stderr, result.output
    data = json.loads(result.stdout)
    assert data["version"] == "1.2" and data["document_version"] is None and data["text"] == text
