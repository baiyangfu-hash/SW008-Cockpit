"""One disposable Windows run, two synthetic CLI reads. No live projects."""
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath
from zipfile import ZipFile

REPO = "baiyangfu-hash/SW008-Cockpit"
BASE = "0756eb620fe8849f8b6d85878ee1568f4f7489ef"
BRANCH = "codex/vault-read-0756eb62-once-52903026599"
RUN = 52903026599
# Artifact ID, outer bytes, outer SHA256, portable ZIP SHA256, wheel SHA256.
PINS = (
    18305448318, 354862626,
    "3e998bf588fc0cc071e90ca362055225e60e4936fc6b2bf201bab3aed1ba32d6",
    "103a077e2df1a9b52d360fc77258d3765898c265a7cdd5567084bc5e7749979b",
    "6815c319e3965751a1c31583f6689fadb0fa5c1030548931f7c5e661aab2fef3",
)
ROOT = Path(os.environ["RUNNER_TEMP"]).resolve() / "vault-once"
BUNDLE = ROOT / "SW008-Cockpit-Trial"
FIX = ROOT / "synthetic"
RECEIPT = ROOT / "receipt.json"
HERE = Path(__file__).resolve().parents[1]


def need(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(data):
    RECEIPT.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def api(path, target=None):
    result = subprocess.run(["gh", "api", "repos/" + REPO + "/actions/" + path],
                            stdout=target or subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=150 if target else 25, check=True)
    if not target:
        return json.loads(result.stdout)


def check_origin():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=HERE, text=True).strip()
    head = os.environ["GITHUB_SHA"]
    need(git("rev-parse", "HEAD") == head and git("show", "-s", "--format=%P") == BASE, "parent")
    need(git("diff", "--name-status", BASE, head).splitlines() == [
        "A\t.github/workflows/vault-read-once.yml", "A\ttests/verify_vault_once.py",
    ] and not git("status", "--porcelain"), "scope")
    for term in ("branch=" + BRANCH, "head_sha=" + head):
        history = api("runs?" + term + "&per_page=2")
        need(history["total_count"] == 1, "existing run")
        row, = history["workflow_runs"]
        need(str(row["id"]) == os.environ["GITHUB_RUN_ID"] and row["run_attempt"] == 1
             and row["head_sha"] == head and row["head_branch"] == BRANCH
             and row["event"] == "push", "unexpected run")
    run = api(f"runs/{RUN}")
    need(run["id"] == RUN and run["run_attempt"] == 1 and run["head_branch"] == "main"
         and run["event"] == "workflow_dispatch" and run["path"] == ".github/workflows/standalone.yml"
         and run["head_sha"] == BASE and run["repository"]["full_name"] == REPO
         and run["status"] == "completed" and run["conclusion"] == "success", "source")
    jobs = api(f"runs/{RUN}/attempts/1/jobs?per_page=100")
    need(len(jobs["jobs"]) == jobs["total_count"], "job pagination")
    for name in ("windows-installed-wheel", "validate-wheel-handoff",
                 "personal-windows-delivery / windows-desktop",
                 "personal-windows-delivery / read-back-published-package"):
        job, = [j for j in jobs["jobs"] if j["name"] == name]
        need(job["head_sha"] == BASE and job["run_attempt"] == 1 and job["conclusion"] == "success", "job")
    rows = api(f"runs/{RUN}/artifacts?per_page=100")
    need(len(rows["artifacts"]) == rows["total_count"], "artifact pagination")
    item, = [v for v in rows["artifacts"] if v["name"] == f"SW008-Cockpit-Windows-x64-{BASE}-1"]
    need(item["id"] == PINS[0] and not item["expired"] and item["size_in_bytes"] == PINS[1]
         and item["digest"] == "sha256:" + PINS[2] and item["workflow_run"]["id"] == RUN
         and item["workflow_run"]["head_sha"] == BASE, "artifact identity")


