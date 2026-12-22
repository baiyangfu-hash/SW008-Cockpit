"""One temporary Windows worker. Keep downloads, synthetic state and raw UIA private."""
import ctypes as c
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

BASE = "f5e0c36ebb61302c5161a885a6cdab35ef9ee7c4"
SOURCE = "68aea8ceebc41929ff4073e91a98ae775e61335f"
REPO = "baiyangfu-hash/SW008-Cockpit"
NAME = "SW008-Cockpit-Windows-x64.zip"
URL = f"https://github.com/{REPO}/releases/download/v1.5.3/{NAME}"
SIZE = 353374389
SHA = "8be8ee5f9a6839d07bcc10f41e206f823e87a1fd5baf97feea4b62070b3c403d"
HERE = Path(__file__).resolve().parent
STEPS = ("asset", "compile", "seed", "binding", "before", "launch", "current_b",
         "preview_copy", "clipboard", "preview_snapshot", "enter_a", "wizard",
         "json", "report", "compare", "after", "close", "closed", "done")


def require(ok):
    if not ok:
        raise RuntimeError("incomplete")


def download(root):
    with urllib.request.urlopen(f"https://api.github.com/repos/{REPO}/releases/tags/v1.5.3", timeout=25) as f:
        rel = json.load(f)
    require(rel["id"] == 492431419 and rel["tag_name"] == "v1.5.3" and rel["target_commitish"] == SOURCE
            and rel["draft"] is False and rel["prerelease"] is False)
    asset, = [x for x in rel["assets"] if x["name"] == NAME]
    require(asset["id"] == 920289880 and asset["size"] == SIZE and asset["state"] == "uploaded"
            and asset["digest"] == "sha256:" + SHA and asset["browser_download_url"] == URL)
    path = root / NAME
    digest = hashlib.sha256()
    with urllib.request.urlopen(URL, timeout=90) as f, path.open("xb") as out:
        require(f.status == 200 and f.url.startswith("https://"))
        while block := f.read(1024 * 1024):
            require(out.tell() + len(block) <= SIZE)
            digest.update(block)
            out.write(block)
    require(path.stat().st_size == SIZE and digest.hexdigest() == SHA)
    (root / "events").write_text(f"zip_bytes {path.stat().st_size}\nzip_sha {digest.hexdigest()}\n", encoding="ascii")
    with zipfile.ZipFile(path) as z:
        require(all(n.startswith("SW008-Cockpit-Trial/") and ".." not in Path(n).parts for n in z.namelist()))
        require(len(set(z.namelist())) == len(z.namelist()))
        build = json.loads(z.read("SW008-Cockpit-Trial/build.json").decode("utf-8-sig"))
        require(build["packaging_commit"] == SOURCE and build["product_version"] == "1.5.3")
        z.extractall(root)


def worker(root):
    # Wait for the supervisor to confirm Job membership BEFORE any child can start.
    require(sys.stdin.buffer.read(1) == b"G")
    (root / "stage").write_text("asset")
    download(root)
    (root / "stage").write_text("compile")
    framework = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319"
    for src, exe in (("windows_trial_desktop.cs", "picker.exe"), ("qa1415.cs", "observe.exe")):
        args = [framework / "csc.exe", "/nologo", "/codepage:65001", "/platform:x64",
                "/target:exe", "/out:" + str(root / exe), "/r:System.Drawing.dll", "/r:System.Management.dll",
                "/r:System.Windows.Forms.dll", *["/r:" + str(framework / "WPF" / (n + ".dll"))
                for n in ("UIAutomationClient", "UIAutomationTypes", "WindowsBase")], HERE / src]
        code = subprocess.run(args, timeout=25).returncode
        with (root / "events").open("a", encoding="ascii") as log:
            print("compile_" + exe.split(".")[0], code, file=log)
        if code:
            return code
    kit = root / "SW008-Cockpit-Trial"
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        os.environ[key] = str(root / "u")
    os.environ["PATH"] = os.pathsep.join([str(kit / "git/cmd"), str(kit / "runtime"), os.environ["PATH"]])
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    os.environ["QA1415_GROUPED"] = "1"
    return subprocess.run([kit / "runtime/python.exe", "-I", "-B", "-X", "utf8", HERE / "qa1415.py"]).returncode


