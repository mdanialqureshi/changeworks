"""Create the Changeworks GitHub Apps from a manifest; keep their secrets safe.

DESIGN §2.1 (the App's permissions), §2.4 "Credentials", README
"Getting started" step 3. Run it after `make deploy-guard` and before
`make deploy`::

    uv run python scripts/app_manifest.py
    uv run python scripts/app_manifest.py --webhook-url https://...
    uv run python scripts/app_manifest.py --rotate --private-key-file F
    uv run python scripts/app_manifest.py --rotate --webhook-only
    uv run python scripts/app_manifest.py --baseline --repo OWNER/REPO

**Create** (no flag). Builds the manifest, starts a one-shot HTTP
listener on ``127.0.0.1`` (a random free port), opens the browser on it;
the page posts the manifest to GitHub, you name and create the App,
and GitHub redirects back to the listener with a one-time ``code``. The
script converts it (``POST /app-manifests/{code}/conversions``, no
auth), writes the App ID and private key to the SecureString
``/changeworks/secret/app-key`` as ``{"app_id", "private_key"}`` (what
``changeworks.lambdas.common.app_credentials`` reads), sets a webhook
secret it generated on the App (``PATCH /app/hook/config`` as the App)
and writes that secret to ``/changeworks/secret/webhook-secret``.

**Set the webhook URL** (``--webhook-url``) once ``make deploy`` has
printed the ingress function URL.

**Rotate** (``--rotate``): a new webhook secret, and a new private key
that you generated in GitHub's UI (``--private-key-file``), both
overwritten in SSM. ``--webhook-only`` rotates the secret alone.

**The bought baseline's App** (``--baseline``, with one ``--repo`` per
repository the baseline runs in): the same flow for a second, separate
App that ``templates/baseline.yml`` mints its token from. Its manifest
grants exactly Contents, Issues and Pull requests write, and has no
webhook and no events. Nothing goes to SSM or AWS: the private key goes
to each repo's Actions secret ``BASELINE_APP_PRIVATE_KEY`` and the
client ID to the Actions variable ``BASELINE_APP_CLIENT_ID``, through
``gh secret set`` (the key on stdin) and ``gh variable set``, as the
``gh`` user you are logged in as.

The manifest grants exactly DESIGN §2.1's permissions: issues,
pull requests, contents and checks read/write; actions write (dispatch
only); metadata read. Nothing else: no workflows, administration or
statuses. It subscribes to exactly ``issues``, ``issue_comment``,
``pull_request``, ``pull_request_review``, ``check_suite`` and
``push``.

Rules decided here (the design is silent):

- **Secrets never leave memory except into SSM** (or, for
  ``--baseline``, Actions secrets). The private key, the webhook secret
  and the conversion's client secret are never printed, logged or
  written to a file; the client secret is discarded (the App uses no
  OAuth). Output is the App ID, slug, page and install URL only (and
  the baseline App's client ID, which is not a secret).
- **The webhook starts inactive.** The ingress URL exists only after
  `make deploy`, which needs the App's secrets first, so the manifest
  carries a placeholder URL with ``active: false`` (unless
  ``--webhook-url`` is given at creation). GitHub's API cannot switch a
  hook on, so ticking "Active" is a UI step (below).
- **Our own webhook secret.** It is 32 random bytes (hex), generated
  here and set with ``PATCH /app/hook/config`` as the App (a JWT from
  the new key), so the value in SSM is the value GitHub signs with.
- **No silent replacement.** Create refuses if
  ``/changeworks/secret/app-key`` already exists: an existing App's key
  is replaced only by ``--rotate``.
- **The redirect is checked.** The listener answers only
  ``GET /`` (the form) and ``GET /callback``; the ``state`` it sent is
  compared in constant time, and the ``code`` must be 1-100 URL-safe
  characters before it goes into a URL. It stops after one valid
  callback or ``--timeout`` seconds.
- **A rotated key is proven first.** ``GET /app`` with a JWT signed by
  the new key must return the App ID stored in SSM before anything is
  overwritten.
- **Rotation order:** GitHub's secret first, then SSM. Ingress caches
  the secret for up to 5 minutes, so deliveries in that window fail
  with 401; redeliver them from the App's "Advanced" tab (or
  `changeworks pause` first).
- **Webhook URLs** must be ``https://``.
- **The baseline App is its own App.** It never reuses the factory's
  App or the official Claude app (whose install grants more), so M1's
  token can do no more than the action needs. Its manifest lists only
  ``contents``, ``issues`` and ``pull_requests`` (GitHub adds
  ``metadata`` read to every App) and leaves out ``hook_attributes``
  and events: the action is started by Actions, not by a webhook.
- **The baseline App is checked before its key is stored.** The
  conversion's ``permissions`` must be those three (plus ``metadata``
  read) and its ``events`` empty; otherwise nothing is stored and you
  delete the App.
- **The baseline key leaves memory only into Actions secrets**, on
  ``gh``'s stdin, never in argv, a file or the output. Before the
  browser opens, every ``--repo`` must be one ``gh`` can list Actions
  secrets for and must not have ``BASELINE_APP_PRIVATE_KEY`` yet (no
  silent replacement: delete it with ``gh secret delete`` first). If a
  ``gh secret set`` fails after creation, the key is gone: generate a
  new one in the App's settings and set it with
  ``gh secret set BASELINE_APP_PRIVATE_KEY --repo R < key.pem``.

What this script cannot do (GitHub has no API for it), in order:

1. **Install** the App: open the install URL it prints, choose "Only
   select repositories" and pick the target repos. Never "All".
2. **Activate the webhook** after ``--webhook-url``: App settings >
   General > Webhook > tick "Active" > Save.
3. **Generate a private key** for ``--rotate``: App settings > General
   > Private keys > "Generate a private key" (a .pem downloads).
4. **Delete the old private key** after a rotation, on the same page,
   so it stops working.
5. **Revoke the client secret** GitHub made at creation (App settings >
   General > Client secrets), if you want it gone; it is never stored.
6. **Delete the App** at teardown (App settings > Advanced > Delete
   GitHub App); `make destroy` deletes the SSM secrets, not the App.
   The baseline App too, and its repo secret and variable
   (``gh secret delete``, ``gh variable delete``).
"""

