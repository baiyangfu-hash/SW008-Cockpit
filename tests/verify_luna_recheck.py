"""Verify first-party Windows acceptance before reusing a wheel in a Luna recheck."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

WORKFLOW = ".github/workflows/standalone.yml"
JOBS = (
    "windows-installed-wheel",
    "personal-windows-delivery / windows-desktop",
    "personal-windows-delivery / read-back-published-package",
)


def api(path: str, *, pages: bool = False):
    args = ["gh", "api", path]
    if pages:
        args.extend(["--paginate", "--slurp"])
    return json.loads(subprocess.check_output(args))


def revisions(event: dict, repo: str) -> tuple[int, str]:
    if os.environ["GITHUB_EVENT_NAME"] == "pull_request":
        pull = event["pull_request"]
        if pull["head"]["repo"]["full_name"] != repo:
            raise ValueError("Recheck titles are only supported on same-repository pull requests")
        match = re.fullmatch(r"\[Windows\] \[Luna-recheck ([1-9]\d*)\](?: .*)?", pull["title"], re.ASCII)
        if not match:
            raise ValueError("Expected title: [Windows] [Luna-recheck <run ID>] description")
        run_id = match[1]
        test = pull["head"]["sha"]
    elif os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        run_id = event["inputs"]["luna_recheck_run_id"]
        test = os.environ["GITHUB_SHA"]
    else:
        raise ValueError("Rechecks require a manual dispatch or a same-repository pull request")
    if not re.fullmatch(r"[1-9][0-9]*", run_id) or run_id == os.environ["GITHUB_RUN_ID"]:
        raise ValueError("Expected a previous numeric standalone run ID")
    if subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() != test:
        raise ValueError("The checked-out tests do not match the requested revision")
    return int(run_id), test


def check_product_files(product: str, test: str) -> None:
    if not re.fullmatch("[0-9a-f]{40}", product):
        raise ValueError("Source run did not identify a full product commit")
    if subprocess.run(["git", "cat-file", "-e", product + "^{commit}"], stderr=subprocess.DEVNULL).returncode:
        subprocess.run(["git", "fetch", "--no-tags", "--depth=1", "origin", product], check=True)
    # Decompose renames into deletion plus addition, and keep raw path boundaries for Unicode/newline names.
    changed = subprocess.check_output(["git", "diff", "--no-ext-diff", "--ignore-submodules=none", "--no-renames",
                                       "--name-only", "-z", product, test, "--"]).split(b"\0")
    outside = [os.fsdecode(p) for p in changed if p and not p.startswith((b"tests/", b".github/workflows/"))]
    if outside:
        raise ValueError(f"Product files differ outside tests/ or .github/workflows/: {outside[:15]!r}. "
                         "Run the full Windows acceptance for this candidate.")


def acceptance(repo: str, run_id: int, test: str):
    base = f"repos/{repo}/actions"
    run = api(f"{base}/runs/{run_id}")
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    if (run["id"] != run_id or run["path"] != WORKFLOW
            or run["workflow_id"] != api(f"{base}/workflows/standalone.yml")["id"]
            or any(run[k]["id"] != repo_id or run[k]["full_name"] != repo for k in ("repository", "head_repository"))):
        raise ValueError("Previous run is not a same-repository standalone acceptance")
    product = run["head_sha"]
    check_product_files(product, test)
    artifacts = [a for page in api(f"{base}/runs/{run_id}/artifacts?per_page=100", pages=True) for a in page["artifacts"]]
    for attempt in range(run["run_attempt"], 0, -1):
        jobs = [j for page in api(f"{base}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", pages=True)
                for j in page["jobs"] if j["name"] in JOBS]
        if (len(jobs) != len(JOBS) or {j["name"] for j in jobs} != set(JOBS) or
                any(j["status"] != "completed" or j["conclusion"] != "success" or j["run_id"] != run_id
                    or j["run_attempt"] != attempt or j["head_sha"] != product for j in jobs)):
            continue
        required_names = (f"standalone-windows-{product}-{attempt}", f"SW008-Cockpit-Windows-x64-{product}-{attempt}")
        verified = []
        for name in required_names:
            matches = [artifact for artifact in artifacts if artifact["name"] == name]
            if len(matches) == 1:
                a = matches[0]
                source = a.get("workflow_run", {})
                if (not a["expired"] and a["size_in_bytes"] > 0 and re.fullmatch("sha256:[0-9a-f]{64}", a.get("digest") or "")
                        and source.get("id") == run_id and source.get("head_sha") == product
                        and source.get("repository_id") == source.get("head_repository_id") == repo_id):
                    verified.append(a)
        if len(verified) == len(required_names):
            return product, attempt, jobs, verified
    raise ValueError("No source attempt has a successful Windows wheel, desktop exe and independent readback "
                     "with both matching, unexpired GitHub artifacts. Run full Windows acceptance.")


def main() -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id, test = revisions(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()), repo)
    product, attempt, jobs, artifacts = acceptance(repo, run_id, test)
    wheel, desktop = artifacts
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        for k, v in {"wheel_run_id": run_id, "wheel_artifact_id": wheel["id"],
                     "product_commit": product, "test_commit": test}.items():
            print(f"{k}={v}", file=out)
    url = f"https://github.com/{repo}/actions/runs/{run_id}"
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        print(f"Reusing the Windows acceptance from [run {run_id}, attempt {attempt}]({url}/attempts/{attempt}).\n", file=summary)
        print(f"Product `{product}`  \nTest checkout `{test}`\n", file=summary)
        for job in jobs:
            print(f"- [{job['name']}]({job['html_url']})", file=summary)
        for artifact in (wheel, desktop):
            print(f"- [{artifact['name']}]({url}/artifacts/{artifact['id']}) · `{artifact['digest']}`", file=summary)
    print(f"Verified product {product}, test checkout {test}, source run {run_id}, wheel {wheel['id']}, desktop {desktop['id']}")


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        sys.exit(str(error))
