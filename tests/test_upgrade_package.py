"""Exercise version qualification and refusal without a Windows artifact or network."""
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
import upgrade_package as qualification


def package(directory: Path, version: str, commit: str) -> dict:
    directory.mkdir()
    wheel = io.BytesIO()
    with zipfile.ZipFile(wheel, "w") as whl:
        whl.writestr(f"auto_pm-{version}.dist-info/METADATA", f"Name: auto-pm\nVersion: {version}\n")
    data = wheel.getvalue()
    build = {"packaging_commit": commit, "wheel": f"auto_pm-{version}.whl",
             "wheel_sha256": hashlib.sha256(data).hexdigest()}
    with zipfile.ZipFile(directory / qualification.ZIP_NAME, "w") as archive:
        archive.writestr(qualification.PREFIX + "runtime/python.exe", b"test: synthetic runtime")
        archive.writestr(qualification.PREFIX + "build.json", json.dumps(build))
        archive.writestr(qualification.PREFIX + "wheel/" + build["wheel"], data)
    return qualification.package_identity(directory / qualification.ZIP_NAME)


def test_download_failure_is_not_an_empty_release_list(tmp_path, monkeypatch):
    def failed_api(endpoint, **kwargs):
        raise ConnectionError(endpoint)

    monkeypatch.setattr(qualification, "api", failed_api)
    with pytest.raises(ConnectionError, match="releases"):
        qualification.baseline(tmp_path / "baseline")


