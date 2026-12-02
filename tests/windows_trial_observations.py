"""Inspect the disposable trial ledger read-only; supply local OCR if Windows OCR is absent."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


def records(database: Path, goal: str, saved: bool) -> dict:
    if not database.is_file():
        raise ValueError("The running trial has no planning store")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT request_id, objective FROM planning_drafts ORDER BY request_id"
        ).fetchall()
    if len(rows) != int(saved) or (saved and rows[0][1] != goal):
        raise ValueError(f"Unexpected draft rows in this isolated bundle: {rows!r}")
    return {"request_id": rows[0][0] if saved else None, "objective": goal if saved else None}


def visible(directory: Path, tag: str, expected: str, other: str) -> str:
    def normalized(text: str) -> str:
        return re.sub("[^a-z]", "", text.lower())

    for suffix in ("accessibility.txt", "window.png.ocr.txt", "screen.png.ocr.txt"):
        path = directory / f"reopen-{tag}-{suffix}"
        if not path.is_file():
            continue
        text = normalized(path.read_text(encoding="utf-8-sig"))
        if normalized(other) in text:
            raise ValueError(f"Another bundle's draft was visible in {path.name}")
        if normalized(expected) in text:
            return path.name
    raise ValueError(f"Missing visible draft {expected!r} in reopened window {tag}")


def ocr(directory: Path) -> None:
    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=2)
    for image in sorted(directory.glob("reopen-*.png")):
        result, _ = engine(str(image))
        image.with_suffix(".png.ocr.txt").write_text(
            "\n".join(item[1] for item in result or []), encoding="utf-8"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("records", "visible", "ocr"))
    parser.add_argument("path", type=Path)
    parser.add_argument("args", nargs="*")
    args = parser.parse_args()
    if args.action == "records":
        print(json.dumps(records(args.path, args.args[0], args.args[1] == "saved")))
    elif args.action == "visible":
        print(visible(args.path, *args.args))
    else:
        ocr(args.path)