from __future__ import annotations

import argparse
import hmac
import html
import json
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from changeworks.github.client import (
    API,
    API_VERSION,
    USER_AGENT,
    Response,
    Transport,
    app_jwt,
    urllib_transport,
)
from changeworks.lambdas.common import app_credentials

REGION = "us-east-1"
APP_KEY_PARAM = "/changeworks/secret/app-key"
WEBHOOK_PARAM = "/changeworks/secret/webhook-secret"
PLACEHOLDER_HOOK = "https://example.invalid/changeworks-webhook-not-set"
GITHUB = "https://github.com"

#: DESIGN §2.1: exactly these, nothing else.
PERMISSIONS: dict[str, str] = {
    "issues": "write",
    "pull_requests": "write",
    "contents": "write",
    "checks": "write",
    "actions": "write",
    "metadata": "read",
}
EVENTS: tuple[str, ...] = (
    "issues",
    "issue_comment",
    "pull_request",
    "pull_request_review",
    "check_suite",
    "push",
)

#: templates/baseline.yml's token: exactly these (``metadata`` read is
#: GitHub's own addition to every App).
BASELINE_PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "issues": "write",
    "pull_requests": "write",
}
BASELINE_KEY_SECRET = "BASELINE_APP_PRIVATE_KEY"
BASELINE_CLIENT_VAR = "BASELINE_APP_CLIENT_ID"

_CODE_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
_ORG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")

#: run(argv, stdin) -> (exit code, stdout+stderr), for ``gh``.
GhRunner = Callable[[Sequence[str], str | None], tuple[int, str]]

UI_STEPS = """\
GitHub UI steps this script cannot do:
  1. Install the App: open the install URL, choose "Only select
     repositories" and pick the target repos (never "All").
  2. After --webhook-url: App settings > General > Webhook > tick
     "Active" > Save.
  3. For --rotate: App settings > General > Private keys > "Generate a
     private key"; pass the downloaded .pem as --private-key-file.
  4. After a rotation: delete the old private key on the same page.
  5. Optional: revoke the client secret made at creation (App settings >
     General > Client secrets); it is never stored.
  6. At teardown: App settings > Advanced > Delete GitHub App
     (`make destroy` removes the SSM secrets, not the App).
  7. After --baseline: install that App on only the --repo repositories
     too; at teardown delete it like the factory's App.
"""


