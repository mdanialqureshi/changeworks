"""scripts/subject.py: the exact OIDC sub for cdk.json."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest

KEYS = ["repo", "context", "job_workflow_ref"]


def runner(
    templates: dict[str, Any], repos: dict[str, Any] | None = None
) -> Any:
    calls: list[list[str]] = []

    def run(argv: Sequence[str]) -> tuple[int, str]:
        calls.append(list(argv))
        assert argv[:2] == ["gh", "api"]
        path = argv[2]
        name = path.removeprefix("repos/").split("/actions/")[0]
        if path.endswith("/actions/oidc/customization/sub"):
            if name not in templates:
                return 1, "gh: Not Found (HTTP 404)\n"
            return 0, json.dumps(templates[name])
        owner = name.split("/")[0]
        reply = (repos or {}).get(name) or {
            "id": 501,
            "full_name": name,
            "default_branch": "main",
            "owner": {"login": owner, "id": 77},
        }
        return 0, json.dumps(reply)

    run.calls = calls  # type: ignore[attr-defined]
    return run


def custom(keys: list[str] = KEYS) -> dict[str, Any]:
    return {"use_default": False, "include_claim_keys": keys}


def test_the_three_key_template_renders_the_exact_sub(subject):
    run = runner({"acme/quillstack": custom()})
    [(facts, sub)] = subject.subjects(run, ["acme/quillstack"])
    assert sub == (
        "repo:acme/quillstack:ref:refs/heads/main:job_workflow_ref:"
        "acme/quillstack/.github/workflows/changeworks.yml@refs/heads/main"
    )
    assert (facts.repo_id, facts.owner_id) == (501, 77)


def test_claims_follow_the_template_order_and_ids_render(subject):
    keys = ["repository_owner_id", "repository_id", *KEYS]
    run = runner(
        {"acme/q": custom(keys)},
        {
            "acme/q": {
                "id": 9,
                "full_name": "acme/q",
                "default_branch": "trunk",
                "owner": {"id": 3},
            }
        },
    )
    [(_, sub)] = subject.subjects(run, ["acme/q"])
    assert sub.startswith(
        "repository_owner_id:3:repository_id:9:repo:acme/q:"
        "ref:refs/heads/trunk:"
    )
    assert sub.endswith("changeworks.yml@refs/heads/trunk")


def test_a_default_template_is_refused_with_the_fix(subject):
    run = runner({"acme/q": {"use_default": True}})
    with pytest.raises(subject.SubjectError, match="use_default=false"):
        subject.subjects(run, ["acme/q"])


def test_a_template_without_the_three_keys_is_refused(subject):
    run = runner({"acme/q": custom(["repo", "context"])})
    with pytest.raises(subject.SubjectError, match="job_workflow_ref"):
        subject.subjects(run, ["acme/q"])


def test_a_claim_unknown_before_a_run_is_refused(subject):
    run = runner({"acme/q": custom([*KEYS, "run_id"])})
    with pytest.raises(subject.SubjectError, match="run_id"):
        subject.subjects(run, ["acme/q"])


def test_wildcards_and_bad_names_never_reach_gh(subject):
    run = runner({})
    for name in ("acme/*", "acme/q?", "acme", "a/b/c", "-x/y"):
        with pytest.raises(subject.SubjectError):
            subject.subjects(run, [name])
    assert run.calls == []


def test_a_wildcard_in_a_rendered_value_is_refused(subject):
    run = runner(
        {"acme/q": custom()},
        {
            "acme/q": {
                "id": 1,
                "full_name": "acme/q",
                "default_branch": "release/*",
                "owner": {"id": 2},
            }
        },
    )
    with pytest.raises(subject.SubjectError, match="wildcard"):
        subject.subjects(run, ["acme/q"])


def test_gh_failures_are_reported(subject):
    with pytest.raises(subject.SubjectError, match="404"):
        subject.subjects(runner({}), ["acme/q"])


def test_main_prints_a_json_list_on_stdout(subject, capsys):
    run = runner({"acme/a": custom(), "acme/b": custom()})
    assert subject.main(["acme/a", "acme/b", "ACME/a"], run) == 0
    out = capsys.readouterr()
    subs = json.loads(out.out)
    assert len(subs) == 2 and subs[0].startswith("repo:acme/a:")
    assert "repo ID 501, owner ID 77" in out.err


def test_main_exits_non_zero_on_a_refusal(subject, capsys):
    assert subject.main(["acme/q"], runner({})) == 1
    assert "subject:" in capsys.readouterr().err


def test_an_immutable_subject_renders_the_repo_claim_with_ids(subject):
    # The demo repo's real template; the sub below is the one a live token
    # carried (CloudTrail, 27 Nov 2026).
    template = custom() | {
        "use_immutable_subject": True,
        "sub_claim_prefix": "repo:mdanialqureshi@43326215/changeworks-demo@1473958224",
    }
    run = runner(
        {"mdanialqureshi/changeworks-demo": template},
        {
            "mdanialqureshi/changeworks-demo": {
                "id": 1473958224,
                "full_name": "mdanialqureshi/changeworks-demo",
                "default_branch": "main",
                "owner": {"id": 43326215},
            }
        },
    )
    [(_, sub)] = subject.subjects(run, ["mdanialqureshi/changeworks-demo"])
    assert sub == (
        "repo:mdanialqureshi@43326215/changeworks-demo@1473958224:"
        "ref:refs/heads/main:job_workflow_ref:mdanialqureshi/changeworks-demo"
        "/.github/workflows/changeworks.yml@refs/heads/main"
    )


def test_an_immutable_subject_without_a_prefix_renders_from_ids(subject):
    run = runner({"acme/q": custom() | {"use_immutable_subject": True}})
    [(_, sub)] = subject.subjects(run, ["acme/q"])
    assert sub.startswith("repo:acme@77/q@501:ref:refs/heads/main:")


def test_a_prefix_that_disagrees_with_the_ids_is_refused(subject):
    template = custom() | {
        "use_immutable_subject": True,
        "sub_claim_prefix": "repo:acme@1/q@2",
    }
    run = runner({"acme/q": template})
    with pytest.raises(subject.SubjectError, match="sub_claim_prefix"):
        subject.subjects(run, ["acme/q"])


# --- --deploy: what make diff / make deploy pass as -c oidc_subjects ---------


def test_deploy_mode_reads_repos_from_the_environment(subject, capsys):
    run = runner({"acme/q": custom(), "acme/r": custom()})
    env = {"CHANGEWORKS_REPOS": " acme/q, acme/r "}
    code = subject.main(["--deploy"], run, env, role=lambda: True)
    out = capsys.readouterr().out
    assert code == 0
    assert out.count("\n") == 1  # one line, for -c oidc_subjects=
    assert [s.split(":")[1] for s in json.loads(out)] == ["acme/q", "acme/r"]


def test_deploy_mode_refuses_to_drop_a_deployed_callback_role(subject, capsys):
    code = subject.main(["--deploy"], runner({}), {}, role=lambda: True)
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert "CHANGEWORKS_REPOS" in captured.err


def test_deploy_mode_allows_a_first_deploy_with_no_repos(subject, capsys):
    code = subject.main(["--deploy"], runner({}), {}, role=lambda: False)
    assert code == 0
    assert json.loads(capsys.readouterr().out) == []


def test_deploy_mode_refuses_when_the_stack_cannot_be_read(subject, capsys):
    def broken() -> bool:
        raise RuntimeError("ExpiredToken")

    assert subject.main(["--deploy"], runner({}), {}, role=broken) == 1
    assert "ExpiredToken" in capsys.readouterr().err


def test_a_refusal_in_deploy_mode_prints_nothing_on_stdout(subject, capsys):
    run = runner({"acme/q": {"use_default": True}})
    code = subject.main(["--deploy", "acme/q"], run, {}, role=lambda: True)
    assert code == 1
    assert capsys.readouterr().out == ""


def test_plain_mode_still_needs_a_repo(subject):
    with pytest.raises(SystemExit):
        subject.main([], runner({}), {})
