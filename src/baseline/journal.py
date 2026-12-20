"""Append-only JSONL with a verified prefix for interrupted sessions."""

import json
import os

from .common import fingerprint, require


class Journal:
    def __init__(self, path, **header):
        path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        self.path = path
        self.previous = None
        self.append(event="start", **header)

    def append(self, **row):
        checksum = fingerprint((self.previous, row))
        data = json.dumps(
            row | {"sha256": checksum},
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        with self.path.open("ab") as target:
            target.write(data.encode() + b"\n")
            target.flush()
            os.fsync(target.fileno())
        self.previous = checksum


def read_journal(path):
    require(path.is_file() and not path.is_symlink(), "missing or unsafe trace")
    rows, previous, torn = [], None, False
    with path.open("rb") as source:
        for line in source:
            if not line.endswith(b"\n"):
                torn = True
                break
            row = json.loads(line)
            require(isinstance(row, dict), "invalid trace row")
            checksum = row.pop("sha256", None)
            require(checksum == fingerprint((previous, row)), "trace contents changed")
            rows.append(row)
            previous = checksum
    require(rows and rows[0].get("event") == "start", "missing trace header")
    return rows, torn
