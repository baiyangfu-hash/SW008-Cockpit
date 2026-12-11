"""Synthetic acceptance and fail-closed cases for the installed Windows gate."""
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

gate = runpy.run_path(str(Path(__file__).with_name("gate.py")))
write = gate["write"]


class ReceiptsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        inputs = self.root / "protection-input"
        inputs.mkdir()
        ids = ["project-data-tests/test_m1_hooks.py::test_a", "project-data-tests/test_m2b_desk.py::test_b"]
        self.identity = {"head": "example", "tree": "test-tree", "wheel": "synthetic", "run": "1"}
        self.git = {
            "archive_sha256": "a" * 64, "version": "git version 2.56.1.windows.2",
            "launcher_sha256": "b" * 64, "core_sha256": "c" * 64,
        }
        self.environment = {
            "os": "Windows-test", "python": "3.12.10", "packages": [{"name": "pytest", "version": "9.1.1"}],
            "git": self.git,
        }
        write(inputs / "collection.json", ids)
        write(inputs / "manifest.json", {"collection": ids, "groups": gate["assign"](ids)})
        write(inputs / "environment.json", self.environment)
        write(inputs / "git-process.json", self.git)
        write(inputs / "runner-image.json", {"image": "freeze-image"})
        write(inputs / "binding.json", self.identity)
        jobs = []
        for runner_id, (group, node) in enumerate(zip(gate["GROUPS"], ids), 1):
            folder = self.root / ("protection-" + group)
            folder.mkdir()
            for name in ("collection", "environment", "binding", "git-process"):
                (folder / (name + ".json")).write_bytes((inputs / (name + ".json")).read_bytes())
            write(folder / "runner-image.json", {"image": f"{group}-image"})
            write(folder / "timing.json", dict(prepare_start=10, start=20, end=30, elapsed=10, runner=group))
            jobs.append(dict(id=runner_id + 10, run_id=1, name=f"protection ({group})", runner_id=runner_id,
                             runner_name=group, labels=["windows-latest"], conclusion="success",
                             created_at="2026-01-01T00:00:00Z", started_at="2026-01-01T00:00:02Z"))
            with (folder / "progress.jsonl").open("w", encoding="utf-8") as log:
                for event in ("start", "finish"):
                    print(json.dumps([20, event, node]), file=log)
            result = ET.Element("testsuites")
            suite = ET.SubElement(result, "testsuite", tests="1", errors="0", skipped="0", failures="0")
            module, name = node.split("::")
            case = ET.SubElement(suite, "testcase", classname=module[:-3].replace("/", "."), name=name)
            ET.SubElement(ET.SubElement(case, "properties"), "property", name="frozen_nodeid", value=node)
            ET.ElementTree(result).write(folder / "results.xml")
        write(self.root / "jobs.json", {"jobs": jobs})

    def verify(self):
        gate["verify"](self.root, self.identity, self.root, self.git)

    def test_different_runner_images_are_diagnostic(self):
        self.verify()
        self.assertEqual(len(ET.parse(self.root / "project-data-checks.xml").findall(".//testcase")), 2)

    def test_missing_group_artifact(self):
        (self.root / "protection-workspace").rename(self.root / "not-downloaded")
        with self.assertRaises(FileNotFoundError):
            self.verify()
        self.assertFalse((self.root / "project-data-checks.xml").exists())

    def test_omitted_case_even_if_junit_claims_success(self):
        path = self.root / "protection-workflow/results.xml"
        path.write_text('<testsuites><testsuite tests="0" failures="0" errors="0" skipped="0"/></testsuites>')
        with self.assertRaisesRegex(ValueError, "missing, repeated"):
            self.verify()
        self.assertFalse((self.root / "project-data-checks.xml").exists())

    def test_replayed_group_for_other_wheel(self):
        write(self.root / "protection-workflow/binding.json", {**self.identity, "wheel": "other"})
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.verify()

    def test_hard_environment_difference(self):
        folder = self.root / "protection-workflow"
        for field, different in (
            ("os", "other Windows"), ("python", "3.12.11"), ("packages", [{"name": "pytest", "version": "9.1.2"}]),
        ):
            with self.subTest(field=field):
                write(folder / "environment.json", {**self.environment, field: different})
                with self.assertRaisesRegex(ValueError, "environment differs"):
                    self.verify()

    def test_consistent_but_different_git_in_one_group(self):
        folder = self.root / "protection-workflow"
        different = {**self.git, "core_sha256": "d" * 64}
        write(folder / "environment.json", {**self.environment, "git": different})
        write(folder / "git-process.json", different)
        with self.assertRaisesRegex(ValueError, "environment differs"):
            self.verify()

    def test_git_process_cannot_be_replaced_by_the_environment_record(self):
        folder = self.root / "protection-workflow"
        write(folder / "git-process.json", {**self.git, "launcher_sha256": "d" * 64})
        with self.assertRaisesRegex(ValueError, "Git process receipt mismatch"):
            self.verify()
        (folder / "git-process.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.verify()

    def test_invalid_and_legacy_environments(self):
        folder = self.root / "protection-workflow"
        for invalid in (
            {key: value for key, value in self.environment.items() if key != "git"},
            {**self.environment, "git": {**self.git, "core_sha256": ""}},
            {**self.environment, "image": "legacy"},
        ):
            with self.subTest(environment=invalid):
                write(folder / "environment.json", invalid)
                with self.assertRaisesRegex(ValueError, "Invalid protection environment|invalid protection Git"):
                    self.verify()

    def test_frozen_git_must_match_pinned_bundle(self):
        different = {**self.git, "launcher_sha256": "d" * 64}
        with self.assertRaisesRegex(ValueError, "Frozen Git differs"):
            gate["verify"](self.root, self.identity, self.root, different)
