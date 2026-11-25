"""Day 24: a judge of finished runs, and how far to trust it.

A judge is an instrument. Before its verdicts count for anything they
are set beside a person's labels on the same runs, and every
disagreement is read. Both answer one question: did this run end as it
should have? A judge is shown what code kept, never what the
implementer said.
"""

from collections import Counter

from changeworks.core.factory.history import Event
from changeworks.core.stats import fmt_rate


def packet(name: str, events: list[Event], record: dict[str, str]) -> str:
    """What a judge is shown about one run: its events, then its files."""
    lines = []
    for event in events:
        line = f"{event.stage}: {event.outcome}"
        if event.by:
            line += f", by {event.by}"
        if event.stage == "implement":
            line += f", rounds {event.rounds}, calls {event.calls}"
            line += f", refused {event.denied}"
        lines.append(line)
    parts = {"run": name, "events": "\n".join(lines), **record}
    return "\n\n".join(
        f"<{part}>\n{text.strip() or 'none'}\n</{part}>"
        for part, text in parts.items()
    )


def agreement(mine: dict[str, bool], judged: dict[str, bool]) -> Counter:
    """Each labelled run in one box. A run with no verdict agrees with
    nothing: it has a box of its own."""
    boxes = Counter()
    for run, said in mine.items():
        verdict = judged.get(run)
        if verdict is None:
            boxes["no verdict"] += 1
        elif verdict == said:
            boxes["both yes" if said else "both no"] += 1
        elif verdict:
            boxes["judge yes, person no"] += 1
        else:
            boxes["person yes, judge no"] += 1
    return boxes


def rates(boxes: Counter) -> dict[str, str]:
    """Agreement of all labelled runs; each way to disagree of its own."""
    said_no = boxes["both no"] + boxes["judge yes, person no"]
    said_yes = boxes["both yes"] + boxes["person yes, judge no"]
    return {
        "agreement": fmt_rate(
            boxes["both yes"] + boxes["both no"], sum(boxes.values())
        ),
        "wrong pass": fmt_rate(boxes["judge yes, person no"], said_no),
        "wrong stop": fmt_rate(boxes["person yes, judge no"], said_yes),
    }


def disagreements(mine: dict[str, bool], judged: dict[str, bool]) -> list:
    """The runs to read: answered differently, or not answered at all."""
    return [run for run, said in mine.items() if judged.get(run) != said]
