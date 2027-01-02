"""Promote an installed, cross-version tested Windows ZIP without rebuilding it."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from http.client import HTTPResponse
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast, overload

ZIP_NAME = "SW008-Cockpit-Windows-x64.zip"
CHECKSUM_NAME = "SHA256SUMS.txt"
STABLE_NOTICE = "关闭旧程序，用新目录内的驾驶舱打开原工作空间。保留原程序目录和个人账本以备核查。"
RC_NOTICE = ("关闭旧程序，仅用新目录内的驾驶舱打开原有的独立演练工作空间。"
             "没有演练工作空间时跳过升级验证，请勿打开或写入真实业务工程。保留原程序目录和个人账本以备核查。")

# One reviewed draft only. None of these pins or the replacement text are dispatch inputs.
REFRESH_SOURCE = ("baiyangfu-hash/SW008-Cockpit", "v1.5.4-rc.1", "ddeab25e0768ce2693e6454d628a3e5d6344aed5", 51357937385)
REFRESH_DRAFT = 494829416
REFRESH_ARTIFACT = 17678245442
REFRESH_BODY = (2975, "37326beea07c15e3503b6d8b3232f58486f3d1a3deb8628a766b66ac11e24152")
REVIEWED_RC_BODY = (3086, "f944fa95613b32b4f095cd964bfc0a8b6fd2b6e39ad0f364cb16b56a18345809")
UNTAGGED_RC = "untagged-65756f3401f7d7cd5832"
REFRESH_ASSETS = {
    ZIP_NAME: (928905533, 353414219, "sha256:5ad1e7ee0d87b04e1201c413e43ff0534741b1d255bba82e4d3b5fa5edb59f63"),
    CHECKSUM_NAME: (928905460, 96, "sha256:3872ca65af2d5c27753e26130d51cd62186c0adc4a5e9205c6260fdd53e6b31c"),
}
SOURCE_WORKFLOW = ".github/workflows/standalone.yml"
JOBS = {
    "windows-installed-wheel",
    "personal-windows-delivery / windows-desktop",
    "personal-windows-delivery / read-back-published-package",
}
FIRST_BASELINE = (
    "010be1e9422ceba7268138c183e3e1d8dedc56db",
    "f65253be18c804711ce30b96205bd88b1c479ebda4f653307bdefeb995684311",
)
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
COMMIT = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"[a-f0-9]{64}")


class RefusedError(Exception):
    """A release identity, source, or acceptance check failed."""


Refused = RefusedError
JsonObject = dict[str, Any]


def require(condition: object, message: str) -> None:
    if not condition:
        raise Refused(message)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class GitHub:
    """Repository REST API. The bearer token is never forwarded on storage redirects."""

    def __init__(self, repo: str, token: str) -> None:
        require(bool(re.fullmatch(r"[\w.-]+/[\w.-]+", repo)), "Invalid repository name")
        self.repo = repo
        self.token = token

    @overload
    def open(self, path: str, *, method: Literal["GET"] = "GET") -> HTTPResponse | None: ...

    @overload
    def open(
        self, path: str, *, method: Literal["POST", "PATCH", "DELETE"],
        body: bytes | BinaryIO | None = None, headers: dict[str, str] | None = None,
        upload: bool = False,
    ) -> HTTPResponse: ...

    def open(
        self, path: str, *, method: str = "GET", body: bytes | BinaryIO | None = None,
        headers: dict[str, str] | None = None, upload: bool = False,
    ) -> HTTPResponse | None:
        host = "uploads.github.com" if upload else "api.github.com"
        req = urllib.request.Request(f"https://{host}/repos/{self.repo}" + ("/" + path if path else ""), method=method, data=body)
        req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            return cast(HTTPResponse, urllib.request.urlopen(req, timeout=120))
        except urllib.error.HTTPError as exc:
            # Return genuine absence only; permission, rate and network errors must block.
            if method == "GET" and exc.code == 404:
                exc.close()
                return None
            raise Refused(f"GitHub refused {method} {path}: HTTP {exc.code}") from exc

    def get(self, path: str, *, optional: bool = False) -> Any:
        response = self.open(path)
        if response is None:
            require(optional, f"GitHub resource missing: {path}")
            return None
        with response:
            return json.load(response)

    def all(self, path: str, key: str | None = None) -> list[JsonObject]:
        rows: list[JsonObject] = []
        for page in range(1, 1001):
            data = self.get(f"{path}?per_page=100&page={page}")
            batch = data[key] if key else data
            rows.extend(batch)
            if len(batch) < 100:
                return rows
        raise Refused(f"Unexpectedly large paginated result: {path}")

    def change(self, method: Literal["POST", "PATCH"], path: str, data: JsonObject) -> JsonObject:
        with self.open(path, method=method, body=json.dumps(data).encode(), headers={"Content-Type": "application/json"}) as response:
            return cast(JsonObject, json.load(response))

    def download(self, artifact_id: int, path: Path) -> None:
        response = self.open(f"actions/artifacts/{artifact_id}/zip")
        require(response is not None, f"Artifact {artifact_id} is unavailable")
        response = cast(HTTPResponse, response)
        with response, path.open("xb") as target:
            shutil.copyfileobj(response, target, 1024 * 1024)

    def delete_empty_upload(self, asset_id: int) -> None:
        with self.open(f"releases/assets/{asset_id}", method="DELETE") as response:
            require(response.status == 204, "GitHub did not confirm removal of the empty upload placeholder")

    def upload(self, release_id: int, path: Path) -> JsonObject:
        endpoint = f"releases/{release_id}/assets?" + urllib.parse.urlencode({"name": path.name})
        mime = "application/zip" if path.name == ZIP_NAME else "text/plain"
        with path.open("rb") as source, self.open(
            endpoint, method="POST", body=source, upload=True,
            headers={"Content-Length": str(path.stat().st_size), "Content-Type": mime},
        ) as response:
            return cast(JsonObject, json.load(response))


def product_version(tag: str) -> str:
    version, separator, rc = tag.removeprefix("v").partition("-rc.")
    require(tag.startswith("v") and VERSION.fullmatch(version)
            and (not separator or re.fullmatch(r"[1-9][0-9]*", rc)),
            "Expected vMAJOR.MINOR.PATCH or vMAJOR.MINOR.PATCH-rc.N")
    return version


def input_identity(tag: str, commit: str, run_id: int | str) -> None:
    product_version(tag)
    require(COMMIT.fullmatch(commit), "Expected full lower-case candidate commit SHA")
    require(re.fullmatch(r"[1-9][0-9]*", str(run_id)), "Expected a positive Actions run ID")


def source_artifact(
    api: GitHub, tag: str, commit: str, run_id: int | str, branch: str, *, refresh: bool = False,
) -> JsonObject:
    qbranch = urllib.parse.quote(branch, safe="")
    comparison = api.get(f"compare/{commit}...{qbranch}?per_page=1")
    require(comparison["status"] in {"ahead", "identical"} and comparison["merge_base_commit"]["sha"] == commit,
            "The exact candidate commit has not landed on the default branch")
    content = api.get(f"contents/pyproject.toml?ref={commit}")
    package = tomllib.loads(base64.b64decode(content["content"]).decode())["project"]
    require(package["name"] == "auto-pm" and package["version"] == product_version(tag), "Tag differs from the committed product version")
    run = api.get(f"actions/runs/{run_id}")
    require(run["path"] == SOURCE_WORKFLOW and run["event"] == "workflow_dispatch"
            and run["head_branch"] == branch and run["head_sha"] == commit
            and run["head_repository"]["full_name"] == api.repo and run["repository"]["full_name"] == api.repo,
            "Source must be a manual standalone Windows acceptance on the default branch at the requested commit")
    require(run["status"] == "completed" and run["conclusion"] == "success", "Source run did not complete successfully")
    attempt = run["run_attempt"]
    if refresh:
        require(run["id"] == int(run_id) and attempt == 1, "Expected original RC run and attempt 1")
    jobs = api.all(f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    for name in JOBS:
        matches = [j for j in jobs if j["name"] == name]
        require(len(matches) == 1 and matches[0]["conclusion"] == "success", f"Successful job required in this attempt: {name}")
    name = f"SW008-Cockpit-Windows-x64-{commit}-{attempt}"
    found = [a for a in api.all(f"actions/runs/{run_id}/artifacts", "artifacts") if a["name"] == name]
    require(len(found) == 1, "Expected exactly one matching Windows delivery artifact")
    artifact: JsonObject = api.get(f"actions/artifacts/{found[0]['id']}")
    require(artifact["id"] == found[0]["id"] and artifact["name"] == name and not artifact["expired"]
            and artifact["workflow_run"]["id"] == int(run_id) and artifact["workflow_run"]["head_sha"] == commit
            and re.fullmatch(r"sha256:[a-f0-9]{64}", artifact.get("digest") or ""),
            "Artifact identity, digest, expiry or workflow binding is invalid")
    if refresh:
        require(artifact["id"] == REFRESH_ARTIFACT, "Expected original RC artifact")
    return artifact


def small_json(archive: zipfile.ZipFile, name: str) -> JsonObject:
    info = archive.getinfo(name)
    require(info.file_size <= 1024 * 1024, f"Oversized release record: {name}")
    return cast(JsonObject, json.loads(archive.read(info).decode("utf-8-sig")))


@dataclass
class Candidate:
    tag: str
    commit: str
    run_id: int
    artifact_id: int
    archive_digest: str
    previous: tuple[str, str, str, JsonObject]
    assets: dict[str, Path]
    notes: str

    def identity(self, repo: str) -> str:
        prev_commit, _, prev_version, _ = self.previous
        channel = "预发布试用版，正式版下载入口仍指向之前的稳定版本。" if "-rc." in self.tag else "正式稳定版。"
        return (f"{channel}\n\n" + self.notes + "\n\n" + f"本版已在干净 Windows x64 上，用合成工程验证从 {prev_version} 升级到 {product_version(self.tag)}。"
                "验收包括打开原工程、续办既有任务和工作空间隔离。"
                "旧版回读记录仅在合成工程中验证，不构成业务回退承诺。实际操作以本版「回退范围」为准。\n\n"
                f"需要升级时，下载 `{ZIP_NAME}`，与 `{CHECKSUM_NAME}` 核对校验值，完整解压到新目录。"
                f"{RC_NOTICE if '-rc.' in self.tag else STABLE_NOTICE}\n\n"
                f"[版本改动](https://github.com/{repo}/compare/{prev_commit}...{self.commit}) · "
                f"[Windows 验收记录](https://github.com/{repo}/actions/runs/{self.run_id})\n\n"
                f"产品提交 `{self.commit}`\n\n"
                f"Actions 工件 `{self.artifact_id}`，SHA-256 `{self.archive_digest}`\n\n"
                f"Windows ZIP SHA-256 `{self.archive_digest_for_zip}`")
    @property
    def archive_digest_for_zip(self) -> str:
        return self.assets[CHECKSUM_NAME].read_text(encoding="ascii").split()[0]


def release_notes(api: GitHub, tag: str, commit: str) -> str:
    data = api.get(f"contents/docs/release-notes/v{product_version(tag)}.md?ref={commit}")
    notes = base64.b64decode(data["content"]).decode("utf-8").strip()
    require(0 < len(notes) <= 16000, "Missing or oversized version-specific release notes")
    for heading in ("本版改动", "账本格式", "回退范围"):
        section = re.search(rf"(?m)^## {heading}\s*\n([\s\S]*?)(?=^## |\Z)", notes)
        require(section and section.group(1).strip(), f"Release notes must document {heading}")
    return notes


def prepare_candidate(
    api: GitHub, tag: str, commit: str, run_id: int | str, artifact: JsonObject, directory: Path,
) -> Candidate:
    notes = release_notes(api, tag, commit)
    outer = directory / "delivery.actions.zip"
    api.download(artifact["id"], outer)
    digest = sha256(outer)
    require("sha256:" + digest == artifact["digest"] and outer.stat().st_size == artifact["size_in_bytes"],
            "Downloaded Actions artifact differs from GitHub's recorded bytes")
    kit = directory / ZIP_NAME
    with zipfile.ZipFile(outer) as archive:
        require(len(archive.namelist()) == len(set(archive.namelist())), "Duplicate names in Actions artifact")
        provenance = small_json(archive, "provenance.json")
        upgrade = small_json(archive, "acceptance/upgrade.json")
        with archive.open(ZIP_NAME) as source, kit.open("xb") as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
    kit_hash = sha256(kit)
    require(provenance["product_commit"] == provenance["packaging_commit"] == commit
            and provenance["product_version"] == product_version(tag) and str(provenance["packaging_run"]) == str(run_id)
            and provenance["portable_zip_sha256"] == kit_hash and provenance["portable_zip_bytes"] == kit.stat().st_size,
            "Windows package provenance does not match the original ZIP and release")
    require(upgrade["schema"] == "windows-cross-version.v1" and upgrade["passed"] is True
            and upgrade["product_commit"] == commit and upgrade["candidate_zip_sha256"] == kit_hash
            and upgrade["candidate_version"] == product_version(tag), "Missing successful cross-version rehearsal for these ZIP bytes")
    previous = upgrade["previous_commit"], upgrade["previous_zip_sha256"], upgrade["previous_version"], upgrade["previous_source"]
    require(COMMIT.fullmatch(previous[0]) and DIGEST.fullmatch(previous[1]) and VERSION.fullmatch(previous[2])
            and previous[0] != commit and previous[1] != kit_hash and previous[3].get("mode") in {"release", "artifact"}
            and tuple(map(int, previous[2].split("."))) < tuple(map(int, product_version(tag).split("."))), "Invalid previous release identity")
    with zipfile.ZipFile(kit) as bundle:
        names = bundle.namelist()
        require(len(names) == len(set(names)), "Duplicate names in Windows ZIP")
        prefix = "SW008-Cockpit-Trial/"
        build = small_json(bundle, prefix + "build.json")
        wheels = [n for n in names if n.startswith(prefix + "wheel/") and n.endswith(".whl")]
        require(len(wheels) == 1 and build["product_version"] == product_version(tag) and build["packaging_commit"] == commit,
                "Embedded build and version do not match")
        info = bundle.getinfo(wheels[0])
        require(info.file_size < 100 * 1024 * 1024, "Unexpected wheel size")
        wheel_bytes = bundle.read(info)
        require(hashlib.sha256(wheel_bytes).hexdigest() == provenance["wheel_sha256"] == build["wheel_sha256"],
                "Embedded wheel differs from the installed wheel")
        with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as wheel:
            metadata = [n for n in wheel.namelist() if n.endswith(".dist-info/METADATA")]
            require(len(metadata) == 1, "Ambiguous wheel metadata")
            msg = BytesParser().parsebytes(wheel.read(metadata[0]), headersonly=True)
            require(msg["Name"] == "auto-pm" and msg["Version"] == product_version(tag), "Installed wheel version disagrees with release tag")
    checksums = directory / CHECKSUM_NAME
    checksums.write_bytes(f"{kit_hash}  {ZIP_NAME}\n".encode("ascii"))
    return Candidate(tag, commit, int(run_id), artifact["id"], digest, previous, {p.name: p for p in (kit, checksums)}, notes)


def tag_commit(api: GitHub, tag: str) -> str | None:
    ref = api.get("git/ref/tags/" + urllib.parse.quote(tag, safe=""), optional=True)
    if ref is None:
        return None
    obj = ref["object"]
    for _ in range(8):
        if obj["type"] == "commit":
            return cast(str, obj["sha"])
        require(obj["type"] == "tag", f"{tag} does not point to a commit")
        obj = api.get(f"git/tags/{obj['sha']}")["object"]
    raise Refused(f"Tag chain too deep: {tag}")


def check_previous_release(api: GitHub, candidate: Candidate, releases: list[JsonObject]) -> None:
    latest = api.get("releases/latest", optional=True)
    prev_commit, prev_hash, prev_ver, source = candidate.previous
    if latest is None:
        require(not any(not r["draft"] and not r["prerelease"] for r in releases),
                "A stable release exists but GitHub has no readable latest release")
        require(source == {"mode": "artifact", "artifact_id": 15828099140, "run_id": 47307751781}
                and (prev_commit, prev_hash) == FIRST_BASELINE and prev_ver == "1.3.3",
                "The first release must use the pinned historical Windows baseline")
        return
    require(source.get("mode") == "release" and source.get("release_id") == latest["id"]
            and source.get("tag") == latest["tag_name"] and not latest["draft"] and not latest["prerelease"] and latest["tag_name"] == "v" + prev_ver
            and tag_commit(api, latest["tag_name"]) == prev_commit, "Rehearsal baseline differs from the current stable release")
    assets = api.all(f"releases/{latest['id']}/assets")
    matches = [a for a in assets if a["name"] == ZIP_NAME]
    require(len(matches) == 1 and source.get("asset_id") == matches[0]["id"] and matches[0]["state"] == "uploaded"
            and matches[0].get("digest") == "sha256:" + prev_hash,
            "Rehearsal baseline digest does not match the latest public Windows asset")


def empty_actions_upload(asset: JsonObject) -> bool:
    return (asset["state"] == "starter" and asset["size"] == 0 and not asset.get("digest")
            and asset.get("uploader", {}).get("login") == "github-actions[bot]")


def inspect_assets(
    api: GitHub, release: JsonObject, candidate: Candidate,
    *, pins: dict[str, tuple[int, int, str]] | None = None,
) -> tuple[list[str], dict[str, int]]:
    """Missing files may be uploaded. Only an empty Actions-created starter on our draft may be reclaimed."""
    existing: set[str] = set()
    starters: dict[str, int] = {}
    for asset in api.all(f"releases/{release['id']}/assets"):
        name = asset["name"]
        require(name in candidate.assets and name not in existing, f"Unexpected release asset: {name}")
        if pins is not None:
            require(pins.get(name) == (asset["id"], asset["size"], asset.get("digest")),
                    f"Reviewed RC asset changed: {name}")
        existing.add(name)
        if release["draft"] and empty_actions_upload(asset):
            starters[name] = asset["id"]
            continue
        expected = candidate.assets[name]
        digest = candidate.archive_digest_for_zip if name == ZIP_NAME else sha256(expected)
        require(asset["state"] == "uploaded" and asset["size"] == expected.stat().st_size
                and asset.get("digest") == "sha256:" + digest, f"Conflicting existing release asset: {name}")
    return sorted((candidate.assets.keys() - existing) | starters.keys()), starters


def matches_release(release: JsonObject, desired: JsonObject) -> bool:
    return all(release.get(k) == value for k, value in desired.items())


def promote(api: GitHub, candidate: Candidate, mode: str) -> str:
    require(mode in {"verify", "prepare-draft", "publish-reviewed"}, "Unknown release operation")
    tags_to_commit = tag_commit(api, candidate.tag)
    require(tags_to_commit in {None, candidate.commit}, "Existing tag belongs to a different commit")
    releases = api.all("releases")
    found = [r for r in releases if r["tag_name"] == candidate.tag]
    require(len(found) <= 1, "Multiple releases or drafts claim the target tag")
    release = found[0] if found else None
    prerelease = "-rc." in candidate.tag
    desired = {"tag_name": candidate.tag, "target_commitish": candidate.commit,
               "name": f"SW008-Cockpit {candidate.tag}", "body": candidate.identity(api.repo), "prerelease": prerelease}
    if release is not None:
        require(matches_release(release, desired), "Existing release or draft does not match this promotion")
        missing, _ = inspect_assets(api, release, candidate)
        if not release["draft"]:
            require(not missing and tags_to_commit == candidate.commit, "Existing public release is incomplete or has the wrong tag")
            return f"Already published and verified: {release['html_url']}"
    check_previous_release(api, candidate, releases)
    if mode == "verify":
        return (f"Verified {candidate.tag} at {candidate.commit} from original Windows artifact {candidate.artifact_id}. "
                f"ZIP SHA-256: {candidate.archive_digest_for_zip}")
    if mode == "prepare-draft":
        if release is None:
            release = api.change("POST", "releases", {**desired, "draft": True})
        missing, starters = inspect_assets(api, release, candidate)
        for name in missing:
            current = api.get(f"releases/{release['id']}")
            require(current["draft"] and matches_release(current, desired), "Draft changed while preparing assets")
            if name in starters:
                # GitHub may retain an empty starter on a failed upload. Recheck its ID and owner,
                # on this exact draft, before removing it. A completed upload always survives.
                _, live_starters = inspect_assets(api, current, candidate)
                require(live_starters.get(name) == starters[name], "Empty upload changed; retry with the current state")
                asset = api.get(f"releases/assets/{starters[name]}")
                require(asset["name"] == name and empty_actions_upload(asset), "Upload placeholder changed; refusing removal")
                api.delete_empty_upload(starters[name])
            api.upload(release["id"], candidate.assets[name])
        require(not inspect_assets(api, release, candidate)[0], "Draft asset upload is incomplete")
        return f"Ready for human review: {release['html_url']}"
    require(release is not None and release["draft"] and not missing, "Prepare and review the complete matching draft first")
    release = cast(JsonObject, release)
    # Refresh immediately before publishing so a manually edited draft is not silently promoted.
    current = api.get(f"releases/{release['id']}")
    require(current["draft"] and matches_release(current, desired), "Draft changed after inspection")
    require(not inspect_assets(api, current, candidate)[0], "Draft assets changed after inspection")
    require(tag_commit(api, candidate.tag) in {None, candidate.commit}, "Tag changed after inspection")
    check_previous_release(api, candidate, api.all("releases"))
    # GitHub can drop a draft's tag association when tag_name is omitted on edit.
    result = api.change("PATCH", f"releases/{release['id']}", {
        "tag_name": candidate.tag, "draft": False, "prerelease": prerelease,
        "make_latest": "false" if prerelease else "true",
    })
    require(not result["draft"] and matches_release(result, desired) and tag_commit(api, candidate.tag) == candidate.commit,
            "Published release could not be verified")
    require(not inspect_assets(api, result, candidate)[0], "Published assets could not be verified")
    return f"Published and verified: {result['html_url']}"


def update_rc_draft(api: GitHub, candidate: Candidate, branch: str, *, restore_tag: bool) -> str:
    """Allow exactly one reviewed transition on the original, still-private RC."""
    require((api.repo, candidate.tag, candidate.commit, candidate.run_id) == REFRESH_SOURCE
            and candidate.artifact_id == REFRESH_ARTIFACT and candidate.previous[2] == "1.5.3",
            "Wrong RC source or upgrade baseline")
    new = candidate.identity(api.repo)
    require(new.count(RC_NOTICE) == 1 and STABLE_NOTICE not in new, "Ambiguous RC instruction")
    old = new.replace(RC_NOTICE, STABLE_NOTICE, 1)
    raw = old.encode("utf-8")
    require((len(raw), hashlib.sha256(raw).hexdigest()) == REFRESH_BODY, "Original RC body does not match review")
    reviewed = new.encode("utf-8")
    require((len(reviewed), hashlib.sha256(reviewed).hexdigest()) == REVIEWED_RC_BODY,
            "Updated RC body does not match review")
    path = f"releases/{REFRESH_DRAFT}"
    expected = {"id": REFRESH_DRAFT, "target_commitish": candidate.commit, "name": f"SW008-Cockpit {candidate.tag}"}
    initial = (UNTAGGED_RC, new) if restore_tag else (candidate.tag, old)
    final = (candidate.tag, new)

    def checked_state(row: JsonObject) -> tuple[str, str]:
        require(matches_release(row, expected) and row["draft"] is True and row["prerelease"] is True
                and row["published_at"] is None, "Wrong or published RC draft")
        assets = row["assets"]
        require(len(assets) == len(REFRESH_ASSETS)
                and {a["name"]: (a["id"], a["size"], a.get("digest")) for a in assets if a["state"] == "uploaded"}
                == REFRESH_ASSETS, "RC assets changed")
        state = row["tag_name"], row["body"]
        require(state in (initial, final), "Unexpected RC draft tag or body")
        return state

    def read_checked() -> tuple[str, str]:
        artifact = source_artifact(api, candidate.tag, candidate.commit, candidate.run_id, branch, refresh=True)
        require(artifact["digest"] == "sha256:" + candidate.archive_digest, "Reviewed Windows artifact changed")
        for tag in (candidate.tag, UNTAGGED_RC):
            require(api.get(f"git/ref/tags/{tag}", optional=True) is None, "Unexpected RC tag reference")
        releases = api.all("releases")
        matches = [r for r in releases if r["id"] == REFRESH_DRAFT or r["tag_name"] in (candidate.tag, UNTAGGED_RC)
                   or r.get("name") == expected["name"]]
        require(len(matches) == 1, "Missing or conflicting RC draft")
        listed = checked_state(matches[0])
        check_previous_release(api, candidate, releases)
        require(not inspect_assets(api, matches[0], candidate, pins=REFRESH_ASSETS)[0], "Incomplete RC assets")
        require(checked_state(api.get(path)) == listed, "RC draft changed during readback")
        return listed

    label = "draft tag" if restore_tag else "notice"
    if read_checked() == final:
        return f"RC {label} already verified. No change."
    patch = {"tag_name": candidate.tag}
    if not restore_tag:
        patch["body"] = new
    # Never retry a write. Reconcile an uncertain outcome by inspection before another dispatch.
    result = api.change("PATCH", path, patch)
    require(checked_state(result) == final, "RC update response does not confirm the reviewed draft")
    require(read_checked() == final, "RC draft update could not be confirmed")
    return f"Updated and verified only the private RC {label}. Human review still required."


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["verify", "prepare-draft", "refresh-rc-notice", "restore-rc-draft-tag", "publish-reviewed"])
    parser.add_argument("tag")
    parser.add_argument("commit")
    parser.add_argument("run_id")
    args = parser.parse_args()
    input_identity(args.tag, args.commit, args.run_id)
    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    branch = api.get("")["default_branch"]
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.environ.get("GITHUB_REF") == "refs/heads/" + branch,
            "Release promotion requires manual dispatch on the default branch")
    refresh = args.mode in ("refresh-rc-notice", "restore-rc-draft-tag")
    if refresh:
        require((api.repo, args.tag, args.commit, int(args.run_id)) == REFRESH_SOURCE, "Unexpected RC draft request")
    artifact = source_artifact(api, args.tag, args.commit, args.run_id, branch, refresh=refresh)
    with tempfile.TemporaryDirectory(prefix="sw008-release-") as temp:
        candidate = prepare_candidate(api, args.tag, args.commit, args.run_id, artifact, Path(temp))
        if refresh:
            print(update_rc_draft(api, candidate, branch, restore_tag=args.mode == "restore-rc-draft-tag"))
        else:
            print(promote(api, candidate, args.mode))


if __name__ == "__main__":
    try:
        main()
    except (Refused, OSError, KeyError, ValueError, TypeError, zipfile.BadZipFile) as exc:
        raise SystemExit(f"Release promotion stopped: {exc}") from exc
