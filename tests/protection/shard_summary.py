"""Diagnostic Markdown from one shard's receipts; never publish node IDs or captured text."""
import json
import math
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def read_receipt(path):
    # Bound failure-path I/O independently of the test output size.
    limit = 4 * 1024 * 1024
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return data


def seconds(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError
    return value


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="milliseconds")


def local_timing(evidence):
    record = json.loads(read_receipt(evidence / "timing.json"))
    start, end, elapsed = (seconds(record[key]) for key in ("start", "end", "elapsed"))
    if end < start:
        raise ValueError
    line = f"Timing: UTC {utc(start)} to {utc(end)}; local elapsed {elapsed:.1f} s."
    # A clock adjustment undermines wall-clock breakdowns. Keep the independent monotonic elapsed.
    if abs(end - start - elapsed) > 1:
        return line + " Wall/monotonic clocks disagree.", None
    return line, (start, end)


def progress(evidence, nodes, window, outcome, budget):
    raw = read_receipt(evidence / "progress.jsonl")
    complete, _, tail = raw.rpartition(b"\n")
    starts = finishes = 0
    first = previous = active = None
    pairs = []
    for line in complete.splitlines():
        stamp, event, node = json.loads(line)
        stamp = seconds(stamp)
        if previous is not None and stamp < previous:
            raise ValueError
        if window and not window[0] <= stamp <= window[1]:
            raise ValueError
        if first is None:
            first = stamp
        previous = stamp
        if event == "start" and active is None and starts < len(nodes) and node == nodes[starts]:
            starts += 1
            active = stamp
        elif event == "finish" and active is not None and node == nodes[starts - 1]:
            finishes += 1
            pairs.append((finishes, stamp - active))
            active = None
        else:
            raise ValueError
    lines = [f"Progress: {starts} starts / {finishes} finishes (of {len(nodes)} scheduled)."]
    if tail:
        lines.append("Ignored incomplete tail; progress covers the preceding records only.")
    total = sum(span for _, span in pairs)
    open_time = None
    if active is not None:
        if window and not tail:
            cutoff = min(window[1], window[0] + budget) if outcome == "timeout" else window[1]
            if cutoff >= active:
                open_time = cutoff - active
        observed = "unknown" if open_time is None else f"{open_time:.1f} s observed"
        lines.append(f"#{starts} open: {observed}.")
    if pairs:
        longest = sorted(pairs, key=lambda pair: -pair[1])[:3]
        lines.append("Longest completed intervals: " +
                     ", ".join(f"#{n} {duration:.1f} s" for n, duration in longest) + ".")
    if window and first is not None and not tail and (active is None or open_time is not None):
        before = first - window[0]
        remainder = window[1] - window[0] - before - total - (open_time or 0)
        lines.append(f"Before first start {before:.1f} s; paired intervals {total:.1f} s; "
                     f"remaining wall time {max(0, remainder):.1f} s.")
    return lines


def junit(evidence, nodes):
    data = read_receipt(evidence / "results.xml")
    # pytest emits UTF-8 without a DTD. Only counts and frozen numeric positions may leave the runner.
    xml = data.decode("utf-8-sig")
    if "\x00" in xml or "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError
    root = ET.fromstring(xml)
    suite, = root.findall("testsuite")
    cases = suite.findall("testcase")
    if root.tag != "testsuites" or len(cases) != len(nodes) or int(suite.attrib["tests"]) != len(cases):
        raise ValueError
    counts = Counter()
    first = None
    for index, (node, case) in enumerate(zip(nodes, cases), 1):
        prop, = case.findall("properties/property[@name='frozen_nodeid']")
        if prop.get("value") != node:
            raise ValueError
        outcomes = [child.tag for child in case if child.tag in ("failure", "error", "skipped")]
        if len(outcomes) > 1:
            raise ValueError
        kind = outcomes[0] if outcomes else "passed"
        counts[kind] += 1
        if first is None and kind in ("failure", "error"):
            first = f"#{index} {kind}"
    if any(int(suite.attrib[key]) != counts[tag] for key, tag in
           (("failures", "failure"), ("errors", "error"), ("skipped", "skipped"))):
        raise ValueError
    result = (f"JUnit: {counts['passed']} passed, {counts['failure']} failed, {counts['error']} errors, "
              f"{counts['skipped']} skipped.")
    return result if first is None else result + f" In report order, first adverse: {first}."


def append_summary(destination, group, inputs, evidence, outcome, budget):
    errors = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, ET.ParseError)
    lines = [f"### Protection ({group})", f"Shard command: {outcome}."]
    try:
        timing, window = local_timing(evidence)
    except errors:
        timing, window = "Timing: unknown.", None
    lines.append(timing)
    try:
        nodes = json.loads(read_receipt(inputs / "manifest.json"))["groups"][group]
        if (not isinstance(nodes, list) or not nodes or not all(isinstance(n, str) for n in nodes)
                or len(set(nodes)) != len(nodes)):
            raise ValueError
    except errors:
        lines.extend(["Progress: unknown.", "JUnit: unknown."])
    else:
        try:
            lines.extend(progress(evidence, nodes, window, outcome, budget))
        except errors:
            lines.append("Progress: unknown (missing or inconsistent records).")
        try:
            lines.append(junit(evidence, nodes))
        except errors:
            lines.append("JUnit: unknown (missing, incomplete or inconsistent report).")
    with Path(destination).open("a", encoding="utf-8") as summary:
        summary.write("\n\n".join(lines) + "\n")