class ManifestError(RuntimeError):
    """The flow stopped; the message says why (never a secret)."""


# --- the manifest ------------------------------------------------------------


def build_manifest(
    name: str,
    redirect_url: str,
    *,
    homepage: str = "https://github.com",
    webhook_url: str | None = None,
) -> dict[str, Any]:
    """The App manifest: §2.1's permissions and events, private."""
    if webhook_url is not None:
        _check_https(webhook_url)
    return {
        "name": name,
        "url": homepage,
        "hook_attributes": {
            "url": webhook_url or PLACEHOLDER_HOOK,
            "active": webhook_url is not None,
        },
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(PERMISSIONS),
        "default_events": list(EVENTS),
    }


def build_baseline_manifest(
    name: str, redirect_url: str, *, homepage: str = "https://github.com"
) -> dict[str, Any]:
    """The bought baseline's App: three permissions, no webhook, private."""
    return {
        "name": name,
        "url": homepage,
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(BASELINE_PERMISSIONS),
        "default_events": [],
    }


def new_app_url(state: str, org: str | None = None) -> str:
    """Where the manifest form posts: a personal account, or ``org``."""
    query = urllib.parse.urlencode({"state": state})
    if org is None:
        return f"{GITHUB}/settings/apps/new?{query}"
    if not _ORG_RE.fullmatch(org):
        raise ManifestError(f"not an organisation login: {org!r}")
    return f"{GITHUB}/organizations/{org}/settings/apps/new?{query}"


def form_page(manifest: Mapping[str, Any], action: str) -> str:
    """A page that posts the manifest to GitHub as soon as it loads."""
    value = html.escape(json.dumps(manifest), quote=True)
    target = html.escape(action, quote=True)
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Create the Changeworks App</title></head><body>"
        f"<form id='f' method='post' action='{target}'>"
        f"<input type='hidden' name='manifest' value='{value}'>"
        "<button type='submit'>Create the GitHub App</button></form>"
        "<script>document.getElementById('f').submit()</script>"
        "</body></html>"
    )


# --- the one-shot listener ---------------------------------------------------


@dataclass
class Callback:
    """What the listener expects and what it received."""

    state: str
    page: str
    code: str | None = None
    errors: list[str] = field(default_factory=list)
    done: threading.Event = field(default_factory=threading.Event)

    def answer(self, path: str) -> tuple[int, str]:
        """``(status, html)`` for one ``GET``; records a valid code."""
        url = urllib.parse.urlsplit(path)
        if url.path == "/":
            return 200, self.page
        if url.path != "/callback":
            return 404, "<p>Not found.</p>"
        query = urllib.parse.parse_qs(url.query)
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        if not hmac.compare_digest(state.encode(), self.state.encode()):
            self.errors.append("a callback with the wrong state")
            return 400, "<p>Wrong state: this is not your request.</p>"
        if not _CODE_RE.fullmatch(code):
            self.errors.append("a callback with no usable code")
            return 400, "<p>No usable code.</p>"
        self.code = code
        self.done.set()
        return 200, (
            "<p>The App is created. Return to the terminal; you can close "
            "this tab.</p>"
        )


def _handler(callback: Callback) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status, body = callback.answer(self.path)
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            return  # the query string carries the code: never log it

    return Handler


def listen(
    manifest_for: Callable[[str], dict[str, Any]],
    *,
    org: str | None,
    open_browser: Callable[[str], Any],
    timeout: float,
    state: str | None = None,
    out: Callable[[str], Any] = print,
) -> str:
    """Run the manifest flow; return the one-time conversion code.

    ``manifest_for(redirect_url)`` builds the manifest once the port is
    known.
    """
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    try:
        port = server.server_address[1]
        state = state or secrets.token_urlsafe(24)
        manifest = manifest_for(f"http://127.0.0.1:{port}/callback")
        callback = Callback(
            state=state, page=form_page(manifest, new_app_url(state, org))
        )
        server.RequestHandlerClass = _handler(callback)
        server.timeout = 0.5
        local = f"http://127.0.0.1:{port}/"
        out(f"opening {local} (open it yourself if no browser appears)")
        open_browser(local)
        deadline = time.monotonic() + timeout
        while not callback.done.is_set():
            if time.monotonic() > deadline:
                raise ManifestError(
                    f"no callback from GitHub within {timeout:.0f} s"
                )
            server.handle_request()
    finally:
        server.server_close()
    assert callback.code is not None
    return callback.code


