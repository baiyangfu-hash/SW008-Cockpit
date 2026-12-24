"""Local release API simulation; never connects to GitHub or signs or publishes assets."""

import base64
import copy
import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location("promotion", Path(__file__).resolve().parents[1] / "scripts/promote_release.py")
promotion = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = promotion
spec.loader.exec_module(promotion)
TAG = "v1.3.4"
HEAD = "a" * 40
RUN = 23
ASSET = 42


def digest(data):
    return hashlib.sha256(data).hexdigest()


def zip_bytes(files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return data.getvalue()


def delivery(*, change_upgrade=None, wheel_version="1.3.4", build_version="1.3.4"):
    wheel = zip_bytes({"auto_pm.dist-info/METADATA": f"Name: auto-pm\nVersion: {wheel_version}\n"})
    build = {"product_version": build_version, "packaging_commit": HEAD, "wheel_sha256": digest(wheel)}
    kit = zip_bytes({"SW008-Cockpit-Trial/build.json": json.dumps(build),
                     "SW008-Cockpit-Trial/wheel/auto_pm-1.3.4-py3-none-any.whl": wheel})
    upgrade = {"schema": "windows-cross-version.v1", "passed": True, "previous_commit": promotion.FIRST_BASELINE[0],
               "product_commit": HEAD, "previous_zip_sha256": promotion.FIRST_BASELINE[1],
               "candidate_version": TAG[1:], "candidate_zip_sha256": digest(kit), "previous_version": "1.3.3",
               "previous_source": {"mode": "artifact", "artifact_id": 15828099140, "run_id": 47307751781}}
    upgrade.update(change_upgrade or {})
    provenance = {"product_version": TAG[1:], "packaging_commit": HEAD, "product_commit": HEAD, "packaging_run": RUN,
                  "wheel_sha256": digest(wheel), "portable_zip_bytes": len(kit), "portable_zip_sha256": digest(kit)}
    artifact = zip_bytes({promotion.ZIP_NAME: kit, "acceptance/upgrade.json": json.dumps(upgrade),
                          "provenance.json": json.dumps(provenance)})
    return kit, artifact


class Repo:
    repo = "owner/example"

    def __init__(self, **args):
        self.zip, self.artifact = delivery(**args)
        self.artifact_meta = {"id": ASSET, "name": f"SW008-Cockpit-Windows-x64-{HEAD}-1", "expired": False,
                              "workflow_run": {"id": RUN, "head_sha": HEAD}, "size_in_bytes": len(self.artifact),
                              "digest": "sha256:" + digest(self.artifact)}
        self.source = {"path": promotion.SOURCE_WORKFLOW, "event": "workflow_dispatch", "head_branch": "main",
                       "head_repository": {"full_name": self.repo}, "repository": {"full_name": self.repo},
                       "head_sha": HEAD, "run_attempt": 1, "status": "completed", "conclusion": "success"}
        self.jobs = [{"name": n, "conclusion": "success"} for n in promotion.JOBS]
        self.comparison = {"status": "ahead", "merge_base_commit": {"sha": HEAD}}
        self.pyproject = f'[project]\nname = "auto-pm"\nversion = "{TAG[1:]}"'
        self.notes = "## 本版改动\n合成变更\n\n## 账本格式\n沿用\n\n## 回退范围\n合成旧版本\n"
        self.releases = {}
        self.assets = {}
        self.tags = {}
        self.latest = None
        self.mutations = []

    def download(self, artifact_id, path):
        assert artifact_id == ASSET
        path.write_bytes(self.artifact)

    def get(self, path, optional=False):
        if path == "releases/latest":
            return copy.deepcopy(self.latest)
        if path.startswith("git/ref/tags/"):
            sha = self.tags.get(path.removeprefix("git/ref/tags/"))
            return {"object": {"type": "commit", "sha": sha}} if sha else None
        if path.startswith("releases/assets/"):
            asset_id = int(path.rsplit("/", 1)[1])
            return copy.deepcopy(next(a for group in self.assets.values() for a in group if a["id"] == asset_id))
        if path.startswith("releases/"):
            return copy.deepcopy(self.releases[int(path.split("/")[1])])
        return copy.deepcopy({
            f"compare/{HEAD}...main?per_page=1": self.comparison,
            f"contents/pyproject.toml?ref={HEAD}": {"content": base64.b64encode(self.pyproject.encode()).decode()},
            f"contents/docs/release-notes/{TAG}.md?ref={HEAD}": {"content": base64.b64encode(self.notes.encode()).decode()},
            f"actions/runs/{RUN}": self.source, f"actions/artifacts/{ASSET}": self.artifact_meta,
        }[path])

    def all(self, path, key=None):
        if path == "releases":
            return copy.deepcopy(list(self.releases.values()))
        if path.startswith("releases/"):
            return copy.deepcopy(self.assets.get(int(path.split("/")[1]), []))
        return copy.deepcopy({f"actions/runs/{RUN}/attempts/1/jobs": self.jobs,
                              f"actions/runs/{RUN}/artifacts": [self.artifact_meta]}[path])

    def change(self, method, path, data):
        self.mutations.append((method, path))
        if method == "POST":
            assert path == "releases" and data["draft"] is True
            rid = max([6, *self.releases]) + 1
            row = {"id": rid, "html_url": f"https://example.invalid/draft/{rid}", **data}
            self.releases[rid] = row
        else:
            row = self.releases[int(path.split("/")[1])]
            assert data == {"tag_name": row["tag_name"], "draft": False, "prerelease": row["prerelease"],
                            "make_latest": "false" if row["prerelease"] else "true"}
            row["draft"] = False
            if not row["prerelease"]:
                self.latest = row
            self.tags[row["tag_name"]] = row["target_commitish"]
        return copy.deepcopy(row)

    def delete_empty_upload(self, asset_id):
        hit = self.get(f"releases/assets/{asset_id}")
        assert promotion.empty_actions_upload(hit)
        self.assets[7] = [a for a in self.assets[7] if a["id"] != asset_id]
        self.mutations.append(("delete-empty", asset_id))

    def upload(self, release_id, path):
        assert self.releases[release_id]["draft"]
        self.mutations.append(("upload", path.name))
        self.assets.setdefault(release_id, []).append({"id": len(self.mutations), "name": path.name, "state": "uploaded",
                                                      "size": path.stat().st_size, "digest": "sha256:" + promotion.sha256(path)})


class TestPromotion(unittest.TestCase):
    def candidate(self, repo, tag=TAG):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        evidence = promotion.source_artifact(repo, tag, HEAD, RUN, "main")
        return promotion.prepare_candidate(repo, tag, HEAD, RUN, evidence, Path(td.name))

    def test_prepare_publish_and_repeat_without_reupload(self):
        repo = Repo()
        candidate = self.candidate(repo)
        self.assertEqual(candidate.assets[promotion.ZIP_NAME].read_bytes(), repo.zip)
        self.assertIn("Verified", promotion.promote(repo, candidate, "verify"))
        self.assertEqual(repo.mutations, [])
        with self.assertRaisesRegex(promotion.Refused, "Prepare"):
            promotion.promote(repo, candidate, "publish-reviewed")
        self.assertIn("Ready", promotion.promote(repo, candidate, "prepare-draft"))
        self.assertEqual(repo.tags, {})
        writes = repo.mutations.copy()
        self.assertIn("Ready", promotion.promote(repo, candidate, "prepare-draft"))
        self.assertEqual(repo.mutations, writes)
        self.assertIn("Published", promotion.promote(repo, candidate, "publish-reviewed"))
        self.assertEqual(repo.tags, {TAG: HEAD})
        self.assertEqual(repo.mutations[-1], ("PATCH", "releases/7"))
        for mode in ("verify", "prepare-draft", "publish-reviewed"):
            self.assertIn("Already published", promotion.promote(repo, candidate, mode))
        self.assertEqual(len(repo.mutations), len(writes) + 1)

    def test_readback_evidence_respects_version_specific_rollback_scope(self):
        for tag in (TAG, TAG + "-rc.1"):
            with self.subTest(tag=tag):
                repo = Repo()
                candidate = self.candidate(repo, tag)
                promotion.promote(repo, candidate, "prepare-draft")
                body = repo.releases[7]["body"]
                self.assertEqual(body.count(repo.notes.strip()), 1)
                footer = body.split(repo.notes.strip(), 1)[1]
                self.assertIn("旧版回读记录仅在合成工程中验证，不构成业务回退承诺", footer)
                self.assertIn("以本版「回退范围」为准", footer)
                self.assertNotIn("从旧目录打开同一工作空间", footer)
                repo.releases[7]["body"] = body.replace("不构成业务回退承诺", "可回退")
                writes = repo.mutations.copy()
                for mode in ("verify", "prepare-draft", "publish-reviewed"):
                    with self.assertRaisesRegex(promotion.Refused, "does not match"):
                        promotion.promote(repo, candidate, mode)
                self.assertEqual(repo.mutations, writes)

    def test_prerelease_and_stable_have_distinct_tags_and_unchanged_bytes(self):
        repo = Repo()
        prerelease = self.candidate(repo, TAG + "-rc.1")
        promotion.promote(repo, prerelease, "prepare-draft")
        promotion.promote(repo, prerelease, "publish-reviewed")
        self.assertIsNone(repo.latest)
        self.assertTrue(repo.releases[7]["prerelease"])
        self.assertEqual(repo.tags, {"v1.3.4-rc.1": HEAD})
        stable = self.candidate(repo)
        self.assertEqual(prerelease.archive_digest_for_zip, stable.archive_digest_for_zip)
        promotion.promote(repo, stable, "prepare-draft")
        self.assertIsNone(repo.latest)
        promotion.promote(repo, stable, "publish-reviewed")
        self.assertEqual(repo.latest["tag_name"], TAG)
        self.assertFalse(repo.latest["prerelease"])
        self.assertEqual(repo.tags, {"v1.3.4-rc.1": HEAD, "v1.3.4": HEAD})
        self.assertEqual({a["digest"] for a in repo.assets[7]}, {a["digest"] for a in repo.assets[8]})
        self.assertIn("Already published", promotion.promote(repo, prerelease, "publish-reviewed"))
        self.assertEqual(repo.latest["tag_name"], TAG)

    def test_partial_draft_resumes_only_missing_file(self):
        repo = Repo()
        candidate = self.candidate(repo)
        promotion.promote(repo, candidate, "prepare-draft")
        repo.assets[7].pop()
        with self.assertRaisesRegex(promotion.Refused, "complete matching draft"):
            promotion.promote(repo, candidate, "publish-reviewed")
        writes = len(repo.mutations)
        promotion.promote(repo, candidate, "prepare-draft")
        self.assertEqual(len(repo.mutations), writes + 1)
        self.assertEqual(repo.mutations[-1][0], "upload")

    def test_conflicting_tag_release_or_assets_never_change(self):
        for kind in ("tag", "notes", "different commit", "asset", "unexpected asset", "wrong size", "public"):
            with self.subTest(kind=kind):
                repo = Repo()
                candidate = self.candidate(repo)
                promotion.promote(repo, candidate, "prepare-draft")
                if kind == "tag":
                    repo.tags[TAG] = "b" * 40
                elif kind == "notes":
                    repo.releases[7]["body"] = "Unrelated human draft"
                elif kind == "different commit":
                    repo.releases[7]["target_commitish"] = "b" * 40
                elif kind == "public":
                    repo.releases[7]["draft"] = False
                    repo.tags[TAG] = HEAD
                    repo.assets[7].clear()
                elif kind == "unexpected asset":
                    repo.assets[7][0]["name"] = "other-user-file"
                elif kind == "wrong size":
                    repo.assets[7][0]["size"] += 1
                else:
                    repo.assets[7][0]["digest"] = "sha256:" + "1" * 64
                writes = repo.mutations.copy()
                for mode in ("prepare-draft", "publish-reviewed"):
                    with self.assertRaises(promotion.Refused):
                        promotion.promote(repo, candidate, mode)
                self.assertEqual(repo.mutations, writes)

    def test_recover_only_own_interrupted_upload_placeholder(self):
        for who in ("github-actions[bot]", "another-uploader"):
            with self.subTest(who=who):
                repo = Repo()
                candidate = self.candidate(repo)
                promotion.promote(repo, candidate, "prepare-draft")
                asset = repo.assets[7][0]
                asset.update(state="starter", size=0, digest=None, uploader={"login": who})
                writes = repo.mutations.copy()
                with self.assertRaises(promotion.Refused):
                    promotion.promote(repo, candidate, "publish-reviewed")
                self.assertEqual(repo.mutations, writes)
                if who == "github-actions[bot]":
                    promotion.promote(repo, candidate, "verify")
                    self.assertEqual(repo.mutations, writes)
                    promotion.promote(repo, candidate, "prepare-draft")
                    self.assertEqual(repo.mutations[len(writes):], [("delete-empty", asset["id"]), ("upload", asset["name"])])
                else:
                    with self.assertRaises(promotion.Refused):
                        promotion.promote(repo, candidate, "prepare-draft")
                    self.assertEqual(repo.mutations, writes)

    def test_default_branch_metadata_uses_canonical_repository_url(self):
        repo = promotion.GitHub("owner/example", "test-local-only")
        with mock.patch.object(promotion.urllib.request, "urlopen", return_value=io.BytesIO(b'{"default_branch":"main"}')) as request:
            self.assertEqual(repo.get("")["default_branch"], "main")
        sent = request.call_args.args[0]
        self.assertEqual(sent.full_url, "https://api.github.com/repos/owner/example")
        self.assertIn("Authorization", sent.unredirected_hdrs)
        self.assertNotIn("Authorization", sent.headers)

    def test_upload_streams_original_named_bytes_to_repository_upload_api(self):
        repo = promotion.GitHub("owner/example", "test-local-only")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / promotion.ZIP_NAME
            path.write_bytes(b"identical verified synthetic bytes")
            received = []
            def receive(req, *, timeout):
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(req.full_url, "https://uploads.github.com/repos/owner/example/releases/7/assets?name=" + promotion.ZIP_NAME)
                self.assertEqual(req.get_header("Content-length"), str(path.stat().st_size))
                self.assertEqual(req.get_header("Content-type"), "application/zip")
                received.append(req.data.read())
                return io.BytesIO(b'{"state":"uploaded"}')
            with mock.patch.object(promotion.urllib.request, "urlopen", side_effect=receive):
                self.assertEqual(repo.upload(7, path), {"state": "uploaded"})
            self.assertEqual(received, [path.read_bytes()])

    def test_missing_release_and_permission_errors_are_distinct(self):
        repo = promotion.GitHub("owner/example", "test-local-only")
        for http_status in (404, 403, 500):
            err = promotion.urllib.error.HTTPError("https://example.invalid", http_status, "test", None, io.BytesIO())
            with mock.patch.object(promotion.urllib.request, "urlopen", side_effect=err):
                if http_status == 404:
                    self.assertIsNone(repo.get("releases/latest", optional=True))
                else:
                    with self.assertRaisesRegex(promotion.Refused, str(http_status)):
                        repo.get("releases/latest", optional=True)

    def test_wrong_source_run_job_sha_version_and_expired_artifact(self):
        for key, value, target in [
            ("event", "pull_request", "source"), ("head_branch", "topic", "source"),
            ("conclusion", "failure", "source"), ("head_repository", {"full_name": "other/fork"}, "source"),
            ("path", ".github/workflows/elsewhere.yml", "source"), ("head_sha", "b" * 40, "source"),
            ("name", "different-artifact", "artifact_meta"), ("expired", True, "artifact_meta"),
            ("digest", None, "artifact_meta"), ("workflow_run", {"id": RUN + 1, "head_sha": HEAD}, "artifact_meta"),
            ("status", "diverged", "comparison"), ("merge_base_commit", {"sha": "b" * 40}, "comparison"),
        ]:
            with self.subTest(key=key, value=value):
                repo = Repo()
                getattr(repo, target)[key] = value
                with self.assertRaises(promotion.Refused):
                    self.candidate(repo)
        repo = Repo()
        repo.jobs[0]["conclusion"] = "skipped"
        with self.assertRaisesRegex(promotion.Refused, "job"):
            self.candidate(repo)
        repo = Repo()
        repo.pyproject = repo.pyproject.replace("1.3.4", "1.3.3")
        with self.assertRaisesRegex(promotion.Refused, "version"):
            self.candidate(repo)

    def test_rehearsal_frozen_bytes_and_embedded_version(self):
        for args in [{"change_upgrade": {"passed": False}}, {"change_upgrade": {"candidate_zip_sha256": "0" * 64}},
                     {"change_upgrade": {"product_commit": "b" * 40}}, {"change_upgrade": {"previous_commit": HEAD}},
                     {"change_upgrade": {"previous_version": "1.3.4"}}, {"wheel_version": "9.9.9"}, {"build_version": "1.3.3"}]:
            with self.subTest(args=args), self.assertRaises(promotion.Refused):
                self.candidate(Repo(**args))
        repo = Repo()
        repo.artifact += b"changed after GitHub recorded the digest"
        with self.assertRaisesRegex(promotion.Refused, "GitHub's recorded bytes"):
            self.candidate(repo)

    def test_stable_release_must_still_match_rehearsal_even_after_draft_exists(self):
        repo = Repo()
        candidate = self.candidate(repo)
        promotion.promote(repo, candidate, "prepare-draft")
        stable = {"id": 4, "tag_name": "v1.3.3", "draft": False, "prerelease": False}
        repo.releases[4] = repo.latest = stable
        repo.tags["v1.3.3"] = promotion.FIRST_BASELINE[0]
        repo.assets[4] = [{"id": 55, "name": promotion.ZIP_NAME, "state": "uploaded",
                           "digest": "sha256:" + promotion.FIRST_BASELINE[1]}]
        with self.assertRaisesRegex(promotion.Refused, "baseline"):
            promotion.promote(repo, candidate, "publish-reviewed")
        receipt = {"mode": "release", "tag": "v1.3.3", "release_id": 4, "asset_id": 55}
        candidate = self.candidate(Repo(change_upgrade={"previous_source": receipt}))
        promotion.check_previous_release(repo, candidate, [stable])
        repo.assets[4][0]["id"] = 77
        with self.assertRaisesRegex(promotion.Refused, "digest"):
            promotion.check_previous_release(repo, candidate, [stable])
        repo.latest = None
        with self.assertRaisesRegex(promotion.Refused, "no readable latest"):
            promotion.check_previous_release(repo, candidate, [stable])

    def test_version_notes_must_cover_the_product_ledger_and_rollback(self):
        repo = Repo()
        repo.notes = "## 本版改动\n用户需求\n## 账本格式\n  \n## 回退范围\n测试"
        with self.assertRaisesRegex(promotion.Refused, "账本格式"):
            self.candidate(repo)
        for invalid in ("v1.3.4-rc.0", "v1.3.4-preview", "v1.3.4-rc.01", "latest", "v1.03.4"):
            with self.assertRaises(promotion.Refused):
                promotion.input_identity(invalid, HEAD, RUN)

    def test_first_release_rejects_unknown_baseline_artifact(self):
        repo = Repo(change_upgrade={"previous_source": {"mode": "artifact", "artifact_id": 9, "run_id": 99}})
        with self.assertRaisesRegex(promotion.Refused, "pinned"):
            promotion.promote(repo, self.candidate(repo), "prepare-draft")
        self.assertFalse(repo.mutations)


class NoticeRepo(Repo):
    repo = "baiyangfu-hash/SW008-Cockpit"
    untagged = "untagged-65756f3401f7d7cd5832"

    def all(self, path, key=None):
        rows = super().all(path, key)
        if path == "releases":
            for row in rows:
                row["assets"] = copy.deepcopy(self.assets.get(row["id"], []))
        return rows

    def get(self, path, optional=False):
        if not path:
            return {"default_branch": "main"}
        if path == "releases/494829416":
            return {**super().get(path), "assets": copy.deepcopy(self.assets[494829416])}
        return super().get(path, optional)

    def change(self, method, path, data):
        self.mutations.append((method, path, data))
        assert (method, path) == ("PATCH", "releases/494829416")
        assert set(data) in ({"body"}, {"tag_name"}, {"tag_name", "body"})
        # Model the API losing a draft's tag association when the caller omits tag_name.
        if "tag_name" not in data:
            self.releases[494829416]["tag_name"] = self.untagged
        self.releases[494829416].update(data)
        return copy.deepcopy({**self.releases[494829416], "assets": self.assets[494829416]})


class TestRcNotice(unittest.TestCase):
    rc = "v1.5.4-rc.1"
    restore = "restore-rc-draft-tag"
    original = "关闭旧程序，用新目录内的驾驶舱打开原工作空间。保留原程序目录和个人账本以备核查。"
    revision = ("关闭旧程序，仅用新目录内的驾驶舱打开原有的独立演练工作空间。"
                "没有演练工作空间时跳过升级验证，请勿打开或写入真实业务工程。保留原程序目录和个人账本以备核查。")

    def setUp(self):
        # Same dispatch, job, artifact and release identifiers. Only the body and file
        # fingerprints below are replaced with those of a tiny local synthetic delivery.
        self.enterContext(mock.patch.multiple(
            sys.modules[__name__], TAG="v1.5.4", HEAD="ddeab25e0768ce2693e6454d628a3e5d6344aed5",
            RUN=51357937385, ASSET=17678245442))
        previous = "68aea8ceebc41929ff4073e91a98ae775e61335f"
        receipt = {"mode": "release", "tag": "v1.5.3", "release_id": 4, "asset_id": 55}
        repo = self.repo = NoticeRepo(wheel_version="1.5.4", build_version="1.5.4", change_upgrade={
            "previous_version": "1.5.3", "previous_commit": previous, "previous_source": receipt})
        repo.source["id"] = RUN
        repo.latest = repo.releases[4] = {"id": 4, "tag_name": "v1.5.3", "draft": False, "prerelease": False}
        repo.tags["v1.5.3"] = previous
        repo.assets[4] = [{"id": 55, "name": promotion.ZIP_NAME, "state": "uploaded",
                           "digest": "sha256:" + promotion.FIRST_BASELINE[1]}]
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.candidate = promotion.prepare_candidate(repo, self.rc, HEAD, RUN, repo.artifact_meta, folder)
        self.new = self.candidate.identity(repo.repo)
        self.assertEqual(self.new.count(self.revision), 1)
        self.old = self.new.replace(self.revision, self.original)
        self.draft = repo.releases[494829416] = {
            "id": 494829416, "tag_name": self.rc, "target_commitish": HEAD, "draft": True,
            "prerelease": True, "published_at": None, "name": "SW008-Cockpit " + self.rc, "body": self.old}
        ids = {promotion.ZIP_NAME: 928905533, promotion.CHECKSUM_NAME: 928905460}
        self.assertEqual({name: pin[0] for name, pin in promotion.REFRESH_ASSETS.items()}, ids)
        pins = {name: (ids[name], path.stat().st_size, "sha256:" + promotion.sha256(path))
                for name, path in self.candidate.assets.items()}
        self.assets = repo.assets[494829416] = [
            {"name": name, "id": aid, "size": size, "digest": sha, "state": "uploaded"}
            for name, (aid, size, sha) in pins.items()]
        self.enterContext(mock.patch.object(promotion, "GitHub", return_value=repo))
        self.enterContext(mock.patch.dict(promotion.os.environ, {
            "GITHUB_REPOSITORY": repo.repo, "GH_TOKEN": "local-only",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main"}))
        self.enterContext(mock.patch.object(promotion, "REFRESH_ASSETS", pins))
        self.body_pin = (len(self.old.encode()), digest(self.old.encode()))
        self.enterContext(mock.patch.object(promotion, "REFRESH_BODY", self.body_pin))
        self.enterContext(mock.patch.object(promotion, "REVIEWED_RC_BODY", (len(self.new.encode()), digest(self.new.encode()))))

    def invoke(self, mode="refresh-rc-notice", tag=None, commit=None, run=None):
        argv = ["promote_release.py", mode, tag or self.rc, commit or HEAD, str(run or RUN)]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdout", new_callable=io.StringIO) as output:
            promotion.main()
            return output.getvalue()

    def refused(self, **args):
        with self.assertRaises(promotion.Refused):
            self.invoke(**args)
        self.assertEqual(self.repo.mutations, [])

    def test_only_body_updated_once_and_rechecked(self):
        original = copy.deepcopy((self.repo.assets, self.repo.latest, self.repo.tags, self.draft))
        self.assertIn("Updated", self.invoke())
        self.assertEqual(self.draft["body"], self.old.replace(self.original, self.revision, 1))
        self.assertIn("already verified", self.invoke())
        self.assertIn("Verified", self.invoke("verify"))
        self.assertEqual(self.repo.mutations, [("PATCH", "releases/494829416", {"tag_name": self.rc, "body": self.new})])
        self.assertEqual((self.repo.assets, self.repo.latest, self.repo.tags, {**self.draft, "body": self.old}), original)

    def test_stable_body_byte_parity_with_original_generator(self):
        self.candidate.tag = TAG
        self.candidate.archive_digest = "0" * 64
        self.candidate.assets[promotion.CHECKSUM_NAME].write_bytes(
            b"5ad1e7ee0d87b04e1201c413e43ff0534741b1d255bba82e4d3b5fa5edb59f63  SW008-Cockpit-Windows-x64.zip\n")
        body = self.candidate.identity(self.repo.repo).encode()
        self.assertEqual(digest(body), "23541c31d5bb9e449c0a40b457e5ce5dbf6162707cd14c95c85e33f32e52c856")

    def test_simulated_omitted_tag_drifts_despite_correct_body(self):
        row = self.repo.change("PATCH", "releases/494829416", {"body": self.new})
        self.assertEqual((row["tag_name"], row["body"], row["draft"]), (self.repo.untagged, self.new, True))
        self.assertEqual(set(self.repo.tags), {"v1.5.3"})

    def test_restore_only_pinned_tag_once_and_revalidate_on_repeat(self):
        self.draft.update(tag_name=self.repo.untagged, body=self.new)
        original = copy.deepcopy((self.draft, self.repo.assets, self.repo.tags, self.repo.latest))
        self.refused(mode="refresh-rc-notice")
        with mock.patch.object(self.repo, "all", wraps=self.repo.all) as listing, \
                mock.patch.object(self.repo, "get", wraps=self.repo.get) as details:
            self.assertIn("Updated", self.invoke(self.restore))
            self.assertEqual(listing.call_args_list.count(mock.call("releases")), 2)
            self.assertEqual(details.call_args_list.count(mock.call("releases/494829416")), 2)
        self.assertEqual(self.draft["tag_name"], self.rc)
        self.assertEqual(({**self.draft, "tag_name": self.repo.untagged}, self.repo.assets, self.repo.tags, self.repo.latest),
                         original)
        self.assertIn("already verified", self.invoke(self.restore))
        with mock.patch.dict(self.assets[0], id=7), self.assertRaises(promotion.Refused):
            self.invoke(self.restore)
        self.assertIn("Verified", self.invoke("verify"))
        self.assertEqual(self.repo.mutations, [("PATCH", "releases/494829416", {"tag_name": self.rc})])

    def test_restore_cannot_refresh_body_or_change_release_identity(self):
        self.refused(mode=self.restore)
        self.draft.update(tag_name=self.repo.untagged, body=self.new)
        for key, value in (("id", 7), ("draft", False), ("prerelease", False), ("published_at", "published"),
                           ("tag_name", "untagged-other"), ("tag_name", TAG), ("target_commitish", "f" * 40),
                           ("name", "other"), ("body", self.old), ("body", self.new + "\n")):
            with self.subTest(key=key, value=str(value)[:12]), mock.patch.dict(self.draft, {key: value}):
                self.refused(mode=self.restore)
        with mock.patch.object(promotion, "REVIEWED_RC_BODY", (len(self.new.encode()), "0" * 64)):
            self.refused(mode=self.restore)
        with mock.patch.dict(self.repo.releases, {4: self.repo.latest}, clear=True):
            self.refused(mode=self.restore)
        for tag in (self.rc, self.repo.untagged):
            with self.subTest(ref=tag), mock.patch.dict(self.repo.tags, {tag: HEAD}):
                self.refused(mode=self.restore)
            duplicate = {**self.draft, "id": 9, "tag_name": tag, "name": "other"}
            with self.subTest(duplicate=tag), mock.patch.dict(self.repo.releases, {9: duplicate}):
                self.refused(mode=self.restore)

    def test_restore_rejects_wrong_dispatch_source_and_latest(self):
        self.draft.update(tag_name=self.repo.untagged, body=self.new)
        for args in ({"tag": TAG}, {"tag": TAG + "-rc.2"}, {"commit": "f" * 40}, {"run": RUN + 1}):
            with self.subTest(args=args):
                self.refused(mode=self.restore, **args)
        for obj, updates in ((self.repo.source, {"run_attempt": 2}), (self.repo.source, {"id": RUN + 1}),
                             (self.repo.artifact_meta, {"expired": True}), (self.repo.jobs[0], {"conclusion": "skipped"}),
                             (self.repo.latest, {"tag_name": "v1.5.2"}), (self.repo.assets[4][0], {"id": 99}),
                             (promotion.os.environ, {"GITHUB_REF": "refs/heads/other"}),
                             (promotion.os.environ, {"GITHUB_EVENT_NAME": "push"})):
            with self.subTest(updates=updates), mock.patch.dict(obj, updates):
                self.refused(mode=self.restore)
        with mock.patch.object(promotion, "REFRESH_ARTIFACT", ASSET + 1):
            self.refused(mode=self.restore)

    def test_restore_rejects_missing_extra_or_changed_assets(self):
        self.draft.update(tag_name=self.repo.untagged, body=self.new)
        for asset in self.assets:
            for key, value in (("id", 7), ("size", 0), ("state", "starter"), ("digest", "sha256:" + "0" * 64)):
                with self.subTest(name=asset["name"], key=key), mock.patch.dict(asset, {key: value}):
                    self.refused(mode=self.restore)
        for group in (self.assets[:1], self.assets + self.assets):
            with mock.patch.dict(self.repo.assets, {494829416: group}):
                self.refused(mode=self.restore)

    def test_restore_stops_when_id_read_disagrees_with_list(self):
        self.draft.update(tag_name=self.repo.untagged, body=self.new)
        get = self.repo.get

        def concurrent(path, **kwargs):
            row = get(path, **kwargs)
            if path == "releases/494829416":
                row.update(change)
            return row

        for change in ({"tag_name": self.rc}, {"body": self.old}, {"target_commitish": "f" * 40}, {"assets": []}):
            with self.subTest(key=list(change)), mock.patch.object(self.repo, "get", side_effect=concurrent):
                self.refused(mode=self.restore)

    def test_restore_stops_on_uncertain_patch_or_changed_readback(self):
        self.draft.update(tag_name=self.repo.untagged, body=self.new)
        change = self.repo.change

        def uncertain(*args):
            result = change(*args)
            if fault == "timeout":
                raise TimeoutError
            if fault == "response":
                result["tag_name"] = self.repo.untagged
            elif fault == "wrong_asset":
                result["assets"][0]["id"] += 1
            elif fault == "readback":
                self.draft["tag_name"] = self.repo.untagged
            elif fault == "body":
                self.draft["body"] = self.old
            elif fault == "ref":
                self.repo.tags[self.rc] = HEAD
            elif fault == "latest":
                self.repo.latest["tag_name"] = "v1.5.2"
            return result

        for fault in ("timeout", "response", "wrong_asset", "readback", "body", "ref", "latest"):
            with self.subTest(fault=fault), mock.patch.object(self.repo, "change", side_effect=uncertain), \
                    mock.patch.dict(self.draft), mock.patch.dict(self.repo.tags), mock.patch.dict(self.repo.latest):
                with self.assertRaises(TimeoutError if fault == "timeout" else promotion.Refused):
                    self.invoke(self.restore)
                self.assertEqual(self.repo.mutations, [("PATCH", "releases/494829416", {"tag_name": self.rc})])
                self.repo.mutations.clear()

    def test_other_modes_do_not_refresh_old_draft(self):
        for mode in ("verify", "prepare-draft", "publish-reviewed"):
            with self.subTest(mode=mode):
                self.refused(mode=mode)

    def test_only_manual_default_branch_and_exact_rc_source(self):
        for args in ({"tag": TAG}, {"tag": TAG + "-rc.2"}, {"commit": "f" * 40}, {"run": RUN + 1}):
            with self.subTest(args=args):
                self.refused(**args)
        for env in ({"GITHUB_REF": "refs/heads/other"}, {"GITHUB_EVENT_NAME": "push"}):
            with self.subTest(env=env), mock.patch.dict(promotion.os.environ, env):
                self.refused()
        for key, value in (("id", RUN + 1), ("run_attempt", 2), ("head_sha", "f" * 40)):
            with self.subTest(key=key), mock.patch.dict(self.repo.source, {key: value}):
                self.refused()
        with mock.patch.object(promotion, "REFRESH_ARTIFACT", ASSET + 1):
            self.refused()
        with mock.patch.dict(self.repo.jobs[0], conclusion="skipped"):
            self.refused()

    def test_draft_identity_body_and_latest_drift(self):
        for key, value in (("id", 7), ("draft", False), ("prerelease", False), ("tag_name", TAG),
                           ("target_commitish", "f" * 40), ("name", "edited"), ("body", self.old + "\n"),
                           ("body", self.new + "\n")):
            with self.subTest(key=key), mock.patch.dict(self.draft, {key: value}):
                self.refused()
        with mock.patch.object(promotion, "REFRESH_BODY", (self.body_pin[0], "0" * 64)):
            self.refused()
        with mock.patch.dict(self.repo.tags, {self.rc: HEAD}):
            self.refused()
        with mock.patch.dict(self.repo.latest, tag_name="v1.5.2"):
            self.refused()
        with mock.patch.dict(self.repo.releases, {4: self.repo.latest}, clear=True):
            self.refused()

    def test_missing_replaced_or_changed_assets_are_not_repaired(self):
        for asset in self.assets:
            for key, value in (("id", 8), ("size", 0), ("state", "starter"), ("digest", "sha256:" + "0" * 64)):
                with self.subTest(name=asset["name"], field=key), mock.patch.dict(asset, {key: value}):
                    self.refused()
        for group in (self.assets[:1], self.assets + self.assets):
            with mock.patch.dict(self.repo.assets, {494829416: group}):
                self.refused()

    def test_changed_at_final_read_stops_before_patch(self):
        get = self.repo.get

        def edited(path, **kwargs):
            row = get(path, **kwargs)
            if path == "releases/494829416":
                if fault == "body":
                    row["body"] += "!"
                else:
                    row["assets"][0]["id"] += 1
            return row

        for fault in ("body", "assets"):
            with self.subTest(fault=fault), mock.patch.object(self.repo, "get", side_effect=edited):
                self.refused()

    def test_write_timeout_after_mutation_never_retries(self):
        change = self.repo.change

        def lost(*args):
            change(*args)
            raise TimeoutError

        with mock.patch.object(self.repo, "change", side_effect=lost), self.assertRaises(TimeoutError):
            self.invoke()
        self.assertIn("already verified", self.invoke())
        self.assertEqual(len(self.repo.mutations), 1)

    def test_unconfirmed_write_or_drift_after_write_stops(self):
        change = self.repo.change

        def inconsistent(*args):
            result = change(*args)
            if fault == "response":
                result["body"] = self.old
            elif fault == "readback":
                self.draft["body"] += "!"
            elif fault == "asset":
                self.assets[0]["id"] += 1
            else:
                self.repo.latest["tag_name"] = "v1.5.2"
            return result

        for fault in ("response", "readback", "asset", "latest"):
            with self.subTest(fault=fault), mock.patch.object(self.repo, "change", side_effect=inconsistent), \
                    mock.patch.dict(self.draft), mock.patch.dict(self.assets[0]), mock.patch.dict(self.repo.latest):
                with self.assertRaises(promotion.Refused):
                    self.invoke()
                self.assertEqual(len(self.repo.mutations), 1)
                self.repo.mutations.clear()


if __name__ == "__main__":
    unittest.main()
