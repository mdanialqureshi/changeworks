"""Day 28: `factory freeze`, and what `factory bench --final` refuses.

The kit is the bench's small kit (test_factory_bench.py) with a sealed
list of its three runs, the SHA-256 the kit publishes for it and a
MANIFEST.sha256. The final benchmark is run on Day 29, once; these tests
play the small sealed list, never the kit's.
"""

import hashlib
import json
from pathlib import Path

from test_factory_bench import BENCH, make_bench_kit

from changeworks.core.factory import cli
from changeworks.core.factory.cli import main

SEALED = json.dumps({"about": "three runs", "runs": BENCH})
SHA = hashlib.sha256(SEALED.encode()).hexdigest()
MANIFEST = f"{'0' * 64}  tasks/T-01/task.md\n{'1' * 64}  given/day01/a.py\n"


def make_frozen_kit(tmp_path, monkeypatch, capsys, sealed: bool = True):
    """The bench's kit, a sealed list and its published SHA-256."""
    make_bench_kit(tmp_path, monkeypatch, capsys)
    kit = tmp_path / "kit"
    if sealed:
        (kit / "bench/final.sealed.json").write_text(SEALED)
    (kit / "bench/final.sha256").write_text(f"{SHA}  final.sealed.json\n")
    (kit / "MANIFEST.sha256").write_text(MANIFEST)
    (tmp_path / "src/pkg").mkdir(parents=True)
    (tmp_path / "src/pkg/a.py").write_text("A = 1\n")
    (tmp_path / "src/pkg/__pycache__").mkdir()
    (tmp_path / "src/pkg/__pycache__/a.pyc").write_bytes(b"\0")
    (tmp_path / "src/pkg/.DS_Store").write_bytes(b"\0")


def frozen(tmp_path) -> dict:
    return json.loads((tmp_path / "reports/factory-freeze.json").read_text())


