"""Read visible reopened draft rows from the native window and run optional local OCR."""

import argparse
import re
from pathlib import Path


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
    parser.add_argument("action", choices=("visible", "ocr"))
    parser.add_argument("path", type=Path)
    parser.add_argument("args", nargs="*")
    args = parser.parse_args()
    if args.action == "visible":
        print(visible(args.path, *args.args))
    else:
        ocr(args.path)
