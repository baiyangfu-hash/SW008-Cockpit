"""Real synthetic package, archive, and interruption regression cases."""

import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from auto_pm.application.delivery.archive_manager import ArchiveManager
from auto_pm.application.delivery.constants import (
    ARCHIVE_MANIFEST_FILENAME,
    DIR_ARCHIVE,
    DIR_DELIVERY,
    DIR_EXECUTABLE,
    DIR_RELEASE_NOTES,
)
from auto_pm.application.delivery.delivery_service import DeliveryService
from auto_pm.application.delivery.verifier import DeliveryVerifier


def put(path: Path, value: bytes = b"sample") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)
    return path


def service(root):
    svc = DeliveryService(root)
    # Use the real verifier with scaled payload sizes in the synthetic engineering project.
    svc._verifier = DeliveryVerifier(
        {
            "total_min_files": 1,
            "zip_min_mb": 0,
            "exe_min_mb": 0,
            "delivery_min_files": 1,
            "internal_min_files": 0,
        }
    )
    return svc


def contents(path):
    with zipfile.ZipFile(path) as z:
        assert z.testzip() is None
        return {n: z.read(n) for n in z.namelist()}


def test_package_uses_only_current_selection_preserves_history_and_private_files(tmp_path):
    root = tmp_path / DIR_DELIVERY
    svc = service(tmp_path)
    put(root / DIR_EXECUTABLE / "controller.exe", b"v1")
    put(root / DIR_EXECUTABLE / "_internal" / "base_library.zip")
    put(root / DIR_EXECUTABLE / ".auto-pm" / "card.json")
    put(root / ".auto-pm" / "private.json")
    put(root / "private-notes.txt")
    put(root / "old-customer-backup.zip")
    put(root / DIR_ARCHIVE / "Legacy_V0_20201010.zip")
    put(root / "README.md")
    put(root / DIR_RELEASE_NOTES / "1_更新说明.md")
    put(root / DIR_RELEASE_NOTES / "2_更新说明.md")
    put(root / "附件" / "接线.pdf")
    arg = {"product_name": "Panel", "include_files": ("附件/接线.pdf",)}
    first = svc.package("1", **arg)
    assert first["success"], first
    first_zip = Path(first["zip_path"])
    original = first_zip.read_bytes()
    expected = {
        f"{DIR_EXECUTABLE}/controller.exe": b"v1",
        f"{DIR_EXECUTABLE}/_internal/base_library.zip": b"sample",
        f"{DIR_RELEASE_NOTES}/1_更新说明.md": b"sample",
        "README.md": b"sample",
        "附件/接线.pdf": b"sample",
    }
    assert contents(first_zip) == expected
    put(root / DIR_EXECUTABLE / "controller.exe", b"v2")
    second = svc.package("2", **arg)
    assert second["success"], second
    second_zip = Path(second["zip_path"])
    del expected[f"{DIR_RELEASE_NOTES}/1_更新说明.md"]
    expected[f"{DIR_RELEASE_NOTES}/2_更新说明.md"] = b"sample"
    expected[f"{DIR_EXECUTABLE}/controller.exe"] = b"v2"
    assert contents(second_zip) == expected
    assert (root / DIR_ARCHIVE / first_zip.name).read_bytes() == original
    assert (root / "old-customer-backup.zip").read_bytes() == b"sample"
    assert (root / DIR_ARCHIVE / "Legacy_V0_20201010.zip").read_bytes() == b"sample"


@pytest.mark.parametrize(
    "name",
    (
        "../other",
        ".auto-pm/requirement.json",
        "archive/old.zip",
        "old.zip",
        r"C:\outside.txt",
        r"\network\outside.txt",
    ),
)
def test_prepared_package_survives_invalid_selection(tmp_path, name):
    svc = service(tmp_path)
    root = tmp_path / DIR_DELIVERY
    put(root / DIR_EXECUTABLE / "controller.exe")
    pkg = svc.package("1")
    assert pkg["success"]
    live = Path(pkg["zip_path"])
    before = live.read_bytes()
    assert not svc.package("1", include_files=(name,))["success"]
    assert live.read_bytes() == before
    assert not (root / DIR_ARCHIVE).exists()


