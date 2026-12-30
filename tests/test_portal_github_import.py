"""Production imports through the GitHub App (M2d-2 plan sections 4.3-4.5, 5.1).

A production portal whose two GitHub apps (sign-in and the GitHub App) both
talk to one :class:`~github_fake.FakeGitHub`: its API through
``httpx.MockTransport``, its git over dumb HTTP on a real socket
(``github_git_server``), so the import really clones with a repo-scoped
installation token. Ben signs in with GitHub and owns ``acme``; Ada is the
password instance admin.

Covered: the authorize / install / callback flow (state, PKCE on authorize
and none on install, one cookie, the account and org re-checks, the
server-built return URL, ``start_from_portal``, ``setup_action=request``,
``iss``), the listings, the import (happy path, every ``no_access`` case,
duplicates per org, the same repo in two orgs, slug retries, concurrency,
the tracked-state refusal, the production Initialize, the forge layer),
the user tokens' lifetime, the production config allowlist, removal, and
the ``503`` / ``404`` of an unconfigured app and of local mode.
"""

# ruff: noqa: F811 -- pytest fixtures imported from test_portal_app

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import select

from github_fake import FakeGitHub
from test_portal_runner import wait_for
from test_portal_app import (  # noqa: F401 -- fixtures
    GITHUB_APP_CLIENT_ID,
    GITHUB_APP_CLIENT_SECRET,
    GITHUB_APP_SLUG,
    GITHUB_WEBHOOK_SECRET,
    PROD_BASE,
    PROD_DOMAIN,
    GitServer,
    admin_request,
    at,
    claim_instance,
    env,
    github_app_key,
    github_git_server,
    github_sign_in,
    history_db,
    log_in,
    portal_client,
    prod_portal,
    production_env,
    seed_history,
    wait_scan,
)
from test_portal_identity_routes import (  # noqa: F401 -- `audit_log` is a fixture
    audit_log,
    create_org,
    events,
)
from whygraph.portal import db as portal_db
from whygraph.portal import runner as runner_mod
from whygraph.portal import sessions
from whygraph.portal import webhook as webhook_mod
from whygraph.portal.clones import clone_dir_is_safe, sweep_clone_dirs
from whygraph.portal.github_app import GitHubApp, UserTokens
from whygraph.portal.github_auth import GitHubOAuth
from whygraph.portal.history import history_owner
from whygraph.portal.models import Membership, Organization, Project, User
from whygraph.portal.orgs import add_member
from whygraph.portal.repo_cache import RepoListCache
from whygraph.portal.runner import RunnerUnavailable

API = 2**31  # repository ids above 2^31, as on github.com (spike #9)
API_REPO, PULLLESS_REPO, HIDDEN_REPO, OTHER_PUBLIC, OWN_REPO, POISONED = (
    API + 1,
    API + 2,
    API + 3,
    API + 4,
    API + 5,
    API + 6,
)
INSTALLATION, OTHER_INSTALLATION = 7, 8
TOKEN_SHAPE = re.compile(r"gh[opsur]_[A-Za-z0-9]{8,}")