# --- GitHub calls ------------------------------------------------------------


def _headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _expect(response: Response, ok: tuple[int, ...], what: str) -> Any:
    if response.status not in ok:
        message = ""
        try:
            data = response.json()
            if isinstance(data, dict):
                message = str(data.get("message", ""))[:200]
        except ValueError:
            pass
        raise ManifestError(f"{what}: GitHub said {response.status} {message}")
    return response.json()


@dataclass(frozen=True)
class NewApp:
    """The conversion's result. ``repr`` hides both secrets."""

    app_id: str
    slug: str
    html_url: str
    private_key: str = field(repr=False)
    client_id: str = ""
    permissions: Mapping[str, str] = field(default_factory=dict)
    events: tuple[str, ...] = ()

    @property
    def install_url(self) -> str:
        return f"{GITHUB}/apps/{self.slug}/installations/new"


def convert(code: str, send: Transport) -> NewApp:
    """``POST /app-manifests/{code}/conversions`` (no auth)."""
    if not _CODE_RE.fullmatch(code):
        raise ManifestError("not a manifest code")
    data = _expect(
        send(
            "POST",
            f"{API}/app-manifests/{code}/conversions",
            _headers(),
            None,
        ),
        (201,),
        "manifest conversion",
    )
    if not isinstance(data, dict):
        raise ManifestError("manifest conversion: not a JSON object")
    try:
        app = NewApp(
            app_id=str(data["id"]),
            slug=str(data["slug"]),
            html_url=str(data["html_url"]),
            private_key=str(data["pem"]),
            client_id=str(data.get("client_id") or ""),
            permissions={
                str(k): str(v)
                for k, v in (data.get("permissions") or {}).items()
            },
            events=tuple(str(e) for e in data.get("events") or ()),
        )
    except KeyError as exc:
        raise ManifestError(
            f"manifest conversion: no {exc.args[0]!r} in the reply"
        ) from None
    return app


def get_app_id(
    app_id: str, private_key: str, send: Transport, now: int
) -> str:
    """``GET /app`` as the App; the ID GitHub says the key belongs to."""
    token = app_jwt(app_id, private_key.encode("ascii"), now)
    data = _expect(
        send("GET", f"{API}/app", _headers(token), None), (200,), "GET /app"
    )
    return str((data or {}).get("id", ""))


def set_hook_config(
    app_id: str,
    private_key: str,
    send: Transport,
    now: int,
    *,
    url: str | None = None,
    secret: str | None = None,
) -> None:
    """``PATCH /app/hook/config`` as the App (url and/or secret)."""
    body: dict[str, str] = {"content_type": "json", "insecure_ssl": "0"}
    if url is not None:
        _check_https(url)
        body["url"] = url
    if secret is not None:
        body["secret"] = secret
    token = app_jwt(app_id, private_key.encode("ascii"), now)
    _expect(
        send(
            "PATCH",
            f"{API}/app/hook/config",
            {**_headers(token), "Content-Type": "application/json"},
            json.dumps(body).encode(),
        ),
        (200,),
        "PATCH /app/hook/config",
    )


