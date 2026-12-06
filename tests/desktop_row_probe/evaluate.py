"""Compare full visible Qt row identity with the independent installed CLI observation."""
import json
import sys
from pathlib import Path

TAGS = ("A", "B", "New")
EXE_HASH = "37085752e7c7caf43e36b65dcf6ef436849739f1ac9f6187e806e0d2f2d1eb7a"


def enclosed(box, outer):
    if not box or not outer:
        return False
    x, y, w, h = box
    left, top, width, height = outer
    return (w > 0 and h > 0 and left <= x and top <= y
            and x + w <= left + width and y + h <= top + height)


def visible_rows(view):
    if (view["minimized"] or not view["visible"] or not view["foreground"]
            or view["title"] != "我的驾驶舱"):
        return []
    result = []
    for node in view["nodes"]:
        if (node["id"].split(".")[-1] != "savedPlanningDraftRow"
                or node["pid"] != view["pid"] or node["role"] != "ControlType.Text"
                or node["offscreen"] or not node["hit"]
                or not enclosed(node["bounds"], view["window"])
                or not enclosed(node["bounds"], view["screen"])):
            continue
        result.append(node["name"].replace("\r\n", "\n"))
    return result


def matches(rows, identity):
    names = {
        f"{identity['project_id']} · {identity['goal']}\n{phase} · {identity['request_id']}"
        for phase in ("本地草稿", "待 Agent 编制范围")
    }
    return any(row in names for row in rows)


def evaluate(directory):
    def read(tag, suffix):
        return json.loads((directory / f"reopen-{tag}-{suffix}.json").read_text(encoding="utf-8-sig"))

    ids = {tag: read(tag, "cli") for tag in TAGS}
    if (len({item["request_id"] for item in ids.values()}) != len(TAGS)
            or len({item["project_path"] for item in ids.values()}) != len(TAGS)):
        raise ValueError("Independent project observations must have distinct paths and requests")
    outcomes = {}
    for tag, identity in ids.items():
        view, minimized = read(tag, "raw"), read(tag, "minimized")
        if (identity["exe_sha256"].lower() != EXE_HASH or identity["pid"] != view["pid"]
                or view["hwnd"] != minimized["hwnd"] or not minimized["minimized"]):
            raise ValueError("Invalid source window or executable")
        rows = visible_rows(view)
        others = [other for key, other in ids.items() if key != tag]
        outcomes[tag] = {
            "raw_nodes": len(view["nodes"]),
            "raw_row_ids": sum(n["id"].split(".")[-1] == "savedPlanningDraftRow" for n in view["nodes"]),
            "raw_names_containing_request": sum(identity["request_id"] in n["name"] for n in view["nodes"]),
            "exact_visible": len(rows) == 1 and matches(rows, identity),
            "other_project_visible": any(matches(rows, other) for other in others),
            "wrong_id_visible": any(matches(rows, dict(identity, request_id=o["request_id"])) for o in others),
            "minimized_visible": matches(visible_rows(minimized), identity),
        }
    print(json.dumps(outcomes, indent=2))
    (directory / "row-results.json").write_text(json.dumps(outcomes, indent=2), encoding="utf-8")
    return all(o["exact_visible"] and not any(o[k] for k in
               ("other_project_visible", "wrong_id_visible", "minimized_visible")) for o in outcomes.values())


if __name__ == "__main__":
    sys.exit(0 if evaluate(Path(sys.argv[1])) else 1)
