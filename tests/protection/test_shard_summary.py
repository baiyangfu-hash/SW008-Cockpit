"""Offline checks for the diagnostic-only shard epilogue. All records are synthetic."""
import hashlib
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

GATE = runpy.run_path(str(Path(__file__).with_name("gate.py")))
SECRET = "PRIVATE_SENTINEL_[pin-path-stdin]"


class ShardSummaryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.inputs = self.root / "inputs"
        self.receipt = self.root / "receipt"
        self.inputs.mkdir()
        self.receipt.mkdir()
        self.output = self.root / "summary.md"
        self.group = "workspace"
        self.nodes = [f"test_local.py::test_{i}[{SECRET}]" for i in range(1, 197)]
        self.write_inputs()
        self.events = []

    def write_inputs(self):
        (self.inputs / "manifest.json").write_text(json.dumps({"collection": self.nodes, "groups": {self.group: self.nodes}}))

    def timing(self, start, end):
        (self.receipt / "timing.json").write_text(json.dumps({
            "prepare_start": start - 6, "start": start, "end": end,
            "elapsed": end - start, "runner": SECRET,
        }))

    def progress(self, tail=""):
        data = "".join(json.dumps(row) + "\n" for row in self.events) + tail
        (self.receipt / "progress.jsonl").write_text(data)

    def junit(self, outcomes):
        root = ET.Element("testsuites")
        suite = ET.SubElement(root, "testsuite", tests=str(len(outcomes)), failures=str(outcomes.count("failure")),
                              errors=str(outcomes.count("error")), skipped=str(outcomes.count("skipped")))
        for node, outcome in zip(self.nodes, outcomes):
            case = ET.SubElement(suite, "testcase", name=SECRET)
            ET.SubElement(ET.SubElement(case, "properties"), "property", name="frozen_nodeid", value=node)
            if outcome:
                ET.SubElement(case, outcome, message=SECRET).text = SECRET
        ET.ElementTree(root).write(self.receipt / "results.xml", encoding="utf-8")

    def digests(self):
        return {p: hashlib.sha256(p.read_bytes()).digest() for folder in (self.inputs, self.receipt)
                for p in folder.iterdir()}

    def exercise(self, target=None, expected_error=None):
        entry = GATE["run_shard"]
        before = self.digests()
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(self.output)}), \
             patch.dict(entry.__globals__, {"run_group": target or (lambda *_: None)}):
            if expected_error is None:
                entry(self.group, self.inputs, self.receipt)
            else:
                with self.assertRaises(expected_error) as caught:
                    entry(self.group, self.inputs, self.receipt)
                if isinstance(caught.exception, subprocess.CalledProcessError):
                    self.assertEqual(caught.exception.returncode, 17)
        self.assertEqual(before, self.digests())
        summary = self.output.read_text() if self.output.is_file() else ""
        self.assertNotIn(SECRET, summary)
        self.assertNotIn(str(self.root), summary)
        return summary

    def test_anonymous_historical_shape_timeout(self):
        self.timing(1000, 1720)
        clock = 1000.5
        for i, node in enumerate(self.nodes[:194]):
            duration = {3: 95, 5: 47, 7: 37}.get(i, 1)
            self.events.extend([[clock, "start", node], [clock + duration, "finish", node]])
            clock += duration + .25
        self.events.append([1717.2, "start", self.nodes[194]])
        self.progress()
        def timeout(*_):
            subprocess.run([sys.executable, "-I", "-c", "import time; time.sleep(2)"], timeout=.05, check=True)
        summary = self.exercise(timeout, subprocess.TimeoutExpired)
        for value in ("timeout", "195 starts / 194 finishes", "#195 open: 2.8 s", "#4 95.0 s",
                      "#6 47.0 s", "#8 37.0 s", "JUnit: unknown"):
            self.assertIn(value, summary)
        self.assertLess(summary.index("#4 95.0 s"), summary.index("#8 37.0 s"))

    def test_success_failure_and_missing_receipts(self):
        self.nodes = self.nodes[:2]
        self.write_inputs()
        self.timing(10, 20)
        self.events = [[10 + i, e, n] for i, (n, e) in
                       enumerate((n, e) for n in self.nodes for e in ("start", "finish"))]
        self.progress()
        self.junit(["", ""])
        self.assertIn("JUnit: 2 passed, 0 failed, 0 errors, 0 skipped", self.exercise())
        self.output.unlink()
        self.junit(["", "failure"])
        def failed(*_):
            subprocess.run([sys.executable, "-I", "-c", "raise SystemExit(17)"], check=True)
        summary = self.exercise(failed, subprocess.CalledProcessError)
        self.assertIn("JUnit: 1 passed, 1 failed, 0 errors, 0 skipped", summary)
        self.assertIn("first adverse: #2 failure", summary)
        self.output.unlink()
        for f in self.receipt.iterdir():
            f.unlink()
        summary = self.exercise(failed, subprocess.CalledProcessError)
        for label in ("Timing: unknown", "Progress: unknown", "JUnit: unknown"):
            self.assertIn(label, summary)

    def test_bad_tail_order_clock_and_xml(self):
        self.timing(10, 20)
        self.events = [[11, "start", self.nodes[0]], [12, "finish", self.nodes[0]]]
        self.progress(tail='[13, "start", "PRIVATE_SENTINEL_')
        (self.receipt / "results.xml").write_text("<bad " + SECRET)
        summary = self.exercise()
        self.assertIn("incomplete tail", summary)
        self.assertIn("1 starts / 1 finishes", summary)
        self.assertIn("JUnit: unknown", summary)
        for row in ([11, "start", self.nodes[1]], [13, "finish", self.nodes[1]],
                    [13, "start", self.nodes[0]], [float("nan"), "start", self.nodes[1]]):
            with self.subTest(row=row):
                self.output.unlink()
                self.events = self.events[:2] + [row]
                self.progress()
                self.assertIn("Progress: unknown", self.exercise())

    def test_real_pytest_observer_exit_and_junit(self):
        # Exercise the production observer and pytest on a disposable portable case.
        suite = self.root / "suite"
        suite.mkdir()
        (suite / "test_demo.py").write_text(
            'import os\ndef test_demo():\n    assert os.environ["DEMO_PASS"] == "yes"\n'
        )
        observer = str(Path(__file__).with_name("observe.py").resolve())
        command = [sys.executable, "-I", "-B", observer, str(suite), str(self.receipt)]
        subprocess.run([*command, "freeze"], cwd=self.root, capture_output=True, check=True)
        self.nodes = json.loads((self.receipt / "collection.json").read_text())
        self.write_inputs()
        entry = GATE["run_shard"]
        digests_after_test = {}

        def run_observer(*_):
            process = subprocess.run(
                [*command, self.group, str(self.inputs / "manifest.json")],
                cwd=self.root, capture_output=True,
            )
            digests_after_test.update(self.digests())
            process.check_returncode()

        for flag, expected in (("yes", 0), ("no", 1)):
            with self.subTest(flag=flag):
                digests_after_test.clear()
                with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(self.output), "DEMO_PASS": flag}), \
                     patch.dict(entry.__globals__, {"run_group": run_observer}):
                    if expected:
                        with self.assertRaises(subprocess.CalledProcessError) as caught:
                            entry(self.group, self.inputs, self.receipt)
                        self.assertEqual(caught.exception.returncode, expected)
                    else:
                        entry(self.group, self.inputs, self.receipt)
                self.assertEqual(digests_after_test, self.digests())
                result = self.output.read_text()
                self.assertIn("1 starts / 1 finishes", result)
                self.assertIn("1 passed, 0 failed" if expected == 0 else "0 passed, 1 failed", result)
                self.output.unlink()
                (self.receipt / "progress.jsonl").unlink()

    def test_staggered_groups_emit_only_their_own_clock(self):
        for group, start in (("workspace", 1000), ("workflow", 1100)):
            self.group = group
            self.write_inputs()
            self.timing(start, start + 700)
            summary = self.exercise()
            self.assertIn("local elapsed 700.0 s", summary)
            self.assertIn("00:16:40" if group == "workspace" else "00:18:20", summary)
            self.assertIn("00:28:20" if group == "workspace" else "00:30:00", summary)
            self.assertNotIn("800.0", summary)
            self.output.unlink()

    def test_unwritable_summary_preserves_success_and_original_error(self):
        self.output.mkdir()
        self.exercise()
        def fail(*_):
            raise subprocess.CalledProcessError(17, SECRET)
        self.exercise(fail, subprocess.CalledProcessError)
