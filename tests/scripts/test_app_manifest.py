"""scripts/app_manifest.py: the manifest, the flow, SSM, rotation, baseline."""

from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import boto3
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from moto import mock_aws

from changeworks.github.client import API, Response
from changeworks.lambdas.common import app_credentials

STATE = "s" * 32
APP_ID = "424242"


def pem(key: Any = None) -> str:
    key = key or rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode("ascii")


KEY = pem()
NEW_KEY = pem()


class FakeGitHub:
    """A transport: replies by (method, path), every request recorded."""

    def __init__(self, app_id: str = APP_ID) -> None:
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []
        self.app_id = app_id
        self.hook_status = 200
        self.extra: dict[str, Any] = {}

    def __call__(
        self, method: str, url: str, headers: Any, body: bytes | None
    ) -> Response:
        data = json.loads(body) if body else None
        self.calls.append((method, url, dict(headers), data))
        path = url.removeprefix(API)
        if method == "POST" and path.startswith("/app-manifests/"):
            reply = {
                "id": int(APP_ID),
                "slug": "changeworks-acme",
                "html_url": "https://github.com/apps/changeworks-acme",
                "pem": KEY,
                "client_secret": "cs-never-shown",
                "webhook_secret": None,
                **self.extra,
            }
            return Response(201, {}, json.dumps(reply).encode())
        if method == "PATCH" and path == "/app/hook/config":
            return Response(self.hook_status, {}, b'{"message": "x"}')
        if method == "GET" and path == "/app":
            return Response(200, {}, json.dumps({"id": self.app_id}).encode())
        return Response(404, {}, b'{"message": "Not Found"}')

    def find(self, method: str, path: str) -> list[Any]:
        return [c for c in self.calls if c[:2] == (method, API + path)]