def function(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = args
    return fn


def supervise(root, data):
    kernel = c.WinDLL("kernel32", use_last_error=True)
    h, i, p = c.c_void_p, c.c_uint32, c.c_void_p
    query = function(kernel, "QueryInformationJobObject", i, h, i, p, i, p)
    terminate = function(kernel, "TerminateJobObject", i, h, i)
    close = function(kernel, "CloseHandle", i, h)
    job = function(kernel, "CreateJobObjectW", h, p, p)(None, None)
    require(job)

    def active():
        # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION.ActiveProcesses (offset 40).
        buf = c.create_string_buffer(48)
        require(query(job, 1, buf, len(buf), None))
        return i.from_buffer_copy(buf, 40).value

    proc = None
    try:
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, x64; KILL_ON_JOB_CLOSE.
        require(c.sizeof(h) == 8)
        limits = c.create_string_buffer(144)
        i.from_buffer(limits, 16).value = 0x2000
        require(function(kernel, "SetInformationJobObject", i, h, i, p, i)(job, 9, limits, len(limits)))
        # Never turn a marked agent environment into an owner session.
        require(not any(os.environ.get(k) for k in (
            "AUTO_PM_AGENT", "AUTO_PM_DESK_CREDENTIAL_FILE", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
            "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_THREAD_ID", "AI_AGENT",
            "GEMINI_CLI", "GEMINI_CLI_SESSION_ID")))
        env = {k: v for k, v in os.environ.items() if k.upper() in (
            "PATH", "PATHEXT", "WINDIR", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PROGRAMDATA",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROCESSOR_ARCHITECTURE",
            "NUMBER_OF_PROCESSORS", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "USERPROFILE",
            "LOCALAPPDATA", "APPDATA")}
        env.update(TEMP=str(root), TMP=str(root))
        proc = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "worker"],
                                cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        ph = function(kernel, "OpenProcess", h, i, i, i)(0x101 | 0x1000, 0, proc.pid)
        require(ph)
        try:
            require(function(kernel, "AssignProcessToJobObject", i, h, h)(job, ph))
            require(active() == 1)
        finally:
            close(ph)
        data["grouped"] = True
        proc.stdin.write(b"G")
        proc.stdin.close()
        data["worker_exit"] = proc.wait(timeout=660)
    finally:
        try:
            if proc is not None and proc.poll() is None:
                data["forced"] = True
                proc.kill()
                data["worker_exit"] = proc.wait(timeout=5)
            if active():
                data["forced"] = True
                require(terminate(job, 125))
                for _ in range(50):
                    if not active():
                        break
                    time.sleep(.1)
            data["remaining"] = active()
        finally:
            close(job)


def remove_private(root):
    # The synthetic Git object store includes read-only objects. Never chmod
    # reparse points or shared files. A failed cleanup cannot yield a pass.
    require(not root.lstat().st_file_attributes & 0x400)
    for directory, dirs, files in os.walk(root, onerror=raise_error):
        for name in dirs + files:
            path = Path(directory) / name
            meta = path.lstat()
            require(not meta.st_file_attributes & 0x400)
            if stat.S_ISREG(meta.st_mode) and meta.st_file_attributes & 1:
                require(meta.st_nlink == 1)
                path.chmod(stat.S_IWRITE)
    shutil.rmtree(root)
    try:
        root.lstat()
    except FileNotFoundError:
        return True
    return False


def raise_error(exc):
    raise exc


def clear_clipboard():
    # Disposable hosted desktop only. Do not read or export text.
    ui = c.WinDLL("user32", use_last_error=True)
    require(ui.OpenClipboard(None))
    try:
        require(ui.EmptyClipboard())
        require(not ui.IsClipboardFormatAvailable(13))
    finally:
        require(ui.CloseClipboard())


def classify(data):
    # The same-order observation can stand on its own, including when the check
    # list has zero blockers. Missing observations or incomplete cleanup cannot.
    normal = (
        data.get("business") == "four_matching_snapshots"
        and data.get("stop_evidence") in ("no_blocked_checks", "matched_blocked_checks")
        and data.get("empty_proof") == "refused_in_seed"
        and data.get("grouped") is True and data.get("remaining") == 0
        and data.get("removed") is True and data.get("clipboard_cleared") is True
        and data.get("worker_exit") == 0 and data.get("forced") is False
        and not any(key in data for key in ("host_error", "receipt_error", "cleanup_error"))
    )
    data["normal_same_order"] = "PASS" if normal else "HOLD"
    # Neither displayed blockers nor the seed's empty proof exercise a native
    # business refusal. This one-shot observer has no such action or success path.
    data["native_refusal"] = "not_exercised"
    data["native_refusal_verdict"] = "HOLD"
    data["outstanding"] = ([] if normal else ["normal_same_order"]) + ["native_refusal"]
    data.update(complete=False, passed=False, verdict="HOLD")