def _check_https(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise ManifestError(f"the webhook URL must be https://, not {url!r}")


# --- SSM ---------------------------------------------------------------------


def app_key_value(app_id: str, private_key: str) -> str:
    """The ``app-key`` SecureString: JSON ``{"app_id", "private_key"}``."""
    value = json.dumps({"app_id": app_id, "private_key": private_key})
    app_credentials(value)  # the Lambdas' own parser must accept it
    return value


def read_app_key(ssm: Any) -> tuple[str, str]:
    """``(app_id, private_key)`` from SSM, or ManifestError."""
    try:
        raw = ssm.get_parameter(Name=APP_KEY_PARAM, WithDecryption=True)
    except ssm.exceptions.ParameterNotFound:
        raise ManifestError(
            f"{APP_KEY_PARAM} does not exist: create the App first"
        ) from None
    app_id, key = app_credentials(str(raw["Parameter"]["Value"]))
    return app_id, key.decode("ascii")


def exists(ssm: Any, name: str) -> bool:
    try:
        ssm.get_parameter(Name=name, WithDecryption=False)
    except ssm.exceptions.ParameterNotFound:
        return False
    return True


def put_secret(ssm: Any, name: str, value: str, *, overwrite: bool) -> None:
    ssm.put_parameter(
        Name=name, Value=value, Type="SecureString", Overwrite=overwrite
    )


def new_webhook_secret() -> str:
    return secrets.token_hex(32)


# --- the three modes ---------------------------------------------------------


@dataclass
class Deps:
    """Everything that reaches outside the process."""

    ssm: Any
    send: Transport
    open_browser: Callable[[str], Any] = webbrowser.open
    ask: Callable[[str], str] = input
    clock: Callable[[], float] = time.time
    out: Callable[[str], Any] = print
    mint_secret: Callable[[], str] = new_webhook_secret
    gh: GhRunner = field(default=lambda argv, stdin: _gh(argv, stdin))


def create(
    deps: Deps,
    *,
    name: str,
    org: str | None = None,
    webhook_url: str | None = None,
    timeout: float = 600.0,
    state: str | None = None,
) -> NewApp:
    """The manifest flow, then both secrets into SSM."""
    if exists(deps.ssm, APP_KEY_PARAM):
        raise ManifestError(
            f"{APP_KEY_PARAM} already exists: use --rotate to replace a "
            "key, or delete the parameter if that App is gone"
        )
    if webhook_url is not None:
        _check_https(webhook_url)
    code = listen(
        lambda redirect: build_manifest(
            name, redirect, webhook_url=webhook_url
        ),
        org=org,
        open_browser=deps.open_browser,
        timeout=timeout,
        state=state,
        out=deps.out,
    )
    app = convert(code, deps.send)
    put_secret(
        deps.ssm,
        APP_KEY_PARAM,
        app_key_value(app.app_id, app.private_key),
        overwrite=False,
    )
    deps.out(f"created App {app.slug} (ID {app.app_id}): {app.html_url}")
    secret = deps.mint_secret()
    try:
        set_hook_config(
            app.app_id,
            app.private_key,
            deps.send,
            int(deps.clock()),
            url=webhook_url,
            secret=secret,
        )
    except ManifestError as exc:
        raise ManifestError(
            f"{exc}; the key is stored: set the webhook secret with "
            "--rotate --webhook-only"
        ) from None
    put_secret(deps.ssm, WEBHOOK_PARAM, secret, overwrite=True)
    deps.out(f"stored {APP_KEY_PARAM} and {WEBHOOK_PARAM} (SecureString)")
    deps.out(f"install it on selected repositories: {app.install_url}")
    if webhook_url is None:
        deps.out(
            "the webhook is inactive until `make deploy` gives the ingress "
            "URL: then run --webhook-url URL and tick Active"
        )
    return app


def set_webhook_url(deps: Deps, url: str) -> None:
    """Point the App's webhook at the ingress function URL."""
    _check_https(url)
    app_id, key = read_app_key(deps.ssm)
    set_hook_config(app_id, key, deps.send, int(deps.clock()), url=url)
    deps.out(f"webhook URL set for App {app_id}")
    deps.out(
        'now tick "Active": App settings > General > Webhook > Active > Save'
    )


def rotate(
    deps: Deps,
    *,
    private_key_file: Path | None,
    webhook_only: bool = False,
) -> None:
    """A new webhook secret and (unless ``webhook_only``) a new key."""
    if not webhook_only and private_key_file is None:
        raise ManifestError(
            "GitHub has no API to make a private key: generate one in the "
            "App's settings (Private keys) and pass --private-key-file, or "
            "rotate the webhook secret alone with --webhook-only"
        )
    app_id, key = read_app_key(deps.ssm)
    new_key = key
    if private_key_file is not None:
        new_key = private_key_file.read_text(encoding="ascii")
        _check_rsa(new_key)
        seen = get_app_id(app_id, new_key, deps.send, int(deps.clock()))
        if seen != app_id:
            raise ManifestError(
                f"that key belongs to App {seen or '?'}, not App {app_id}"
            )
    secret = deps.mint_secret()
    set_hook_config(
        app_id, new_key, deps.send, int(deps.clock()), secret=secret
    )
    put_secret(deps.ssm, WEBHOOK_PARAM, secret, overwrite=True)
    deps.out(f"rotated the webhook secret of App {app_id}")
    if private_key_file is None:
        return
    put_secret(
        deps.ssm,
        APP_KEY_PARAM,
        app_key_value(app_id, new_key),
        overwrite=True,
    )
    deps.out(f"rotated the private key of App {app_id} in {APP_KEY_PARAM}")
    deps.out(
        "delete the old private key: App settings > General > Private keys"
    )
    answer = deps.ask(f"delete the downloaded key {private_key_file}? [y/N] ")
    if answer.strip().lower() in ("y", "yes"):
        private_key_file.unlink()
        deps.out(f"deleted {private_key_file}")


def _check_rsa(pem: str) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    try:
        key = serialization.load_pem_private_key(pem.encode(), None)
    except ValueError, TypeError:
        raise ManifestError("that file is not a PEM private key") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ManifestError("a GitHub App key is an RSA private key")


# --- the bought baseline's App ----------------------------------------------


def _gh(argv: Sequence[str], stdin: str | None) -> tuple[int, str]:
    done = subprocess.run(
        list(argv), input=stdin, capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout + done.stderr


def _check_repos(repos: Sequence[str]) -> list[str]:
    if not repos:
        raise ManifestError("--baseline needs at least one --repo OWNER/REPO")
    for repo in repos:
        if not _REPO_RE.fullmatch(repo) or repo.split("/")[1] in (".", ".."):
            raise ManifestError(f"not an OWNER/REPO: {repo!r}")
    return list(dict.fromkeys(repos))


def repo_secrets(gh: GhRunner, repo: str) -> set[str]:
    """The names of ``repo``'s Actions secrets (``gh secret list``)."""
    code, text = gh(
        [
            "gh",
            "secret",
            "list",
            "--repo",
            repo,
            "--app",
            "actions",
            "--json",
            "name",
        ],
        None,
    )
    if code != 0:
        raise ManifestError(
            f"gh cannot list {repo}'s Actions secrets: {text.strip()[:200]}"
        )
    try:
        rows = json.loads(text or "[]")
        return {str(row["name"]) for row in rows}
    except ValueError, TypeError, KeyError:
        raise ManifestError(f"gh secret list {repo}: not JSON") from None


def check_baseline_app(app: NewApp) -> None:
    """The App GitHub made is the manifest's, or ManifestError."""
    extra = {k: v for k, v in app.permissions.items() if k != "metadata"}
    if (
        extra != BASELINE_PERMISSIONS
        or app.permissions.get("metadata", "read") != "read"
    ):
        raise ManifestError(
            f"App {app.slug} has permissions {dict(app.permissions)}, not "
            f"{BASELINE_PERMISSIONS}: nothing stored; delete it "
            f"({app.html_url} > Advanced)"
        )
    if app.events:
        raise ManifestError(
            f"App {app.slug} subscribes to {list(app.events)}: nothing "
            f"stored; delete it ({app.html_url} > Advanced)"
        )
    if not app.client_id:
        raise ManifestError("manifest conversion: no 'client_id' in the reply")


def create_baseline(
    deps: Deps,
    *,
    name: str,
    repos: Sequence[str],
    org: str | None = None,
    timeout: float = 600.0,
    state: str | None = None,
) -> NewApp:
    """The manifest flow for the baseline App, then repo secrets via gh."""
    repos = _check_repos(repos)
    for repo in repos:
        if BASELINE_KEY_SECRET in repo_secrets(deps.gh, repo):
            raise ManifestError(
                f"{repo} already has {BASELINE_KEY_SECRET}: delete it "
                f"(gh secret delete {BASELINE_KEY_SECRET} --repo {repo}) "
                "if that App is gone"
            )
    code = listen(
        lambda redirect: build_baseline_manifest(name, redirect),
        org=org,
        open_browser=deps.open_browser,
        timeout=timeout,
        state=state,
        out=deps.out,
    )
    app = convert(code, deps.send)
    check_baseline_app(app)
    deps.out(f"created App {app.slug} (ID {app.app_id}): {app.html_url}")
    done: list[str] = []
    for repo in repos:
        steps = (
            (
                ["gh", "secret", "set", BASELINE_KEY_SECRET],
                ["--app", "actions"],
                app.private_key,
            ),
            (
                ["gh", "variable", "set", BASELINE_CLIENT_VAR],
                ["--body", app.client_id],
                None,
            ),
        )
        for head, tail, stdin in steps:
            status, text = deps.gh([*head, "--repo", repo, *tail], stdin)
            if status != 0:
                raise ManifestError(
                    f"{' '.join(head)} for {repo} failed "
                    f"({text.strip()[:200]}); done: {done or 'none'}. The "
                    "key was not kept: generate one in the App's settings "
                    f"and run gh secret set {BASELINE_KEY_SECRET} --repo "
                    f"{repo} < key.pem"
                )
        done.append(repo)
        deps.out(
            f"stored {BASELINE_KEY_SECRET} (secret) and "
            f"{BASELINE_CLIENT_VAR} (variable) in {repo}"
        )
    deps.out(f"install it on only {', '.join(repos)}: {app.install_url}")
    return app


# --- command line ------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app_manifest.py",
        description=(
            "Create the Changeworks GitHub App from a manifest and keep its "
            "key and webhook secret in SSM (SecureString); with --baseline, "
            "the bought baseline's App, its key kept in Actions secrets."
        ),
        epilog=UI_STEPS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--name",
        help="App name (default changeworks, or changeworks-baseline)",
    )
    parser.add_argument("--org", help="create it under this organisation")
    parser.add_argument(
        "--webhook-url",
        help="the ingress function URL (alone: set it on an existing App)",
    )
    parser.add_argument(
        "--rotate",
        action="store_true",
        help="new webhook secret and private key",
    )
    parser.add_argument(
        "--private-key-file",
        type=Path,
        help="with --rotate: the .pem you generated in GitHub's UI",
    )
    parser.add_argument(
        "--webhook-only",
        action="store_true",
        help="with --rotate: the webhook secret alone",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="seconds to wait for GitHub's redirect (default 600)",
    )
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="the bought baseline's App (no webhook, no SSM)",
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="OWNER/REPO",
        help="with --baseline: a repo to get its key (repeat for more)",
    )
    return parser


