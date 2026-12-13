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
from unittest import mock
import zipfile
from pathlib import Path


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
            assert data == {"draft": False, "prerelease": row["prerelease"], "make_latest": "false" if row["prerelease"] else "true"}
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


if __name__ == "__main__":
    unittest.main()
