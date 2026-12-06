"""One-off timing evidence for the installed 746c0b0 candidate on hosted Windows."""
import hashlib
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

source = Path(__file__).resolve().parents[1]
runner = Path(os.environ["RUNNER_TEMP"])
trial = runner / "protection-diagnostic"
suite = trial / "project-data-tests"
reports = trial / "evidence"
suite.mkdir(parents=True)
reports.mkdir()
wheel, = (runner / "input").rglob("*.whl")
digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
assert digest == "5aabb609857d8035e71387b487c599c36f57b2c09ac979b4af9c01c6b0247ed8"
(reports / "wheel.sha256").write_text(digest, encoding="ascii")
harness = runpy.run_path(str(source / "tests/test_installed_product.py"))
env = harness["clean_environment"](trial)
venv = trial / "clean-venv"
subprocess.run([sys.executable, "-I", "-m", "venv", str(venv)], check=True)
python = str(venv / "Scripts/python.exe")
subprocess.run([python, "-I", "-m", "pip", "install", "-c", str(source / "requirements/windows-py312.txt"),
                str(wheel), "pytest>=8,<10", "ruff>=0.5,<0.17", "mypy>=1,<3"],
               cwd=trial, env=env, check=True)
modules = [*("test_m1_" + name for name in harness["M1_SUITES"]), *harness["M2_SUITES"],
           "test_r1_worktree", "test_r1_vartable_export", "test_r1_entrypoints_final"]
for name in modules:
    shutil.copy2(source / "tests/unit_portable" / (name + ".py"), suite)
# Keep the original invocation and checks. Record wall time for each dispatched case
# separately so even an interrupted last case leaves a durable observation.
(suite / "conftest.py").write_text("""
from pathlib import Path
import time

def record(event, nodeid):
    with (Path(__file__).resolve().parent.parent / 'evidence/progress.tsv').open('a', encoding='utf-8') as f:
        print(time.monotonic(), event, nodeid, sep='\\t', file=f)

def pytest_runtest_logstart(nodeid, location):
    record('start', nodeid)

def pytest_runtest_logfinish(nodeid, location):
    record('finish', nodeid)
""", encoding="utf-8")
report = reports / "project-data-checks.xml"
with (reports / "pytest.log").open("wb") as log:
    subprocess.run([python, "-I", "-u", "-X", "utf8", "-c", harness["RUN_REQUIRED_TESTS"], str(suite), str(report)],
                   cwd=trial, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=720, check=True)
cases = ET.parse(report).findall(".//testcase")
assert len(cases) == 201
print(f"All {len(cases)} expected cases reported", flush=True)
