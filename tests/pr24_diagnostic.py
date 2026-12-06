"""Time only the protection group of the failed PR 24 Windows wheel."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

source = Path(__file__).resolve().parents[1] / "frozen"
trial = Path(os.environ["RUNNER_TEMP"]) / "pr24"
reports = trial / "evidence"
reports.mkdir(parents=True)
suite = trial / "project-data-tests"
suite.mkdir()
caller = trial / "启动位置 outside source"
caller.mkdir()

revision = subprocess.check_output(["git", "rev-parse", "HEAD", "HEAD^{tree}"], cwd=source, text=True)
(reports / "revision.txt").write_text(revision, encoding="ascii")
assert revision.split() == ["961c823662b9cca95b1bb49ace89ff22193ff0af", "b100f54f2a4e3cc8c8dc0f95e193fdaf5e8ea477"]
wheel, = (trial.parent / "input").rglob("*.whl")
digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
(reports / "wheel.sha256").write_text(digest, encoding="ascii")
assert digest == "1e9167840b79a497f6207967b63fb46fb93758ff43695a7ef40c68b3875a209e"

harness = runpy.run_path(str(source / "tests/test_installed_product.py"))
env = harness["clean_environment"](trial)
venv = trial / "clean-venv"
def run(argv):
    subprocess.run(argv, cwd=caller, env=env, check=True)
bootstrap = time.monotonic()
run([sys.executable, "-I", "-X", "utf8", "-m", "venv", str(venv)])
python = str(venv / "Scripts/python.exe")
pip = [python, "-I", "-X", "utf8", "-m", "pip", "install", "--disable-pip-version-check",
       "--constraint", str(source / "requirements/windows-py312.txt")]
run([*pip, str(wheel)])
run([*pip, "pytest>=8,<10", "ruff>=0.5,<0.17", "mypy>=1,<3"])
run([python, "-I", "-X", "utf8", "-c", harness["PROBE"], str(source)])

modules = [*("test_m1_" + name for name in harness["M1_SUITES"]), *harness["M2_SUITES"],
           "test_r1_worktree", "test_r1_vartable_export", "test_r1_entrypoints_final"]
for module in modules:
    shutil.copyfile(source / "tests/unit_portable" / (module + ".py"), suite / (module + ".py"))

(suite / "conftest.py").write_text("""
from pathlib import Path
import time

def record(kind, value):
    with (Path(__file__).resolve().parent.parent / 'evidence/progress.tsv').open('a', encoding='utf-8') as f:
        print(time.monotonic(), kind, value, sep=chr(9), file=f)

def pytest_collection_finish(session):
    record('collected', len(session.items))

def pytest_runtest_logstart(nodeid, location):
    record('start', nodeid)

def pytest_runtest_logfinish(nodeid, location):
    record('finish', nodeid)
""", encoding="utf-8")
report = reports / "project-data-checks.xml"
command = [python, "-I", "-u", "-X", "utf8", "-c", harness["RUN_REQUIRED_TESTS"], str(suite), str(report)]
started = time.monotonic()
timing = {"setup_seconds": started - bootstrap, "process_start_monotonic": started, "limit_seconds": 720}
try:
    with (reports / "pytest.log").open("wb") as log:
        subprocess.run(command, cwd=caller, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=720, check=True)
except subprocess.TimeoutExpired:
    timing["timeout"] = True
    raise
finally:
    timing["process_seconds"] = time.monotonic() - started
    progress = reports / "progress.tsv"
    if progress.exists():
        for line in progress.read_text(encoding="utf-8").splitlines():
            stamp, event, value = line.split(chr(9), 2)
            if event == "start":
                timing.setdefault("seconds_to_first_case", float(stamp) - started)
            timing["last_" + event] = value
    (reports / "timing.json").write_text(json.dumps(timing, indent=2), encoding="utf-8")
cases = ET.parse(report).findall(".//testcase")
assert len(cases) == int(timing["last_collected"])
assert not any(list(case.iter(tag)) for case in cases for tag in ("failure", "error", "skipped"))
print(f"Passed {len(cases)} cases", flush=True)
