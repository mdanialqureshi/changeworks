"""Day 21: the release decision. Evidence first, then a person by risk.

`release` has three answers: merge, wait, refuse. Evidence that is not
green is refused, whoever asks. Where the stage table names the item's
risk, a named person decides, and a decision counts for one evidence
text only. `merge` moves the base branch forward to the commit that was
checked, or changes nothing.
"""

from pathlib import Path

from changeworks.core.factory.definition import Risk, Stage
from changeworks.core.factory.spec import Decision, fingerprint
from changeworks.core.factory.verify import EvidencePacket
from changeworks.core.harness.repo import git


def decide(item_id: str, by: str, approved: bool, evidence: str) -> Decision:
    """A person's yes or no to a release, bound to this evidence text."""
    who, sha = by.strip(), fingerprint(evidence)
    if not who:
        raise ValueError("a release decision needs a name (--by)")
    return Decision(
        item=item_id, about="release", by=who, approved=approved, sha256=sha
    )


def release(
    evidence: str, risk: Risk, stage: Stage, said: Decision | None
) -> tuple[str, str]:
    """merge, wait or refuse, and why. `said`: the person's decision."""
    packet = EvidencePacket.model_validate_json(evidence)
    if not packet.green:
        return "refuse", "the evidence is not green"
    if said is not None and said.sha256 != fingerprint(evidence):
        said = None  # a decision about other evidence decides nothing
    if said is not None and not said.approved:
        return "refuse", f"{said.by} rejected this evidence"
    if risk not in stage.person:
        return "merge", f"{risk} risk: green evidence is enough"
    if said is None:
        return "wait", f"{risk} risk: a person decides this release"
    return "merge", f"{risk} risk: released by {said.by}"


def merge(repo: Path, base: str, packet: EvidencePacket) -> None:
    """Move `base` forward to the checked commit, or change nothing."""
    on = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if on != base:
        raise ValueError(f"{repo} is on {on}: a release needs it on {base}")
    if git(repo, "rev-parse", base).strip() != packet.base_commit:
        raise ValueError(f"{base} moved after the evidence was made")
    git(repo, "merge", "-q", "--ff-only", packet.head_commit)
