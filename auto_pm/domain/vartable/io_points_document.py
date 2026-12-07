"""A lossless editable snapshot of an engineering io_points.csv file."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from pathlib import Path

from auto_pm.domain.vartable.parsers.io_points_parser import REQUIRED_COLUMNS
from auto_pm.domain.vartable.utils.encoding import detect_bytes_encoding

# csv.reader supplies decoded values. Keep the original spelling of fields such
# as "001" when another cell in the same record changes.
_CSV_FIELD = re.compile(r'(?:^|,)("(?:[^"]|"")*"|[^,\r\n]*)')


@dataclass
class IoPointsDocument:
    project_id: str
    path: Path
    original: bytes
    encoding: str
    bom: str
    columns: list[str]
    records: list[str]
    row_positions: list[int]
    rows: list[dict[str, str]]

    @classmethod
    def parse(cls, project_id: str, path: Path, source: bytes) -> IoPointsDocument:
        encoding = detect_bytes_encoding(source)
        text = source.decode(encoding)
        if text.encode(encoding) != source:
            raise ValueError("无法无损保留原文件编码")
        bom = "\ufeff" if text.startswith("\ufeff") else ""
        lines = io.StringIO(text.removeprefix(bom), newline="").readlines()
        reader = csv.reader(lines, strict=True)
        columns = next(reader, [])
        if not set(REQUIRED_COLUMNS).issubset(columns) or len(columns) != len(set(columns)):
            raise ValueError("变量表缺少必需列或存在重复列名")
        last_line = reader.line_num
        records = ["".join(lines[:last_line])]
        rows = []
        positions = []
        for values in reader:
            raw = "".join(lines[last_line : reader.line_num])
            last_line = reader.line_num
            if values and any(v.strip() for v in values):
                if len(values) != len(columns):
                    raise ValueError(f"第 {last_line} 行字段数量与表头不符")
                row = dict(zip(columns, values, strict=True))
                if not all(row[k].strip() for k in ("station", "address", "tag")):
                    raise ValueError(f"第 {last_line} 行缺少站点、地址或标签")
                positions.append(len(records))
                rows.append(row)
            records.append(raw)
        return cls(project_id, path, source, encoding, bom, columns, records, positions, rows)

    def edited_bytes(self, edits: list[dict[str, str]]) -> bytes:
        if len(edits) != len(self.rows):
            raise ValueError("模型行数与载入时不符，请重新载入")
        records = self.records.copy()
        for index, original, edited in zip(self.row_positions, self.rows, edits, strict=True):
            if all(edited[k] == original[k] for k in REQUIRED_COLUMNS):
                continue
            raw = records[index]
            body = raw.rstrip("\r\n")
            fields = _CSV_FIELD.findall(body)
            if len(fields) != len(self.columns) or ",".join(fields) != body:
                raise ValueError("无法无损保留原行的字段格式")
            for i, name in enumerate(self.columns):
                if name not in edited or edited[name] == original[name]:
                    continue
                value = edited[name]
                if fields[i].startswith('"') or any(ch in value for ch in ',"\r\n'):
                    value = '"' + value.replace('"', '""') + '"'
                fields[i] = value
            records[index] = ",".join(fields) + raw[len(body):]
        return (self.bom + "".join(records)).encode(self.encoding)
