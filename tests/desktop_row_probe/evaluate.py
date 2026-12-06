"""Evaluate same-window Qt raw UIA records independently of the installed CLI."""
import json
import sys
from pathlib import Path

TAGS = ("A", "B", "New")


def enclosed(box, outer):
    if not box or not outer:
        return False
    x, y, w, h = box
    left, top, width, height = outer
    return (w > 0 and h > 0 and left <= x and top <= y
            and x + w <= left + width and y + h <= top + height)


def named(view, identifier):
    return [node for node in view["nodes"] if node["id"].split(".")[-1] == identifier]


def visible_rows(view):
    if (view["minimized"] or not view["visible"] or not view["foreground"]
            or view["title"] != "我的驾驶舱"):
        return []
    return [node["name"].replace("\r\n", "\n") for node in named(view, "savedPlanningDraftRow")
            if node["pid"] == view["pid"] and node["role"] == "ControlType.Text"
            and not node["offscreen"] and node["hit"] and enclosed(node["bounds"], view["window"])
            and enclosed(node["bounds"], view["screen"])]


def matches(rows, identity, phases=("本地草稿", "待 Agent 编制范围")):
    return any(f"{identity['project_id']} · {identity['goal']}\n{phase} · {identity['request_id']}"
               in rows for phase in phases)


def read(directory, name):
    return json.loads((directory / name).read_text(encoding="utf-8-sig"))


def scroll_proven(inside, outside, identity):
    # Same size and foreground HWND for both samples. Require actual content travel,
    # and the complete row past the bottom (or removed with its projected top past it).
    if (not inside["foreground"] or not outside["foreground"] or outside["minimized"]
            or inside["window"] != outside["window"] or not matches(visible_rows(inside), identity)
            or matches(visible_rows(outside), identity)):
        return False
    before, after = (named(v, "savePlanningDraft") for v in (inside, outside))
    row = named(inside, "savedPlanningDraftRow")
    if not (len(before) == len(after) == len(row) == 1):
        return False
    if not all(item["bounds"] for item in (before[0], after[0], row[0])):
        return False
    travel = after[0]["bounds"][1] - before[0]["bounds"][1]
    bottom = outside["window"][1] + outside["window"][3]
    return travel > 0 and row[0]["bounds"][1] + travel >= bottom and all(
        not n["bounds"] or n["bounds"][1] >= bottom for n in named(outside, "savedPlanningDraftRow"))


def baseline_control(original):
    for tag in TAGS:
        identity = read(original, f"reopen-{tag}-cli.json")
        view = read(original, f"reopen-{tag}-raw.json")
        if (identity["exe_sha256"].lower() != "37085752e7c7caf43e36b65dcf6ef436849739f1ac9f6187e806e0d2f2d1eb7a"
                or view["pid"] != identity["pid"] or not view["foreground"]
                or not view["nodes"] or matches(visible_rows(view), identity)
                or len(named(view, "copyPlanningHandoff")) != (0 if tag == "New" else 1)):
            raise ValueError(f"Invalid original EXE negative control for {tag}")


def evaluate(directory):
    binding = read(directory, "binding.json")
    ids = {tag: read(directory, f"reopen-{tag}-cli.json") for tag in TAGS}
    if any(len({i[key] for i in ids.values()}) != len(TAGS)
           for key in ("request_id", "project_path", "project_id")):
        raise ValueError("Expected three independent project identities")
    outcomes = {}
    for tag, identity in ids.items():
        def sample(stage):
            return read(directory, f"reopen-{tag}-{stage}.json")

        view, minimized = sample("raw"), sample("minimized")
        samples = [view, minimized]
        rows = visible_rows(view)
        others = [other for key, other in ids.items() if key != tag]
        button = named(view, "copyPlanningHandoff")
        # In the archived fixtures the two clones prepare an Agent scope; the
        # freshly created project stores a local-only draft with no handoff action.
        local_only = tag == "New"
        phase = "本地草稿" if local_only else "待 Agent 编制范围"
        checks = {
            "one_exact_visible": len(rows) == 1 and matches(rows, identity, (phase,)),
            "single_announcement": sum(identity["request_id"] in n["name"] for n in view["nodes"]) == 1,
            "handoff_matches_stage": not button if local_only else (
                len(button) == 1 and button[0]["role"] == "ControlType.Button"
                and button[0]["name"] == "复制给 Agent" and not button[0]["offscreen"]
                and button[0]["invokable"]),
            "other_project_refused": all(not matches(rows, dict(identity, project_id=o["project_id"])) for o in others),
            "same_title_wrong_id_refused": all(not matches(rows, dict(identity, request_id=o["request_id"])) for o in others),
            "minimized_refused": minimized["minimized"] and not matches(visible_rows(minimized), identity),
        }
        if tag == "A":
            inside, outside = sample("scrolled-in"), sample("scrolled-out")
            samples.extend([inside, outside])
            checks["real_scroll_out_refused"] = scroll_proven(inside, outside, identity)
        if (identity["exe_sha256"].lower() != binding["exe_sha256"]
                or not all(v["pid"] == identity["pid"] and v["hwnd"] == view["hwnd"] for v in samples)):
            raise ValueError("Executable or observed window identity changed")
        outcomes[tag] = checks
    print(json.dumps(outcomes, indent=2))
    (directory / "row-results.json").write_text(json.dumps(outcomes, indent=2), encoding="utf-8")
    return all(all(checks.values()) for checks in outcomes.values())


if __name__ == "__main__":
    baseline_control(Path(sys.argv[2]))
    sys.exit(0 if evaluate(Path(sys.argv[1])) else 1)