@pytest.fixture
def ssm(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        yield boto3.client("ssm", region_name="us-east-1")


def browser_that_approves(state: str = STATE, code: str = "c0de-1"):
    """A browser: loads the form page, then follows GitHub's redirect."""
    seen: dict[str, Any] = {}

    def open_browser(local: str) -> None:
        def visit() -> None:
            with urllib.request.urlopen(local, timeout=5) as page:
                seen["page"] = page.read().decode()
            query = urllib.parse.urlencode({"code": code, "state": state})
            with urllib.request.urlopen(
                f"{local}callback?{query}", timeout=5
            ) as done:
                seen["done"] = done.read().decode()

        seen["thread"] = threading.Thread(target=visit, daemon=True)
        seen["thread"].start()

    return open_browser, seen


def deps(m: ModuleType, ssm: Any, gh: FakeGitHub, **kw: Any) -> Any:
    out: list[str] = []
    made = m.Deps(
        ssm=ssm,
        send=gh,
        open_browser=kw.pop("open_browser", lambda url: None),
        ask=kw.pop("ask", lambda prompt: "n"),
        clock=lambda: 1_790_000_000.0,
        out=out.append,
        mint_secret=kw.pop("mint", lambda: "w" * 64),
    )
    made.lines = out
    return made


def secret(ssm: Any, name: str) -> str:
    reply = ssm.get_parameter(Name=name, WithDecryption=True)
    assert reply["Parameter"]["Type"] == "SecureString"
    return reply["Parameter"]["Value"]


# --- the manifest ------------------------------------------------------------


def test_the_manifest_grants_exactly_design_2_1(app_manifest):
    m = app_manifest.build_manifest("cw", "http://127.0.0.1:9/callback")
    assert m["default_permissions"] == {
        "issues": "write",
        "pull_requests": "write",
        "contents": "write",
        "checks": "write",
        "actions": "write",
        "metadata": "read",
    }
    for absent in ("workflows", "administration", "statuses"):
        assert absent not in m["default_permissions"]
    assert m["default_events"] == [
        "issues",
        "issue_comment",
        "pull_request",
        "pull_request_review",
        "check_suite",
        "push",
    ]
    assert m["public"] is False
    assert m["redirect_url"] == "http://127.0.0.1:9/callback"


def test_the_webhook_starts_inactive_until_a_url_is_known(app_manifest):
    m = app_manifest.build_manifest("cw", "http://127.0.0.1:9/callback")
    assert m["hook_attributes"] == {
        "url": app_manifest.PLACEHOLDER_HOOK,
        "active": False,
    }
    url = "https://abc.lambda-url.us-east-1.on.aws/"
    live = app_manifest.build_manifest("cw", "x", webhook_url=url)
    assert live["hook_attributes"] == {"url": url, "active": True}
    with pytest.raises(app_manifest.ManifestError, match="https"):
        app_manifest.build_manifest("cw", "x", webhook_url="http://a.b/")


def test_the_form_posts_the_escaped_manifest_with_the_state(app_manifest):
    manifest = {"name": "x'><script>", "n": 1}
    action = app_manifest.new_app_url(STATE)
    page = app_manifest.form_page(manifest, action)
    assert f"action='https://github.com/settings/apps/new?state={STATE}'" in (
        page
    )
    assert "<script>document" in page
    assert "x'><script>" not in page
    assert "&#x27;&gt;&lt;script&gt;" in page


def test_an_org_gets_its_own_form_url_and_a_bad_one_is_refused(
    app_manifest,
):
    assert app_manifest.new_app_url("st", "acme-co") == (
        "https://github.com/organizations/acme-co/settings/apps/new?state=st"
    )
    with pytest.raises(app_manifest.ManifestError):
        app_manifest.new_app_url("st", "../evil")


# --- the listener ------------------------------------------------------------


def test_the_callback_checks_state_and_code(app_manifest):
    cb = app_manifest.Callback(state=STATE, page="<form>")
    assert cb.answer("/") == (200, "<form>")
    assert cb.answer("/favicon.ico")[0] == 404
    assert cb.answer(f"/callback?code=abc&state={'x' * 32}")[0] == 400
    assert cb.answer(f"/callback?code=a%2Fb&state={STATE}")[0] == 400
    assert cb.answer(f"/callback?state={STATE}")[0] == 400
    assert cb.code is None and not cb.done.is_set()
    assert cb.answer(f"/callback?code=abc_1-2&state={STATE}")[0] == 200
    assert cb.code == "abc_1-2" and cb.done.is_set()


def test_the_listener_serves_the_form_and_returns_the_code(app_manifest):
    browser, seen = browser_that_approves()
    redirects: list[str] = []

    def manifest_for(redirect: str) -> dict:
        redirects.append(redirect)
        return app_manifest.build_manifest("cw", redirect)

    code = app_manifest.listen(
        manifest_for,
        org=None,
        open_browser=browser,
        timeout=10,
        state=STATE,
        out=lambda line: None,
    )
    assert code == "c0de-1"
    seen["thread"].join(5)
    assert redirects[0].startswith("http://127.0.0.1:")
    assert redirects[0].endswith("/callback")
    assert "settings/apps/new?state=" + STATE in seen["page"]
    assert "terminal" in seen["done"]


def test_the_listener_gives_up_after_its_timeout(app_manifest):
    with pytest.raises(app_manifest.ManifestError, match="no callback"):
        app_manifest.listen(
            lambda r: {},
            org=None,
            open_browser=lambda url: None,
            timeout=0.2,
            out=lambda line: None,
        )


# --- conversion --------------------------------------------------------------


def test_conversion_posts_the_code_without_auth(app_manifest):
    gh = FakeGitHub()
    app = app_manifest.convert("c0de-1", gh)
    [(method, url, headers, body)] = gh.calls
    assert (method, url) == ("POST", f"{API}/app-manifests/c0de-1/conversions")
    assert "Authorization" not in headers and body is None
    assert app.app_id == APP_ID and app.slug == "changeworks-acme"
    assert app.install_url == (
        "https://github.com/apps/changeworks-acme/installations/new"
    )
    assert "PRIVATE KEY" not in repr(app)
    with pytest.raises(app_manifest.ManifestError):
        app_manifest.convert("../x", gh)


def test_a_refused_conversion_names_the_status_only(app_manifest):
    def send(*_: Any) -> Response:
        return Response(422, {}, b'{"message": "code expired"}')

    with pytest.raises(app_manifest.ManifestError, match="422 code expired"):
        app_manifest.convert("abc", send)


def test_the_app_key_value_is_what_the_lambdas_read(app_manifest):
    value = app_manifest.app_key_value(APP_ID, KEY)
    app_id, key = app_credentials(value)
    assert app_id == APP_ID and key.decode() == KEY


# --- create ------------------------------------------------------------------


def test_create_stores_both_secrets_and_prints_neither(
    app_manifest, ssm, capsys
):
    gh = FakeGitHub()
    browser, _ = browser_that_approves()
    d = deps(app_manifest, ssm, gh, open_browser=browser)
    app = app_manifest.create(d, name="cw", timeout=10, state=STATE)
    assert app.app_id == APP_ID
    app_id, key = app_credentials(secret(ssm, app_manifest.APP_KEY_PARAM))
    assert (app_id, key.decode()) == (APP_ID, KEY)
    assert secret(ssm, app_manifest.WEBHOOK_PARAM) == "w" * 64
    [(_, _, headers, body)] = gh.find("PATCH", "/app/hook/config")
    assert body == {
        "content_type": "json",
        "insecure_ssl": "0",
        "secret": "w" * 64,
    }
    assert headers["Authorization"].startswith("Bearer ey")
    text = "\n".join(d.lines) + capsys.readouterr().out
    for hidden in ("PRIVATE KEY", "w" * 64, "cs-never-shown"):
        assert hidden not in text
    assert "installations/new" in text and "inactive" in text


def test_create_with_a_webhook_url_sets_it_too(app_manifest, ssm):
    gh = FakeGitHub()
    browser, _ = browser_that_approves()
    url = "https://abc.lambda-url.us-east-1.on.aws/"
    d = deps(app_manifest, ssm, gh, open_browser=browser)
    app_manifest.create(d, name="cw", webhook_url=url, timeout=10, state=STATE)
    [(_, _, _, body)] = gh.find("PATCH", "/app/hook/config")
    assert body["url"] == url


def test_create_never_replaces_an_existing_app_key(app_manifest, ssm):
    ssm.put_parameter(
        Name=app_manifest.APP_KEY_PARAM, Value="old", Type="SecureString"
    )
    opened: list[str] = []
    d = deps(app_manifest, ssm, FakeGitHub(), open_browser=opened.append)
    with pytest.raises(app_manifest.ManifestError, match="--rotate"):
        app_manifest.create(d, name="cw", timeout=1)
    assert opened == []
    assert secret(ssm, app_manifest.APP_KEY_PARAM) == "old"


def test_a_failed_hook_secret_says_how_to_finish(app_manifest, ssm):
    gh = FakeGitHub()
    gh.hook_status = 500
    browser, _ = browser_that_approves()
    d = deps(app_manifest, ssm, gh, open_browser=browser)
    with pytest.raises(app_manifest.ManifestError, match="--webhook-only"):
        app_manifest.create(d, name="cw", timeout=10, state=STATE)
    with pytest.raises(ssm.exceptions.ParameterNotFound):
        ssm.get_parameter(Name=app_manifest.WEBHOOK_PARAM)


# --- webhook URL and rotation ------------------------------------------------


def stored(app_manifest: ModuleType, ssm: Any, key: str = KEY) -> None:
    ssm.put_parameter(
        Name=app_manifest.APP_KEY_PARAM,
        Value=app_manifest.app_key_value(APP_ID, key),
        Type="SecureString",
    )
    ssm.put_parameter(
        Name=app_manifest.WEBHOOK_PARAM, Value="old", Type="SecureString"
    )


def test_set_webhook_url_patches_the_hook_as_the_app(app_manifest, ssm):
    stored(app_manifest, ssm)
    gh = FakeGitHub()
    d = deps(app_manifest, ssm, gh)
    url = "https://abc.lambda-url.us-east-1.on.aws/"
    app_manifest.set_webhook_url(d, url)
    [(_, _, _, body)] = gh.find("PATCH", "/app/hook/config")
    assert body["url"] == url and "secret" not in body
    assert any("Active" in line for line in d.lines)
    with pytest.raises(app_manifest.ManifestError):
        app_manifest.set_webhook_url(d, "http://insecure.example/")


def test_rotate_needs_a_key_file_or_webhook_only(app_manifest, ssm):
    stored(app_manifest, ssm)
    d = deps(app_manifest, ssm, FakeGitHub())
    with pytest.raises(app_manifest.ManifestError, match="no API"):
        app_manifest.rotate(d, private_key_file=None)


def test_rotate_webhook_only_keeps_the_key(app_manifest, ssm):
    stored(app_manifest, ssm)
    gh = FakeGitHub()
    d = deps(app_manifest, ssm, gh, mint=lambda: "n" * 64)
    app_manifest.rotate(d, private_key_file=None, webhook_only=True)
    assert secret(ssm, app_manifest.WEBHOOK_PARAM) == "n" * 64
    assert app_credentials(secret(ssm, app_manifest.APP_KEY_PARAM))[1] == (
        KEY.encode()
    )
    assert gh.find("GET", "/app") == []


def test_rotate_proves_the_new_key_then_overwrites_both(
    app_manifest, ssm, tmp_path: Path
):
    stored(app_manifest, ssm)
    path = tmp_path / "new.pem"
    path.write_text(NEW_KEY)
    gh = FakeGitHub()
    d = deps(app_manifest, ssm, gh, mint=lambda: "n" * 64, ask=lambda p: "y")
    app_manifest.rotate(d, private_key_file=path)
    assert [c[0] for c in gh.calls] == ["GET", "PATCH"]
    assert app_credentials(secret(ssm, app_manifest.APP_KEY_PARAM))[1] == (
        NEW_KEY.encode()
    )
    assert secret(ssm, app_manifest.WEBHOOK_PARAM) == "n" * 64
    assert not path.exists()
    assert "PRIVATE KEY" not in "\n".join(d.lines)


def test_a_key_for_another_app_changes_nothing(
    app_manifest, ssm, tmp_path: Path
):
    stored(app_manifest, ssm)
    path = tmp_path / "other.pem"
    path.write_text(NEW_KEY)
    d = deps(app_manifest, ssm, FakeGitHub(app_id="999"), ask=lambda p: "y")
    with pytest.raises(app_manifest.ManifestError, match="App 999"):
        app_manifest.rotate(d, private_key_file=path)
    assert secret(ssm, app_manifest.WEBHOOK_PARAM) == "old"
    assert path.exists()


def test_a_key_file_that_is_not_rsa_is_refused(
    app_manifest, ssm, tmp_path: Path
):
    stored(app_manifest, ssm)
    path = tmp_path / "ec.pem"
    ec_key = ec.generate_private_key(ec.SECP256R1())
    path.write_text(
        ec_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
    )
    d = deps(app_manifest, ssm, FakeGitHub())
    with pytest.raises(app_manifest.ManifestError, match="RSA"):
        app_manifest.rotate(d, private_key_file=path)
    path.write_text("not a key")
    with pytest.raises(app_manifest.ManifestError, match="PEM"):
        app_manifest.rotate(d, private_key_file=path)


def test_rotate_keeps_the_file_unless_told(app_manifest, ssm, tmp_path):
    stored(app_manifest, ssm)
    path = tmp_path / "new.pem"
    path.write_text(NEW_KEY)
    d = deps(app_manifest, ssm, FakeGitHub(), ask=lambda p: "")
    app_manifest.rotate(d, private_key_file=path)
    assert path.exists()


# --- command line ------------------------------------------------------------


def test_main_routes_flags_and_refuses_strays(app_manifest, ssm, capsys):
    stored(app_manifest, ssm)
    gh = FakeGitHub()
    d = deps(app_manifest, ssm, gh)
    assert app_manifest.main(["--private-key-file", "x.pem"], d) == 1
    assert "--rotate" in capsys.readouterr().err
    url = "https://abc.lambda-url.us-east-1.on.aws/"
    assert app_manifest.main(["--webhook-url", url], d) == 0
    assert gh.find("PATCH", "/app/hook/config")
    assert app_manifest.main(["--rotate", "--webhook-only"], d) == 0
    assert app_manifest.main(["--rotate"], d) == 1


def test_help_lists_the_ui_steps(app_manifest, capsys):
    with pytest.raises(SystemExit):
        app_manifest.main(["--help"])
    text = capsys.readouterr().out
    for step in ("Only select", "Active", "Generate a", "Delete GitHub App"):
        assert step in text


# --- the bought baseline's App -----------------------------------------------

BASELINE_REPLY = {
    "client_id": "Iv23liBaseline",
    "permissions": {
        "contents": "write",
        "issues": "write",
        "pull_requests": "write",
        "metadata": "read",
    },
    "events": [],
}


class FakeGh:
    """``gh``: Actions secrets per repo; every call and its stdin kept."""

    def __init__(self, **secrets_of: list[str]) -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        self.secrets = {
            repo.replace("__", "/"): names
            for repo, names in secrets_of.items()
        }
        self.fail: str | None = None

    def __call__(self, argv: Any, stdin: str | None) -> tuple[int, str]:
        argv = list(argv)
        self.calls.append((argv, stdin))
        repo = argv[argv.index("--repo") + 1]
        if self.fail and self.fail in " ".join(argv):
            return 1, "HTTP 403: Resource not accessible"
        if argv[1:3] == ["secret", "list"]:
            if repo not in self.secrets:
                return 1, "HTTP 404: Not Found"
            return 0, json.dumps([{"name": n} for n in self.secrets[repo]])
        return 0, ""


def baseline_deps(m: ModuleType, gh: FakeGitHub, run: FakeGh, **kw: Any):
    d = deps(m, None, gh, **kw)
    d.gh = run
    return d


def test_the_baseline_manifest_has_three_permissions_and_no_webhook(
    app_manifest,
):
    m = app_manifest.build_baseline_manifest("cwb", "http://127.0.0.1:9/cb")
    assert m["default_permissions"] == {
        "contents": "write",
        "issues": "write",
        "pull_requests": "write",
    }
    assert "hook_attributes" not in m and m["default_events"] == []
    assert m["public"] is False and m["redirect_url"].endswith("/cb")


def test_create_baseline_stores_key_and_client_id_in_each_repo_only(
    app_manifest, capsys
):
    gh = FakeGitHub()
    gh.extra = BASELINE_REPLY
    run = FakeGh(acme__demo=["CLAUDE_CODE_OAUTH_TOKEN"], acme__bench=[])
    browser, seen = browser_that_approves()
    d = baseline_deps(app_manifest, gh, run, open_browser=browser)
    app = app_manifest.create_baseline(
        d,
        name="cwb",
        repos=["acme/demo", "acme/bench", "acme/demo"],
        timeout=10,
        state=STATE,
    )
    seen["thread"].join(5)
    assert app.client_id == "Iv23liBaseline"
    assert "hook_attributes" not in seen["page"]
    sets = [(argv, stdin) for argv, stdin in run.calls if argv[2] == "set"]
    assert sets == [
        (
            [
                "gh",
                "secret",
                "set",
                "BASELINE_APP_PRIVATE_KEY",
                "--repo",
                "acme/demo",
                "--app",
                "actions",
            ],
            KEY,
        ),
        (
            [
                "gh",
                "variable",
                "set",
                "BASELINE_APP_CLIENT_ID",
                "--repo",
                "acme/demo",
                "--body",
                "Iv23liBaseline",
            ],
            None,
        ),
        (
            [
                "gh",
                "secret",
                "set",
                "BASELINE_APP_PRIVATE_KEY",
                "--repo",
                "acme/bench",
                "--app",
                "actions",
            ],
            KEY,
        ),
        (
            [
                "gh",
                "variable",
                "set",
                "BASELINE_APP_CLIENT_ID",
                "--repo",
                "acme/bench",
                "--body",
                "Iv23liBaseline",
            ],
            None,
        ),
    ]
    assert all("PRIVATE KEY" not in " ".join(argv) for argv, _ in run.calls)
    assert gh.find("PATCH", "/app/hook/config") == []
    text = "\n".join(d.lines) + capsys.readouterr().out
    for hidden in ("PRIVATE KEY", "cs-never-shown"):
        assert hidden not in text
    assert "installations/new" in text and "acme/bench" in text


def test_create_baseline_never_replaces_a_key_or_guesses_a_repo(
    app_manifest,
):
    opened: list[str] = []
    run = FakeGh(acme__demo=["BASELINE_APP_PRIVATE_KEY"])
    d = baseline_deps(
        app_manifest, FakeGitHub(), run, open_browser=opened.append
    )
    with pytest.raises(app_manifest.ManifestError, match="gh secret delete"):
        app_manifest.create_baseline(d, name="cwb", repos=["acme/demo"])
    with pytest.raises(app_manifest.ManifestError, match="cannot list"):
        app_manifest.create_baseline(d, name="cwb", repos=["acme/other"])
    for bad in ([], ["demo"], ["acme/.."], ["a/b c"], ["../x/y"]):
        with pytest.raises(app_manifest.ManifestError):
            app_manifest.create_baseline(d, name="cwb", repos=bad)
    assert opened == []
    assert all(argv[2] == "list" for argv, _ in run.calls)


@pytest.mark.parametrize(
    "change",
    [
        {"permissions": {"contents": "write", "issues": "write"}},
        {
            "permissions": {
                **BASELINE_REPLY["permissions"],
                "workflows": "write",
            }
        },
        {"events": ["issues"]},
        {"client_id": ""},
    ],
)
def test_a_baseline_app_unlike_its_manifest_is_not_stored(
    app_manifest, change
):
    gh = FakeGitHub()
    gh.extra = {**BASELINE_REPLY, **change}
    run = FakeGh(acme__demo=[])
    browser, _ = browser_that_approves()
    d = baseline_deps(app_manifest, gh, run, open_browser=browser)
    with pytest.raises(app_manifest.ManifestError):
        app_manifest.create_baseline(
            d, name="cwb", repos=["acme/demo"], timeout=10, state=STATE
        )
    assert all(argv[2] == "list" for argv, _ in run.calls)


def test_a_failed_baseline_secret_says_how_to_finish(app_manifest):
    gh = FakeGitHub()
    gh.extra = BASELINE_REPLY
    run = FakeGh(acme__demo=[])
    run.fail = "secret set"
    browser, _ = browser_that_approves()
    d = baseline_deps(app_manifest, gh, run, open_browser=browser)
    with pytest.raises(app_manifest.ManifestError) as err:
        app_manifest.create_baseline(
            d, name="cwb", repos=["acme/demo"], timeout=10, state=STATE
        )
    assert "< key.pem" in str(err.value)
    assert "PRIVATE KEY" not in str(err.value)


def test_main_baseline_routes_and_refuses_strays(app_manifest, capsys):
    d = baseline_deps(app_manifest, FakeGitHub(), FakeGh())
    assert app_manifest.main(["--repo", "acme/demo"], d) == 1
    assert "--baseline" in capsys.readouterr().err
    assert app_manifest.main(["--baseline"], d) == 1
    assert "--repo" in capsys.readouterr().err
    for stray in (["--rotate"], ["--webhook-url", "https://a.b/"]):
        assert app_manifest.main(["--baseline", *stray], d) == 1
        assert "do not go with --baseline" in capsys.readouterr().err
    assert app_manifest.main(["--baseline", "--repo", "acme/demo"], d) == 1
    assert "cannot list" in capsys.readouterr().err