def test_public_release_is_bound_to_tag_and_asset(tmp_path, monkeypatch):
    old = tmp_path / "package"
    identity = package(old, "1.4.0", "a" * 40)
    release = {"id": 67, "draft": False, "prerelease": False, "tag_name": "v1.4.0", "assets": [
        {"id": 77, "state": "uploaded", "name": qualification.ZIP_NAME, "digest": "sha256:" + identity["sha256"]}]}
    endpoints = {"releases?per_page=100": [[release]], "releases/latest": release,
                 "git/ref/tags/v1.4.0": {"object": {"type": "commit", "sha": identity["commit"]}}}
    monkeypatch.setattr(qualification, "api", lambda endpoint, **kwargs: endpoints[endpoint])

    def download(endpoint, path, *, accept):
        assert endpoint == "releases/assets/77" and accept == "application/octet-stream"
        path.write_bytes((old / qualification.ZIP_NAME).read_bytes())

    monkeypatch.setattr(qualification, "download", download)
    qualification.baseline(tmp_path / "ok")
    record = qualification.read_json(tmp_path / "ok/baseline.json")
    assert record["sha256"] == identity["sha256"] and record["source"]["tag"] == "v1.4.0"
    release["assets"][0]["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="differs"):
        qualification.baseline(tmp_path / "bad")


def test_upgrade_receipt_binds_exact_bytes_including_on_readback(tmp_path):
    old = tmp_path / "old"
    baseline = package(old, "1.3.3", "b" * 40)
    baseline["source"] = {"mode": "release", "tag": "v1.3.3", "asset_id": 2, "release_id": 1}
    (old / "baseline.json").write_text(json.dumps(baseline))
    kit = tmp_path / "kit"
    identity = package(kit, "1.3.4", "c" * 40)
    (kit / "provenance.json").write_text(json.dumps({"product_commit": identity["commit"],
                                                      "portable_zip_sha256": identity["sha256"]}))
    (kit / "acceptance").mkdir()
    path = kit / "acceptance/upgrade.json"
    report = {"schema": "windows-cross-version.v1", "passed": True, "product_commit": identity["commit"],
              "previous_commit": baseline["commit"]}
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="two installed versions"):
        qualification.examine(kit, identity["commit"], old)
    report.update(previous_zip_sha256=baseline["sha256"], candidate_zip_sha256=identity["sha256"],
                  installed_versions={"previous": baseline["version"], "candidate": identity["version"]})
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="incomplete task"):
        qualification.examine(kit, identity["commit"], old)
    checksums = {"CP-VERIFY": "1" * 64, "CP-PARK": "2" * 64}
    before = {"mission_id": "MISSION-A", "work_id": "WORK-A", "run_id": "RUN-A",
              "mission_state": "PARKED", "latest_checkpoint": "CP-PARK", "project_b_draft": "REQ-B",
              "checkpoint_hashes": checksums, "ledger_head": "3" * 64, "ledger_events": 5}
    after = {**before, "mission_state": "ACCEPTANCE_PENDING", "latest_checkpoint": "CP-NEW",
             "checkpoint_hashes": {**checksums, "CP-NEW": "7" * 64}, "ledger_head": "4" * 64, "ledger_events": 6}
    report["identities"] = {"project": "PROJ", "request": "REQ-A", "other_request": "REQ-B", "mission": "MISSION-A",
                            "work": "WORK-A", "run": "RUN-A", "verify_checkpoint": "CP-VERIFY", "park_checkpoint": "CP-PARK"}
    report["checks"] = {"old_saved_and_parked": before, "interrupted_unpack_old_reopened": before,
                        "candidate_resumed": {"before": before, "after": after, "acceptance_exit_code": 0,
                                              "acceptance_report_sha256": "0" * 64},
                        "old_backup_verified": {"a": {"sha256": "5" * 64}, "b": {"sha256": "6" * 64}},
                        "old_reopened_after_new_write": after, "candidate_reopened_after_rollback": after}
    report["checks"]["old_install_unavailable_during_resume"] = True
    hooks = dict.fromkeys(("old_path_unavailable", "old_hook_commit_blocked", "new_hook_allowed", "new_hook_refused",
                           "git_head_unchanged_on_refusal", "custom_preserved", "unregistered_refused"), True)
    hooks.update(original_head="1" * 40, allowed_head="2" * 40,
                 original_hook_sha256={"pre-commit": "7" * 64, "commit-msg": "8" * 64},
                 repaired_hook_sha256={"pre-commit": "9" * 64, "commit-msg": "a" * 64},
                 old_executable_sha256=qualification.runtime_digest(old / qualification.ZIP_NAME),
                 new_executable_sha256=qualification.runtime_digest(kit / qualification.ZIP_NAME))
    report["checks"]["hooks"] = hooks
    old_example = {"selected": "original", "bundle_default": "original", "version": baseline["version"],
                   "requests": ["REQ-EXAMPLE"]}
    new_example = {**old_example, "version": identity["version"], "bundle_default": "new-default"}
    report["checks"]["previous_example"] = {"same_request_and_directory": True, "old": old_example, "new": new_example}
    path.write_text(json.dumps(report))
    qualification.examine(kit, identity["commit"], old)
    verified = qualification.read_json(path)
    assert verified["candidate_version"] == "1.3.4" and verified["previous_source"] == baseline["source"]
    qualification.examine(kit, identity["commit"], None)
    verified["candidate_zip_sha256"] = "0" * 64
    path.write_text(json.dumps(verified))
    with pytest.raises(ValueError, match="two installed versions"):
        qualification.examine(kit, identity["commit"], None)
    verified["candidate_zip_sha256"] = identity["sha256"]
    verified["checks"]["old_reopened_after_new_write"] = before
    path.write_text(json.dumps(verified))
    with pytest.raises(ValueError, match="survive"):
        qualification.examine(kit, identity["commit"], None)


def test_bootstrap_requires_the_original_run_and_exact_outer_and_inner_bytes(tmp_path, monkeypatch):
    old = tmp_path / "m2"
    identity = package(old, "1.3.3", "a" * 40)
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as artifact:
        artifact.write(old / qualification.ZIP_NAME, qualification.ZIP_NAME)
    bootstrap = {**identity, "artifact_id": 99, "run_id": 42, "outer_digest": "sha256:" + qualification.sha256(outer)}
    monkeypatch.setattr(qualification, "M2", bootstrap)
    previous = {"expired": False, "workflow_run": {"id": 42}, "digest": bootstrap["outer_digest"]}
    def api(endpoint, **kwargs):
        return {"releases?per_page=100": [[]], "actions/artifacts/99": previous}[endpoint]
    def download(endpoint, path, *, accept):
        assert endpoint == "actions/artifacts/99/zip" and accept == "application/vnd.github+json"
        path.write_bytes(outer.read_bytes())
    monkeypatch.setattr(qualification, "api", api)
    monkeypatch.setattr(qualification, "download", download)
    qualification.baseline(tmp_path / "first")
    expected = {**identity, "source": {"mode": "artifact", "artifact_id": 99, "run_id": 42}}
    assert qualification.read_json(tmp_path / "first/baseline.json") == expected
    previous["workflow_run"]["id"] = 43
    with pytest.raises(ValueError, match="unavailable"):
        qualification.baseline(tmp_path / "other-run")
    previous["workflow_run"]["id"] = 42
    outer.write_bytes(outer.read_bytes() + b"modified")
    with pytest.raises(ValueError, match="differs"):
        qualification.baseline(tmp_path / "different-outer")


