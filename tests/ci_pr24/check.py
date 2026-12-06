"""PR 24 diagnostic only. All product code and tests come from the frozen inputs."""
import ast
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import platform
import runpy
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

HEAD = "961c823662b9cca95b1bb49ace89ff22193ff0af"
TREE = "b100f54f2a4e3cc8c8dc0f95e193fdaf5e8ea477"
WHEEL = "1e9167840b79a497f6207967b63fb46fb93758ff43695a7ef40c68b3875a209e"
GROUPS = ("workspace", "workflow")
# Keep all imported fixture providers in the same shard as their consumers.
WORKSPACE = set("""
test_m1_hooks test_m1_studio_state test_m2a_workbench test_r1_worktree
test_r1_vartable_export test_r1_entrypoints_final test_m1_change_ledger
test_m1_studio_cli test_m1_studio_ui test_m1_workbench_pause test_m2a_triage
test_m2a_daily test_m1_project_identity test_m1_delivery_selection test_m2a_tracks
""".split())


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, data):
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def partition(ids):
    assert len(ids) == len(set(ids)) == 203, "Unexpected frozen collection"
    groups = {name: [] for name in GROUPS}
    for node in ids:
        module = Path(node.split("::")[0]).stem
        groups["workspace" if module in WORKSPACE else "workflow"].append(node)
    assert all(groups.values())
    return groups


def execute(mode, root):
    source = Path.cwd() / "frozen"
    trial = root / "pr24-shards"
    evidence = trial / "evidence"
    evidence.mkdir(parents=True)
    suite = trial / "project-data-tests"
    suite.mkdir()
    caller = trial / "启动位置 outside source"
    caller.mkdir()
    start = time.time()
    checkout = subprocess.check_output(["git", "rev-parse", "HEAD", "HEAD^{tree}"], cwd=source, text=True).split()
    assert checkout == [HEAD, TREE]
    wheel, = (root / "input").rglob("*.whl")
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == WHEEL
    h = runpy.run_path(str(source / "tests/test_installed_product.py"))
    env = h["clean_environment"](trial)
    venv = trial / "clean-venv"
    python = str(venv / "Scripts/python.exe")

    def run(*cmd):
        subprocess.run(cmd, cwd=caller, env=env, check=True)

    run(sys.executable, "-I", "-X", "utf8", "-m", "venv", str(venv))
    pip = [python, "-I", "-X", "utf8", "-m", "pip", "install", "--disable-pip-version-check",
           "--constraint", str(source / "requirements/windows-py312.txt")]
    run(*pip, str(wheel))
    run(*pip, "pytest>=8,<10", "ruff>=0.5,<0.17", "mypy>=1,<3")
    run(python, "-I", "-X", "utf8", "-c", h["PROBE"], str(source))
    packages = json.loads(subprocess.check_output([python, "-I", "-m", "pip", "list", "--format=json",
                                                  "--disable-pip-version-check"], cwd=caller, env=env))
    identity = dict(head=HEAD, tree=TREE, wheel=WHEEL, image=os.environ["ImageVersion"],
                    os=platform.platform(), python=platform.python_version(), packages=packages)
    save(evidence / "identity.json", identity)
    modules = [*("test_m1_" + m for m in h["M1_SUITES"]), *h["M2_SUITES"],
               "test_r1_worktree", "test_r1_vartable_export", "test_r1_entrypoints_final"]
    for m in modules:
        path = source / "tests/unit_portable" / (m + ".py")
        imports = [node.module for node in ast.walk(ast.parse(path.read_bytes()))
                   if isinstance(node, ast.ImportFrom) and node.module in modules]
        assert all((name in WORKSPACE) == (m in WORKSPACE) for name in imports), (m, imports)
        shutil.copyfile(path, suite / (m + ".py"))
    cmd = [python, "-I", "-u", "-X", "utf8", str(Path(__file__).with_name("observe.py").resolve()),
           str(suite), str(evidence), mode]
    if mode != "freeze":
        cmd.append(str(root / "plan/manifest.json"))
    started = time.time()
    monotonic = time.monotonic()
    timing = dict(host=platform.node(), runner=os.environ["RUNNER_NAME"], setup_start=start, start=started, setup_seconds=started-start)
    try:
        with (evidence / "pytest.log").open("wb") as log:
            subprocess.run(cmd, cwd=caller, env=env, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=720)
    finally:
        timing.update(end=time.time(), elapsed=time.monotonic()-monotonic)
        save(evidence / "timing.json", timing)
    if mode == "freeze":
        ids = read(evidence / "collection.json")
        assert {Path(n.split("::")[0]).stem for n in ids} == set(modules)
        save(evidence / "manifest.json", dict(collection=ids, groups=partition(ids)))


