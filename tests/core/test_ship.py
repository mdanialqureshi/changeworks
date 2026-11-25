"""Day 21: the release decision, and the merge.

`release` is a function of four values and needs no repository: the
evidence text, the item's risk, the ship row of the stage table and a
person's decision. `merge` gets a tiny git repository with `main` and
one commit on a branch.
"""

from pathlib import Path

import pytest

from changeworks.core.factory.definition import RISKS, Stage
from changeworks.core.factory.ship import decide, merge, release
from changeworks.core.factory.spec import fingerprint
from changeworks.core.factory.verify import EvidencePacket
from changeworks.core.harness.repo import git, snapshot

SHIP = Stage(name="ship", by="code", person=["medium", "high"])
HELD = [("the tests pass", ""), ("constraints: all hold", "")]


def evidence(checks=HELD, review=(), head: str = "h1") -> str:
    """The text of an evidence file: green unless a test says otherwise."""
    packet = EvidencePacket(
        item="W-01",
        spec_sha256="s1",
        base_commit="b1",
        head_commit=head,
        checks=checks,
        review=None if review is None else list(review),
    )
    return packet.model_dump_json(indent=2) + "\n"


GREEN = evidence()


def test_low_risk_ships_on_green_evidence_alone():
    assert release(GREEN, "low", SHIP, None) == (
        "merge",
        "low risk: green evidence is enough",
    )


@pytest.mark.parametrize("risk", ["medium", "high"])
def test_where_the_table_names_the_risk_a_person_is_waited_for(risk):
    verdict, why = release(GREEN, risk, SHIP, None)
    assert verdict == "wait"
    assert why == f"{risk} risk: a person decides this release"


def test_a_named_persons_yes_to_this_evidence_releases_it():
    said = decide("W-01", " Ana ", True, GREEN)
    assert (said.item, said.about, said.by) == ("W-01", "release", "Ana")
    assert said.approved and said.sha256 == fingerprint(GREEN)
    assert release(GREEN, "high", SHIP, said) == (
        "merge",
        "high risk: released by Ana",
    )


def test_a_decision_needs_a_name():
    with pytest.raises(ValueError, match="needs a name"):
        decide("W-01", "  ", True, GREEN)


def test_a_yes_to_other_evidence_decides_nothing():
    said = decide("W-01", "Ana", True, GREEN)
    newer = evidence(head="h2")  # the item was implemented again
    assert release(newer, "medium", SHIP, said)[0] == "wait"


def test_a_persons_no_refuses_at_every_risk():
    said = decide("W-01", "Ana", False, GREEN)
    for risk in RISKS:
        assert release(GREEN, risk, SHIP, said) == (
            "refuse",
            "Ana rejected this evidence",
        )


def test_a_no_to_other_evidence_does_not_refuse_this_one():
    said = decide("W-01", "Ana", False, evidence(head="h0"))
    assert release(GREEN, "low", SHIP, said)[0] == "merge"
    assert release(GREEN, "high", SHIP, said)[0] == "wait"


@pytest.mark.parametrize(
    "text",
    [
        evidence(checks=[("the tests pass", "exit code 1, expected 0")]),
        evidence(review=["tests: nothing tests the new rule"]),
        evidence(review=None),  # verified, and no reviewer has read it
    ],
)
def test_evidence_that_is_not_green_is_refused_whoever_says_yes(text):
    said = decide("W-01", "Ana", True, text)
    for risk in RISKS:
        assert release(text, risk, SHIP, said) == (
            "refuse",
            "the evidence is not green",
        )


def test_the_stage_table_says_which_risks_need_a_person():
    everyone = Stage(name="ship", by="code", person=list(RISKS))
    only_high = Stage(name="ship", by="code", person=["high"])
    assert release(GREEN, "low", everyone, None)[0] == "wait"
    assert release(GREEN, "medium", only_high, None)[0] == "merge"
    assert release(GREEN, "high", only_high, None)[0] == "wait"


def make_repo(tmp_path) -> tuple[Path, EvidencePacket]:
    """`main` with one file; a branch with one commit that adds a file."""
    repo = tmp_path / "practice"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    snapshot(repo)
    base = git(repo, "rev-parse", "main").strip()
    git(repo, "checkout", "-q", "-b", "factory/W-01")
    (repo / "done.txt").write_text("yes\n", encoding="utf-8")
    snapshot(repo, "W-01: say yes")
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    packet = EvidencePacket.model_validate_json(GREEN)
    return repo, packet.model_copy(
        update={"base_commit": base, "head_commit": head}
    )


def test_merge_moves_main_forward_to_the_checked_commit(tmp_path):
    repo, packet = make_repo(tmp_path)
    assert not (repo / "done.txt").exists()
    merge(repo, "main", packet)
    assert git(repo, "rev-parse", "main").strip() == packet.head_commit
    assert (repo / "done.txt").read_text() == "yes\n"  # your folder too
    parents = git(repo, "log", "-1", "--format=%P", "main").strip()
    assert parents == packet.base_commit  # no merge commit: the same one


def test_merge_takes_the_commit_of_the_evidence_not_the_branch(tmp_path):
    repo, packet = make_repo(tmp_path)
    git(repo, "checkout", "-q", "factory/W-01")
    (repo / "late.txt").write_text("added after verify\n", encoding="utf-8")
    snapshot(repo, "one more commit, never checked")
    git(repo, "checkout", "-q", "main")
    merge(repo, "main", packet)
    assert git(repo, "rev-parse", "main").strip() == packet.head_commit
    assert not (repo / "late.txt").exists()


def test_merge_changes_nothing_when_main_has_moved(tmp_path):
    repo, packet = make_repo(tmp_path)
    (repo / "other.txt").write_text("somebody else\n", encoding="utf-8")
    snapshot(repo, "a commit on main since the evidence")
    now = git(repo, "rev-parse", "main").strip()
    with pytest.raises(ValueError, match="main moved after the evidence"):
        merge(repo, "main", packet)
    assert git(repo, "rev-parse", "main").strip() == now
    assert not (repo / "done.txt").exists()


def test_merge_needs_the_repository_on_the_base_branch(tmp_path):
    repo, packet = make_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "my-own-work")
    with pytest.raises(ValueError, match="is on my-own-work: a release"):
        merge(repo, "main", packet)
    assert git(repo, "rev-parse", "main").strip() == packet.base_commit


def test_merge_never_makes_a_merge_commit(tmp_path):
    repo, packet = make_repo(tmp_path)
    git(repo, "checkout", "-q", "--orphan", "elsewhere")
    snapshot(repo, "a commit with no history in common")
    side = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    apart = packet.model_copy(update={"head_commit": side})
    with pytest.raises(ValueError, match="git merge failed"):
        merge(repo, "main", apart)
    assert git(repo, "rev-parse", "main").strip() == packet.base_commit
