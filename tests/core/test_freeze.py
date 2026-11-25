"""Day 28: fingerprints of files, and what changed since a record."""

import hashlib

from changeworks.core.factory.freeze import changed, fingerprints

RECORD = {"a.py": "1" * 64, "b.py": "2" * 64}


def test_a_fingerprint_is_the_sha256_of_the_files_bytes(tmp_path):
    path = tmp_path / "a.py"
    path.write_bytes(b"print('a')\r\n")
    want = hashlib.sha256(b"print('a')\r\n").hexdigest()
    assert fingerprints([path]) == {path.as_posix(): want}


def test_fingerprints_are_sorted_by_path(tmp_path):
    for name in ("b.py", "a.py"):
        (tmp_path / name).write_text(name)
    found = fingerprints([tmp_path / "b.py", tmp_path / "a.py"])
    assert list(found) == [(tmp_path / n).as_posix() for n in ("a.py", "b.py")]


def test_the_same_files_have_nothing_changed():
    assert changed(RECORD, dict(RECORD)) == []


def test_a_file_with_other_bytes_differs():
    now = RECORD | {"b.py": "3" * 64}
    assert changed(RECORD, now) == ["b.py: differs"]


def test_a_file_the_record_does_not_have_is_new():
    now = RECORD | {"c.py": "4" * 64}
    assert changed(RECORD, now) == ["c.py: new"]


def test_a_file_that_is_gone_is_missing():
    now = {"a.py": RECORD["a.py"]}
    assert changed(RECORD, now) == ["b.py: missing"]


def test_every_change_is_named_once_in_the_order_of_the_paths():
    now = {"a.py": "5" * 64, "c.py": "6" * 64}
    assert changed(RECORD, now) == [
        "a.py: differs",
        "b.py: missing",
        "c.py: new",
    ]
