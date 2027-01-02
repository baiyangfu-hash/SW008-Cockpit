"""Freeze, run and reconcile the installed wheel's Windows project protection tests."""
import hashlib
import json
import os
import platform
import re
import runpy
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2]
GROUPS = ("workspace", "workflow")
BUDGET = 3600
COLLECTION_TIMEOUT = 720
GIT_FIELDS = ("archive_sha256", "version", "launcher_sha256", "core_sha256")
# The probe runs inside the same clean interpreter that calls pytest. run_path on a script
# leaves its checkout directory off sys.path. Only observe.py adds the copied test suite.
OBSERVE_WITH_GIT = """
import json, runpy
selected = json.loads(sys.argv.pop(1))
observed = verify_git_process(selected)
# The parent already verified the complete pinned archive; the actual pytest process
# independently proves the launcher and core it resolved from the prepared tree.
observed['archive_sha256'] = selected['archive_sha256']
(Path(sys.argv[3]) / 'git-process.json').write_text(json.dumps(observed), encoding='utf-8')
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
# Keep the hooks, journal and workbench fixture consumers together in their original order.
WORKSPACE = set("""
test_m1_hooks test_m1_studio_state test_m2a_workbench test_r1_worktree
test_r1_vartable_export test_r1_entrypoints_final test_m1_change_ledger
test_m1_studio_cli test_m1_studio_ui test_m1_workbench_pause test_m2a_triage
test_agent_onboard
test_m2a_daily test_m1_project_identity test_m1_delivery_selection test_m2a_tracks
""".split())


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path, data):
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def binding(wheel, git, env):
    checkout = subprocess.check_output(
        [git["path"], "rev-parse", "--show-toplevel", "HEAD", "HEAD^{tree}"], cwd=SOURCE, env=env, text=True,
        encoding="utf-8",
    ).splitlines()
    top, head, tree = checkout
    require(Path(top).resolve() == SOURCE, "Git resolved a different protection checkout")
    return dict(head=head, tree=tree, wheel=hashlib.sha256(wheel.read_bytes()).hexdigest(),
                run=os.environ["GITHUB_RUN_ID"])


def assign(ids):
    require(len(ids) == len(set(ids)), "Duplicate node in full collection")
    groups = {name: [] for name in GROUPS}
    for node in ids:
        module = Path(node.split("::", 1)[0]).stem
        groups["workspace" if module in WORKSPACE else "workflow"].append(node)
    require(all(groups.values()), "Empty protection group")
    return groups


def require_reopen_case(ids):
    # A module can still collect successfully after losing this particular case.
    target = "test_native_registry.py::test_enabled_reopen_fresh_process"
    require(sum(Path(node).name == target for node in ids) == 1,
            f"Expected exactly one installed protection case: {target}")


IDENTITY_MODULE = "test_installed_spec_identity"


def require_identity_cases(ids):
    for case in ("matching", "wrong_commit", "missing_identity"):
        target = f"{IDENTITY_MODULE}.py::test_snapshot_identity[{case}]"
        require(sum(Path(node).name == target for node in ids) == 1,
                f"Expected exactly one installed identity case: {target}")


def prepare_protection_git(env):
    sys.path.insert(0, str(SOURCE / "scripts"))
    try:
        from windows_dev_env import GIT_PROCESS_PROBE, _git, git_process_environment
        from windows_dev_mingit import prepare_mingit
    finally:
        sys.path.pop(0)
    launcher, pin = prepare_mingit(SOURCE, create=True)
    return _git(SOURCE, launcher, pin), git_process_environment(env, launcher.parent), GIT_PROCESS_PROBE


def git_identity(git):
    return {field: git[field] for field in GIT_FIELDS}


def validate_environment(environment):
    require(isinstance(environment, dict) and set(environment) == {"os", "python", "packages", "git"},
            "Invalid protection environment receipt")
    git = environment["git"]
    require(isinstance(git, dict) and set(git) == set(GIT_FIELDS)
            and all(isinstance(git[key], str) and git[key].strip() for key in GIT_FIELDS)
            and all(re.fullmatch("[a-f0-9]{64}", git[key]) for key in GIT_FIELDS if key != "version"),
            "Missing or invalid protection Git identity")
    require(all(isinstance(environment[key], str) and environment[key].strip() for key in ("os", "python"))
            and isinstance(environment["packages"], list) and environment["packages"]
            and all(isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip()
                    for k in ("name", "version")) for row in environment["packages"]),
            "Missing or invalid installed environment identity")
    return environment


def confirmed_environment(folder):
    environment = validate_environment(read(folder / "environment.json"))
    require(read(folder / "git-process.json") == environment["git"], "Git process receipt mismatch")
    return environment


def compare_environment(actual, frozen):
    require(validate_environment(actual) == validate_environment(frozen),
            "Installed environment differs from freeze")


def record_environment(evidence, packages, git):
    environment = dict(os=platform.platform(), python=platform.python_version(), packages=packages,
                       git=git_identity(git))
    write(evidence / "environment.json", environment)
    write(evidence / "runner-image.json", {"image": os.environ.get("ImageVersion")})
    return environment


def observe(installed, name, inputs, evidence, suite, environment, git, git_probe, prepared_at):
    if name != "freeze":
        compare_environment(environment, confirmed_environment(inputs))
    command = [
        "-u", "-c", git_probe + OBSERVE_WITH_GIT, json.dumps(git),
        str(Path(__file__).with_name("observe.py")), str(suite), str(evidence), name,
    ]
    if name != "freeze":
        command.append(str(inputs / "manifest.json"))
    begin = time.time()
    tick = time.monotonic()
    try:
        with (evidence / "pytest.log").open("wb") as log:
            timeout = COLLECTION_TIMEOUT if name == "freeze" else BUDGET
            installed(*command, timeout=timeout, stdout=log, stderr=subprocess.STDOUT)
    finally:
        write(evidence / "timing.json", dict(prepare_start=prepared_at, start=begin, end=time.time(),
              elapsed=time.monotonic()-tick, runner=os.environ["RUNNER_NAME"]))
    compare_environment(confirmed_environment(evidence), environment)


def run_group(name, inputs, evidence):
    evidence.mkdir(parents=True, exist_ok=True)
    started = time.time()
    wheel, = inputs.glob("*.whl")
    suite = evidence.parent / "project-data-tests"
    suite.mkdir()
    harness = runpy.run_path(str(SOURCE / "tests/test_installed_product.py"))
    git, env, git_probe = prepare_protection_git(harness["clean_environment"](suite.parent))
    identity = binding(wheel, git, env)
    if name != "freeze":
        require(identity == read(inputs / "binding.json"), "Wheel or checkout mismatch before installation")
    # setup-python exposes a fresh interpreter on each disposable hosted runner.
    # Use a dedicated venv to retain the standalone gate's installed-only import checks.
    venv = suite.parent / "clean-venv"
    subprocess.run([sys.executable, "-I", "-m", "venv", str(venv)], cwd=suite.parent, env=env, check=True)
    python = str(venv / "Scripts/python.exe")

    def installed(*args, **kwargs):
        return subprocess.run([python, "-I", "-X", "utf8", *args], cwd=suite.parent, env=env, check=True, **kwargs)

    pip = ["-m", "pip", "install", "--disable-pip-version-check", "-c", str(SOURCE / "requirements/windows-py312.txt")]
    installed(*pip, str(wheel))
    installed(*pip, "pytest>=8,<10", "ruff>=0.5,<0.17", "mypy>=1,<3")
    installed("-c", harness["PROBE"], str(SOURCE))
    packages = installed("-m", "pip", "list", "--disable-pip-version-check", "--format=json", capture_output=True)
    environment = record_environment(evidence, json.loads(packages.stdout), git)
    write(evidence / "binding.json", identity)
    for module in harness["PROTECTION_MODULES"]:
        shutil.copyfile(SOURCE / "tests/unit_portable" / (module + ".py"), suite / (module + ".py"))
    # Only the installed gate has a disposable venv and an independently frozen binding.
    shutil.copyfile(Path(__file__).with_name("installed_spec_identity.py"), suite / (IDENTITY_MODULE + ".py"))
    observe(installed, name, inputs, evidence, suite, environment, git, git_probe, started)
    if name == "freeze":
        ids = read(evidence / "collection.json")
        modules = {Path(n.split("::", 1)[0]).stem for n in ids}
        require(modules == {*harness["PROTECTION_MODULES"], IDENTITY_MODULE}, "Required protection module missing")
        require_reopen_case(ids)
        require_identity_cases(ids)
        write(evidence / "manifest.json", dict(collection=ids, groups=assign(ids)))


def verify(root, identity, out, pinned_git):
    inputs = root / "protection-input"
    ids = read(inputs / "collection.json")
    groups = assign(ids)
    require(read(inputs / "manifest.json") == dict(collection=ids, groups=groups), "Invalid frozen manifest")
    require(read(inputs / "binding.json") == identity, "Frozen inputs differ from wheel under acceptance")
    environment = confirmed_environment(inputs)
    require(environment["git"] == pinned_git, "Frozen Git differs from the pinned tool under acceptance")
    jobs = read(root / "jobs.json")["jobs"]
    merged = ET.Element("testsuites")
    timings = {}
    runners = set()
    for name, expected in groups.items():
        folder = root / ("protection-" + name)
        require(read(folder / "binding.json") == identity, f"{name}: wheel or checkout mismatch")
        compare_environment(confirmed_environment(folder), environment)
        require(read(folder / "collection.json") == ids, f"{name}: collection mismatch")
        timing = read(folder / "timing.json")
        job, = [j for j in jobs if j["name"] == f"protection ({name})"]
        require(str(job["run_id"]) == identity["run"] and job["conclusion"] == "success"
                and job["runner_name"] == timing["runner"]
                and "windows-latest" in job["labels"] and job["runner_id"] > 0, f"{name}: runner mismatch")
        runners.add(job["runner_id"])
        job_start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00")).timestamp()
        queued = datetime.fromisoformat(job["created_at"].replace("Z", "+00:00")).timestamp()
        timing.update(job_id=job["id"], runner_id=job["runner_id"], queue_seconds=job_start-queued,
                      prepare_seconds=timing["start"]-timing["prepare_start"])
        timings[name] = timing
        require(0 < timing["elapsed"] <= BUDGET, f"{name}: time budget exceeded")
        events = [json.loads(line)[1:] for line in (folder / "progress.jsonl").read_text(encoding="utf-8").splitlines()]
        require(events == [[e, n] for n in expected for e in ("start", "finish")], f"{name}: incomplete progress")
        found = []
        for suite in ET.parse(folder / "results.xml").getroot().findall("testsuite"):
            cases = suite.findall("testcase")
            require(len(cases) == int(suite.attrib["tests"]) and all(int(suite.attrib[k]) == 0
                    for k in ("failures", "errors", "skipped")), f"{name}: JUnit did not pass")
            for case in cases:
                prop, = case.findall("properties/property[@name='frozen_nodeid']")
                node = prop.attrib["value"]
                address, bracket, params = node.partition("[")
                path, *parents, test = address.split("::")
                test += bracket + params
                classname = ".".join([path.removesuffix(".py").replace("/", "."), *parents])
                require(case.attrib["classname"] == classname and case.attrib["name"] == test
                        and all(case.find(k) is None for k in ("failure", "error", "skipped")),
                        f"{name}: wrong JUnit identity or outcome for {node}")
                found.append(node)
            merged.append(suite)
        require(found == expected, f"{name}: missing, repeated or unexpected JUnit cases")
    require(len(runners) == len(groups), "Groups require distinct hosted runners")
    span = max(t["end"] for t in timings.values()) - min(t["start"] for t in timings.values())
    require(0 < span <= BUDGET, f"Shared {BUDGET}-second protection budget exceeded")
    write(out / "project-data-timing.json", dict(binding=identity, environment=environment,
          groups=timings, wall_seconds=span, tests=len(ids)))
    ET.ElementTree(merged).write(out / "project-data-checks.xml", encoding="utf-8", xml_declaration=True)


def run_shard(name, inputs, evidence):
    outcome = "failed"
    try:
        run_group(name, inputs, evidence)
        outcome = "completed"
    except subprocess.TimeoutExpired:
        outcome = "timeout"
        raise
    finally:
        destination = os.environ.get("GITHUB_STEP_SUMMARY")
        if destination:
            try:
                helper = runpy.run_path(str(Path(__file__).with_name("shard_summary.py")))
                helper["append_summary"](destination, name, inputs, evidence, outcome, BUDGET)
            except Exception:
                # Diagnostics must preserve even an active exception from the protection command.
                try:
                    print("Protection job summary unavailable.", file=sys.stderr)
                except (OSError, ValueError):
                    pass


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "verify":
        root, wheel, out = map(Path, sys.argv[2:])
        git, env, _ = prepare_protection_git(os.environ)
        verify(root, binding(wheel, git, env), out, git_identity(git))
    elif mode in GROUPS:
        run_shard(mode, *map(Path, sys.argv[2:]))
    else:
        run_group(mode, *map(Path, sys.argv[2:]))
