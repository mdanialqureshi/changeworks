"""Day 20: a reviewer that was not there when the change was made.

The reviewer is a judge (Day 10) with a context of its own. It is shown
the spec's task, the diff between the two commits of the evidence packet
and the results of the checks. Code builds all three: nothing the
implementer said is in them. It gets no tools, so it can change nothing.
"""

from pathlib import Path

from changeworks.core.factory.spec import Spec, to_task
from changeworks.core.factory.verify import EvidencePacket
from changeworks.core.harness.judge import Judge, judge_packet, objections
from changeworks.core.harness.model import Request
from changeworks.core.harness.repo import git


def review_request(
    judge: Judge, spec: Spec, repo: Path, packet: EvidencePacket
) -> Request:
    """All the reviewer is shown. The diff is git's, between two commits."""
    old, new = packet.base_commit, packet.head_commit
    diff = git(repo, "diff", "--no-renames", old, new)
    results = [f"{what}: ok" for what, why in packet.checks if not why]
    return judge_packet(judge.rubric, to_task(spec), diff, "\n".join(results))


def review(
    judge: Judge, spec: Spec, repo: Path, packet: EvidencePacket
) -> EvidencePacket:
    """Ask the reviewer about a verified change. Code reads the answers."""
    if packet.failed:
        raise ValueError("a change that fails a check is not reviewed")
    verdict = judge.judge(review_request(judge, spec, repo, packet))
    found = objections(judge.rubric, verdict)
    return packet.model_copy(update={"review": found})