def main():
    require(os.name == "nt" and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("QA1415_HOST") == "github-hosted"
            and os.environ.get("GITHUB_EVENT_NAME") == "push")
    temp = Path(os.environ["RUNNER_TEMP"])
    dest = temp / "qa1415-result.json"
    root = Path(tempfile.mkdtemp(prefix="q15-", dir=temp)).resolve()
    data = dict(base=BASE, source=SOURCE, tag="v1.5.3", asset=920289880, expected_bytes=SIZE,
                expected_sha256=SHA, commit=os.environ["GITHUB_SHA"], run=int(os.environ["GITHUB_RUN_ID"]),
                attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]), forced=False, passed=False,
                stop_evidence="missing", empty_proof="unverified", native_refusal="not_exercised",
                business="unverified", verdict="HOLD")
    start = time.monotonic()
    try:
        require(data["attempt"] == 1 and os.environ["GITHUB_REPOSITORY"] == REPO and
                os.environ["GITHUB_REF"] == "refs/heads/codex/qa1415-153-r4-once-2922ca4d")
        supervise(root, data)
    except Exception as exc:
        data["host_error"] = type(exc).__name__
    try:
        stage = (root / "stage").read_text()
        require(stage in STEPS)
        data["stage"] = stage
        rows = (root / "events").read_text(encoding="ascii").splitlines()
        data["events"] = []
        for row in rows:
            require(re.fullmatch(r"[a-z_]{1,28} (?:-?\d{1,11}|[0-9a-f]{64})", row))
            data["events"].append(row)
        receipts = dict(line.split() for line in rows)
        require(len(receipts) == len(rows))
        if receipts.get("empty_proof_refused") == "1":
            data["empty_proof"] = "refused_in_seed"
        if "blocked" in receipts:
            n = int(receipts["blocked"])
            require(n >= 0 and receipts.get("same_stop") == str(int(n > 0)))
            require(re.fullmatch("[0-9a-f]{64}", receipts["blocked_digest"]))
            require((receipts["blocked_digest"] == hashlib.sha256(b"[]").hexdigest()) == (n == 0))
            data["stop_evidence"] = "matched_blocked_checks" if n else "no_blocked_checks"
        require(stage == "done" and rows[-1] == "completed 1")
        require(receipts["zip_bytes"] == str(SIZE) and receipts["zip_sha"] == SHA)
        for label in ("compile_picker", "compile_observe", "current_b", "picker", "preview_copy", "enter_a",
                      "wizard", "json", "report", "close", "launcher", "gui"):
            require(receipts[label] == "0")
        for label in ("seed_identity", "copied_binding", "guidance", "report_digest", "same_order",
                      "binding_b", "preview_current", "preview_target", "checkpoint", "blocked_digest",
                      "before", "ledger_before"):
            require(re.fullmatch("[0-9a-f]{64}", receipts[label]))
        require(receipts["seed_identity"] == receipts["same_order"])
        require(receipts["binding_b"] == receipts["preview_current"] != receipts["copied_binding"])
        require(receipts["preview_target"] == receipts["copied_binding"])
        require(receipts["action_code"] in ("1", "2", "3"))
        require(receipts["order_parked"] == "1" and receipts["clipboard_owner"] == "1")
        require(receipts["same_next"] == "1" and receipts["handoff_review"] in ("0", "1"))
        require(data["empty_proof"] == "refused_in_seed")
        for prefix in ("", "ledger_", "tables_", "lineage_", "chg_"):
            baseline = receipts[prefix + "before"]
            require(re.fullmatch("[0-9a-f]{64}", baseline))
            for label in ("preview_snapshot", "after", "closed"):
                require(receipts[prefix + label] == baseline)
        for point in ("before", "preview_snapshot", "after", "closed"):
            for side in ("a", "b"):
                key = "count_" + side + "_"
                count = int(receipts[key + point])
                require(count >= 22 or (side == "b" and count == 0))
                require(receipts[key + point] == receipts[key + "before"])
                require(int(receipts["locks_" + side + "_" + point]) >= 0)
                require(int(receipts["studio_" + side + "_" + point]) >= -1)
            require(int(receipts["log_" + point]) >= -1)
        data["business"] = "four_matching_snapshots"
    except Exception as exc:
        data["receipt_error"] = type(exc).__name__
    try:
        if data.get("remaining") == 0:
            try:
                if data.get("grouped"):
                    clear_clipboard()
                    data["clipboard_cleared"] = True
            finally:
                data["removed"] = remove_private(root)
    except Exception as exc:
        data["cleanup_error"] = type(exc).__name__
    data["elapsed_s"] = round(time.monotonic() - start, 2)
    classify(data)
    dest.write_text(json.dumps(data, indent=2), encoding="ascii")
    return 0 if data["passed"] else 1


if __name__ == "__main__":
    if sys.argv[1:] != ["worker"]:
        sys.exit(main())
    try:
        sys.exit(worker(Path.cwd()))
    except Exception as exc:
        tb = exc.__traceback__
        while tb.tb_next and tb.tb_next.tb_frame.f_code.co_filename == __file__:
            tb = tb.tb_next
        with Path("events").open("a", encoding="ascii") as log:
            print("worker_line", tb.tb_lineno, file=log)
            print("worker_failure", {RuntimeError: 1, OSError: 2, subprocess.TimeoutExpired: 3,
                                     zipfile.BadZipFile: 4, KeyError: 5, ValueError: 6}.get(type(exc), 9), file=log)
        sys.exit(1)
