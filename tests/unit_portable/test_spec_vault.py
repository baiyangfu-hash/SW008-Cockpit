import hashlib
import json
from pathlib import Path

import pytest

from auto_pm.domain.spec.core.config import WorkspaceConfig
from auto_pm.domain.spec.core.registry import SpecRegistry
from auto_pm.domain.spec.core.vault import (
    LEGACY_VAULT_DIR,
    SpecDocumentError,
    SpecVaultError,
    bind_spec_vault,
    clear_spec_vault,
    inspect_vault_document,
    read_agent_spec_documents,
    read_vault_registry,
    resolve_spec_vault,
)
from auto_pm.domain.spec.services.check_svc import CheckService
from auto_pm.domain.spec.services.frontmatter_svc import FrontmatterService
from auto_pm.domain.spec.services.index_svc import IndexService
from auto_pm.domain.spec.services.report_svc import ReportService


@pytest.fixture
def project(tmp_path, monkeypatch):
    cfg = tmp_path / "配置"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setenv("APPDATA", str(cfg))
    monkeypatch.setattr(Path, "home", lambda: cfg)
    project = tmp_path / "合成工程 甲"
    project.mkdir()
    return project


def registry(root, specs, **metadata):
    root.mkdir(exist_ok=True)
    (root / "spec_registry.json").write_text(json.dumps({"specs": specs, **metadata}), encoding="utf-8")


def test_bound_vault_reads_old_absolute_and_relative_paths_and_rejects_escape(project, tmp_path):
    root = tmp_path / "任意名 规范库"
    canonical = rf"D:\旧工程\{LEGACY_VAULT_DIR}\任意.md"
    registry(root, [{"spec_id": "LSP-901", "version": "V1.2.0", "canonical_path": canonical}],
             workspace_root="D:/旧工程")
    document = root / "任意.md"
    document.write_text("# 合成资料", encoding="utf-8")
    vault = bind_spec_vault(root)
    assert resolve_spec_vault(project).root == root
    for path in (canonical, f"{LEGACY_VAULT_DIR}/任意.md", "任意.md", str(document)):
        assert vault.resolve_document(path) == document
    for path in ("../外部.md", rf"E:\其他\{LEGACY_VAULT_DIR}\任意.md", "D:任意.md"):
        with pytest.raises(SpecVaultError):
            vault.resolve_document(path)
    info = read_vault_registry(vault)["specs"]["LSP-901"]
    assert inspect_vault_document(vault, "LSP-901", info) == (document, None)
    old = project / LEGACY_VAULT_DIR
    registry(old, {})
    root.rename(tmp_path / "库已移动")
    assert resolve_spec_vault(project).status() == "unreadable"
    with pytest.raises(SpecVaultError):
        bind_spec_vault(tmp_path / "坏库")
    assert resolve_spec_vault(project).bound
    clear_spec_vault()
    clear_spec_vault()
    fallback = resolve_spec_vault(project)
    assert not fallback.bound and fallback.root == old and fallback.status() == "ready"


@pytest.mark.parametrize(("content", "status"), [
    ("", "missing_document"),
    ("---\nversion: V1.2.0\n---\n", "missing_document"),
    ("---\nversion: unknown\n---\n合成", "unknown_version"),
    ("---\nversion: V2.0.0\n---\n合成", "version_mismatch"),
    ("---\nspec_id: 其他\n---\n合成", "id_mismatch"),
])
def test_declared_document_values(project, tmp_path, content, status):
    root = tmp_path / "库"
    entry = {"version": "V1.2.0", "canonical_path": "任意.md"}
    registry(root, {"LSP-901": entry})
    (root / "任意.md").write_text(content, encoding="utf-8")
    vault = bind_spec_vault(root)
    with pytest.raises(SpecDocumentError) as raised:
        inspect_vault_document(vault, "LSP-901", entry)
    assert raised.value.status == status
    result = CheckService(project).run(["SHC-002"])
    assert result.error_count == 1 and "LSP-901" in result.results[0].message


def test_services_guard_bound_files_and_explicit_overrides(project, tmp_path):
    root = tmp_path / "只读规范库"
    entry = {"canonical_path": "folder/随意.md", "version": "V1.0.0"}
    registry(root, {"LSP-901": entry})
    document = root / entry["canonical_path"]
    document.parent.mkdir()
    body = "# 合成规范\n"
    document.write_text(body, encoding="utf-8")
    bind_spec_vault(root)
    frontmatter = FrontmatterService(project)
    items = frontmatter.preview()
    assert len(items) == 1 and items[0].file_path == document
    with pytest.raises(SpecVaultError):
        frontmatter.apply(items)
    with pytest.raises(SpecVaultError):
        IndexService(project).run()
    check = CheckService(project)
    assert check.run(["SHC-002"]).info_count == 1
    with pytest.raises(SpecVaultError):
        check.run(["SHC-002"], auto_fix=True)
    with pytest.raises(SpecVaultError):
        SpecRegistry(project).save()
    reports = ReportService(project)
    with pytest.raises(SpecVaultError):
        reports.generate()
    with pytest.raises(SpecVaultError):
        reports.generate(output_path=document)
    external = tmp_path / "库外报告.md"
    external.hardlink_to(document)
    reports.generate(output_path=external)
    assert external.read_text(encoding="utf-8") != body
    # 显式配置使用自己的登记表，仍保护所选库中的文件。
    custom_root = project / "custom"
    registry(custom_root, {"LSP-901": {**entry, "canonical_path": str(document)}})
    cfg = WorkspaceConfig(project, registry_path="custom/spec_registry.json", use_spec_vault=False)
    custom = FrontmatterService(project, cfg)
    with pytest.raises(SpecVaultError):
        custom.apply(custom.preview())
    alias = custom_root / "文档副本.md"
    alias.hardlink_to(document)
    registry(custom_root, {"LSP-901": {**entry, "canonical_path": str(alias)}})
    custom = FrontmatterService(project, cfg)
    assert custom.apply(custom.preview()).modified_count == 1
    assert alias.read_text(encoding="utf-8").startswith("---")
    assert document.read_text(encoding="utf-8") == body


