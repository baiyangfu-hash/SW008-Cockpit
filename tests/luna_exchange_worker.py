"""Transport a fresh synthetic Windows cockpit microtask to the external Luna test operator."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import time


def publish(path: Path, content: dict) -> None:
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def main() -> None:
    journal_arg, request_id, target_arg, *command = sys.argv[1:]
    target = int(target_arg)
    assert 43 <= target <= 98
    model = "gpt-6-luna"
    assert command[:4] == ["exec", "--ephemeral", "-m", model]
    assert command[4] == "-C" and Path(command[5]).resolve() == Path.cwd().resolve()
    assert command[6:9] == ["--sandbox", "workspace-write", "--json"]
    marker = json.loads(Path(".codex-microtask.json").read_text(encoding="utf-8"))
    paths = ["SW-2099-901_Rehearsal/sample.py", "SW-2099-901_Rehearsal/test_sample.py"]
    assert sorted(marker["declared_dirty_paths"]) == paths == sorted(marker["owned_paths"])
    assert marker["approved_model"] == model and request_id in marker["operation_id"]
    original = {name: Path(name).read_text(encoding="utf-8") for name in paths}
    assert all(content.count("42") == 1 and len(content) <= 512 for content in original.values())
    spool = Path(os.environ["SW008_LUNA_EXCHANGE"]).resolve(strict=True)
    assert not (spool / "request.json").exists() and not (spool / "response.json").exists()
    identity = {
        "github_run_id": os.environ["GITHUB_RUN_ID"],
        "request_id": request_id,
        "operation_id": marker["operation_id"],
        "nonce": secrets.token_hex(16),
        "model": model,
    }
    assert identity["github_run_id"].isdecimal()
    # Exclusive creation detects any second spawn. No lease, PIN or environment is sent.
    journal = Path(journal_arg)
    with journal.open("x", encoding="utf-8") as stream:
        json.dump({"provider": "external-live-test-transport", **identity}, stream)
    print(json.dumps({"type": "thread.started", "thread_id": "luna-trial-" + identity["nonce"]}), flush=True)
    publish(spool / "request.json", {
        "schema": "sw008-luna-request.v1", **identity, "target": target,
        "objective": marker["objective"], "allowed_paths": paths, "files": original,
    })

    answer = spool / "response.json"
    deadline = time.monotonic() + 590
    while not answer.is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError("No live Luna response for this run")
        time.sleep(1)
    assert 0 < answer.stat().st_size <= 8192
    response_bytes = answer.read_bytes()
    response = json.loads(response_bytes.decode("utf-8-sig"))
    assert set(response) == set(identity) | {"schema", "files"}
    assert response["schema"] == "sw008-luna-response.v1"
    assert all(response[key] == value for key, value in identity.items())
    supplied = response["files"]
    # Validate ALL paths and the entire permitted edit before writing either file.
    # This oracle solely checks the answer. The bytes that get written come from Luna.
    assert isinstance(supplied, dict) and set(supplied) == set(original)
    for name in paths:
        assert supplied[name] == original[name].replace("42", str(target)), name
    for name in paths:
        Path(name).write_text(supplied[name], encoding="utf-8", newline="\n")
    publish(journal, {
        "provider": "external-live-test-transport", **identity,
        "response_sha256": hashlib.sha256(response_bytes).hexdigest(),
        "received": True,
    })


if __name__ == "__main__":
    main()