def test_bad_zip_and_interrupted_write_preserve_accepted_package(tmp_path, monkeypatch):
    svc = service(tmp_path)
    root = tmp_path / DIR_DELIVERY
    executable = put(root / DIR_EXECUTABLE / "controller.exe")
    pkg = svc.package("1")
    live = Path(pkg["zip_path"])
    before = live.read_bytes()
    executable.unlink()
    rejected = svc.package("1")
    assert not rejected["success"] and "CHK-003" in rejected["report"]
    put(executable, b"new sample")

    def fail(*args, **kwargs):
        raise OSError("injected interrupted write")

    monkeypatch.setattr(zipfile.ZipFile, "write", fail)
    interrupted = svc.package("1")
    assert not interrupted["success"] and "interrupted write" in interrupted["message"]
    assert live.read_bytes() == before
    assert not (root / DIR_ARCHIVE).exists()


def test_only_verifying_empty_project_has_no_side_effect(tmp_path):
    assert not service(tmp_path).package("1", verify_only=True)["success"]
    assert list(tmp_path.iterdir()) == []


def test_build_and_package_use_same_version_selection(tmp_path):
    dist = tmp_path / "dist" / "sim"
    exe = put(dist / "sim.exe", b"first")
    put(dist / "_internal" / "dependency.zip")
    put(dist / ".auto-pm" / "implementation-card")
    put(tmp_path / "CHANGELOG.md", b"## [1]\n")
    put(tmp_path / DIR_RELEASE_NOTES / "1_更新说明.md")
    svc = service(tmp_path)

    def build(version):
        result = svc.build(version, skip_pyinstaller=True, auto_package=True, product_name="sim")
        assert result["success"], result
        return Path(result["package_result"]["zip_path"])

    first = build("1")
    old = first.read_bytes()
    put(exe, b"second")
    put(tmp_path / DIR_RELEASE_NOTES / "2_更新说明.md")
    second = build("2")
    payload = contents(second)
    assert payload[f"{DIR_EXECUTABLE}/sim.exe"] == b"second"
    assert f"{DIR_RELEASE_NOTES}/2_更新说明.md" in payload
    assert all("implementation-card" not in n and "1_更新" not in n for n in payload)
    archive = tmp_path / DIR_DELIVERY / DIR_ARCHIVE
    assert (archive / first.name).read_bytes() == old
    directories = ArchiveManager(tmp_path).list_archives("delivery")
    assert len(directories) == 1
    assert (Path(directories[0]["path"]) / DIR_EXECUTABLE / "sim.exe").read_bytes() == b"first"


def test_links_cannot_introduce_external_assets(tmp_path):
    stage = tmp_path / DIR_DELIVERY
    private = put(tmp_path / "private" / "data.txt", b"private sample")
    put(stage / DIR_EXECUTABLE / "controller.exe")

    def link_directory(link):
        if os.name == "nt":
            # Directory junctions work on Windows without the file-symlink privilege.
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(private.parent)],
                check=True,
                capture_output=True,
            )
        else:
            link.symlink_to(private.parent, target_is_directory=True)

    link_directory(stage / DIR_EXECUTABLE / "linked")
    result = service(tmp_path).package("1")
    assert not result["success"]
    assert not list(stage.glob("*.zip"))
    source = tmp_path / "dist"
    source.mkdir()
    put(source / "sim.exe")
    link_directory(source / "linked")
    assert not service(tmp_path).build("1", skip_pyinstaller=True, dist_dir=source)["success"]