def unpack():
    def unique_fields(pairs):
        fields = dict(pairs)
        need(len(fields) == len(pairs), "duplicate provenance field")
        return fields

    outer = ROOT / "archive.zip"
    with outer.open("xb") as f:
        api(f"artifacts/{PINS[0]}/zip", f)
    need(outer.stat().st_size == PINS[1] and digest(outer) == PINS[2], "outer")
    kit = ROOT / "SW008-Cockpit-Windows-x64.zip"
    with ZipFile(outer) as archive:
        names = archive.namelist()
        need(len(set(names)) == len(names) and archive.testzip() is None, "archive")
        p = json.loads(archive.read("provenance.json"), object_pairs_hook=unique_fields)
        size = p["portable_zip_bytes"]
        need(type(size) is int and size > 0 and archive.getinfo(kit.name).file_size == size,
             "portable ZIP byte count")
        w = json.loads(archive.read("wheel-acceptance.json"))
        need(str(p["packaging_run"]) == str(p["wheel_run"]) == str(RUN)
             and p["product_commit"] == p["packaging_commit"] == BASE
             and p["product_version"] == "1.5.4", "provenance")
        need(w["steps"] and all(s["result"] == "PASS" for s in w["steps"]), "wheel acceptance")
        with archive.open(kit.name) as src, kit.open("xb") as out:
            shutil.copyfileobj(src, out)
    actual_size = kit.stat().st_size
    need(actual_size == size and digest(kit) == p["portable_zip_sha256"] == PINS[3], "inner")
    with ZipFile(kit) as z:
        names = z.namelist()
        need(len({s.casefold() for s in names}) == len(names), "duplicate member")
        for info in z.infolist():
            parts = info.filename.rstrip("/").split("/")
            need(parts[0] == BUNDLE.name and "\\" not in info.filename and ":" not in info.filename
                 and all(x not in ("", ".", "..") and x.rstrip(" .") == x
                         and not PureWindowsPath(x).is_reserved() for x in parts)
                 and not stat.S_ISLNK(info.external_attr >> 16), "unsafe ZIP")
        z.extractall(ROOT)
    build = json.loads((BUNDLE / "build.json").read_bytes())
    need(build["packaging_commit"] == BASE and build["product_version"] == "1.5.4"
         and build["architecture"] == "x64", "build")
    wheel, = (BUNDLE / "wheel").glob("*.whl")
    need(wheel.name == build["wheel"] and digest(wheel) == build["wheel_sha256"]
         == p["wheel_sha256"] == w["wheel_sha256"] == PINS[4], "wheel")
    site = BUNDLE / "runtime/Lib/site-packages"
    rel = "auto_pm-1.5.4.dist-info/extra_metadata/product.json"
    with ZipFile(wheel) as wh:
        need(json.loads(wh.read(rel)) == dict(product="SW008-Cockpit", version="1.5.4", commit=BASE),
             "product")
        for n in (rel, "auto_pm/ui/cli/__main__.py", "auto_pm/ui/cli/spec.py",
                  "auto_pm/domain/spec/core/vault.py", "auto_pm/application/core/project_specification.py"):
            need((site / n).read_bytes() == wh.read(n), "installed content")
    need((BUNDLE / "trial_cli.py").read_bytes() == (HERE / "packaging/windows/trial_cli.py").read_bytes(),
         "launcher")
    return actual_size


def fingerprint(root):
    rows = []
    for p in [root, *sorted(root.rglob("*"))]:
        s = p.lstat()
        need(not s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, "redirect")
        need(p.is_dir() or (p.is_file() and s.st_nlink == 1), "unexpected object")
        rows.append((p.relative_to(root).as_posix(), s.st_mtime_ns, digest(p) if p.is_file() else None))
    return sha(json.dumps(rows).encode())


def prepare():
    ROOT.mkdir()
    save(dict(commit=BASE, run=RUN, attempt=1, pins=PINS, verifier=os.environ["GITHUB_SHA"],
              passed=False, cases=[]))
    check_origin()
    portable_zip_bytes = unpack()
    for name in ("profile/auto-pm", "workspace", "vault", "temp"):
        (FIX / name).mkdir(parents=True)
    (FIX / "workspace/README.md").write_bytes(b"Only synthetic data.\n")
    vault = FIX / "vault"
    (FIX / "profile/auto-pm/spec-vault.txt").write_bytes(str(vault.resolve()).encode())
    registry = {}
    for num, version in (("SPEC-001", "1.2"), ("SPEC-002", "1.20")):
        text = ("---\ndescription: |\n  合成首行\n  ---\n  合成末行\n"
                f"spec_id: {num}\nversion: '{version}'\n...  \n# 合成正文\n\n结束 {num}\n")
        raw = text.replace("\n", "\r\n").encode("utf-8-sig")
        (vault / (num + ".md")).write_bytes(raw)
        registry[num] = dict(version="1.2", canonical_path=num + ".md")
    (vault / "spec_registry.json").write_bytes(json.dumps(dict(specs=registry)).encode())
    data = json.loads(RECEIPT.read_bytes())
    data.update(portable_zip_bytes=portable_zip_bytes,
                before=fingerprint(FIX), executable=digest(BUNDLE / "runtime/python.exe"),
                launcher=digest(BUNDLE / "trial_cli.py"))
    save(data)


