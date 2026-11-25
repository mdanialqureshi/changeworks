"""Day 17: work items on disk, one JSON file each, in state/items/.

`state/` is the factory's memory between commands. Git ignores it, and
every file in it can be made again by running the stages again.
Day 18: the spec of an item is the text file state/specs/W-NN.toml, and
a person's decision about it is state/decisions/W-NN-spec.json.
Day 20: what code found about a change is state/evidence/W-NN.json, and
state/runs/W-NN/implementer.json says who made the change.
"""

import json
from pathlib import Path

from pydantic import BaseModel, ValidationError

from changeworks.core.factory.intake import WorkItem
from changeworks.core.factory.spec import (
    Decision,
    Spec,
    fingerprint,
    parse_spec,
    standing,
)
from changeworks.core.factory.verify import EvidencePacket

STATE = Path("state")
# Every status a stage writes. An item file is plain text that anybody
# can edit: a word that is not here would end every walk without a word.
STATUSES = (
    "new",
    "duplicate",
    "rejected",
    "needs_info",
    "ready",
    "specced",
    "approved",
    "implemented",
    "verified",
    "reviewed",
    "awaiting_human",
    "merged",
    "failed",
)


def exact(path: Path) -> str:
    """A file's text with its own line ends: what a fingerprint is of."""
    return path.read_bytes().decode("utf-8")


def read_as[Shape: BaseModel](shape: type[Shape], path: Path) -> Shape:
    """A file under state/ as its shape, or an error that names the file."""
    try:
        return shape.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as err:
        one = err.errors()[0]
        where = ".".join(str(part) for part in one["loc"]) or "the file"
        raise ValueError(f"{path}: {where}: {one['msg']}") from None


def read_item(path: Path) -> WorkItem:
    """One item file, or an error that names the file and its status."""
    item = read_as(WorkItem, path)
    if item.status not in STATUSES:
        raise ValueError(
            f"{path}: status: {item.status!r} is not a status the factory "
            f"writes ({', '.join(STATUSES)})"
        )
    return item


def load_items(state: Path = STATE) -> list[WorkItem]:
    """Every work item, in the order of their ids."""
    paths = sorted((state / "items").glob("W-*.json"))
    return [read_item(path) for path in paths]


def load_item(item_id: str, state: Path = STATE) -> WorkItem:
    path = state / "items" / f"{item_id}.json"
    if not path.is_file():
        raise ValueError(f"no work item {item_id} (see `factory status`)")
    return read_item(path)


def save_item(item: WorkItem, state: Path = STATE) -> None:
    path = state / "items" / f"{item.id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(item.model_dump_json(indent=2) + "\n", encoding="utf-8")


def spec_file(item_id: str, state: Path = STATE) -> Path:
    return state / "specs" / f"{item_id}.toml"


def save_spec(item_id: str, text: str, state: Path = STATE) -> Path:
    """Keep the text exactly as it came: its fingerprint depends on it."""
    path = spec_file(item_id, state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))  # no line end is translated
    return path


def load_spec(item_id: str, state: Path = STATE) -> str:
    """The spec file as it is now, which may not be what was approved."""
    path = spec_file(item_id, state)
    if not path.is_file():
        hint = f"run `factory spec {item_id}`"
        raise ValueError(f"{item_id} has no spec yet ({hint})")
    return exact(path)


def save_decision(decision: Decision, state: Path = STATE) -> None:
    name = f"{decision.item}-{decision.about}.json"
    path = state / "decisions" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    text = decision.model_dump_json(indent=2) + "\n"
    path.write_text(text, encoding="utf-8")


def load_decision(
    item_id: str, about: str, state: Path = STATE
) -> Decision | None:
    """The newest decision of this kind about an item, or None."""
    path = state / "decisions" / f"{item_id}-{about}.json"
    if not path.is_file():
        return None
    return read_as(Decision, path)


def approved_spec(item_id: str, state: Path = STATE) -> tuple[Spec, Decision]:
    """The spec of an item, handed on only while its approval stands.

    Every later stage gets its spec through this function, so a spec
    that was edited after the approval reaches no implementer.
    """
    text = load_spec(item_id, state)
    decision = load_decision(item_id, "spec", state)
    if decision is None:
        hint = f"`factory approve {item_id} --by YOUR-NAME`"
        raise ValueError(f"{item_id}: the spec is not approved ({hint})")
    if not standing(decision, text):
        was, now = decision.sha256[:12], fingerprint(text)[:12]
        raise ValueError(
            f"{item_id}: the spec changed after {decision.by} approved it "
            f"(approved {was}, now {now}): read "
            f"{spec_file(item_id, state)} and approve it again"
        )
    return parse_spec(text), decision


def evidence_file(item_id: str, state: Path = STATE) -> Path:
    return state / "evidence" / f"{item_id}.json"


def drop_evidence(item_id: str, state: Path = STATE) -> None:
    """Forget what was found about an earlier commit of this item."""
    for path in (state / "evidence").glob(f"{item_id}*"):
        path.unlink()


def save_packet(packet: EvidencePacket, state: Path = STATE) -> Path:
    path = evidence_file(packet.item, state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(packet.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return path


def load_packet(item_id: str, state: Path = STATE) -> EvidencePacket:
    path = evidence_file(item_id, state)
    if not path.is_file():
        hint = f"run `factory verify {item_id}`"
        raise ValueError(f"{item_id} has no evidence yet ({hint})")
    return read_as(EvidencePacket, path)


def save_implementer(item_id: str, who: dict, state: Path = STATE) -> None:
    """Remember who made an attempt: a kit script by name, or a command."""
    path = state / "runs" / item_id / "implementer.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(who, indent=2) + "\n", encoding="utf-8")


def load_implementer(item_id: str, state: Path = STATE) -> dict:
    path = state / "runs" / item_id / "implementer.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))
