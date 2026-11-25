import pytest

from changeworks.labels import (
    CANDIDATE,
    CATALOGUE,
    TERMINAL,
    Status,
    can_move,
    diff_labels,
    is_owned,
    labels_for,
)


def test_status_labels_are_prefixed():
    assert labels_for("spec-ready") == {"factory:spec-ready"}
    assert labels_for(Status.NEEDS_INFO) == {"factory:needs-info"}


def test_full_label_set():
    got = labels_for(
        "in-progress",
        task_class="bug",
        risk="medium",
        autonomy="supervised",
        throttled=True,
    )
    assert got == {
        "factory:in-progress",
        "type:bug",
        "risk:medium",
        "autonomy:supervised",
        "factory:throttled",
    }


def test_paused_flag():
    assert "factory:paused" in labels_for("approved", paused=True)


def test_lint_types_class():
    assert "type:lint-types" in labels_for("triaged", task_class="lint-types")


def test_rejected_needs_reason():
    got = labels_for("rejected", reason="R-HIGH-RISK")
    assert got == {"factory:rejected", "reason:R-HIGH-RISK"}
    with pytest.raises(ValueError):
        labels_for("rejected")
    with pytest.raises(ValueError):
        labels_for("triaged", reason="R-LARGE")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "merged"},
        {"status": "done", "task_class": "feature"},
        {"status": "done", "risk": "critical"},
        {"status": "done", "autonomy": "full"},
        {"status": "rejected", "reason": "R-MADE-UP"},
    ],
)
def test_unknown_values_refused(kwargs):
    status = kwargs.pop("status")
    with pytest.raises(ValueError):
        labels_for(status, **kwargs)


def test_transition_moves_status_and_keeps_foreign_labels():
    current = {
        "factory:candidate",
        "bug",
        "good first issue",
        "factory:spec-ready",
        "type:docs",
        "risk:low",
    }
    wanted = labels_for("approved", task_class="docs", risk="low")
    add, remove = diff_labels(current, wanted)
    assert add == {"factory:approved"}
    assert remove == {"factory:spec-ready"}


def test_repo_namespace_lookalikes_survive():
    current = {
        "type:enhancement",
        "risk:unknown",
        "reason:wontfix",
        "autonomy:full",
        "factory:triaged",
    }
    add, remove = diff_labels(current, labels_for("failed"))
    assert add == {"factory:failed"}
    assert remove == {"factory:triaged"}


def test_candidate_never_added_or_removed():
    assert not is_owned(CANDIDATE)
    _add, remove = diff_labels({CANDIDATE}, labels_for("done"))
    assert CANDIDATE not in remove
    with pytest.raises(ValueError):
        diff_labels(set(), {CANDIDATE})


def test_wanted_must_be_owned():
    with pytest.raises(ValueError):
        diff_labels(set(), {"bug"})


def test_stale_factory_labels_removed():
    _add, remove = diff_labels({"factory:old-thing"}, labels_for("done"))
    assert remove == {"factory:old-thing"}


def test_case_insensitive():
    add, remove = diff_labels({"Factory:Done"}, labels_for("done"))
    assert add == set() and remove == set()


def test_no_change_when_equal():
    wanted = labels_for("pr-open", task_class="test", risk="low")
    assert diff_labels(set(wanted), wanted) == (set(), set())


def test_catalogue_is_owned():
    assert all(is_owned(label) for label in CATALOGUE)


@pytest.mark.parametrize(
    ("current", "new"),
    [
        (None, "triaged"),
        ("triaged", "needs-info"),
        ("triaged", "rejected"),
        ("triaged", "spec-ready"),
        ("needs-info", "triaged"),
        ("spec-ready", "approved"),
        ("spec-ready", "triaged"),
        ("approved", "in-progress"),
        ("in-progress", "pr-open"),
        ("pr-open", "done"),
        ("pr-open", "in-progress"),
        ("in-progress", "failed"),
        ("spec-ready", "closed"),
    ],
)
def test_legal_moves(current, new):
    assert can_move(current, new)


@pytest.mark.parametrize(
    ("current", "new"),
    [
        (None, "approved"),
        ("triaged", "approved"),
        ("spec-ready", "in-progress"),
        ("approved", "done"),
        ("done", "triaged"),
        ("rejected", "spec-ready"),
        ("failed", "in-progress"),
    ],
)
def test_illegal_moves(current, new):
    assert not can_move(current, new)


def test_terminal_states_have_no_exit():
    for state in TERMINAL:
        for new in Status:
            assert not can_move(state, new)