@pytest.mark.parametrize(("endpoint", "media"), [
    ("actions/artifacts/99/zip", "application/vnd.github+json"),
    ("releases/assets/77", "application/octet-stream"),
])
def test_download_passes_the_selected_media_type_and_streams_binary(tmp_path, monkeypatch, endpoint, media):
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/synthetic")
    body = b"PK\x03\x04\x00\xff"

    def github_cli(args, *, check, stdout):
        assert check and args == ["gh", "api", "-H", f"Accept: {media}", f"repos/org/synthetic/{endpoint}"]
        stdout.write(body)

    monkeypatch.setattr(qualification.subprocess, "run", github_cli)
    target = tmp_path / "download.zip"
    qualification.download(endpoint, target, accept=media)
    assert target.read_bytes() == body


def test_v135_pins_fixed_v134_tag_and_digest_without_querying_mutable_latest(tmp_path, monkeypatch):
    old = tmp_path / "pkg-v134"
    identity = package(old, "1.3.4", "d346137ca88f5deffb4bfb5309b4f7c952b818d5")
    pinned = {
        "tag": "v1.3.4",
        "version": "1.3.4",
        "commit": identity["commit"],
        "sha256": identity["sha256"],
    }
    monkeypatch.setattr(qualification, "PINNED_BASELINES", {"1.3.5": pinned})
    release = {
        "id": 472512321,
        "draft": False,
        "prerelease": False,
        "tag_name": "v1.3.4",
        "assets": [
            {
                "id": 846192549,
                "state": "uploaded",
                "name": qualification.ZIP_NAME,
                "digest": "sha256:" + identity["sha256"],
            }
        ],
    }
    seen_endpoints: list[str] = []

    def api(endpoint, **kwargs):
        seen_endpoints.append(endpoint)
        assert endpoint != "releases/latest", "Pinned upgrade baseline must never rely on mutable releases/latest"
        return {
            "releases/tags/v1.3.4": release,
            "git/ref/tags/v1.3.4": {"object": {"type": "commit", "sha": identity["commit"]}},
        }[endpoint]

    def download(endpoint, path, *, accept):
        assert endpoint == "releases/assets/846192549" and accept == "application/octet-stream"
        path.write_bytes((old / qualification.ZIP_NAME).read_bytes())

    monkeypatch.setattr(qualification, "api", api)
    monkeypatch.setattr(qualification, "download", download)
    qualification.baseline(tmp_path / "ok", candidate_version="1.3.5")
    record = qualification.read_json(tmp_path / "ok/baseline.json")
    assert record["pinned"] is True
    assert record["source"]["tag"] == "v1.3.4"
    assert record["sha256"] == identity["sha256"]
    assert "releases/tags/v1.3.4" in seen_endpoints

    # Reject digest mismatch on pinned baseline.
    release["assets"][0]["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="Pinned asset digest"):
        qualification.baseline(tmp_path / "bad-digest", candidate_version="1.3.5")

    # Reject commit drift on pinned tag.
    release["assets"][0]["digest"] = "sha256:" + identity["sha256"]
    monkeypatch.setattr(
        qualification,
        "api",
        lambda endpoint, **kwargs: {
            "releases/tags/v1.3.4": release,
            "git/ref/tags/v1.3.4": {"object": {"type": "commit", "sha": "e" * 40}},
        }[endpoint],
    )
    with pytest.raises(ValueError, match="Pinned tag"):
        qualification.baseline(tmp_path / "bad-commit", candidate_version="1.3.5")