def _pem(key: rsa.RSAPrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _set_app_env(
    tmp: Path, key: rsa.RSAPrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The five ``WHYGRAPH_GITHUB_APP_*`` variables, files in ``tmp``."""
    secret = tmp / "app-secret"
    secret.write_text(GITHUB_APP_CLIENT_SECRET + "\n")
    pem = tmp / "app-key.pem"
    pem.write_text(_pem(key))
    hook = tmp / "webhook-secret"
    hook.write_text(GITHUB_WEBHOOK_SECRET + "\n")
    monkeypatch.setenv("WHYGRAPH_GITHUB_APP_SLUG", GITHUB_APP_SLUG)
    monkeypatch.setenv("WHYGRAPH_GITHUB_APP_CLIENT_ID", GITHUB_APP_CLIENT_ID)
    monkeypatch.setenv("WHYGRAPH_GITHUB_APP_CLIENT_SECRET_FILE", str(secret))
    monkeypatch.setenv("WHYGRAPH_GITHUB_APP_PRIVATE_KEY_FILE", str(pem))
    monkeypatch.setenv("WHYGRAPH_GITHUB_APP_WEBHOOK_SECRET_FILE", str(hook))


@dataclass
class World:
    """A production portal with the GitHub App, over the fake's git server."""

    client: TestClient
    server: GitServer
    env: SimpleNamespace

    @property
    def fake(self) -> FakeGitHub:
        return self.server.fake

    @property
    def state(self):  # noqa: ANN201
        return self.client.app.state.portal

    @property
    def repos(self) -> Path:
        return self.env.data / "repos"


@pytest.fixture
def app_env(
    production_env: SimpleNamespace,
    github_git_server: GitServer,
    github_app_key: rsa.RSAPrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> GitServer:
    """``production_env`` with the GitHub App, both apps on the fake.

    The fake's repositories: ``acme/api`` (Ben reads it), ``acme/web`` (Ben
    sees it with ``pull`` false), ``acme/hidden`` (private, Ben has no
    access), ``acme/poisoned`` (tracks ``.whygraph/``) - all covered by
    installation 7 on the ``acme`` organization -; ``other/lib``, public,
    covered by installation 8 that Ben cannot see; and ``ben/tool``, Ben's
    own repository, covered by no installation.
    """
    server = github_git_server
    for var in list(os.environ):
        if var.lower().endswith("_proxy"):
            monkeypatch.delenv(var)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("WHYGRAPH_GITHUB_URL", server.url)
    monkeypatch.setenv("WHYGRAPH_GITHUB_API_URL", server.url + "/api/v3")
    _set_app_env(production_env.tmp, github_app_key, monkeypatch)
    transport = httpx.MockTransport(server.fake.handle)
    monkeypatch.setattr(
        "whygraph.portal.app.GitHubOAuth",
        lambda config: GitHubOAuth(config, transport=transport),
    )
    monkeypatch.setattr(
        "whygraph.portal.app.GitHubApp",
        lambda config: GitHubApp(config, transport=transport),
    )
    fake = server.fake
    fake.add_installation(INSTALLATION, "acme", account_type="Organization")
    fake.add_installation(OTHER_INSTALLATION, "other", account_type="Organization")
    ben_reads = {"ben": {"pull": True}}
    server.add_repo(
        API_REPO,
        "acme/api",
        INSTALLATION,
        readers=ben_reads,
        files={"README.md": "api\n"},
    )
    server.add_repo(
        PULLLESS_REPO, "acme/web", INSTALLATION, readers={"ben": {"pull": False}}
    )
    server.add_repo(HIDDEN_REPO, "acme/hidden", INSTALLATION)
    server.add_repo(
        POISONED,
        "acme/poisoned",
        INSTALLATION,
        readers=ben_reads,
        files={"README.md": "x\n", ".whygraph/whygraph.db": "not a db\n"},
    )
    server.add_repo(OTHER_PUBLIC, "other/lib", OTHER_INSTALLATION, public=True)
    server.add_repo(OWN_REPO, "ben/tool", None)
    return server


@pytest.fixture
def world(app_env: GitServer, production_env: SimpleNamespace) -> Iterator[World]:
    """Ada claims the instance; Ben signs in with GitHub and creates ``acme``."""
    with prod_portal() as client:
        claim_instance(client)
        client.cookies.clear()
        assert github_sign_in(client, "ben").status_code == 200
        assert create_org(client, "acme", "Acme").status_code == 201
        yield World(client, app_env, production_env)


def start(w: World, org: str = "acme", *, install: bool = False) -> str:
    """``POST /api/github/app/authorize`` (asserted ``200``); the URL to follow."""
    response = w.client.post(
        at(org) + "/api/github/app/authorize", json={"install": install}
    )
    assert response.status_code == 200, response.text
    return response.json()["url"]


def follow(w: World, url: str, **params: str) -> dict[str, str]:
    """Send the browser through the fake GitHub; return the redirect's query."""
    response = w.state.github_app._request("GET", url + "&" + urlencode(params))
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(f"{PROD_BASE}/auth/github-app?"), location
    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


def callback(w: World, query: dict) -> httpx.Response:
    return w.client.post(at() + "/api/github/app/callback", json=query)


def connect(
    w: World, org: str = "acme", *, login: str = "ben", install: bool = False
) -> httpx.Response:
    """The whole authorize (or install) round trip, as the SPA drives it."""
    return callback(w, follow(w, start(w, org, install=install), login=login))


def connected(w: World, org: str = "acme") -> None:
    response = connect(w, org)
    assert response.status_code == 200, response.text


def import_repo(
    w: World, repo_id: int, *, org: str = "acme", installation: int = INSTALLATION
) -> httpx.Response:
    return w.client.post(
        at(org) + "/api/projects",
        json={"source": "github", "installation_id": installation, "repo_id": repo_id},
    )


def wait_import(w: World, response: httpx.Response, org: str = "acme") -> dict:
    """The import's first run (asserted queued by a ``201``), once it ended."""
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body["initial_run_id"], int), body
    url = at(org) + f"/api/projects/{body['project']['slug']}"
    return wait_scan(w.client, url, body["initial_run_id"])


def imported_ok(
    w: World, repo_id: int = API_REPO, *, org: str = "acme", **kw: int
) -> httpx.Response:
    """Import a repository and wait for its first run to end ``ok``; the import's answer."""
    response = import_repo(w, repo_id, org=org, **kw)
    run = wait_import(w, response, org)
    assert run["status"] == "ok", run
    return response


def run_events(w: World, run_id: int) -> list[dict]:
    path = w.env.data / "runs" / f"{run_id}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


class CloneGate:
    """Holds the runner's ``git clone`` until :meth:`open` (a slow clone)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.gate = threading.Event()
        real = runner_mod.Repository.clone

        def clone(url, dest, **kwargs):  # noqa: ANN001, ANN202
            self.entered.set()
            assert self.gate.wait(30)
            return real(url, dest, **kwargs)

        monkeypatch.setattr(runner_mod.Repository, "clone", staticmethod(clone))

    def open(self) -> None:
        self.gate.set()


def project_row(org: str, slug: str) -> Project | None:
    with portal_db.get_session() as session:
        row = session.exec(
            select(Project)
            .join(Organization, Organization.id == Project.org_id)
            .where(Organization.slug == org, Project.slug == slug)
        ).first()
        if row is not None:
            session.expunge(row)
        return row


def clone_dirs(w: World, org: str = "acme") -> list[str]:
    folder = w.repos / org
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def jar_get(w: World, name: str) -> str | None:
    """A cookie's value from the jar, whatever domain form it was stored with."""
    values = [c.value for c in w.client.cookies.jar if c.name == name]
    assert len(values) <= 1, values
    return values[0] if values else None


def ben_session_id(w: World) -> int:
    token = jar_get(w, "whygraph_session")
    row = sessions.lookup(token)
    assert row is not None
    return row.session_id


def ben_id() -> int:
    with portal_db.get_session() as session:
        return session.exec(select(User.id).where(User.github_login == "ben")).one()


def assert_no_token(response: httpx.Response) -> None:
    assert not TOKEN_SHAPE.search(response.text), response.text


# ---------------------------------------------------------------------------
# Authorize, install and the callback (plan section 4.4)
# ---------------------------------------------------------------------------


def test_authorize_uses_pkce_and_the_callback_stores_a_session_token(
    world: World, audit_log: pytest.LogCaptureFixture
) -> None:
    w = world
    url = start(w)
    query = parse_qs(urlsplit(url).query)
    assert url.startswith(f"{w.server.url}/login/oauth/authorize?")
    assert query["client_id"] == [GITHUB_APP_CLIENT_ID]
    assert query["code_challenge_method"] == ["S256"] and query["code_challenge"]
    cookie = jar_get(w, "whygraph_ghapp")
    assert cookie == query["state"][0]

    back = follow(w, url, login="ben")
    assert back["iss"] == f"{w.server.url}/login/oauth"
    response = callback(w, back)
    assert response.status_code == 200, response.text
    # The return URL is built by the server, from the org the state named.
    assert response.json() == {
        "return_to": "http://acme.whygraph.localhost:8765/projects/new"
    }
    assert_no_token(response)
    assert "whygraph_ghapp" not in w.client.cookies  # cleared
    (exchange,) = w.fake.calls("POST", "/login/oauth/access_token")[-1:]
    assert b"code_verifier=" in exchange.content
    entry = w.state.user_tokens.get(ben_session_id(w), ben_id())
    assert entry is not None and entry.github_id == 1001
    assert entry.token.startswith("ghu_") and not w.fake.is_revoked(entry.token)
    (event,) = [e for e in events(audit_log) if e["event"] == "github_app_authorized"]
    assert (event["org"], event["github_login"], event["arrival"]) == (
        "acme",
        "ben",
        "authorize",
    )
    # The state is single use.
    again = callback(w, back)
    assert (again.status_code, again.json()["code"]) == (400, "oauth_state")


def test_install_exchanges_without_pkce(world: World) -> None:
    w = world
    url = start(w, install=True)
    assert url.startswith(
        f"{w.server.url}/apps/{GITHUB_APP_SLUG}/installations/new?state="
    )
    assert "code_challenge" not in url
    back = follow(w, url, login="ben", account="ben")
    assert back["setup_action"] == "install" and "iss" not in back
    response = callback(w, back)
    assert response.status_code == 200, response.text
    assert response.json()["return_to"].endswith(
        "acme.whygraph.localhost:8765/projects/new"
    )
    exchange = w.fake.calls("POST", "/login/oauth/access_token")[-1]
    assert b"code_verifier" not in exchange.content
    installations = w.client.get(at("acme") + "/api/github/installations")
    ids = [i["id"] for i in installations.json()["installations"]]
    assert int(back["installation_id"]) in ids


def test_the_callback_needs_exactly_the_one_matching_cookie(world: World) -> None:
    w = world
    # A second whygraph_ghapp cookie (another host tossed one in) refuses.
    back = follow(w, start(w), login="ben")
    w.client.cookies.set(
        "whygraph_ghapp", "tossed", domain=PROD_DOMAIN, path="/api/github"
    )
    response = callback(w, back)
    assert (response.status_code, response.json()["code"]) == (400, "oauth_state")
    w.client.cookies.delete("whygraph_ghapp", domain=PROD_DOMAIN, path="/api/github")
    # No cookie at all (another browser) refuses too, and spends nothing.
    back = follow(w, start(w), login="ben")
    w.client.cookies.delete("whygraph_ghapp")
    response = callback(w, back)
    assert (response.status_code, response.json()["code"]) == (400, "oauth_state")
    # A cookie that is not the posted state.
    back = follow(w, start(w), login="ben")
    response = callback(w, {**back, "state": "not-the-state"})
    assert (response.status_code, response.json()["code"]) == (400, "oauth_state")
    assert len(w.state.user_tokens) == 0


def test_the_state_belongs_to_the_session_that_started_it(world: World) -> None:
    w = world
    back = follow(w, start(w), login="ben")
    cookie = jar_get(w, "whygraph_ghapp")
    # Ben signs in again: a new session, same browser cookie.
    assert github_sign_in(w.client, "ben").status_code == 200
    assert jar_get(w, "whygraph_ghapp") == cookie == back["state"]
    response = callback(w, back)
    assert (response.status_code, response.json()["code"]) == (400, "oauth_state")


def test_an_iss_other_than_githubs_is_refused_before_the_exchange(
    world: World,
) -> None:
    w = world
    back = follow(w, start(w), login="ben")
    before = len(w.fake.calls("POST", "/login/oauth/access_token"))
    response = callback(w, {**back, "iss": "https://evil.example/login/oauth"})
    assert (response.status_code, response.json()["code"]) == (
        400,
        "github_auth_failed",
    )
    assert len(w.fake.calls("POST", "/login/oauth/access_token")) == before


def test_another_github_account_is_refused_and_revoked(
    world: World, audit_log: pytest.LogCaptureFixture
) -> None:
    w = world
    response = connect(w, login="cy")
    assert (response.status_code, response.json()["code"]) == (
        403,
        "github_account_mismatch",
    )
    (token,) = w.fake.tokens_for("cy")
    assert w.fake.is_revoked(token)
    assert len(w.state.user_tokens) == 0
    assert any(
        e["event"] == "github_account_mismatch" and e["github_login"] == "cy"
        for e in events(audit_log)
    )


def test_a_password_account_cannot_connect_github(world: World) -> None:
    w = world
    w.client.cookies.clear()
    # A password account is admin-only (plan 59 D4): no org host serves it.
    assert log_in(w.client, "ada@example.com").status_code == 200
    response = w.client.post(at("acme") + "/api/github/app/authorize", json={})
    assert (response.status_code, response.json()["code"]) == (401, "login_required")
    # An account with no GitHub id at the start is refused ...
    w.client.cookies.clear()
    assert github_sign_in(w.client, "ben").status_code == 200
    with portal_db.get_session() as session:
        saved = session.exec(
            text("SELECT uid, github_id FROM users WHERE github_login = 'ben'")
        ).one()
        session.exec(
            text(
                "UPDATE users SET github_id = NULL, github_login = NULL "
                "WHERE github_login = 'ben'"
            )
        )
    response = w.client.post(at("acme") + "/api/github/app/authorize", json={})
    assert (response.status_code, response.json()["code"]) == (403, "github_required")
    with portal_db.get_session() as session:
        session.exec(
            text(
                "UPDATE users SET github_id = :id, github_login = 'ben' "
                "WHERE uid = :uid"
            ).bindparams(id=saved[1], uid=saved[0])
        )
    # ... and at the callback: an account that lost its GitHub id meanwhile.
    w.client.cookies.clear()
    assert github_sign_in(w.client, "ben").status_code == 200
    url = start(w)
    with portal_db.get_session() as session:
        session.exec(
            text(
                "UPDATE users SET github_id = NULL, github_login = NULL "
                "WHERE github_login = 'ben'"
            )
        )
    response = callback(w, follow(w, url, login="ben"))
    assert (response.status_code, response.json()["code"]) == (403, "github_required")


def test_the_org_is_rechecked_at_the_callback(world: World) -> None:
    w = world
    url = start(w)
    with portal_db.get_session() as session:
        org_id = session.exec(
            select(Organization.id).where(Organization.slug == "acme")
        ).one()
        membership = session.get(Membership, (org_id, ben_id()))
        membership.role = "member"
        session.add(membership)
    response = callback(w, follow(w, url, login="ben"))
    assert (response.status_code, response.json()["code"]) == (403, "forbidden")
    (token,) = w.fake.tokens_for("ben")[-1:]
    assert w.fake.is_revoked(token)
    assert len(w.state.user_tokens) == 0


def test_an_install_not_started_from_the_portal(world: World) -> None:
    w = world
    # An install started from GitHub's own page: no state, no cookie.
    response = w.state.github_app._request(
        "GET",
        f"{w.server.url}/apps/{GITHUB_APP_SLUG}/installations/new?login=ben",
    )
    query = {
        k: v[0]
        for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()
    }
    assert "state" not in query
    answer = callback(w, query)
    assert (answer.status_code, answer.json()["code"]) == (409, "start_from_portal")
    # An unknown state is the same answer for an install.
    answer = callback(w, {**query, "state": "unknown"})
    assert (answer.status_code, answer.json()["code"]) == (409, "start_from_portal")


def test_a_request_to_the_owners_exchanges_nothing(world: World) -> None:
    w = world
    back = follow(w, start(w, install=True), login="ben", request="1")
    assert back["setup_action"] == "request"
    before = len(w.fake.calls("POST", "/login/oauth/access_token"))
    response = callback(w, back)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "requested": True,
        "return_to": "http://acme.whygraph.localhost:8765/projects/new",
    }
    assert len(w.fake.calls("POST", "/login/oauth/access_token")) == before
    assert len(w.state.user_tokens) == 0


def test_the_return_url_cannot_be_steered(world: World) -> None:
    w = world
    back = follow(w, start(w), login="ben")
    response = callback(w, {**back, "return_to": "https://evil.example/"})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# User tokens (plan section 4.3)
# ---------------------------------------------------------------------------


def _listing(w: World) -> httpx.Response:
    return w.client.get(at("acme") + "/api/github/installations")


def _needs_authorization(response: httpx.Response) -> None:
    assert (response.status_code, response.json()["code"]) == (
        401,
        "github_authorization_required",
    ), response.text


def test_without_a_token_the_listing_asks_to_connect(world: World) -> None:
    _needs_authorization(_listing(world))


def test_sign_out_ends_and_revokes_the_token(world: World) -> None:
    w = world
    connected(w)
    entry = w.state.user_tokens.get(ben_session_id(w), ben_id())
    assert _listing(w).status_code == 200
    assert w.client.post(at() + "/api/auth/logout").status_code == 200
    assert len(w.state.user_tokens) == 0 and w.fake.is_revoked(entry.token)
    assert github_sign_in(w.client, "ben").status_code == 200
    _needs_authorization(_listing(w))


def test_a_token_serves_only_its_own_session(world: World) -> None:
    w = world
    connected(w)
    old = jar_get(w, "whygraph_session")
    # Another browser of Ben's: its own session, no token.
    w.client.cookies.clear()
    assert github_sign_in(w.client, "ben").status_code == 200
    _needs_authorization(_listing(w))
    # Back in the first browser, the token serves its session again.
    w.client.cookies.clear()
    w.client.cookies.set("whygraph_session", old, domain=PROD_DOMAIN)
    assert _listing(w).status_code == 200


def test_rotating_and_disabling_end_the_token(world: World) -> None:
    w = world
    connected(w)
    sid, uid = ben_session_id(w), ben_id()
    # rotate (a credential change) replaces the session: the old one is gone,
    # and the new one does not inherit the token.
    with portal_db.get_session() as session:
        fresh = sessions.rotate(session, sid, uid, "pytest")
    gone = _listing(w)
    assert (gone.status_code, gone.json()["code"]) == (401, "login_required")
    w.client.cookies.clear()
    w.client.cookies.set("whygraph_session", fresh, domain=PROD_DOMAIN)
    _needs_authorization(_listing(w))

    # Disabling (revoke_user) drops and revokes every token of the user.
    connected(w)
    sid = ben_session_id(w)
    entry = w.state.user_tokens.get(sid, uid)
    assert entry is not None
    w.client.cookies.clear()
    assert log_in(w.client, "ada@example.com").status_code == 200
    (ben,) = [
        u
        for u in w.client.get(at() + "/api/admin/users").json()
        if u["github_login"] == "ben"
    ]
    patched = w.client.patch(
        at() + f"/api/admin/users/{ben['uid']}", json={"disabled": True}
    )
    assert patched.status_code == 200, patched.text
    assert w.state.user_tokens.get(sid, uid) is None
    assert len(w.state.user_tokens) == 0 and w.fake.is_revoked(entry.token)


def test_a_token_expires(world: World) -> None:
    w = world
    clock = SimpleNamespace(now=time.time())
    w.state.user_tokens = UserTokens(clock=lambda: clock.now)
    connected(w)
    assert _listing(w).status_code == 200
    clock.now += 8 * 3600 + 60
    _needs_authorization(_listing(w))
    w.state.user_tokens.sweep()
    assert len(w.state.user_tokens) == 0


def test_a_token_github_rejects_is_forgotten(world: World) -> None:
    w = world
    connected(w)
    entry = w.state.user_tokens.get(ben_session_id(w), ben_id())
    assert w.state.github_app.revoke(entry.token)
    _needs_authorization(_listing(w))
    assert len(w.state.user_tokens) == 0


# ---------------------------------------------------------------------------
# Listing (plan section 4.5)
# ---------------------------------------------------------------------------


def test_the_listings_show_what_the_user_sees(world: World) -> None:
    w = world
    connected(w)
    installations = _listing(w)
    assert installations.status_code == 200, installations.text
    assert installations.json() == {
        "installations": [
            {
                "id": INSTALLATION,
                "account_login": "acme",
                "account_type": "Organization",
                "avatar_url": "https://avatars.example.test/a/acme",
                "repository_selection": "selected",
            }
        ]
    }
    url = at("acme") + f"/api/github/installations/{INSTALLATION}/repos"
    repos = w.client.get(url, params={"page": 1})
    assert repos.status_code == 200, repos.text
    body = repos.json()
    assert body["total_count"] == 3 and body["page"] == 1
    assert [(r["full_name"], r["imported"]) for r in body["repos"]] == [
        ("acme/api", False),
        ("acme/web", False),
        ("acme/poisoned", False),
    ]
    assert body["repos"][0] == {
        "id": API_REPO,
        "full_name": "acme/api",
        "private": True,
        "default_branch": "main",
        "imported": False,
        "deleted": False,  # plan 59 D47
    }
    assert body["per_page"] == 100 and body["truncated"] is False
    assert body["imports_left"] == 30
    imported_ok(w)
    body = w.client.get(url).json()
    assert [r["imported"] for r in body["repos"]] == [True, False, False]
    assert body["imports_left"] == 29  # the throttle counts each import
    # An installation the user cannot see.
    hidden = w.client.get(
        at("acme") + f"/api/github/installations/{OTHER_INSTALLATION}/repos"
    )
    assert (hidden.status_code, hidden.json()["code"]) == (404, "no_access")
    assert_no_token(repos)


def test_the_listings_need_the_add_project_role(world: World) -> None:
    w = world
    with portal_db.get_session() as session:
        org_id = session.exec(
            select(Organization.id).where(Organization.slug == "acme")
        ).one()
        membership = session.get(Membership, (org_id, ben_id()))
        membership.role = "member"
        session.add(membership)
    for method, path in (
        ("POST", "/api/github/app/authorize"),
        ("GET", "/api/github/installations"),
        ("GET", f"/api/github/installations/{INSTALLATION}/repos"),
    ):
        response = w.client.request(method, at("acme") + path, json={})
        assert (response.status_code, response.json()["code"]) == (403, "forbidden")


# ---------------------------------------------------------------------------
# Import (plan section 4.5)
# ---------------------------------------------------------------------------


def test_import_answers_at_once_then_its_run_clones_initializes_and_scans(
    world: World,
    audit_log: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world
    connected(w)
    gate = CloneGate(monkeypatch)
    response = import_repo(w, API_REPO)
    assert response.status_code == 201, response.text
    assert_no_token(response)
    body = response.json()
    run_id = body["initial_run_id"]
    assert isinstance(run_id, int) and "scan_error" not in body
    assert body["project"]["slug"] == "api"
    assert not body["project"]["initialized"] and body["project"]["importing"]
    assert body["project"]["remote_url"] == f"{w.server.url}/acme/api"
    assert (
        body["project"]["github_full_name"],
        body["project"]["installation_account"],
    ) == ("acme/api", "acme")
    # Production never sends the server clone path (MODE-1).
    assert body["project"]["root"] is None
    row = project_row("acme", "api")
    assert row is not None and row.initialized_at is None
    assert row.root == "repos/acme/api"
    # The request did no git work: the run clones, as its first phase.
    assert gate.entered.wait(10)
    assert clone_dirs(w) == []
    url = at("acme") + "/api/projects/api"
    run = w.client.get(f"{url}/scans/{run_id}").json()
    assert (run["status"], run["kind"], run["trigger"]) == (
        "running",
        "sync",
        "initial",
    )
    assert {"type": "sync", "status": "cloning", "full_name": "acme/api"} in (
        run_events(w, run_id)
    )
    (event,) = [e for e in events(audit_log) if e["event"] == "project_imported"]
    assert (event["org"], event["repo_id"], event["full_name"]) == (
        "acme",
        API_REPO,
        "acme/api",
    )

    gate.open()
    run = wait_scan(w.client, url, run_id)
    assert run["status"] == "ok", run
    assert run["summary"]["cloned"] is True and run["summary"]["scanned"] is True
    assert "moved" not in run["summary"]
    assert {"type": "sync", "status": "ok", "cloned": True} in run_events(w, run_id)
    listed = w.client.get(at("acme") + "/api/projects").json()["projects"]
    assert [
        (p["github_full_name"], p["installation_account"], p["root"], p["importing"])
        for p in listed
    ] == [("acme/api", "acme", None, False)]
    root = w.repos / "acme" / "api"
    assert (root / "README.md").read_text() == "api\n"
    # The history is in the data dir, not in the clone (a re-clone keeps it).
    assert history_db("api", "acme").is_file()
    assert not (root / ".whygraph" / "whygraph.db").exists()
    assert clone_dirs(w) == ["api"]  # no .clone-* left behind
    assert w.server.url in (root / ".git" / "config").read_text()
    assert "ghs_" not in (root / ".git" / "config").read_text()

    row = project_row("acme", "api")
    assert row is not None
    assert (row.source, row.root, row.github_repo_id) == (
        "github",
        "repos/acme/api",
        API_REPO,
    )
    assert (row.github_installation_id, row.default_branch) == (INSTALLATION, "main")
    assert row.created_by == ben_id() and row.initialized_at is not None
    assert row.last_scan_at is not None  # the scan followed the clone
    config = w.client.get(at("acme") + "/api/projects/api/config").json()
    assert config["config"] == {"scan": {"forge": "auto"}}
    assert w.client.get(url).json()["initialized"] is True
    # The mints were scoped to the one repository.
    mints = w.fake.calls("POST", f"/api/v3/app/installations/{INSTALLATION}/")
    assert mints and all(
        b'"repository_ids":[' + str(API_REPO).encode() + b"]" in m.content
        for m in mints
    )


def test_import_takes_an_optional_name(world: World) -> None:
    w = world
    connected(w)
    response = w.client.post(
        at("acme") + "/api/projects",
        json={
            "source": "github",
            "installation_id": INSTALLATION,
            "repo_id": API_REPO,
            "name": "The API",
        },
    )
    assert response.status_code == 201, response.text
    assert (response.json()["project"]["slug"], response.json()["project"]["name"]) == (
        "the-api",
        "The API",
    )
    assert wait_import(w, response)["status"] == "ok"
    assert clone_dirs(w) == ["the-api"]


@pytest.mark.parametrize(
    ("installation", "repo_id"),
    [
        # A public repo the user can read, through an installation the user
        # cannot see (another org's): visibility is checked (spike #4).
        (OTHER_INSTALLATION, OTHER_PUBLIC),
        # A repo the user cannot read: private and not shared with them,
        # and one they see without pull permission.
        (INSTALLATION, HIDDEN_REPO),
        (INSTALLATION, PULLLESS_REPO),
        # A repo the user owns that the installation does not cover.
        (INSTALLATION, OWN_REPO),
    ],
    ids=["unseen-installation", "unreadable", "no-pull", "outside-installation"],
)
def test_no_access_is_one_answer(world: World, installation: int, repo_id: int) -> None:
    w = world
    connected(w)
    response = import_repo(w, repo_id, installation=installation)
    assert response.status_code == 404, response.text
    assert response.json() == {
        "error": "that repository is not available to you through that installation",
        "code": "no_access",
    }
    assert clone_dirs(w) == []
    with portal_db.get_session() as session:
        assert session.exec(select(Project.id)).first() is None


def test_import_needs_a_token(world: World) -> None:
    _needs_authorization(import_repo(world, API_REPO))


def test_a_repo_imports_once_per_org_and_into_two_orgs(world: World) -> None:
    w = world
    assert create_org(w.client, "bravo", "Bravo").status_code == 201
    connected(w)
    imported_ok(w)
    again = import_repo(w, API_REPO)
    assert (again.status_code, again.json()["code"]) == (409, "duplicate")
    # The same repository in another org: its own clone at repos/bravo/api.
    other = imported_ok(w, org="bravo")
    assert other.json()["project"]["slug"] == "api"
    assert other.json()["project"]["root"] is None
    assert clone_dirs(w, "acme") == ["api"] and clone_dirs(w, "bravo") == ["api"]
    assert project_row("bravo", "api").root == "repos/bravo/api"


def test_a_taken_folder_retries_the_slug(world: World) -> None:
    w = world
    connected(w)
    leftover = w.repos / "acme" / "api"
    leftover.mkdir(parents=True)
    (leftover / "stray").write_text("x")
    response = imported_ok(w)
    # The slug choice skips the leftover folder: the clone never meets it.
    assert response.json()["project"]["slug"] == "api-2"
    assert (leftover / "stray").exists()  # never merged into or removed
    assert (w.repos / "acme" / "api-2" / "README.md").is_file()
    assert clone_dirs(w) == ["api", "api-2"]


def test_a_kept_history_reattaches_by_github_repo_id(world: World) -> None:
    """Criterion 3: a re-import finds its history by the App's repository id."""
    w = world
    connected(w)
    db = seed_history(
        None, "api", {"github_repo_id": API_REPO}, org="acme", source="github"
    )
    seed_history(
        None, "api-2", {"github_repo_id": OTHER_PUBLIC}, org="acme", source="github"
    )
    response = w.client.post(
        at("acme") + "/api/projects",
        json={
            "source": "github",
            "installation_id": INSTALLATION,
            "repo_id": API_REPO,
            "name": "Renamed",  # the slug follows the history, not the name
        },
    )
    assert wait_import(w, response)["status"] == "ok"
    assert response.json()["project"]["slug"] == "api"
    assert history_db("api", "acme") == db and db.is_file()
    detail = w.client.get(at("acme") + "/api/projects/api").json()
    assert detail["detected"]["existing_db"] is True


def test_another_repositorys_history_gets_a_suffix_in_production(world: World) -> None:
    w = world
    connected(w)
    seed_history(
        None, "api", {"github_repo_id": OTHER_PUBLIC}, org="acme", source="github"
    )
    response = imported_ok(w)
    assert response.json()["project"]["slug"] == "api-2"
    owner = history_owner(history_db("api-2", "acme").parent)
    assert owner is not None and owner["identity"] == {"github_repo_id": API_REPO}
    assert owner["source"] == "github" and owner["root"] == "repos/acme/api-2"
    kept = history_owner(history_db("api", "acme").parent)
    assert kept is not None and kept["identity"] == {"github_repo_id": OTHER_PUBLIC}


def test_a_kept_history_is_skipped_when_a_leftover_clone_has_its_name(
    world: World,
) -> None:
    """The clone would collide with the leftover folder: no re-attach to that slug."""
    w = world
    connected(w)
    (w.repos / "acme" / "api").mkdir(parents=True)
    seed_history(None, "api", {"github_repo_id": API_REPO}, org="acme", source="github")
    response = imported_ok(w)
    assert response.json()["project"]["slug"] == "api-2"
    detail = w.client.get(at("acme") + "/api/projects/api-2").json()
    assert detail["detected"]["existing_db"] is True  # its own, fresh DB by now
    assert history_db("api", "acme").is_file()  # the kept one is untouched


def test_a_slug_race_in_the_database_retries(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent import committed the slug first: ``uq_projects_org_slug``."""
    w = world
    connected(w)
    with portal_db.get_session() as session:
        org_id = session.exec(
            select(Organization.id).where(Organization.slug == "acme")
        ).one()
        session.add(
            Project(
                org_id=org_id,
                slug="api",
                name="api",
                source="github",
                root=str(w.env.tmp / "elsewhere"),
            )
        )
    from whygraph.portal import routes

    real = routes.unique_slug
    calls = []

    def stale(session, name, *, org_id, exclude=()):  # noqa: ANN001, ANN202
        calls.append(set(exclude))
        return (
            "api"
            if len(calls) == 1
            else real(session, name, org_id=org_id, exclude=exclude)
        )

    monkeypatch.setattr(routes, "unique_slug", stale)
    response = imported_ok(w)
    assert response.json()["project"]["slug"] == "api-2"
    assert calls == [set(), {"api"}]
    assert clone_dirs(w) == ["api-2"]


def test_concurrent_imports_of_one_repo_keep_one_clone(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    connected(w)
    barrier = threading.Barrier(2, timeout=30)
    real_hit = w.state.import_org.hit

    def hit(key, **kwargs):  # noqa: ANN001, ANN202
        barrier.wait()  # both requests passed the duplicate pre-check
        return real_hit(key, **kwargs)

    monkeypatch.setattr(w.state.import_org, "hit", hit)
    results: list[httpx.Response] = []

    def run() -> None:
        results.append(import_repo(w, API_REPO))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(r.status_code for r in results) == [201, 409], [
        r.text for r in results
    ]
    (refused,) = [r for r in results if r.status_code == 409]
    assert refused.json()["code"] == "duplicate"
    (accepted,) = [r for r in results if r.status_code == 201]
    assert wait_import(w, accepted)["status"] == "ok"
    # The winner takes "api", or "api-2" when it read the loser's history
    # directory between its mkdir and its sidecar link (a directory with no
    # sidecar is foreign). Either way one clone, named after the winner.
    slug = accepted.json()["project"]["slug"]
    assert slug in ("api", "api-2")
    assert clone_dirs(w) == [slug]
    history = w.env.data / "projects" / "acme"
    assert sorted(p.name for p in history.iterdir()) == [slug]  # loser released
    with portal_db.get_session() as session:
        assert len(session.exec(select(Project.id)).all()) == 1


def test_a_repo_tracking_whygraph_state_fails_its_import_run(world: World) -> None:
    w = world
    connected(w)
    response = import_repo(w, POISONED)
    run = wait_import(w, response)
    assert run["status"] == "failed", run
    assert (
        "tracks WhyGraph's own state (.whygraph/whygraph.db)"
        in (run["summary"]["error"])
    )
    assert clone_dirs(w) == []  # no folder left, temp or final
    row = project_row("acme", "poisoned")
    assert row is not None and row.initialized_at is None
    assert row.access_lost_reason == "tracked_whygraph_state"
    listed = w.client.get(at("acme") + "/api/projects/poisoned").json()
    assert listed["importing"] is True


def test_imports_are_throttled_per_org(world: World) -> None:
    w = world
    connected(w)
    for _ in range(30):
        w.state.import_org.record(project_org_id("acme"))
    response = import_repo(w, API_REPO)
    assert (response.status_code, response.json()["code"]) == (429, "throttled")
    assert clone_dirs(w) == []
    with portal_db.get_session() as session:
        assert session.exec(select(Project.id)).first() is None


def project_org_id(slug: str) -> int:
    with portal_db.get_session() as session:
        return session.exec(
            select(Organization.id).where(Organization.slug == slug)
        ).one()


def test_production_initialize_is_rerunnable(world: World) -> None:
    w = world
    connected(w)
    imported_ok(w)
    with portal_db.get_session() as session:
        session.exec(text("UPDATE projects SET initialized_at = NULL"))
    w.state.contexts.invalidate(None)
    init = w.client.post(at("acme") + "/api/projects/api/init", json={"agents": []})
    assert init.status_code == 200, init.text
    assert init.json()["initialized"] is True and init.json()["agent_files"] == []
    assert project_row("acme", "api").initialized_at is not None
    # The call that set initialized_at queued a scan (a sync that scans).
    url = at("acme") + "/api/projects/api"
    run = wait_scan(w.client, url, init.json()["initial_run_id"])
    assert (run["status"], run["kind"]) == ("ok", "sync")
    again = w.client.post(at("acme") + "/api/projects/api/init", json={})
    assert again.status_code == 200, again.text
    assert again.json()["initial_run_id"] is None
    agents = w.client.post(
        at("acme") + "/api/projects/api/init", json={"agents": ["claude"]}
    )
    assert (agents.status_code, agents.json()["code"]) == (422, "not_in_production")
    for value in (["wg-describe"], []):
        beta = w.client.post(
            at("acme") + "/api/projects/api/init", json={"beta_skills": value}
        )
        assert (beta.status_code, beta.json()["code"]) == (422, "not_in_production")
    assert not (w.repos / "acme" / "api" / ".claude").exists()
    assert not (w.repos / "acme" / "api" / ".mcp.json").exists()
    assert not (w.repos / "acme" / "api" / ".whygraph" / "portal.json").exists()


def test_production_config_fixes_the_branch_remote_and_hooks(world: World) -> None:
    w = world
    connected(w)
    imported_ok(w)
    url = at("acme") + "/api/projects/api/config"
    for key, value in (
        ("hooks", True),
        ("remote", "upstream"),
        ("default_branch", "develop"),
    ):
        response = w.client.put(url, json={"config": {"scan": {key: value}}})
        assert response.status_code == 422, (key, response.text)
        assert response.json()["keys"] == [f"scan.{key}"], key
    response = w.client.put(url, json={"config": {"scan": {"forge": "off"}}})
    assert response.status_code == 200, response.text
    assert response.json()["config"] == {"scan": {"forge": "off"}}


def purge_project(
    w: World, slug: str = "api", name: str | None = None
) -> httpx.Response:
    """Remove ``slug`` (a soft delete since plan 59 D12), then purge it as an admin."""
    removed = w.client.request(
        "DELETE",
        at("acme") + f"/api/projects/{slug}",
        json={"confirm_name": name or slug},
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["soft"] is True
    return admin_request(
        w.client,
        "POST",
        f"/api/admin/projects/acme/{slug}/purge",
        {"confirm_name": name or slug},
    )


def test_removing_an_imported_project_deletes_its_clone(
    world: World, audit_log: pytest.LogCaptureFixture
) -> None:
    """The org admin's removal hides it; the platform administrator's purge deletes."""
    w = world
    connected(w)
    imported_ok(w)
    history = history_db("api", "acme")
    assert history.is_file()
    response = purge_project(w)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["checkout_deleted"] is True
    assert clone_dirs(w) == [] and (w.repos / "acme").is_dir()
    # A purge always deletes the history too (D9, plan 59 section 4.3.3).
    assert body["history_deleted"] is True and body["warnings"] == []
    assert not history.parent.exists() and history.parent.parent.is_dir()
    (event,) = [e for e in events(audit_log) if e["event"] == "project_purged"]
    assert (event["checkout_deleted"], event["history_deleted"]) == (True, True)
    (event,) = [e for e in events(audit_log) if e["event"] == "project_removed"]
    assert (event["checkout_deleted"], event["history_deleted"]) == (False, False)
    assert event["soft"] is True


def test_keep_history_on_a_production_remove(world: World) -> None:
    """A production removal keeps the clone and the history (plan 59 D12, D23).

    "Keep history" is gone in production: every removal is soft, so the
    clone and the history stay, ``delete_history`` is ignored, and the
    repository cannot be imported again until a platform administrator
    restores or purges the project.
    """
    w = world
    connected(w)
    imported_ok(w)
    history = history_db("api", "acme")
    refused = w.client.request(
        "DELETE", at("acme") + "/api/projects/api", json={"delete_history": False}
    )
    # The removal still needs the typed name.
    assert (refused.status_code, refused.json()["code"]) == (409, "confirm_name")
    response = w.client.request(
        "DELETE",
        at("acme") + "/api/projects/api",
        json={"confirm_name": "api", "delete_history": False},
    )
    assert response.status_code == 200, response.text
    assert response.json()["checkout_deleted"] is False
    assert response.json()["history_deleted"] is False
    assert history.is_file() and clone_dirs(w) == ["api"]

    again = import_repo(w, API_REPO)
    assert (again.status_code, again.json()["code"]) == (409, "project_deleted")
    assert history_db("api", "acme") == history and history.is_file()


def test_a_reimport_after_a_history_delete_creates_the_db_again(world: World) -> None:
    w = world
    connected(w)
    imported_ok(w)
    history = history_db("api", "acme")
    response = purge_project(w)
    assert response.json()["history_deleted"] is True
    assert not history.parent.exists()

    again = imported_ok(w)
    assert again.json()["project"]["slug"] == "api"
    assert history.is_file()
    assert history_owner(history.parent)["identity"] == {"github_repo_id": API_REPO}
    sessions = w.client.get(at("acme") + "/api/projects/api/chat/sessions")
    assert sessions.status_code == 200, sessions.text


# ---------------------------------------------------------------------------
# The background import (M2f-3 plan sections 4.8, 6.2 #1)
# ---------------------------------------------------------------------------


def test_a_runner_refusal_after_the_commit_still_imports(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row stays (Import failed, with Retry); the answer says why no run started."""
    w = world
    connected(w)

    async def refuse(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RunnerUnavailable("the scan runner is not running")

    monkeypatch.setattr(w.state.runner, "request_import", refuse)
    response = import_repo(w, API_REPO)
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["initial_run_id"], body["scan_error"]) == (None, "runner_unavailable")
    assert body["project"]["importing"] is True
    url = at("acme") + "/api/projects/api"
    assert w.client.get(f"{url}/scans").json()["runs"] == []
    assert clone_dirs(w) == []
    # A webhook push for an importing project queues nothing.
    assert webhook_mod._push_targets(API_REPO) == []


def test_retry_requeues_the_import_hits_the_throttle_and_clears_a_failed_mint(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    connected(w)

    async def refuse(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RunnerUnavailable("the scan runner is not running")

    with monkeypatch.context() as patched:
        patched.setattr(w.state.runner, "request_import", refuse)
        assert import_repo(w, API_REPO).json()["initial_run_id"] is None
    # The first run's mint was refused: the project reads access-lost.
    with portal_db.get_session() as session:
        session.exec(
            text(
                "UPDATE projects SET access_lost_at = '2026-10-01T00:00:00+00:00', "
                "access_lost_reason = 'no_access'"
            )
        )
    url = at("acme") + "/api/projects/api"
    org_id = project_org_id("acme")
    for _ in range(29):  # 1 used by the import itself
        w.state.import_org.record(org_id)
    throttled = w.client.post(f"{url}/scans", json={})
    assert (throttled.status_code, throttled.json()["code"]) == (429, "throttled")
    w.state.import_org = type(w.state.import_org)(30, 3600)

    retry = w.client.post(f"{url}/scans", json={"trigger": "manual", "analyze": True})
    assert retry.status_code == 202, retry.text
    run = wait_scan(w.client, url, retry.json()["run_id"])
    assert (run["status"], run["trigger"], run["analyze"]) == ("ok", "initial", False)
    assert run["summary"]["cloned"] is True
    row = project_row("acme", "api")
    assert row.access_lost_at is None and row.initialized_at is not None
    assert w.state.import_org.remaining(org_id) == 29  # the Retry counted
    assert (w.repos / "acme" / "api" / "README.md").is_file()


def test_a_failed_initialize_discards_the_clone_and_keeps_the_history(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan section 4.3 / criterion 2: the discard needs no context, a retry re-attaches.

    The clone's Initialize fails *in* ``contexts.get``: had the failure path
    asked for the context again, it would fail again and keep the clone.
    """
    import sqlite3
    import sys

    w = world
    connected(w)
    history = history_db("api", "acme")
    real_get = w.state.contexts.get
    asked: list[str] = []

    def get(project_id: int):  # noqa: ANN202
        caller = sys._getframe(1).f_code.co_name
        if caller == "_github_clone":
            asked.append(caller)
            # What the first Initialize would have left: a migrated DB.
            w.state.migrations.ensure(real_get(project_id))
            raise RuntimeError("the context could not be built")
        return real_get(project_id)

    with monkeypatch.context() as patched:
        patched.setattr(w.state.contexts, "get", get)
        run = wait_import(w, import_repo(w, API_REPO))
    assert run["status"] == "failed", run
    assert "could not initialize" in run["summary"]["error"], run
    assert asked == ["_github_clone"]  # never asked again on the way out
    assert clone_dirs(w) == []
    assert history.is_file()  # the history directory is kept
    with sqlite3.connect(history) as conn:
        conn.execute("PRAGMA user_version = 42")

    url = at("acme") + "/api/projects/api"
    retry = w.client.post(f"{url}/scans", json={})
    assert retry.status_code == 202, retry.text
    run = wait_scan(w.client, url, retry.json()["run_id"])
    assert (run["status"], run["summary"]["cloned"]) == ("ok", True), run
    with sqlite3.connect(history) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (42,)
    assert not (w.repos / "acme" / "api" / ".whygraph" / "whygraph.db").exists()


def test_a_failed_import_is_removed_without_a_path_warning(world: World) -> None:
    w = world
    connected(w)
    assert wait_import(w, import_repo(w, POISONED))["status"] == "failed"
    response = purge_project(w, "poisoned")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["warnings"] == [] and body["checkout_deleted"] is False
    assert project_row("acme", "poisoned") is None


def test_a_cancel_during_the_clone_takes_effect_when_it_returns(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    connected(w)
    gate = CloneGate(monkeypatch)
    response = import_repo(w, API_REPO)
    run_id = response.json()["initial_run_id"]
    assert gate.entered.wait(10)
    url = at("acme") + "/api/projects/api"
    cancel = w.client.post(f"{url}/scans/{run_id}/cancel")
    assert cancel.status_code == 202, cancel.text
    assert cancel.json()["was"] == "running"
    time.sleep(0.3)
    assert w.client.get(f"{url}/scans/{run_id}").json()["status"] == "running"
    gate.open()
    run = wait_scan(w.client, url, run_id)
    assert run["status"] == "cancelled", run
    assert clone_dirs(w) == []  # the temp folder went, nothing moved into place
    assert project_row("acme", "api").initialized_at is None


def test_imports_of_one_org_clone_one_at_a_time_and_a_queued_one_cancels_at_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    readers = {"ben": {"pull": True}}
    w.server.add_repo(API + 7, "acme/lib", INSTALLATION, readers=readers)
    w.server.add_repo(API + 8, "acme/cli", INSTALLATION, readers=readers)
    assert create_org(w.client, "bravo", "Bravo").status_code == 201
    connected(w)
    gate = CloneGate(monkeypatch)
    first = import_repo(w, API_REPO).json()["initial_run_id"]
    assert gate.entered.wait(10)
    second = import_repo(w, API + 7).json()["initial_run_id"]
    third = import_repo(w, API + 8).json()["initial_run_id"]
    other = import_repo(w, API_REPO, org="bravo").json()["initial_run_id"]

    def status(org: str, slug: str, run_id: int) -> str:
        url = at(org) + f"/api/projects/{slug}/scans/{run_id}"
        return w.client.get(url).json()["status"]

    # The cap is two, but acme's second import waits for its first; bravo's
    # (another org) takes the free slot.
    wait_for(lambda: status("bravo", "api", other) == "running")
    assert status("acme", "lib", second) == "queued"
    cancel = w.client.post(at("acme") + f"/api/projects/cli/scans/{third}/cancel")
    assert cancel.status_code == 200, cancel.text
    assert status("acme", "cli", third) == "cancelled"  # at once
    gate.open()
    for org, slug, run_id in (
        ("acme", "api", first),
        ("acme", "lib", second),
        ("bravo", "api", other),
    ):
        run = wait_scan(w.client, at(org) + f"/api/projects/{slug}", run_id)
        assert run["status"] == "ok", (slug, run)
    assert clone_dirs(w) == ["api", "lib"] and clone_dirs(w, "bravo") == ["api"]


def test_sweep_clone_dirs_removes_every_leftover_temp_folder(tmp_path: Path) -> None:
    data = tmp_path / "data"
    for rel in (
        "repos/acme/.clone-api-1/.git",
        "repos/acme/api/.git",
        "repos/bravo/.clone-web-2",
        "repos/legacy/.git",
    ):
        (data / rel).mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (data / "repos" / "acme" / ".clone-evil-3").symlink_to(outside)
    assert sweep_clone_dirs(data) == 2
    assert sorted(p.name for p in (data / "repos" / "acme").iterdir()) == [
        ".clone-evil-3",  # a symlink is never followed or removed
        "api",
    ]
    assert list((data / "repos" / "bravo").iterdir()) == []
    assert outside.is_dir() and (data / "repos" / "legacy").is_dir()
    assert sweep_clone_dirs(tmp_path / "nothing") == 0


# ---------------------------------------------------------------------------
# Repo search (M2f-3 plan sections 4.8, 6.2 #2)
# ---------------------------------------------------------------------------


def repos_url(installation: int = INSTALLATION) -> str:
    return at("acme") + f"/api/github/installations/{installation}/repos"


def test_repo_search_filters_and_pages_the_whole_list(world: World) -> None:
    w = world
    readers = {"ben": {"pull": True}}
    for i in range(150):  # API ids order them after the fixture's repos
        w.fake.add_repo(
            API + 100 + i, f"acme/svc-{i:03}", INSTALLATION, readers=readers
        )
    connected(w)
    body = w.client.get(repos_url(), params={"q": "svc"}).json()
    assert (body["total_count"], body["page"], body["per_page"]) == (150, 1, 100)
    assert len(body["repos"]) == 100 and body["truncated"] is False
    assert body["repos"][0]["full_name"] == "acme/svc-000"
    page2 = w.client.get(repos_url(), params={"q": "svc", "page": 2}).json()
    assert [r["full_name"] for r in page2["repos"]][:2] == [
        "acme/svc-100",
        "acme/svc-101",
    ]
    assert len(page2["repos"]) == 50
    narrow = w.client.get(repos_url(), params={"q": "  SVC-01"}).json()
    assert narrow["total_count"] == 10  # svc-010 .. svc-019, case-insensitive
    everything = w.client.get(repos_url()).json()
    assert everything["total_count"] == 153
    assert w.client.get(repos_url(), params={"q": "x" * 101}).status_code == 422
    # One fill served every query (two GitHub pages: 100 + 53).
    calls = w.fake.calls("GET", f"/api/v3/user/installations/{INSTALLATION}/")
    assert len(calls) == 2

    # The cap: a fill reads at most max_pages pages and says it stopped.
    w.state.repo_cache = RepoListCache(max_pages=1)
    capped = w.client.get(repos_url()).json()
    assert (capped["total_count"], capped["truncated"]) == (100, True)


def test_repo_search_caches_per_user_and_refreshes(world: World) -> None:
    w = world
    w.fake.add_user("cat")
    w.server.add_repo(
        API + 9, "acme/cats", INSTALLATION, readers={"cat": {"pull": True}}
    )
    now = [1000.0]
    w.state.repo_cache = RepoListCache(clock=lambda: now[0])
    connected(w)
    ben = w.client.get(repos_url()).json()
    assert [r["full_name"] for r in ben["repos"]] == [
        "acme/api",
        "acme/web",
        "acme/poisoned",
    ]
    # A repository added on GitHub shows after the TTL, or on a refresh -
    # once the 10 s refresh limit passed.
    w.fake.add_repo(API + 10, "acme/new", INSTALLATION, readers={"ben": {"pull": True}})
    now[0] += 5
    assert w.client.get(repos_url(), params={"refresh": 1}).json()["total_count"] == 3
    now[0] += 6
    assert w.client.get(repos_url(), params={"refresh": 1}).json()["total_count"] == 4
    now[0] += 30
    assert w.client.get(repos_url()).json()["total_count"] == 4  # cached

    # Another member of the org never sees Ben's cached list.
    with portal_db.get_session() as session:
        org_id = session.exec(
            select(Organization.id).where(Organization.slug == "acme")
        ).one()
    w.client.cookies.clear()
    assert github_sign_in(w.client, "cat").status_code == 200
    with portal_db.get_session() as session:
        cat = session.exec(select(User).where(User.github_login == "cat")).one()
        add_member(session, org_id=org_id, user_id=cat.id, role="admin")
    assert connect(w, login="cat").status_code == 200
    cats = w.client.get(repos_url()).json()
    assert [r["full_name"] for r in cats["repos"]] == ["acme/cats"]
    assert {key[1] for key in w.state.repo_cache._slots} == {INSTALLATION}
    assert len(w.state.repo_cache._slots) == 2  # one list per (user, installation)


def test_repo_search_maps_github_errors(world: World) -> None:
    w = world
    _needs_authorization(w.client.get(repos_url()))
    connected(w)
    hidden = w.client.get(repos_url(OTHER_INSTALLATION))
    assert (hidden.status_code, hidden.json()["code"]) == (404, "no_access")


# ---------------------------------------------------------------------------
# The clone folder guard (plan section 0.2 #3)
# ---------------------------------------------------------------------------


def test_the_clone_guard_wants_exactly_the_layout_of_the_row(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "repos" / "acme" / "api").mkdir(parents=True)
    (data / "repos" / "legacy").mkdir()
    assert clone_dir_is_safe(data / "repos" / "acme" / "api", data, depth=2)
    assert clone_dir_is_safe(data / "repos" / "acme" / ".clone-x-1", data, depth=2)
    assert not clone_dir_is_safe(data / "repos" / "acme", data, depth=2)
    assert not clone_dir_is_safe(data / "repos" / "acme" / "api", data, depth=1)
    assert clone_dir_is_safe(data / "repos" / "legacy", data, depth=1)
    assert not clone_dir_is_safe(tmp_path / "elsewhere" / "x" / "y", data, depth=2)
    # A symlinked org folder or project folder is refused, wherever it points.
    outside = tmp_path / "outside"
    (outside / "api").mkdir(parents=True)
    (data / "repos" / "evil").symlink_to(outside)
    assert not clone_dir_is_safe(data / "repos" / "evil" / "api", data, depth=2)
    (data / "repos" / "acme" / "link").symlink_to(data / "repos" / "acme" / "api")
    assert not clone_dir_is_safe(data / "repos" / "acme" / "link", data, depth=2)


# ---------------------------------------------------------------------------
# Without the app, and in local mode
# ---------------------------------------------------------------------------


GITHUB_ROUTES = (
    ("POST", "/api/github/app/authorize", "acme"),
    ("GET", "/api/github/installations", "acme"),
    ("GET", f"/api/github/installations/{INSTALLATION}/repos", "acme"),
    ("POST", "/api/github/app/callback", None),
)


def test_every_route_is_503_without_the_app(
    production_env: SimpleNamespace,
    github_git_server: GitServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = httpx.MockTransport(github_git_server.fake.handle)
    monkeypatch.setattr(
        "whygraph.portal.app.GitHubOAuth",
        lambda config: GitHubOAuth(config, transport=transport),
    )
    with prod_portal() as client:
        # Production refuses to start without the app, so the guard is
        # reached only by dropping the client after start.
        client.app.state.portal.github_app = None
        claim_instance(client)
        client.cookies.clear()
        assert github_sign_in(client, "ben").status_code == 200
        assert create_org(client, "acme", "Acme").status_code == 201
        for method, path, org in GITHUB_ROUTES:
            body = {"code": "c", "state": "s"} if org is None else {}
            response = client.request(method, at(org) + path, json=body)
            assert response.status_code == 503, (path, response.text)
            assert response.json()["code"] == "github_app_not_configured", path
        response = client.post(
            at("acme") + "/api/projects",
            json={"source": "github", "installation_id": 7, "repo_id": 1},
        )
        assert (response.status_code, response.json()["code"]) == (
            503,
            "github_app_not_configured",
        )


def test_local_mode_has_none_of_the_routes(env: SimpleNamespace) -> None:
    with portal_client() as client:
        assert (
            client.post("/api/portal/setup", json={"display_name": "T"}).status_code
            == 201
        )
        for method, path, _ in GITHUB_ROUTES:
            response = client.request(method, path, json={})
            assert (response.status_code, response.json()) == (
                404,
                {"error": "not found"},
            ), path
        response = client.post(
            "/api/projects",
            json={"source": "github", "installation_id": 7, "repo_id": 1},
        )
        assert (response.status_code, response.json()["code"]) == (
            403,
            "source_not_allowed",
        )