def check(num):
    data = json.loads(RECEIPT.read_bytes())
    need(data["commit"] == BASE and data["run"] == RUN and tuple(data["pins"]) == PINS
         and data["verifier"] == os.environ["GITHUB_SHA"] and not data["passed"]
         and data["executable"] == digest(BUNDLE / "runtime/python.exe")
         and data["launcher"] == digest(BUNDLE / "trial_cli.py"), "staged identity")
    need([row["id"] for row in data["cases"]] == ([] if num == "SPEC-001" else ["SPEC-001"]),
         "case order")
    need(fingerprint(FIX) == data["before"], "fixture drift")
    work = FIX / "workspace"
    vault = FIX / "vault"
    raw = (vault / (num + ".md")).read_bytes()
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE")}
    env["PATH"] = str(Path(env["SYSTEMROOT"]) / "System32")
    for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[k] = str(FIX / "profile")
    env["TEMP"] = env["TMP"] = str(FIX / "temp")
    argv = [BUNDLE / "runtime/python.exe", "-I", "-B", "-X", "utf8", BUNDLE / "trial_cli.py",
            "-w", work, "spec", "vault", "read", num, "--json"]
    row = dict(id=num, input_sha256=sha(raw), start_ns=time.time_ns(), validated=False)
    data["cases"].append(row)
    save(data)
    try:
        proc = subprocess.run(argv, cwd=work, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=45, check=False)
        out, err = proc.stdout, proc.stderr
        row.update(exit=proc.returncode, end_ns=time.time_ns(), stdout_bytes=len(out),
                   stderr_bytes=len(err), stdout_sha256=sha(out), stderr_sha256=sha(err))
    finally:
        row["after"] = fingerprint(FIX)
        save(data)
    need(row["after"] == data["before"], "input changed")
    if num == "SPEC-001":
        need(proc.returncode == 0 and not err, "positive exit")
        expected = dict(spec_id=num, version="1.2", document_version="1.2", source="external",
                        source_id=sha(os.fsencode(os.path.normcase(str(vault.resolve()))))[:16],
                        relative_path=num + ".md", sha256=sha(raw), text=raw.decode("utf-8-sig"),
                        read_only=True, project_applicability="not_evaluated",
                        adoption_granted=False, execution_granted=False)
        need(out in [(json.dumps(expected, ensure_ascii=False) + nl).encode()
                     for nl in ("\n", "\r\n")], "positive JSON")
    else:
        need(proc.returncode == 1 and not out and err in [
            ("Error: 正文版本与登记表不符" + nl).encode() for nl in ("\n", "\r\n")
        ], "conflict response")
    # Only publish byte-exact synthetic responses. Never include an unexpected diagnostic.
    row.update(validated=True, stdout_b64=base64.b64encode(out).decode(),
               stderr_b64=base64.b64encode(err).decode())
    save(data)


def main():
    need(sys.platform == "win32" and sys.version_info[:2] == (3, 12)
         and sys.flags.isolated and sys.dont_write_bytecode, "Windows Python 3.12")
    need(os.environ["GITHUB_REPOSITORY"] == REPO and os.environ["GITHUB_EVENT_NAME"] == "push"
         and os.environ["GITHUB_REF"] == "refs/heads/" + BRANCH
         and os.environ["GITHUB_RUN_ATTEMPT"] == "1", "workflow scope")
    need(len(PINS) == 5 and all(type(PINS[i]) is int and PINS[i] > 0 for i in (0, 1))
         and all(re.fullmatch("[0-9a-f]{64}", PINS[i]) for i in (2, 3, 4)), "unbound build")
    need(not any((p / ".git").exists() for p in ROOT.parents), "checkout ancestor")
    need(not any(k in os.environ for k in ("AUTO_PM_AGENT", "AUTO_PM_DESK_CREDENTIAL_FILE", "PM_SESSION",
                                           "CODEX_THREAD_ID", "GEMINI_CLI", "CLAUDECODE", "AI_AGENT"))
         and not any(k.startswith(("CODEX_", "GEMINI_")) for k in os.environ), "agent context")
    phase, = sys.argv[1:]
    if phase == "prepare":
        prepare()
    else:
        need(phase in ("SPEC-001", "SPEC-002") and "GH_TOKEN" not in os.environ
             and os.environ.get("FILTER_READY") == "1", "missing isolated stage")
        check(phase)


if __name__ == "__main__":
    main()