def test_clean_filters_one_category_and_preserves_index_unknowns_and_latest(tmp_path):
    svc = service(tmp_path)
    archive = tmp_path / DIR_DELIVERY / DIR_ARCHIVE
    legacy = put(archive / "historical-name.zip")
    index = put(
        archive / ARCHIVE_MANIFEST_FILENAME,
        b"| historical-name.zip | 2 | date | size | 3 | shipped |\n",
    )
    managed = []
    for version in ("1", "2"):
        live = put(archive.parent / f"Panel_V{version}_20250101.zip")
        managed.append(svc._archive.archive_package(version, "3", package_path=live))
    manifest_before = index.read_bytes()
    untouched = [
        legacy,
        put(archive / "foreign.zip"),
        put(archive / "notes.txt"),
        put(archive / "unknown-directory" / "note.md"),
    ]
    metadata = "| 操作人 | auto-pm delivery |\n".encode()
    dirs = [
        put(archive / name / "archive_info.md", metadata).parent
        for name in ("V1_20250101", "V2_20250102")
    ]
    for old, new in [managed, dirs]:
        os.utime(old, (100, 100))
        os.utime(new, (200, 200))
    for kind, entries in (("package", managed), ("delivery", dirs)):
        assert {Path(a["path"]) for a in svc._archive.list_archives(kind)} == (
            set(entries) | ({legacy} if kind == "package" else set())
        )
        preview = svc._archive.clean_archives(kind, keep=1, dry_run=True)
        assert preview == [entries[0]] and entries[0].exists()
        assert svc._archive.clean_archives(kind, keep=1) == preview
        assert not entries[0].exists() and entries[1].exists()
        assert svc._archive.clean_archives(kind, keep=1, dry_run=True) == []
    assert all(p.read_bytes() == b"sample" for p in untouched)
    assert index.read_bytes() == manifest_before
    with pytest.raises(ValueError):
        svc._archive.clean_archives("package", keep=-1)


def test_repeated_same_version_preserves_both_generations_and_unknown_archives(tmp_path):
    svc = service(tmp_path)
    root = tmp_path / DIR_DELIVERY
    exe = put(root / DIR_EXECUTABLE / "panel.exe", b"1")
    live = Path(svc.package("1")["zip_path"])
    first = live.read_bytes()
    foreign = put(root / DIR_ARCHIVE / live.name, b"existing historical artifact")
    put(exe, b"2")
    assert svc.package("1")["success"]
    second = live.read_bytes()
    put(exe, b"3")
    assert svc.package("1")["success"]
    manifest = (root / DIR_ARCHIVE / ARCHIVE_MANIFEST_FILENAME).read_bytes()
    assert svc.package("1")["success"]
    assert (root / DIR_ARCHIVE / ARCHIVE_MANIFEST_FILENAME).read_bytes() == manifest
    assert foreign.read_bytes() == b"existing historical artifact"
    assert {p.read_bytes() for p in (root / DIR_ARCHIVE).glob("*.zip")} == {
        foreign.read_bytes(),
        first,
        second,
    }

    archived = set((root / DIR_ARCHIVE).glob("*.zip")) - {foreign}
    preview = svc._archive.clean_archives("package", keep=0, dry_run=True)
    assert set(preview) == archived
    assert svc._archive.clean_archives("package", keep=0) == preview
    assert set((root / DIR_ARCHIVE).glob("*.zip")) == {foreign}
    assert foreign.read_bytes() == b"existing historical artifact"
    assert (root / DIR_ARCHIVE / ARCHIVE_MANIFEST_FILENAME).read_bytes() == manifest
    assert live.is_file()
    # The text manifest keeps its history, but must never assign ownership of a new file.
    put(preview[0], first)
    assert svc._archive.clean_archives("package", keep=0) == []
    assert preview[0].read_bytes() == first


def test_busy_staging_preserves_live_package_and_failed_build_preserves_staging(tmp_path):
    svc = service(tmp_path)
    root = tmp_path / DIR_DELIVERY
    staged = put(root / DIR_EXECUTABLE / "sim.exe", b"v1")
    live = Path(svc.package("1")["zip_path"])
    expected = live.read_bytes()
    with svc._archive.mutation_lock():
        assert not svc.package("2")["success"]
    dist = tmp_path / "dist" / "sim"
    put(dist / "sim.exe", b"broken")
    svc._verifier = DeliveryVerifier()  # synthetic binary is too small for a release
    assert not svc.build("2", product_name="sim", skip_pyinstaller=True, auto_package=True)[
        "success"
    ]
    assert staged.read_bytes() == b"v1"
    assert live.read_bytes() == expected
    assert not (root / DIR_ARCHIVE).exists()


def test_legacy_delivery_restore_preserves_manually_staged_attachment(tmp_path):
    root = tmp_path / DIR_DELIVERY
    live = put(root / "drawing.txt", b"current drawing")
    saved = put(root / DIR_ARCHIVE / "V1_20250101" / "drawing.txt", b"old drawing")
    assert not ArchiveManager(tmp_path).restore_delivery("V1")
    assert live.read_bytes() == b"current drawing"
    assert saved.read_bytes() == b"old drawing"