def test_vault_rejects_symlink_outside(project, tmp_path):
    root = tmp_path / "库"
    registry(root, {})
    outside = tmp_path / "外部文件.md"
    outside.write_text("合成", encoding="utf-8")
    try:
        (root / "链接.md").symlink_to(outside)
    except OSError:
        pytest.skip("当前系统未授予创建符号链接的权限")
    vault = bind_spec_vault(root)
    with pytest.raises(SpecVaultError):
        vault.resolve_document("链接.md")
    with pytest.raises(SpecVaultError):
        ReportService(project).generate(output_path=root / "链接.md")
    assert (root / "链接.md").is_symlink()
    with pytest.raises(SpecVaultError):
        vault.resolve_document("库/链接.md")
    (root / "有效.md").write_text("正文", encoding="utf-8")
    (root / "库").symlink_to(root / "不存在", target_is_directory=True)
    with pytest.raises(SpecVaultError):
        vault.resolve_document("库/有效.md")


@pytest.mark.parametrize(("name", "canonical", "relative"), [
    ("flat", "docs/989.md", "docs/989.md"),
    ("retained", "10_demo/docs/989.md", "10_demo/docs/989.md"),
    ("10_demo", "10_demo/docs/989.md", "docs/989.md"),
    ("10_demo", r"10_demo\docs\989.md", "10_demo/docs/989.md"),
])
def test_bound_document_layout_and_digest(project, tmp_path, name, canonical, relative):
    root = tmp_path / name
    entry = {"version": "V1.0.0", "lifecycle": "stable", "canonical_path": canonical}
    registry(root, {"SYN-989": entry})
    path = root / relative
    path.parent.mkdir(parents=True)
    body = b"---\nspec_id: SYN-989\nversion: V1.0.0\n---\nExample.\n"
    path.write_bytes(body)
    vault = bind_spec_vault(root)
    assert inspect_vault_document(vault, "SYN-989", entry) == (path, "V1.0.0")
    sources = (("SYN-989", str(path), "V1.0.0"),)
    expected = (("SYN-989", hashlib.sha256(body).hexdigest()),)
    assert read_agent_spec_documents(project, sources, expected_sha256=expected)[0]["sha256"] == expected[0][1]
    path.write_bytes(body.replace(b"Example.", b"Example!"))
    with pytest.raises(SpecVaultError, match="SHA256"):
        read_agent_spec_documents(project, sources, expected_sha256=expected)
    assert resolve_spec_vault(project) == vault
    assert read_vault_registry(vault)["specs"]["SYN-989"] == entry


def test_bound_document_never_guesses_another_root(project, tmp_path):
    root = tmp_path / "10_demo"
    registry(root, {})
    vault = bind_spec_vault(root)
    short = root / "docs/989.md"
    short.parent.mkdir()
    short.write_bytes(b"short")
    direct = root / "10_demo/docs/989.md"
    assert vault.resolve_document(str(direct)) == direct
    assert vault.resolve_document("10_Demo/docs/989.md") != short
    for invalid in ("10_demo/../989.md", r"10_demo\docs/..\989.md", "10_demo/10_demo/docs/989.md"):
        with pytest.raises(SpecVaultError):
            vault.resolve_document(invalid)
    direct.parent.mkdir(parents=True)
    direct.write_bytes(b"direct")
    with pytest.raises(SpecVaultError):
        vault.resolve_document("10_demo/docs/989.md")
    assert vault.resolve_document(str(direct)) == direct
    assert resolve_spec_vault(project) == vault


def test_bound_document_requires_confirmed_absence(project, tmp_path, monkeypatch):
    root = tmp_path / "10_demo"
    registry(root, {})
    vault = bind_spec_vault(root)
    (root / "989.md").write_bytes(b"short")
    original = Path.lstat

    def denied(path):
        if path == root / "10_demo":
            raise PermissionError("unreadable")
        return original(path)

    monkeypatch.setattr(Path, "lstat", denied)
    with pytest.raises(SpecVaultError):
        vault.resolve_document("10_demo/989.md")