def main(argv: list[str] | None = None, deps: Deps | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.baseline:
        return _main_baseline(args, deps)
    if args.repo:
        print("app_manifest: --repo goes with --baseline", file=sys.stderr)
        return 1
    args.name = args.name or "changeworks"
    if deps is None:
        import boto3

        deps = Deps(
            ssm=boto3.Session(region_name=REGION).client("ssm"),
            send=urllib_transport(timeout=30.0),
        )
    try:
        if args.rotate:
            rotate(
                deps,
                private_key_file=args.private_key_file,
                webhook_only=args.webhook_only,
            )
        elif args.private_key_file or args.webhook_only:
            raise ManifestError(
                "--private-key-file and --webhook-only go with --rotate"
            )
        elif args.webhook_url and _app_exists(deps):
            set_webhook_url(deps, args.webhook_url)
        else:
            create(
                deps,
                name=args.name,
                org=args.org,
                webhook_url=args.webhook_url,
                timeout=args.timeout,
            )
    except ManifestError as exc:
        print(f"app_manifest: {exc}", file=sys.stderr)
        return 1
    return 0


def _main_baseline(args: argparse.Namespace, deps: Deps | None) -> int:
    if deps is None:
        deps = Deps(ssm=None, send=urllib_transport(timeout=30.0))
    try:
        stray = [
            flag
            for flag, value in (
                ("--webhook-url", args.webhook_url),
                ("--rotate", args.rotate),
                ("--private-key-file", args.private_key_file),
                ("--webhook-only", args.webhook_only),
            )
            if value
        ]
        if stray:
            raise ManifestError(
                f"{', '.join(stray)} do not go with --baseline (it has no "
                "webhook; rotate its key in the App's settings)"
            )
        create_baseline(
            deps,
            name=args.name or "changeworks-baseline",
            repos=args.repo,
            org=args.org,
            timeout=args.timeout,
        )
    except ManifestError as exc:
        print(f"app_manifest: {exc}", file=sys.stderr)
        return 1
    return 0


def _app_exists(deps: Deps) -> bool:
    return exists(deps.ssm, APP_KEY_PARAM)


if __name__ == "__main__":
    raise SystemExit(main())
