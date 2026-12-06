"""Observe pristine collection, then dispatch a frozen whole-module subsequence."""
import json
import os
from pathlib import Path
import sys
import time

import pytest


class Observer:
    def __init__(self, evidence, mode, expected):
        self.evidence = evidence
        self.mode = mode
        self.expected = expected

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items):
        ids = [item.nodeid for item in items]
        (self.evidence / "collection.json").write_text(json.dumps(ids), encoding="utf-8")
        if self.mode == "freeze":
            return
        if ids != self.expected["collection"]:
            raise pytest.UsageError("Runner collection differs from the frozen collection")
        selected = set(self.expected["groups"][self.mode])
        items[:] = [item for item in items if item.nodeid in selected]
        for item in items:
            item.user_properties.append(("frozen_nodeid", item.nodeid))

    def record(self, event, nodeid):
        with (self.evidence / "progress.jsonl").open("a", encoding="utf-8") as log:
            print(json.dumps([time.time(), event, nodeid]), file=log, flush=True)
            os.fsync(log.fileno())

    def pytest_runtest_logstart(self, nodeid, location):
        self.record("start", nodeid)

    def pytest_runtest_logfinish(self, nodeid, location):
        self.record("finish", nodeid)


def main():
    suite, evidence = map(Path, sys.argv[1:3])
    mode = sys.argv[3]
    sys.path.append(str(suite))
    expected = json.loads(Path(sys.argv[4]).read_text()) if mode != "freeze" else None
    args = ["-q", "-ra", "--durations=8", "--import-mode=importlib"]
    if mode == "freeze":
        args.append("--collect-only")
    else:
        args.extend(["--junitxml", str(evidence / "results.xml")])
    return pytest.main([*args, str(suite)], plugins=[Observer(evidence, mode, expected)])


if __name__ == "__main__":
    sys.exit(main())