def verify(root):
    freeze = root / "pr24-freeze"
    manifest = read(freeze / "manifest.json")
    ids = read(freeze / "collection.json")
    groups = partition(ids)
    assert manifest == dict(collection=ids, groups=groups)
    identity = read(freeze / "identity.json")
    assert [identity[k] for k in ("head", "tree", "wheel")] == [HEAD, TREE, WHEEL]
    freeze_end = read(freeze / "timing.json")["end"]
    actual = []
    timings = {}
    merged = ET.Element("testsuites")
    for name in GROUPS:
        folder = root / ("pr24-" + name)
        assert read(folder / "collection.json") == ids and read(folder / "identity.json") == identity
        timings[name] = read(folder / "timing.json")
        assert timings[name]["elapsed"] <= 720
        expected = groups[name]
        records = [json.loads(line) for line in (folder / "progress.jsonl").read_text().splitlines()]
        assert [(e, n) for _, e, n in records] == [(e, n) for n in expected for e in ("start", "finish")]
        suites = ET.parse(folder / "results.xml").getroot()
        reported = []
        for suite in suites.findall("testsuite"):
            cases = suite.findall("testcase")
            assert len(cases) == int(suite.attrib["tests"])
            assert all(int(suite.attrib[k]) == 0 for k in ("skipped", "errors", "failures"))
            for c in cases:
                assert all(c.find(k) is None for k in ("skipped", "error", "failure"))
                prop, = c.findall("properties/property[@name='frozen_nodeid']")
                nodeid = prop.attrib["value"]
                module, native_name = nodeid.split("::", 1)
                assert c.attrib["classname"].split(".")[-1] == Path(module).stem
                assert c.attrib["name"] == native_name
                reported.append(nodeid)
            merged.append(suite)
        assert reported == expected
        actual.extend(reported)
    assert Counter(actual) == Counter(ids)
    # Hosted workers can share a hostname. Bind each receipt to the Actions job
    # and distinct runner allocated to this attempt by GitHub.
    jobs = read(root / "actions-jobs.json")["jobs"]
    runner_ids = []
    for name in GROUPS:
        job, = [j for j in jobs if j["name"] == f"check ({name})"]
        assert job["conclusion"] == "success" and "windows-latest" in job["labels"]
        assert job["runner_name"] == timings[name]["runner"] and job["runner_id"] > 0
        runner_ids.append(job["runner_id"])
        timings[name].update(runner_id=job["runner_id"], job_id=job["id"])
    assert len(set(runner_ids)) == len(GROUPS)
    span = max(t["end"] for t in timings.values()) - min(t["start"] for t in timings.values())
    assert 0 < span <= 720, f"Combined protection wall clock exceeded: {span}"
    out = root / "pr24-summary"
    out.mkdir()
    ET.ElementTree(merged).write(out / "results.xml", encoding="utf-8", xml_declaration=True)
    save(out / "summary.json", dict(total=len(ids), counts={k:len(v) for k,v in groups.items()},
         protection_wall_seconds=span, timings=timings, frozen_plan_end=freeze_end,
         seconds_from_freeze_to_setup={k:v["setup_start"]-freeze_end for k,v in timings.items()},
         seconds_from_freeze_setup_to_last_finish=max(v["end"] for v in timings.values())-read(freeze / "timing.json")["setup_start"],
         identity=identity))


if __name__ == "__main__":
    if sys.argv[1] == "summary":
        verify(Path(sys.argv[2]))
    else:
        execute(sys.argv[1], Path(os.environ["RUNNER_TEMP"]))
