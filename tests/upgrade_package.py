"""Bind the Windows upgrade trial to the previous published ZIP and this accepted candidate."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import zipfile
from email.parser import BytesParser
from pathlib import Path

ZIP_NAME = "SW008-Cockpit-Windows-x64.zip"
PREFIX = "SW008-Cockpit-Trial/"
M2 = {
    "artifact_id": 15828099140,
    "run_id": 47307751781,
    "sha256": "f65253be18c804711ce30b96205bd88b1c479ebda4f653307bdefeb995684311",
    "commit": "010be1e9422ceba7268138c183e3e1d8dedc56db",
    "outer_digest": "sha256:68fc9b97f2c81da105a226358c4ebab594a79f6dbdb749f5338da99441e7c8a2",
    "version": "1.3.3",
}
# Fixed published v1.3.4 audit baseline for v1.3.5 upgrade qualification (never trust mutable Latest).
V134_BASELINE = {
    "tag": "v1.3.4",
    "version": "1.3.4",
    "commit": "d346137ca88f5deffb4bfb5309b4f7c952b818d5",
    "sha256": "6ec0e621218fe604e0144d9cfb0318227954512f9f1a9171e1047d965c4a991b",
}
PINNED_BASELINES: dict[str, dict[str, str]] = {
    "1.3.5": V134_BASELINE,
}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def api(endpoint: str, *, pages: bool = False):
    args = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{endpoint}"]
    if pages:
        args.extend(["--paginate", "--slurp"])
    return json.loads(subprocess.check_output(args))


def download(endpoint: str, path: Path, *, accept: str) -> None:
    with path.open("xb") as stream:
        subprocess.run(["gh", "api", "-H", f"Accept: {accept}",
                        f"repos/{os.environ['GITHUB_REPOSITORY']}/{endpoint}"], check=True, stdout=stream)


def package_identity(path: Path, expected_sha256: str | None = None) -> dict:
    digest = sha256(path)
    if expected_sha256 and digest != expected_sha256:
        raise ValueError("Portable ZIP differs from the recorded SHA-256")
    with zipfile.ZipFile(path) as archive:
        build = json.loads(archive.read(PREFIX + "build.json").decode("utf-8-sig"))
        wheel = archive.read(PREFIX + "wheel/" + build["wheel"])
    if hashlib.sha256(wheel).hexdigest() != build["wheel_sha256"]:
        raise ValueError("Embedded wheel does not match build.json")
    with zipfile.ZipFile(io.BytesIO(wheel)) as installed:
        metadata, = [name for name in installed.namelist() if name.endswith(".dist-info/METADATA")]
        headers = BytesParser().parsebytes(installed.read(metadata))
    version = headers["Version"]
    commit = build["packaging_commit"]
    if headers["Name"].replace("_", "-").lower() != "auto-pm" or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Expected a versioned auto-pm release wheel")
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Portable ZIP has no exact build commit")
    return {"version": version, "commit": commit, "sha256": digest}


def tag_commit(tag: str) -> str:
    obj = api(f"git/ref/tags/{tag}")["object"]
    while obj["type"] == "tag":
        obj = api(f"git/tags/{obj['sha']}")["object"]
    if obj["type"] != "commit":
        raise ValueError("Release tag does not select a commit")
    return obj["sha"]


def resolve_pin(
    *,
    candidate_version: str = "",
    pin_tag: str = "",
    pin_commit: str = "",
    pin_sha256: str = "",
) -> dict[str, str] | None:
    if any((pin_tag, pin_commit, pin_sha256)):
        if not (pin_tag and pin_commit and pin_sha256):
            raise ValueError("Pinned baseline requires --pin-tag, --pin-commit, and --pin-sha256 together")
        if not re.fullmatch(r"v\d+\.\d+\.\d+", pin_tag):
            raise ValueError(f"Invalid pinned release tag: {pin_tag}")
        if not re.fullmatch(r"[a-f0-9]{40}", pin_commit):
            raise ValueError(f"Invalid pinned commit SHA: {pin_commit}")
        if not re.fullmatch(r"[a-f0-9]{64}", pin_sha256):
            raise ValueError(f"Invalid pinned ZIP SHA-256: {pin_sha256}")
        return {"tag": pin_tag, "version": pin_tag[1:], "commit": pin_commit, "sha256": pin_sha256}
    if candidate_version and candidate_version in PINNED_BASELINES:
        return dict(PINNED_BASELINES[candidate_version])
    return None


def baseline(
    directory: Path,
    *,
    candidate_version: str = "",
    pin_tag: str = "",
    pin_commit: str = "",
    pin_sha256: str = "",
) -> None:
    directory.mkdir(parents=True)
    target = directory / ZIP_NAME
    pinned = resolve_pin(
        candidate_version=candidate_version,
        pin_tag=pin_tag,
        pin_commit=pin_commit,
        pin_sha256=pin_sha256,
    )
    if pinned is not None:
        tag = pinned["tag"]
        release = api(f"releases/tags/{tag}")
        if release["draft"] or release["prerelease"] or release["tag_name"] != tag:
            raise ValueError(f"Pinned stable release {tag} is unavailable or not a public stable release")
        resolved_commit = tag_commit(tag)
        if resolved_commit != pinned["commit"]:
            raise ValueError(f"Pinned tag {tag} commit {resolved_commit} differs from expected {pinned['commit']}")
        asset, = [a for a in release["assets"] if a["name"] == ZIP_NAME and a["state"] == "uploaded"]
        digest = asset.get("digest") or ""
        if digest != "sha256:" + pinned["sha256"]:
            raise ValueError(f"Pinned asset digest {digest!r} differs from expected sha256:{pinned['sha256']}")
        expected = {"version": pinned["version"], "commit": pinned["commit"], "sha256": pinned["sha256"]}
        download(f"releases/assets/{asset['id']}", target, accept="application/octet-stream")
        source = {"mode": "release", "tag": tag, "asset_id": asset["id"], "release_id": release["id"]}
    else:
        # A failed listing must stop qualification. Use the bootstrap only after a
        # successful inventory (including all pages) shows there is no public stable release.
        history = api("releases?per_page=100", pages=True)
        if any(not r["draft"] and not r["prerelease"] for page in history for r in page):
            release = api("releases/latest")
            tag = release["tag_name"]
            if (release["draft"] or release["prerelease"] or
                    not re.fullmatch(r"v\d+\.\d+\.\d+", tag)):
                raise ValueError("The latest stable release must carry its product version")
            asset, = [a for a in release["assets"] if a["name"] == ZIP_NAME and a["state"] == "uploaded"]
            digest = asset.get("digest") or ""
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                raise ValueError("Stable release asset has no GitHub SHA-256")
            expected = {"version": tag[1:], "commit": tag_commit(tag), "sha256": digest.removeprefix("sha256:")}
            download(f"releases/assets/{asset['id']}", target, accept="application/octet-stream")
            source = {"mode": "release", "tag": tag, "asset_id": asset["id"], "release_id": release["id"]}
        else:
            artifact = api(f"actions/artifacts/{M2['artifact_id']}")
            if (artifact["expired"] or artifact["workflow_run"]["id"] != M2["run_id"]
                    or artifact["digest"] != M2["outer_digest"]):
                raise ValueError("The previous verified M2 installation is unavailable")
            outer = directory / "actions-artifact.zip"
            download(f"actions/artifacts/{M2['artifact_id']}/zip", outer, accept="application/vnd.github+json")
            if "sha256:" + sha256(outer) != M2["outer_digest"]:
                raise ValueError("The downloaded M2 artifact differs from the verified original")
            with zipfile.ZipFile(outer) as bundle, bundle.open(ZIP_NAME) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            outer.unlink()
            expected = {k: M2[k] for k in ("version", "commit", "sha256")}
            source = {"mode": "artifact", "artifact_id": M2["artifact_id"], "run_id": M2["run_id"]}
    if package_identity(target, expected["sha256"]) != expected:
        raise ValueError("Downloaded previous ZIP differs from its recorded digest, commit or version")
    with zipfile.ZipFile(target) as archive:
        archive.extractall(directory)
    record = {**expected, "source": source}
    if pinned is not None:
        record["pinned"] = True
    (directory / "baseline.json").write_text(json.dumps(record), encoding="utf-8")


def verify_source(previous: dict) -> None:
    source = previous["source"]
    if source["mode"] == "artifact":
        if (source["artifact_id"] != M2["artifact_id"] or source["run_id"] != M2["run_id"] or
                any(previous[k] != M2[k] for k in ("sha256", "version", "commit"))):
            raise ValueError("Unknown bootstrap artifact")
    elif source["mode"] == "release":
        if (source["tag"] != "v" + previous["version"] or not source["asset_id"] or not source["release_id"]
                or not re.fullmatch(r"[a-f0-9]{40}", previous["commit"])
                or not re.fullmatch(r"[a-f0-9]{64}", previous["sha256"])):
            raise ValueError("Incomplete previous stable release identity")
    else:
        raise ValueError("Unknown previous installation source")


def runtime_digest(archive: Path) -> str:
    with zipfile.ZipFile(archive) as bundle:
        return hashlib.sha256(bundle.read(PREFIX + "runtime/python.exe")).hexdigest()


def verify_checks(report: dict) -> None:
    """Reconcile the independent observations before accepting the qualification."""
    ids, checks = report.get("identities", {}), report.get("checks", {})
    identity_keys = {"project", "request", "mission", "work", "run", "verify_checkpoint", "park_checkpoint",
                     "other_request"}
    if not all(isinstance(ids.get(key), str) and ids[key] for key in identity_keys):
        raise ValueError("The two-workspace trial has incomplete task or checkpoint identities")
    if ids["request"] == ids["other_request"] or ids["verify_checkpoint"] == ids["park_checkpoint"]:
        raise ValueError("The two requests and the two old checkpoints must remain distinct")
    example = checks["previous_example"]
    old, new = example["old"], example["new"]
    if (example["same_request_and_directory"] is not True or not old["selected"]
            or new["selected"] != old["selected"] or old["selected"] != old["bundle_default"]
            or (report["previous_commit"] == M2["commit"] and new["selected"] == new["bundle_default"])
            or new["requests"] != old["requests"]
            or len(old["requests"]) != 1 or not old["requests"][0]
            or {"previous": old["version"], "candidate": new["version"]} != report["installed_versions"]):
        raise ValueError("The new desktop example must reopen the old example and its saved request")
    hooks = checks["hooks"]
    hook_checks = ("old_path_unavailable", "old_hook_commit_blocked", "new_hook_allowed", "new_hook_refused",
                   "git_head_unchanged_on_refusal", "custom_preserved", "unregistered_refused")
    if (not all(hooks.get(key) is True for key in hook_checks)
            or checks.get("old_install_unavailable_during_resume") is not True):
        raise ValueError("Original hooks and the parked task must be tested with the previous install path missing")
    git_heads = (hooks["original_head"], hooks["allowed_head"])
    if git_heads[0] == git_heads[1] or not all(re.fullmatch("[a-f0-9]{40}", head) for head in git_heads):
        raise ValueError("The allowed commit must have advanced the synthetic repository")
    for name in ("pre-commit", "commit-msg"):
        old_hook = hooks["original_hook_sha256"][name]
        repaired_hook = hooks["repaired_hook_sha256"][name]
        if (old_hook == repaired_hook or
                not all(re.fullmatch("[a-f0-9]{64}", v) for v in (old_hook, repaired_hook))):
            raise ValueError(f"The managed {name} hook must change to the new runtime")
    before = checks["old_saved_and_parked"]
    backups = checks["old_backup_verified"]
    resumed = checks["candidate_resumed"]
    after = resumed["after"]
    for field, expected in (("mission_id", ids["mission"]), ("work_id", ids["work"]), ("run_id", ids["run"])):
        if before.get(field) != expected or after.get(field) != expected:
            raise ValueError(f"Both installed versions must reopen the original {field}")
    if (set(backups) != {"a", "b"} or any(not re.fullmatch("[0-9a-f]{64}", item["sha256"])
                                          for item in backups.values())):
        raise ValueError("Both verified workspace backups must be present")
    if (before != checks["interrupted_unpack_old_reopened"] or before != resumed["before"]
            or before["mission_state"] != "PARKED" or before["latest_checkpoint"] != ids["park_checkpoint"]
            or before["project_b_draft"] != ids["other_request"] or after["project_b_draft"] != ids["other_request"]):
        raise ValueError("Before resuming, the old and new versions must see the same parked task and private drafts")
    if (after != checks["old_reopened_after_new_write"] or after != checks["candidate_reopened_after_rollback"]
            or after["mission_state"] != "ACCEPTANCE_PENDING" or resumed["acceptance_exit_code"] != 0
            or not re.fullmatch("[0-9a-f]{64}", resumed["acceptance_report_sha256"])
            or after["ledger_events"] <= before["ledger_events"] or after["ledger_head"] == before["ledger_head"]):
        raise ValueError("The completed native check and newer ledger state must survive the switch back")
    old_hashes, new_hashes = before["checkpoint_hashes"], after["checkpoint_hashes"]
    if (set(old_hashes) != {ids["verify_checkpoint"], ids["park_checkpoint"]}
            or not old_hashes.items() <= new_hashes.items()
            or after["latest_checkpoint"] == ids["park_checkpoint"] or after["latest_checkpoint"] not in new_hashes
            or any(not re.fullmatch("[0-9a-f]{64}", digest) for digest in new_hashes.values())):
        raise ValueError("The original checkpoint evidence and the resumed verification must be recoverable")


def examine(kit: Path, commit: str, baseline_dir: Path | None) -> None:
    report_path = kit / "acceptance/upgrade.json"
    report = read_json(report_path)
    candidate = package_identity(kit / ZIP_NAME)
    provenance = read_json(kit / "provenance.json")
    if (report.get("schema") != "windows-cross-version.v1" or report.get("passed") is not True or
            report["product_commit"] != commit or candidate["commit"] != commit or
            candidate["sha256"] != provenance["portable_zip_sha256"] or provenance["product_commit"] != commit):
        raise ValueError("The Windows qualification does not identify this exact candidate")
    previous = (read_json(baseline_dir / "baseline.json") if baseline_dir else {
        "version": report["previous_version"], "sha256": report["previous_zip_sha256"],
        "commit": report["previous_commit"], "source": report["previous_source"],
    })
    verify_source(previous)
    pinned_for_candidate = PINNED_BASELINES.get(candidate["version"])
    if pinned_for_candidate is not None:
        if (
            previous["version"] != pinned_for_candidate["version"]
            or previous["commit"] != pinned_for_candidate["commit"]
            or previous["sha256"] != pinned_for_candidate["sha256"]
            or previous["source"].get("mode") != "release"
            or previous["source"].get("tag") != pinned_for_candidate["tag"]
        ):
            raise ValueError(
                f"Candidate {candidate['version']} must upgrade from pinned baseline {pinned_for_candidate['tag']}"
            )
    if (report.get("previous_zip_sha256") != previous["sha256"]
            or report.get("candidate_zip_sha256") != candidate["sha256"]
            or report.get("installed_versions") != {"previous": previous["version"], "candidate": candidate["version"]}):
        raise ValueError("The probe must identify both tested ZIP digests and the two installed versions")
    verify_checks(report)
    hooks = report["checks"]["hooks"]
    if hooks["new_executable_sha256"] != runtime_digest(kit / ZIP_NAME):
        raise ValueError("The repaired hooks did not use the candidate executable")
    if (not re.fullmatch("[0-9a-f]{64}", hooks["old_executable_sha256"]) or
            (baseline_dir and hooks["old_executable_sha256"] != runtime_digest(baseline_dir / ZIP_NAME))):
        raise ValueError("The original hooks did not use the previous executable")
    if (report["previous_commit"] != previous["commit"] or previous["commit"] == commit or
            tuple(map(int, previous["version"].split("."))) >= tuple(map(int, candidate["version"].split(".")))):
        raise ValueError("The trial must upgrade from the selected earlier version")
    fields = {
        "previous_source": previous["source"], "previous_version": previous["version"],
        "previous_zip_sha256": previous["sha256"], "candidate_zip_sha256": candidate["sha256"],
        "candidate_version": candidate["version"],
    }
    if any(report[key] != value for key, value in fields.items() if key in report):
        raise ValueError("The previously recorded upgrade identity disagrees with the actual packages")
    if baseline_dir:
        report.update(fields)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elif not fields.keys() <= report.keys():
        raise ValueError("The published upgrade record is incomplete")
    print(f"Verified upgrade {previous['version']} -> {candidate['version']} at {commit}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="mode", required=True)
    base_cmd = commands.add_parser("baseline")
    base_cmd.add_argument("directory", type=Path)
    base_cmd.add_argument("--candidate-version", default="")
    base_cmd.add_argument("--pin-tag", default="")
    base_cmd.add_argument("--pin-commit", default="")
    base_cmd.add_argument("--pin-sha256", default="")
    bind = commands.add_parser("bind")
    bind.add_argument("directory", type=Path)
    readback = commands.add_parser("readback")
    for sub in (bind, readback):
        sub.add_argument("kit", type=Path)
        sub.add_argument("commit")
    args = parser.parse_args()
    if args.mode == "baseline":
        baseline(
            args.directory,
            candidate_version=args.candidate_version,
            pin_tag=args.pin_tag,
            pin_commit=args.pin_commit,
            pin_sha256=args.pin_sha256,
        )
    else:
        examine(args.kit, args.commit, getattr(args, "directory", None))
