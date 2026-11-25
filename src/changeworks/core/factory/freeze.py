"""Day 28: a freeze. The files that decide how a run ends, fingerprinted.

A number measured on this factory is a number about these files. If one
of them is different later, new or gone, the number is not about the
factory that is here any more, and code can say which file it is.
"""

import hashlib
from pathlib import Path


def fingerprints(paths: list[Path]) -> dict[str, str]:
    """The SHA-256 of each file's bytes, by its path as given."""
    return {
        path.as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(paths)
    }


def changed(record: dict[str, str], now: dict[str, str]) -> list[str]:
    """Every path that differs from the record, is new, or is missing."""
    found = []
    for path in sorted(set(record) | set(now)):
        if path not in now:
            found.append(f"{path}: missing")
        elif path not in record:
            found.append(f"{path}: new")
        elif now[path] != record[path]:
            found.append(f"{path}: differs")
    return found