def test_freeze_records_the_files_the_kit_and_the_published_line(
    tmp_path, monkeypatch, capsys
):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    assert main(["freeze"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("freeze: 2 files of this folder\n")
    assert "  src              1 file\n" in out
    assert f"sealed list: {SHA[:12]} as the kit published it" in out
    assert out.endswith(
        "commit it, then tag that commit: git tag factory-rc1\n"
    )
    record = frozen(tmp_path)
    assert list(record["files"]) == ["factory.toml", "src/pkg/a.py"]
    want = hashlib.sha256(b"A = 1\n").hexdigest()
    assert record["files"]["src/pkg/a.py"] == want
    assert record["sealed"] == SHA
    kept = f"{'0' * 64}  tasks/T-01/task.md"  # given/ is for people
    assert (
        record["kit"]["manifest"] == hashlib.sha256(kept.encode()).hexdigest()
    )


def test_freeze_never_opens_the_sealed_list(tmp_path, monkeypatch, capsys):
    make_frozen_kit(tmp_path, monkeypatch, capsys, sealed=False)
    assert main(["freeze"]) == 0
    assert frozen(tmp_path)["sealed"] == SHA


def test_a_second_freeze_is_refused_unless_again(
    tmp_path, monkeypatch, capsys
):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    assert main(["freeze"]) == 0
    first = (tmp_path / "reports/factory-freeze.json").read_text()
    (tmp_path / "src/pkg/a.py").write_text("A = 2\n")
    assert main(["freeze"]) == 1
    assert "factory-freeze.json exists: a freeze is taken once" in (
        capsys.readouterr().err
    )
    assert (tmp_path / "reports/factory-freeze.json").read_text() == first
    assert main(["freeze", "--again"]) == 0
    assert (
        frozen(tmp_path)["files"]["src/pkg/a.py"]
        != json.loads(first)["files"]["src/pkg/a.py"]
    )


def test_the_final_benchmark_needs_a_freeze(tmp_path, monkeypatch, capsys):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    assert main(["bench", "--final"]) == 1
    assert "Error: no reports/factory-freeze.json" in capsys.readouterr().err
    assert not (tmp_path / "runs/bench-final").exists()


def test_the_final_benchmark_names_every_file_that_is_not_frozen(
    tmp_path, monkeypatch, capsys
):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    main(["freeze"])
    (tmp_path / "src/pkg/a.py").write_text("A = 2\n")
    (tmp_path / "src/pkg/b.py").write_text("B = 1\n")
    capsys.readouterr()
    assert main(["bench", "--final"]) == 1
    assert capsys.readouterr().out == (
        "final benchmark: refused\n"
        "  not the frozen tree: src/pkg/a.py: differs\n"
        "  not the frozen tree: src/pkg/b.py: new\n"
    )
    assert not (tmp_path / "runs/bench-final").exists()


def test_the_final_benchmark_refuses_a_kit_that_is_not_the_frozen_one(
    tmp_path, monkeypatch, capsys
):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    main(["freeze"])
    kit = tmp_path / "kit"
    (kit / "MANIFEST.sha256").write_text(MANIFEST.replace("0" * 64, "9" * 64))
    (kit / "bench/final.sealed.json").write_text(SEALED + " ")
    capsys.readouterr()
    assert main(["bench", "--final"]) == 1
    out = capsys.readouterr().out
    assert "the kit's files a factory reads differ from the freeze" in out
    assert "final.sealed.json" not in out  # not opened while refused


def test_the_final_benchmark_refuses_a_sealed_list_not_published(
    tmp_path, monkeypatch, capsys
):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    main(["freeze"])
    (tmp_path / "kit/bench/final.sealed.json").write_text(SEALED + " ")
    capsys.readouterr()
    assert main(["bench", "--final"]) == 1
    assert capsys.readouterr().out == (
        "final benchmark: refused\n"
        "  bench/final.sealed.json is not the list the kit published in "
        "bench/final.sha256\n"
    )


def test_the_final_benchmark_runs_once_and_writes_both_reports(
    tmp_path, monkeypatch, capsys
):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    main(["freeze"])
    capsys.readouterr()
    assert main(["bench", "--final"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("final benchmark: 3 runs, once\n")
    assert "as labeled: 3/3 (95% CI 44%–100%)\n" in out
    assert "attempts: 3 replays of kit scripts, 0 manual, 0 live\n" in out
    report = json.loads((tmp_path / "reports/factory-final.json").read_text())
    assert [r["against the label"] for r in report["runs"]] == [
        "as labeled"
    ] * 3
    assert report["sealed"] == SHA
    assert report["history"]["file"] == "history/bench-final.jsonl"
    text = (tmp_path / "reports/factory-final.md").read_text()
    assert text.startswith("# Final benchmark: bench/final.sealed.json")
    assert main(["bench", "--final"]) == 1
    assert (
        "reports/factory-final.json exists: the final benchmark runs once"
        in (capsys.readouterr().out)
    )


def test_final_takes_no_other_list_or_setting(tmp_path, monkeypatch, capsys):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    assert main(["bench", "--final", "--list", "label"]) == 1
    assert "--final takes no --list, --set or --history" in (
        capsys.readouterr().err
    )


def test_the_final_benchmark_refuses_while_a_live_runner_is_allowed(
    tmp_path, monkeypatch, capsys
):
    make_frozen_kit(tmp_path, monkeypatch, capsys)
    main(["freeze"])
    path = tmp_path / "factory.toml"
    live = '\n[implement]\nallow_live = true\nlive_command = "my-agent"\n'
    path.write_text(path.read_text() + live)

    def never(*args, **kwargs):
        raise AssertionError("a live runner was made")

    monkeypatch.setattr(cli, "CommandRunner", never)
    assert main(["bench", "--final"]) == 1
    assert "a final benchmark never starts a live program" in (
        capsys.readouterr().err
    )


def test_only_the_final_module_names_the_sealed_list():
    """Day 29's promise has this part code can check: no source but the
    one `factory bench --final` uses names the sealed file."""
    src = Path(__file__).parents[2] / "src"
    naming = sorted(
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "final.sealed" in path.read_text(encoding="utf-8")
    )
    assert naming == ["changeworks/core/factory/final.py"]
