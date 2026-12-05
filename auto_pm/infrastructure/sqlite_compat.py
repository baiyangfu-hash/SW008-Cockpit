"""Compatibility markers for the two desktop SQLite files.

The SQLite user_version header records the minimum supported writer as M*1000000 +
m*1000 + p. Zero is the historical unmarked format. The studio file's application_id
also identifies its v1 format. These header fields require no table migration.
"""

from __future__ import annotations

import sqlite3

from auto_pm import __version__

MIN_WRITER = 1_003_003  # M2 1.3.3 correctly reads the two unchanged data formats.
STUDIO_FORMAT = 0x53570001


def require_writer(conn: sqlite3.Connection, error: type[RuntimeError]) -> int:
    (required,) = conn.execute("PRAGMA user_version").fetchone()
    major, minor, patch = (int(part) for part in __version__.split("."))
    current = major * 1_000_000 + minor * 1000 + patch
    if required < 0 or required > current:
        raise error("数据要求较新的驾驶舱写入。请保留原数据，改用兼容的新版。")
    return required


def mark_compatible_writer(conn: sqlite3.Connection) -> None:
    conn.execute(f"PRAGMA user_version={MIN_WRITER}")