def test_replaced_registered_archive_is_visible_but_preserved(tmp_path):
    mgr = ArchiveManager(tmp_path)
    source = put(tmp_path / DIR_DELIVERY / "Panel_V1_20250101.zip", b"owned")
    archived = mgr.archive_package("1", "2", package_path=source)
    put(archived, b"manual replacement")
    assert {Path(row["path"]) for row in mgr.list_archives("package")} == {archived}
    assert mgr.clean_archives("package", keep=0, dry_run=True) == []
    assert mgr.clean_archives("package", keep=0) == []
    assert archived.read_bytes() == b"manual replacement"


def test_restore_preserves_current_outputs_with_unknown_version(tmp_path):
    root = tmp_path / DIR_DELIVERY
    live = put(root / DIR_EXECUTABLE / "panel.exe", b"current")
    notes = put(root / "README.md", b"documentation without version")
    snapshot = root / DIR_ARCHIVE / "VV1_20250101"
    old = put(snapshot / DIR_EXECUTABLE / "panel.exe", b"old")
    put(snapshot / "README.md", b"## [1]")
    assert not ArchiveManager(tmp_path).restore_delivery("V1")
    assert (
        live.read_bytes() == b"current" and notes.read_bytes() == b"documentation without version"
    )
    assert old.read_bytes() == b"old" and (snapshot / "README.md").read_bytes() == b"## [1]"


def test_unregistered_live_zip_is_neither_replaced_nor_adopted_by_cleanup(tmp_path):
    svc = service(tmp_path)
    root = tmp_path / DIR_DELIVERY
    put(root / DIR_EXECUTABLE / "panel.exe")
    older = put(root / "Panel_Vother_20240201.zip", b"customer backup")
    live = Path(svc.package("1", product_name="Panel")["zip_path"])
    assert older.read_bytes() == b"customer backup"
    put(live, b"customer replacement")
    assert not svc.package("1", product_name="Panel")["success"]
    assert svc.package("2", product_name="Panel")["success"]
    assert svc._archive.clean_archives("package", keep=0) == []
    assert live.read_bytes() == b"customer replacement" and older.read_bytes() == b"customer backup"


def test_busy_zip_can_be_retried_after_replacing_process_releases_file(tmp_path, monkeypatch):
    root = tmp_path / DIR_DELIVERY
    exe = put(root / DIR_EXECUTABLE / "panel.exe", b"before")
    svc = service(tmp_path)
    live = Path(svc.package("1")["zip_path"])
    old = live.read_bytes()
    index = root / ".auto-pm-managed-packages.json"
    before_index = index.read_bytes()
    put(exe, b"after")
    original_replace = Path.replace

    def busy(source, target):
        if target == live:
            raise PermissionError("simulated Windows sharing violation")
        return original_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", busy)
        failure = svc.package("1")
        assert not failure["success"] and "sharing violation" in failure["message"]
    assert live.read_bytes() == old and index.read_bytes() == before_index
    assert service(tmp_path).package("1")["success"]
    assert contents(live)[f"{DIR_EXECUTABLE}/panel.exe"] == b"after"
    assert (root / DIR_ARCHIVE / live.name).read_bytes() == old
    assert len(list((root / DIR_ARCHIVE).glob("*.zip"))) == 1


@pytest.mark.parametrize("renamed", [False, True])
def test_aborted_switch_recovers_receipt_from_live_bytes(tmp_path, monkeypatch, renamed):
    root = tmp_path / DIR_DELIVERY
    exe = put(root / DIR_EXECUTABLE / "panel.exe", b"before")
    live = Path(service(tmp_path).package("1")["zip_path"])
    original_replace = Path.replace
    put(exe, b"after")

    class SimulatedStop(BaseException):
        pass

    def stop(source, target):
        if target == live:
            if renamed:
                original_replace(source, target)
            raise SimulatedStop()
        return original_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", stop)
        with pytest.raises(SimulatedStop):
            service(tmp_path).package("1")
    assert contents(live)[f"{DIR_EXECUTABLE}/panel.exe"] == (b"after" if renamed else b"before")
    assert service(tmp_path).package("1")["success"]
    assert contents(live)[f"{DIR_EXECUTABLE}/panel.exe"] == b"after"
    assert len(list((root / DIR_ARCHIVE).glob("*.zip"))) == 1
