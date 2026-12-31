"""Tests for the portal app - :func:`whygraph.portal.app.create_portal_app`.

Each test drives a ``TestClient`` at ``http://127.0.0.1:<port>`` (the
guard's ``Host`` allowlist rejects Starlette's default ``testserver``),
with an isolated data dir and one shared folder holding throwaway git
repos. The MCP transport has its own module, ``test_portal_mcp.py``.
"""

from __future__ import annotations

import atexit
import functools
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from importlib.metadata import version as package_version
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from urllib.parse import parse_qs, urlencode, urlsplit

import anyio
import httpx
import pytest
from alembic import command
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from click.testing import CliRunner
from fastapi import Depends
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import col, select

from conftest import HeaderIdentity, build_fake_codegraph_db, builtin_org_id
from github_fake import (
    FakeGitHub,
    FakeRepo,
    _make_handler,
    create_bare_repo,
    push_commit,
)
from whygraph.core.config import Config
from whygraph.core.context import ProjectContext, is_strict, use_project
from whygraph.db import bootstrap, ensure_initialized
from whygraph.db import engine as db_engine
from whygraph.hooks import managed_hook_names
from whygraph.portal import db as portal_db
from whygraph.portal import repos as portal_repos
from whygraph.portal.app import PortalStartupError, create_portal_app
from whygraph.portal.authz import OrgAccess, Role
from whygraph.portal.config_layers import save_layer
from whygraph.portal.deps import (
    IdentityResolver,
    PortalState,
    current_org,
    current_user,
    load_org_access,
)
from whygraph.portal.github_app import APP_ENV_VARS
from whygraph.portal.github_auth import GitHubAuthConfig, GitHubOAuth
from whygraph.portal.agent_endpoint import AgentEndpointDispatcher
from whygraph.portal.codegraph_host import CodeGraphDispatcher
from whygraph.portal.mcp_mount import McpDispatcher
from whygraph.portal.models import Project, ScanRun, User
from whygraph.portal.orgs import add_member, create_org
from whygraph.portal.paths import project_db_path
from whygraph.portal.platform_routes import default_client_name
from whygraph.portal.runner import ScanRunner
from whygraph.portal.security import PortalGuard, build_origins
from whygraph.serve import chat as serve_chat
from whygraph.services.codegraph import GUARD_STAMP_RELPATH
from whygraph.services.codegraph.bootstrap import GUARD_VERSION
from whygraph.services.github import GitHubError, RepoAccessError
from whygraph.services.llm.chat import TextDelta, TurnDone

PORT = 8765
BASE_URL = f"http://127.0.0.1:{PORT}"
CLIENT_HEADER = {"X-WhyGraph-Client": "1"}
FAKE_SCAN = Path(__file__).parent / "fixtures" / "fake_scan.py"

_NODES = [
    {
        "id": "n_file",
        "kind": "file",
        "name": "sample.py",
        "qualified_name": "sample.py",
        "file_path": "sample.py",
        "language": "python",
        "start_line": 1,
        "end_line": 3,
        "docstring": None,
        "signature": None,
    },
    {
        "id": "n_fn",
        "kind": "function",
        "name": "fn",
        "qualified_name": "sample.fn",
        "file_path": "sample.py",
        "language": "python",
        "start_line": 1,
        "end_line": 3,
        "docstring": None,
        "signature": "def fn()",
    },
]
_EDGES = [("n_file", "n_fn", "contains")]


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


_REPO_TEMPLATE: dict[str, Path] = {}
"""The per-process repo :func:`make_repo` copies (built once: eight ``git`` runs)."""


def make_repo(parent: Path, name: str, *, remote: str | None = None) -> Path:
    """A git repo with ``sample.py`` committed across two commits.

    Copied from a template built once per process, as
    ``test_portal_tenancy``'s marked repos are, so every copy has the same
    commits.
    """
    if "repo" not in _REPO_TEMPLATE:
        holder = Path(tempfile.mkdtemp(prefix="whygraph-repo-"))
        atexit.register(shutil.rmtree, holder, True)
        _REPO_TEMPLATE["repo"] = _build_repo(holder / "repo")
    root = parent / name
    root.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_REPO_TEMPLATE["repo"], root, symlinks=True)
    if remote:
        _git(root, "remote", "add", "origin", remote)
    return Path(os.path.realpath(root))


_NO_MAINTENANCE = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")
"""For a template's commits: no detached auto-maintenance writing into it mid-copy."""


def _build_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tester@example.com")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "sample.py").write_text("line one\nline two\n")
    _git(root, "add", "sample.py")
    _git(root, *_NO_MAINTENANCE, "commit", "-q", "-m", "first commit")
    (root / "sample.py").write_text("line one\nline two\nline three\n")
    _git(root, "add", "sample.py")
    _git(root, *_NO_MAINTENANCE, "commit", "-q", "-m", "second commit")
    return root


def history_db(slug: str, org: str = "local") -> Path:
    """The data-dir WhyGraph DB the portal forces for project ``org/slug``."""
    return project_db_path(portal_db.data_dir(), org, slug)


def manual_ctx(root: Path, slug: str, org: str = "local") -> ProjectContext:
    """A context over project ``org/slug``'s forced DB paths, for seeding test data.

    The WhyGraph DB is the project's data-dir history DB (under the
    ``$WHYGRAPH_DATA`` the test set), the index the repo's ``.codegraph/``:
    pass the row's real slug, and its org in production.
    """
    return ProjectContext(
        slug=slug,
        root=root,
        config=Config(
            whygraph_db=history_db(slug, org),
            codegraph_db=root / ".codegraph" / "codegraph.db",
        ),
    )


def seed_history(
    root: Path | None,
    slug: str,
    identity: dict | None = None,
    *,
    org: str = "local",
    source: str = "local",
    revision: str = "head",
) -> Path:
    """Seed project ``org/slug``'s kept history: a migrated DB plus a matching sidecar.

    What a removed project leaves in the data dir, so the next add of the
    same repository re-attaches it (without the sidecar the directory is
    foreign and the add takes ``<slug>-2``). ``identity`` defaults to a
    local checkout without an ``origin``: ``{"path": <root>}``.

    Returns
    -------
    Path
        The history DB.
    """
    from whygraph.portal.history import write_sidecar

    if identity is None:
        assert root is not None
        identity = {"path": str(root)}
    db = history_db(slug, org)
    stored = (
        f"repos/{org}/{slug}" if source == "github" else str(root) if root else None
    )
    assert write_sidecar(portal_db.data_dir(), org, slug, source, identity, stored)
    ctx = ProjectContext(
        slug=slug,
        root=root or db.parent,
        config=Config(whygraph_db=db, codegraph_db=db.parent / "codegraph.db"),
    )
    with use_project(ctx):
        command.upgrade(bootstrap.alembic_config(), revision)
    db_engine._reset_engine()
    return db


def seed_codegraph(root: Path) -> None:
    """A CodeGraph index, stamped as built behind the symbolic-link guard."""
    (root / ".codegraph").mkdir(exist_ok=True)
    build_fake_codegraph_db(
        root / ".codegraph" / "codegraph.db", nodes=_NODES, edges=_EDGES
    )
    (root / GUARD_STAMP_RELPATH).write_text(GUARD_VERSION + "\n")


@pytest.fixture
def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, portal_database: str
) -> SimpleNamespace:
    """An isolated data dir and portal DB, one shared folder, no ambient keys."""
    data = tmp_path / "data"
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setenv("WHYGRAPH_DATA", str(data))
    monkeypatch.setenv("WHYGRAPH_SHARED_FOLDERS", str(shared))
    for var in (
        "WHYGRAPH_MODE",
        "WHYGRAPH_DEV_ORIGINS",
        "WHYGRAPH_CONFIG_JSON",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("whygraph.serve.app._STATIC_DIR", tmp_path / "nostatic")
    # A scan the portal queues on its own (a first Initialize's, an
    # import's) runs the fake scanner, never the real one; the runner tests'
    # `scanner` fixture replaces it with a recording one.
    monkeypatch.setenv(
        "WHYGRAPH_SCAN_CMD", shlex.join([sys.executable, str(FAKE_SCAN)])
    )
    # No real `codegraph serve --mcp` is ever started (nor pre-warmed): the
    # CodeGraph bridge tests point this at their fake.
    monkeypatch.setenv("WHYGRAPH_CODEGRAPH_CMD", str(tmp_path / "no-codegraph"))
    portal_db._reset_engine()
    return SimpleNamespace(
        data=data, shared=Path(os.path.realpath(shared)), tmp=tmp_path
    )


@contextmanager
def portal_client(
    port: int = PORT,
    *,
    instance_lock: bool = True,
    identity: IdentityResolver | None = None,
) -> Iterator[TestClient]:
    app = create_portal_app(port=port, instance_lock=instance_lock, identity=identity)
    with TestClient(
        app, base_url=f"http://127.0.0.1:{port}", headers=CLIENT_HEADER
    ) as client:
        yield client


PROD_DOMAIN = "whygraph.localhost"
PROD_BASE = f"http://{PROD_DOMAIN}:{PORT}"
PROD_CLIENT = ("203.0.113.5", 1)
GITHUB_CLIENT_ID = "test-client-id"
GITHUB_CLIENT_SECRET = "test-client-secret"
GITHUB_FAKE_URL = "http://127.0.0.1:9"
"""Where ``production_env`` points GitHub: a port nothing listens on."""


@pytest.fixture
def production_env(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """``env`` for a production portal at :data:`PROD_BASE` (M2c plan section 5.1).

    Both GitHub apps are configured, as production requires (M2d-2 plan
    section 0.2 #9): the OAuth App and the GitHub App (the five
    ``WHYGRAPH_GITHUB_APP_*`` variables, the private key from
    :func:`github_app_private_key`), all pointing at :data:`GITHUB_FAKE_URL`.
    """
    monkeypatch.setenv("WHYGRAPH_MODE", "production")
    monkeypatch.setenv("WHYGRAPH_BASE_URL", PROD_BASE)
    for var in ("WHYGRAPH_SHARED_FOLDERS", "WHYGRAPH_TRUSTED_PROXIES"):
        monkeypatch.delenv(var, raising=False)
    secret_file = env.tmp / "github-oauth-secret"
    secret_file.write_text(GITHUB_CLIENT_SECRET + "\n")
    monkeypatch.setenv("WHYGRAPH_GITHUB_OAUTH_CLIENT_ID", GITHUB_CLIENT_ID)
    monkeypatch.setenv("WHYGRAPH_GITHUB_OAUTH_CLIENT_SECRET_FILE", str(secret_file))
    monkeypatch.setenv("WHYGRAPH_GITHUB_URL", GITHUB_FAKE_URL)
    monkeypatch.setenv("WHYGRAPH_GITHUB_API_URL", GITHUB_FAKE_URL + "/api/v3")
    app_secret = env.tmp / "github-app-secret"
    app_secret.write_text(GITHUB_APP_CLIENT_SECRET + "\n")
    app_key = env.tmp / "github-app-key.pem"
    app_key.write_bytes(
        github_app_private_key().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    hook_secret = env.tmp / "github-webhook-secret"
    hook_secret.write_text(GITHUB_WEBHOOK_SECRET + "\n")
    for var, value in zip(
        APP_ENV_VARS,
        (GITHUB_APP_SLUG, GITHUB_APP_CLIENT_ID, app_secret, app_key, hook_secret),
        strict=True,
    ):
        monkeypatch.setenv(var, str(value))
    return env


@pytest.fixture
def github_fake(
    production_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> FakeGitHub:
    """A :class:`FakeGitHub` wired into every production portal started after it.

    The portal's ``GitHubOAuth`` is built with ``httpx.MockTransport`` over
    the fake's handler, so nothing reaches the network; the fake is
    configured with ``production_env``'s client id / secret and the
    callback ``<base>/auth/github``. Request it before the portal starts
    (``prod_portal()``), then drive it (``add_user``, ``force``, ...).
    """
    fake = FakeGitHub(
        GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, f"{PROD_BASE}/auth/github"
    )

    def build(config: GitHubAuthConfig) -> GitHubOAuth:
        return GitHubOAuth(config, transport=httpx.MockTransport(fake.handle))

    monkeypatch.setattr("whygraph.portal.app.GitHubOAuth", build)
    return fake


GITHUB_APP_CLIENT_ID = "Iv1.test-app"
GITHUB_APP_CLIENT_SECRET = "test-app-client-secret"
GITHUB_APP_SLUG = "whygraph-test"
GITHUB_WEBHOOK_SECRET = "test-webhook-secret-of-at-least-32-chars"


@functools.cache
def github_app_private_key() -> rsa.RSAPrivateKey:
    """The GitHub App's private key for the whole run (RSA generation is slow-ish).

    A cached function rather than only a fixture, so ``production_env``
    needs no fixture that a module importing it would also have to import.
    """
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def github_app_key() -> rsa.RSAPrivateKey:
    """:func:`github_app_private_key` as a fixture."""
    return github_app_private_key()


@dataclass
class GitServer:
    """A :class:`FakeGitHub` served on ``127.0.0.1:<port>`` (``github_git_server``).

    Attributes
    ----------
    fake : FakeGitHub
        The fake, with the GitHub App enabled (client id
        :data:`GITHUB_APP_CLIENT_ID`, the ``github_app_key`` public half).
        Its API also answers through ``httpx.MockTransport(fake.handle)``.
    url : str
        ``http://127.0.0.1:<port>`` - the web root git clones from.
    repos_dir : Path
        Where the fixture's bare repositories live.
    """

    fake: FakeGitHub
    url: str
    repos_dir: Path

    def add_repo(
        self,
        id: int,  # noqa: A002
        full_name: str,
        installation: int | None,
        *,
        default_branch: str = "main",
        readers: dict[str, dict[str, bool]] | None = None,
        public: bool = False,
        files: dict[str, str] | None = None,
    ) -> FakeRepo:
        """Create a bare repo with one commit and register it with the fake."""
        path = self.repos_dir / f"{full_name}.git"
        create_bare_repo(path, default_branch=default_branch, files=files)
        return self.fake.add_repo(
            id,
            full_name,
            installation,
            default_branch=default_branch,
            readers=readers,
            public=public,
            path=path,
        )

    def commit(
        self,
        full_name: str,
        *,
        branch: str | None = None,
        files: dict[str, str] | None = None,
        message: str = "Update",
    ) -> str:
        """Add a commit to a fixture repo (default: its default branch); return the SHA."""
        repo = next(r for r in self.fake.repos.values() if r.full_name == full_name)
        assert repo.path is not None
        return push_commit(
            repo.path,
            branch=branch or repo.default_branch,
            files=files,
            message=message,
        )

    def clone_url(self, full_name: str) -> str:
        """``<url>/<full_name>.git``, as the portal derives it."""
        return f"{self.url}/{full_name}.git"


@pytest.fixture
def github_git_server(
    tmp_path: Path, github_app_key: rsa.RSAPrivateKey
) -> Iterator[GitServer]:
    """The fake GitHub on a real socket, serving fixture repos over dumb HTTP.

    The same handler as the out-of-process fake, in a ``ThreadingHTTPServer``
    thread on ``127.0.0.1:0``. Add repositories with
    :meth:`GitServer.add_repo` and commits with :meth:`GitServer.commit`.
    """
    fake = FakeGitHub(
        GITHUB_CLIENT_ID,
        GITHUB_CLIENT_SECRET,
        f"{PROD_BASE}/auth/github",
        app_client_id=GITHUB_APP_CLIENT_ID,
        app_client_secret=GITHUB_APP_CLIENT_SECRET,
        app_callback=f"{PROD_BASE}/auth/github-app",
        app_public_key=github_app_key.public_key(),
        app_slug=GITHUB_APP_SLUG,
        webhook_secret=GITHUB_WEBHOOK_SECRET,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(fake))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield GitServer(
            fake=fake,
            url=f"http://127.0.0.1:{server.server_address[1]}",
            repos_dir=tmp_path / "github-repos",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@contextmanager
def prod_portal(
    base_url: str = PROD_BASE,
    *,
    client: tuple[str, int] = PROD_CLIENT,
    instance_lock: bool = True,
    identity: IdentityResolver | None = None,
) -> Iterator[TestClient]:
    """A production portal client on a real host name (so the cookie jar works).

    No identity is injected by default, so ``SessionIdentity`` runs.
    """
    app = create_portal_app(port=PORT, instance_lock=instance_lock, identity=identity)
    with TestClient(
        app, base_url=base_url, headers=CLIENT_HEADER, client=client
    ) as test_client:
        yield test_client


def at(slug: str | None = None, base: str = PROD_BASE) -> str:
    """The URL prefix of an org host (``None``: the base host)."""
    if slug is None:
        return base
    scheme, rest = base.split("://", 1)
    return f"{scheme}://{slug}.{rest}"


def signed_in(client: TestClient, user_id: int, domain: str = PROD_DOMAIN) -> str:
    """Sign ``user_id`` in on ``client`` with a real session; return the token.

    The session row is made directly, so a test can sign a user in that has
    no password and on a portal whose bootstrap is still pending. Tests of
    the sign-in route itself use :func:`log_in`.
    """
    from whygraph.portal import sessions

    with portal_db.get_session() as session:
        token = sessions.create_session(session, user_id, "pytest")
    client.cookies.set("whygraph_session", token, domain=domain)
    return token


def admin_signed_in(client: TestClient, user_id: int) -> str:
    """Give ``client`` an admin session for ``user_id``; return the token.

    Like :func:`signed_in`, the ``kind="admin"`` row is made directly and
    unpaired. The cookie is set under the name the portal's base URL scheme
    uses (``__Host-whygraph_admin`` on https, ``whygraph_admin`` on http) for
    the base host. httpx's jar is liberal about host-only cookies, so it
    also sends this one to org hosts: a test of host-only behaviour asserts
    on the ``Set-Cookie`` header, not on what the jar sends.
    """
    from whygraph.portal import sessions

    base = client.app.state.portal.base_url
    with portal_db.get_session() as session:
        token = sessions.create_session(session, user_id, "pytest", kind="admin")
    client.cookies.set(sessions.admin_cookie_name(base), token, domain=base.host)
    return token


def admin_request(
    client: TestClient,
    method: str,
    path: str,
    body: dict | None = None,
    *,
    user_id: int | None = None,
) -> httpx.Response:
    """Call an ``/api/admin`` route on the base host with a fresh admin session.

    ``user_id`` defaults to the first instance admin (the one who claimed
    the instance). The admin cookie is dropped afterwards, so whatever
    everyday session ``client`` held is all that is left.
    """
    from whygraph.portal import sessions

    if user_id is None:
        with portal_db.get_session() as session:
            user_id = session.exec(
                select(User.id)
                .where(col(User.is_instance_admin).is_(True))
                .order_by(col(User.id))
            ).first()
        assert user_id is not None, "no instance admin"
    base = client.app.state.portal.base_url
    admin_signed_in(client, user_id)
    try:
        return client.request(method, at() + path, json=body)
    finally:
        client.cookies.delete(sessions.admin_cookie_name(base), domain=base.host)


PROD_PASSWORD = "correct horse battery staple"
"""A password that passes production's rules (15+ chars, not blocklisted)."""


def claim_instance(
    client: TestClient,
    email: str = "ada@example.com",
    *,
    display_name: str = "Ada",
    password: str = PROD_PASSWORD,
) -> dict:
    """Claim a fresh production instance; ``client`` is left signed in as the admin.

    The bootstrap starts an **admin** session (the admin cookie), never an
    everyday one: a password account has none (plan 59 D4).
    """
    secret = client.app.state.portal.bootstrap_secret
    response = client.post(
        at() + "/api/auth/bootstrap",
        json={
            "secret": secret,
            "email": email,
            "display_name": display_name,
            "password": password,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def log_in(
    client: TestClient, email: str, password: str = PROD_PASSWORD, **extra
) -> httpx.Response:
    """Sign in through the real ``POST /api/auth/admin/login`` on the base host.

    The only password sign-in (plan 59 D4): on success ``client`` holds an
    **admin** session (the admin cookie), never an everyday one.
    """
    return client.post(
        at() + "/api/auth/admin/login",
        json={"email": email, "password": password, **extra},
    )


def github_sign_in(
    client: TestClient, login: str, *, next: str | None = None, admin: bool = False
) -> httpx.Response:
    """Sign ``login`` in through the real GitHub routes and the fake GitHub.

    ``POST /api/auth/github/start`` (asserted ``200``), then the fake's
    authorize step with ``login=`` (asserted ``302``) - sent through the
    portal's own :class:`GitHubOAuth`, so it reaches the ``github_fake``
    fixture, which the test must request - then ``POST
    /api/auth/github/callback`` with the redirect's ``code`` and ``state``
    and the browser's ``whygraph_oauth`` cookie. With ``admin=True`` the
    flow starts at ``POST /api/auth/github/admin/start``: the admin panel's
    sign-in, which starts an admin session (plan 59 section 4.2).

    Returns
    -------
    httpx.Response
        The callback's response, **unchecked**: on success ``200`` with
        ``{"redirect": ...}`` and the session cookie (``client`` is then
        signed in as ``login``); a refusal (``nofa``, a disabled account,
        a forced GitHub failure) is the error response.
    """
    path = "/api/auth/github/admin/start" if admin else "/api/auth/github/start"
    start = client.post(at() + path, json={"next": next})
    assert start.status_code == 200, start.text
    github = client.app.state.portal.github
    authorize = github._request(
        "GET", start.json()["authorize_url"] + "&" + urlencode({"login": login})
    )
    assert authorize.status_code == 302, authorize.text
    query = parse_qs(urlsplit(authorize.headers["location"]).query)
    return client.post(
        at() + "/api/auth/github/callback",
        json={"code": query["code"][0], "state": query["state"][0]},
    )


def github_admin(client: TestClient, login: str) -> str:
    """Make ``login`` a GitHub instance admin, signed in with an everyday session.

    Signs ``login`` in through :func:`github_sign_in` (asserted ``200``; the
    ``github_fake`` fixture must know the login), then sets
    ``is_instance_admin`` on the row directly. The client holds the
    everyday session, as a GitHub admin on an org host does (plan 59 D2);
    the admin panel needs an admin session on top (:func:`admin_signed_in`
    or ``github_sign_in(..., admin=True)``). Returns the uid.
    """
    response = github_sign_in(client, login)
    assert response.status_code == 200, response.text
    with portal_db.get_session() as session:
        user = session.exec(select(User).where(User.github_login == login)).one()
        user.is_instance_admin = True
        session.add(user)
        return user.uid


def grant_reader(client: TestClient, admin: str, org_slug: str) -> dict:
    """Open ``org_slug`` read-only for the instance admin ``admin`` (a uid).

    Calls the real ``POST /api/admin/orgs/{slug}/reader-grant`` (asserted
    ``200``) with a fresh admin session of ``admin`` (plan 59 section 4.4):
    the grant then lets ``admin``'s **everyday** session read the org for
    60 minutes. Whatever admin cookie ``client`` held before is put back,
    so the helper never changes who the client is in the admin panel.
    Returns the grant (``{"id", "org_url", "expires_at"}``).
    """
    from whygraph.portal import sessions

    base = client.app.state.portal.base_url
    name = sessions.admin_cookie_name(base)
    before = client.cookies.get(name, domain=base.host)
    with portal_db.get_session() as session:
        user_id = session.exec(select(User.id).where(User.uid == admin)).one()
    admin_signed_in(client, user_id)
    try:
        response = client.post(at() + f"/api/admin/orgs/{org_slug}/reader-grant")
    finally:
        client.cookies.delete(name, domain=base.host)
        if before is not None:
            client.cookies.set(name, before, domain=base.host)
    assert response.status_code == 200, response.text
    return response.json()


def uid_of_login(login: str) -> str:
    """The stable uid of the GitHub account currently holding ``login``."""
    with portal_db.get_session() as session:
        return session.exec(select(User.uid).where(User.github_login == login)).one()


def password_user(
    email: str,
    password: str = PROD_PASSWORD,
    *,
    admin: bool = False,
    display_name: str | None = None,
) -> str:
    """Insert an email + password account directly; return its uid.

    The M2c-era state M2d-1 keeps valid (no route creates one any more),
    for tests of the password paths. ``display_name`` defaults to the
    email's local part, capitalized.
    """
    from whygraph.portal.passwords import hash_password

    email = email.strip().lower()
    user = User(
        display_name=display_name or email.partition("@")[0].capitalize(),
        email=email,
        password_hash=hash_password(password),
        is_instance_admin=admin,
    )
    with portal_db.get_session() as session:
        session.add(user)
        session.flush()
        return user.uid


@pytest.fixture
def client(env: SimpleNamespace) -> Iterator[TestClient]:
    with portal_client() as c:
        yield c


@pytest.fixture
def ready(client: TestClient) -> TestClient:
    """A portal past first-run setup."""
    response = client.post("/api/portal/setup", json={"display_name": "Tess"})
    assert response.status_code == 201, response.text
    return client


def add_local(client: TestClient, root: Path, **extra) -> dict:
    response = client.post(
        "/api/projects", json={"source": "local", "path": str(root), **extra}
    )
    assert response.status_code == 201, response.text
    return response.json()


def init_project(client: TestClient, slug: str, **body) -> dict:
    """``POST /init`` (asserted ``200``); waits for the first scan it queued, if any."""
    response = client.post(f"/api/projects/{slug}/init", json={"agents": [], **body})
    assert response.status_code == 200, response.text
    out = response.json()
    if out.get("initial_run_id") is not None:
        wait_scan(client, f"/api/projects/{slug}", out["initial_run_id"])
    return out


RUN_ENDED = frozenset({"ok", "failed", "cancelled", "interrupted"})


def wait_scan(
    client: TestClient, project_url: str, run_id: int, timeout: float = 30.0
) -> dict:
    """Poll ``GET <project_url>/scans/<run_id>`` until the run ended; the run."""
    deadline = time.monotonic() + timeout
    while True:
        response = client.get(f"{project_url}/scans/{run_id}")
        assert response.status_code == 200, response.text
        run = response.json()
        if run["status"] in RUN_ENDED:
            return run
        assert time.monotonic() < deadline, f"run {run_id} did not end: {run}"
        time.sleep(0.03)


def initialized_repo(client: TestClient, env: SimpleNamespace, name: str) -> Path:
    root = make_repo(env.shared, name)
    seed_codegraph(root)
    slug = add_local(client, root)["project"]["slug"]
    assert init_project(client, slug)["initialized"] is True
    return root


# ---------------------------------------------------------------------------
# Setup, lifespan, degraded mode
# ---------------------------------------------------------------------------


def test_state_file_sharing_comes_from_start_up(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.core import mounts

    client.app.state.portal.file_sharing = "fuse.grpcfuse"

    def boom(*a: object, **k: object) -> str:
        raise AssertionError("the state route must not probe the mount table")

    monkeypatch.setattr(mounts, "mount_fstype", boom)
    for _ in range(2):
        assert client.get("/api/portal/state").json()["file_sharing"] == "fuse.grpcfuse"


def test_setup_flow(client: TestClient, env: SimpleNamespace) -> None:
    from whygraph.core.mounts import mount_fstype

    state = client.get("/api/portal/state").json()
    # Checks are off in tests: the block is null until the loop ticks, then
    # the disabled block; either way, never an enabled one.
    update = state.pop("update")
    assert update is None or update["enabled"] is False
    assert state == {
        "mode": "local",
        "setup_complete": False,
        "user": None,
        "org": None,
        "port": PORT,
        "shared_folders": [str(env.shared)],
        "version": package_version("whygraph"),  # what `whygraph version` prints
        "port_change": None,
        # The banners' spend figures (M2f-2 section 4.12): none before setup
        "usage": None,
        # The machine name the platform link page prefills (M2e section 4.8)
        "hostname": default_client_name(),
        # The first shared folder's filesystem, probed once at start-up
        # (``ext4`` and the like on Linux, ``None`` elsewhere)
        "file_sharing": mount_fstype(env.shared),
        # Counts only: no `codegraph` on the test PATH
        "codegraph": {"available": False, "live": 0},
    }
    assert client.get("/api/projects").json() == {
        "error": "setup required",
        "code": "setup_required",
    }

    assert (
        client.post("/api/portal/setup", json={"display_name": " "}).status_code == 422
    )
    created = client.post("/api/portal/setup", json={"display_name": "Tess"})
    assert created.status_code == 201
    assert created.json()["user"]["display_name"] == "Tess"

    state = client.get("/api/portal/state").json()
    assert state["setup_complete"] is True
    assert state["user"]["display_name"] == "Tess"
    assert state["user"]["role"] == "owner"  # the built-in org's membership
    assert state["org"] == {
        "slug": "local",
        "name": "Local",
        "role": "owner",
        "default_project_role": "contributor",
    }
    assert client.get("/api/projects").json() == {"projects": []}
    again = client.post("/api/portal/setup", json={"display_name": "Other"})
    assert again.status_code == 409


def test_mode_is_stored_at_first_start_not_at_setup(env: SimpleNamespace) -> None:
    from whygraph.portal.models import Setting

    with portal_client():
        pass
    with portal_db.get_session() as session:
        assert session.get(Setting, 1).mode == "local"


def test_the_builtin_org_is_seeded_at_start_and_setup_makes_its_owner(
    env: SimpleNamespace,
) -> None:
    from whygraph.portal.models import Membership, Organization, Setting, User

    with portal_client() as client:
        state = client.app.state.portal
        with portal_db.get_session() as session:
            builtin = session.get(Setting, 1).builtin_org_id
            (org,) = session.exec(select(Organization)).all()
            org_id = org.id
            assert (org.slug, org.name) == ("local", "Local")
        assert builtin == org_id == state.builtin_org_id
        assert state.builtin_org_slug == "local"
        created = client.post("/api/portal/setup", json={"display_name": "Tess"})
        assert created.status_code == 201
        assert created.json()["user"]["role"] == "owner"
    with portal_db.get_session() as session:
        user_id = session.exec(select(User.id)).one()
        assert [
            (m.org_id, m.user_id, m.role) for m in session.exec(select(Membership))
        ] == [(org_id, user_id, "owner")]
    # A restart reuses the org: never a second built-in one.
    with portal_client() as client:
        assert client.app.state.portal.builtin_org_id == org_id
    with portal_db.get_session() as session:
        assert len(session.exec(select(Organization)).all()) == 1


def _recorded_prunes(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Replace the portal's prune of old GitHub-only runs with a recorder."""
    from whygraph.portal import app as app_mod

    calls: list[Path] = []

    def prune(base: Path) -> int:
        calls.append(base)
        if len(calls) == 1:
            raise RuntimeError("the loop must survive this")
        return 3

    monkeypatch.setattr(app_mod, "prune_forge_runs", prune)
    monkeypatch.setattr(app_mod, "FORGE_PRUNE_EVERY_SEC", 0.05)
    return calls


def test_a_local_portal_prunes_old_github_only_runs(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At start, then again after the interval; a failed pass is not fatal (plan 84)."""
    calls = _recorded_prunes(monkeypatch)
    with portal_client() as client:
        deadline = time.monotonic() + 10
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert client.get("/api/portal/state").status_code == 200
    assert len(calls) >= 2 and set(calls) == {env.data}


def test_a_degraded_portal_prunes_no_runs(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _recorded_prunes(monkeypatch)

    def _boom() -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(portal_db, "ensure_initialized", _boom)
    with portal_client() as client:
        assert client.app.state.portal.degraded is not None
        time.sleep(0.3)
    assert calls == []


def test_a_production_portal_prunes_no_runs(
    production_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production's Dashboard counts runs for each day: nothing is removed there."""
    calls = _recorded_prunes(monkeypatch)
    with prod_portal() as client:
        assert client.app.state.portal.mode == "production"
        time.sleep(0.3)
    assert calls == []


def test_setup_is_404_without_a_builtin_org(production_env: SimpleNamespace) -> None:
    """A production portal: no built-in org, so no unauthenticated setup."""
    from whygraph.portal.models import Organization, User

    with prod_portal() as client:
        state = client.app.state.portal
        assert state.mode == "production"
        assert state.builtin_org_id is None and state.builtin_org_slug is None
        response = client.post("/api/portal/setup", json={"display_name": "Eve"})
        assert response.status_code == 404
    with portal_db.get_session() as session:
        assert session.exec(select(User)).all() == []
        assert session.exec(select(Organization)).all() == []


def test_a_mode_change_refuses_to_start(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHYGRAPH_MODE", "local")
    with portal_client():
        pass
    monkeypatch.setenv("WHYGRAPH_MODE", "production")
    with pytest.raises(PortalStartupError, match="cannot be changed"):
        with portal_client():
            pass


def test_strict_mode_is_on_for_the_lifespan_only(env: SimpleNamespace) -> None:
    assert is_strict() is False
    with portal_client() as client:
        assert is_strict() is True
        state = client.app.state.portal
        assert not state.shutdown_event.is_set()
    assert is_strict() is False
    # Exit ends open streams and releases the MCP session manager.
    assert state.shutdown_event.is_set()
    assert state.session_manager is None


def test_a_failing_portal_migration_serves_a_degraded_app(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom() -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(portal_db, "ensure_initialized", _boom)
    with portal_client() as client:
        state = client.get("/api/portal/state")
        assert state.status_code == 200
        assert "disk on fire" in state.json()["error"]
        assert client.get("/api/projects").status_code == 503
        # A degraded local portal starts no CodeGraph child.
        assert client.app.state.portal.codegraph_host is None
        assert client.post("/mcp/demo/code", json={}).status_code == 503
        assert (
            client.post("/api/portal/setup", json={"display_name": "x"}).status_code
            == 503
        )


def test_a_slow_repo_path_check_does_not_block_the_event_loop(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 65 step 7: ``require_initialized`` checks the repo off the loop."""
    from whygraph.portal import deps

    with portal_client() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        initialized_repo(client, env, "demo")
        monkeypatch.setattr(deps, "checked_db_paths", lambda project: time.sleep(2))
        slow = threading.Thread(
            target=lambda: client.get("/api/projects/demo/overview"), daemon=True
        )
        slow.start()
        time.sleep(0.3)
        started = time.monotonic()
        assert client.get("/api/portal/state").status_code == 200
        assert time.monotonic() - started < 1.0
        slow.join(10)


def test_the_instance_lock_keeps_a_second_portal_off_the_database(
    env: SimpleNamespace,
) -> None:
    with portal_client() as first:
        assert first.app.state.portal.instance_lock.is_held()
        with portal_client(8766) as second:
            state = second.app.state.portal
            assert state.degraded is not None
            assert (
                "another WhyGraph portal is already using this database"
                in (second.get("/api/portal/state").json()["error"])
            )
            assert second.get("/api/projects").status_code == 503
            assert not state.instance_lock.is_held()
        assert "error" not in first.get("/api/portal/state").json()
    # Both released theirs: the next portal takes the lock and serves.
    with portal_client() as third:
        assert third.app.state.portal.degraded is None
        assert third.app.state.portal.instance_lock.is_held()


def test_a_failed_start_releases_the_instance_lock(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHYGRAPH_MODE", "local")
    with portal_client():
        pass
    monkeypatch.setenv("WHYGRAPH_MODE", "production")
    with pytest.raises(PortalStartupError):  # raised after the lock was taken
        with portal_client():
            pass
    monkeypatch.setenv("WHYGRAPH_MODE", "local")
    with portal_client() as client:
        assert client.app.state.portal.degraded is None


def test_an_unreachable_database_fails_the_start(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv(
        "WHYGRAPH_DATABASE_URL", f"postgresql://u:pw@127.0.0.1:{port}/whygraph"
    )
    monkeypatch.setenv("WHYGRAPH_DATABASE_WAIT_SEC", "0.5")
    app = create_portal_app(port=PORT)
    with pytest.raises(portal_db.PortalDatabaseUnreachable):
        with TestClient(app, base_url=BASE_URL, headers=CLIENT_HEADER):
            pass
    error = app.state.portal.startup_error
    assert isinstance(error, portal_db.PortalDatabaseUnreachable)
    assert error.target == f"127.0.0.1:{port}/whygraph"


def test_a_lost_instance_lock_shuts_the_portal_down(env: SimpleNamespace) -> None:
    import threading

    lost = threading.Event()
    app = create_portal_app(port=PORT)
    state = app.state.portal
    state.lock_check_interval = 0.05
    state.on_lock_lost = lost.set
    with TestClient(app, base_url=BASE_URL, headers=CLIENT_HEADER):
        assert not lost.wait(0.3)  # healthy: the check keeps passing
        with portal_db.get_engine().connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_locks "
                    "WHERE locktype = 'advisory' AND database = (SELECT oid FROM "
                    "pg_database WHERE datname = current_database())"
                )
            )
        assert lost.wait(5)


def test_the_portal_server_registers_itself_for_a_lock_loss(
    env: SimpleNamespace,
) -> None:
    import uvicorn

    from whygraph.portal.app import PortalServer

    app = create_portal_app(port=PORT)
    server = PortalServer(uvicorn.Config(app), app)
    assert app.state.portal.server is server


def test_stale_running_runs_are_marked_interrupted_at_start(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    add_local(ready, root)
    with portal_db.get_session() as session:
        project = session.exec(select(Project)).one()
        session.add(ScanRun(project_id=project.id, trigger="manual", status="running"))
    # A second app on the same database while `ready` still runs: no lock.
    with portal_client(instance_lock=False):
        pass
    with portal_db.get_session() as session:
        assert session.exec(select(ScanRun)).one().status == "interrupted"


# ---------------------------------------------------------------------------
# The guard: Host / Origin / Sec-Fetch-Site / custom header
# ---------------------------------------------------------------------------


def test_every_api_request_needs_the_client_header(ready: TestClient) -> None:
    bare = {"X-WhyGraph-Client": ""}
    # A cross-origin fetch POST without the custom header ...
    assert ready.post("/api/projects", json={}, headers=bare).status_code == 403
    # ... and an <img>-style cross-site GET that would run an LLM backfill.
    response = ready.get("/api/projects/demo/history?path=a.py", headers=bare)
    assert response.status_code == 403
    assert response.json() == {"error": "missing x-whygraph-client header"}
    assert ready.get("/api/portal/state", headers=bare).status_code == 403


@pytest.mark.parametrize(
    "path", ["/api/portal/state", "/mcp/demo", "/mcp/demo/code", "/"]
)
def test_a_foreign_host_is_rejected(ready: TestClient, path: str) -> None:
    response = ready.get(path, headers={"host": "evil.example:8765"})
    assert response.status_code == 421


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://localhost:3000"},
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Origin": "https://127.0.0.1:8765"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
@pytest.mark.parametrize("path", ["/api/portal/state", "/mcp/demo", "/mcp/demo/code"])
def test_cross_origin_requests_are_rejected(
    ready: TestClient, path: str, headers: dict
) -> None:
    response = ready.post(path, headers=headers, json={})
    assert response.status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://127.0.0.1:8765"},
        {"Origin": "http://localhost:8765"},
        {"Origin": "http://[::1]:8765"},
        {"Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Site": "none"},
    ],
)
def test_same_origin_requests_pass(ready: TestClient, headers: dict) -> None:
    assert ready.get("/api/portal/state", headers=headers).status_code == 200


@pytest.mark.parametrize("host", ["localhost:8765", "[::1]:8765"])
def test_every_loopback_host_is_accepted(ready: TestClient, host: str) -> None:
    assert ready.get("/api/portal/state", headers={"host": host}).status_code == 200


def test_dev_origins_are_added(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHYGRAPH_DEV_ORIGINS", "http://localhost:5173, bogus")
    with portal_client() as client:
        ok = client.get(
            "/api/portal/state",
            headers={"Origin": "http://localhost:5173", "host": "localhost:5173"},
        )
        assert ok.status_code == 200
        state = client.app.state.portal
        assert "http://localhost:5173" in state.origins.origins
        assert "bogus" not in {o.split("//")[-1] for o in state.origins.origins}


def test_no_cors_headers_are_ever_sent(ready: TestClient) -> None:
    response = ready.options(
        "/api/projects",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers


# ---------------------------------------------------------------------------
# Identity: the org slug the guard names, load_org_access, current_org
# ---------------------------------------------------------------------------


def _seed_two_orgs() -> SimpleNamespace:
    """``local`` (alice admin), ``bravo`` (bob owner) and erin with no membership."""
    with portal_db.get_session() as session:
        local = builtin_org_id(session)
        beta = create_org(session, slug="bravo", name="Bravo")
        alice, bob, erin = (
            User(display_name=name) for name in ("Alice", "Bob", "Erin")
        )
        session.add_all([alice, bob, erin])
        session.flush()
        add_member(session, org_id=local, user_id=alice.id, role="admin")
        add_member(session, org_id=beta.id, user_id=bob.id, role="owner")
        return SimpleNamespace(
            local=local,
            beta=beta.id,
            alice=alice.id,
            bob=bob.id,
            erin=erin.id,
            uids={u.display_name.lower(): u.uid for u in (alice, bob, erin)},
        )


def _add_org_probe(client: TestClient) -> None:
    """A test-only ``GET /api/test/org`` behind :func:`current_org`."""

    async def probe(access: OrgAccess = Depends(current_org)) -> dict:
        return {
            "org_id": access.org_id,
            "org_slug": access.org_slug,
            "org_name": access.org_name,
            "role": str(access.role),
        }

    routes = client.app.router.routes
    client.app.add_api_route("/api/test/org", probe, methods=["GET"])
    routes.insert(0, routes.pop())  # ahead of the /api 404 fallback


def test_load_org_access(env: SimpleNamespace) -> None:
    orgs = _seed_two_orgs()
    assert load_org_access(orgs.alice, "local") == OrgAccess(
        org_id=orgs.local,
        org_slug="local",
        org_name="Local",
        role=Role.ADMIN,
        user_id=orgs.alice,
        default_project_role="contributor",
    )
    bob = load_org_access(orgs.bob, "bravo")
    assert bob is not None and bob.role is Role.OWNER and bob.org_id == orgs.beta
    assert load_org_access(orgs.alice, "bravo") is None  # another org's member
    assert load_org_access(orgs.bob, "local") is None
    assert load_org_access(orgs.erin, "local") is None  # no membership at all
    assert load_org_access(orgs.alice, "nope") is None  # unknown org
    assert load_org_access(orgs.alice, "Not A Slug") is None  # malformed


def test_current_org_answers_setup_required_before_not_found(
    env: SimpleNamespace,
) -> None:
    with portal_client() as client:  # LocalIdentity, before setup
        _add_org_probe(client)
        assert client.get("/api/test/org").status_code == 409
        assert client.get("/api/test/org").json() == {
            "error": "setup required",
            "code": "setup_required",
        }
    orgs = _seed_two_orgs()
    with portal_client(identity=HeaderIdentity()) as client:
        _add_org_probe(client)
        for headers in (
            {"x-test-org": "nope"},  # no principal, unknown org
            {"x-test-org": "local"},  # no principal
            {"x-test-user": "no-such-uid", "x-test-org": "local"},
        ):
            response = client.get("/api/test/org", headers=headers)
            assert response.status_code == 409, headers
            assert response.json() == {
                "error": "setup required",
                "code": "setup_required",
            }
        alice = {"x-test-user": orgs.uids["alice"]}
        erin = {"x-test-user": orgs.uids["erin"]}
        for headers in (
            alice,  # the request names no org
            {**alice, "x-test-org": "bravo"},  # not a member
            {**alice, "x-test-org": "nope"},  # no such org
            {**erin, "x-test-org": "local"},  # no membership anywhere
        ):
            response = client.get("/api/test/org", headers=headers)
            assert response.status_code == 404, headers
            assert response.json() == {"error": "not found"}, headers
        ok = client.get("/api/test/org", headers={**alice, "x-test-org": "local"})
        assert ok.json() == {
            "org_id": orgs.local,
            "org_slug": "local",
            "org_name": "Local",
            "role": "admin",
        }
        bob = {"x-test-user": orgs.uids["bob"], "x-test-org": "bravo"}
        assert client.get("/api/test/org", headers=bob).json()["role"] == "owner"


def test_local_identity_resolves_the_builtin_org_after_setup(
    ready: TestClient,
) -> None:
    _add_org_probe(ready)
    state = ready.app.state.portal
    assert ready.get("/api/test/org").json() == {
        "org_id": state.builtin_org_id,
        "org_slug": "local",
        "org_name": "Local",
        "role": "owner",
    }
    # Test headers mean nothing to the default resolver.
    other = ready.get("/api/test/org", headers={"x-test-org": "bravo"})
    assert other.json()["org_slug"] == "local"


def test_the_guard_stores_the_org_slug_and_none_when_degraded(
    tmp_path: Path,
) -> None:
    state = PortalState(port=PORT, data_dir=tmp_path, runner=ScanRunner())
    state.origins = build_origins(PORT)
    state.builtin_org_slug = "local"
    state.set_principal(None)  # no DB read
    seen: list[dict] = []

    async def app(scope, receive, send) -> None:  # noqa: ANN001
        seen.append(dict(scope["state"]))

    guard = PortalGuard(app, state=state)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/portal/state",
        "headers": [
            (b"host", f"127.0.0.1:{PORT}".encode()),
            (b"x-whygraph-client", b"1"),
        ],
    }

    async def call() -> None:
        await guard({**scope, "state": {}}, None, None)

    anyio.run(call)
    state.degraded = "portal database unavailable"
    anyio.run(call)
    assert seen == [
        {"principal": None, "org_slug": "local", "host_kind": "local"},
        {"principal": None, "org_slug": None, "host_kind": "local"},
    ]


def test_state_names_the_org_and_scopes_the_port_report(
    env: SimpleNamespace,
) -> None:
    with portal_client(identity=HeaderIdentity()) as client:
        orgs = _seed_two_orgs()

        def item(project_id: int, org_id: int) -> dict:
            return {
                "project_id": project_id,
                "org_id": org_id,
                "slug": "api",
                "root": f"/repos/{project_id}",
            }

        client.app.state.portal.port_change = {
            "port": PORT,
            "previous_port": 9999,
            "projects": [item(1, orgs.local), item(2, orgs.beta)],
            "unmounted": [item(3, orgs.beta)],
        }

        def state(**headers: str) -> dict:
            response = client.get("/api/portal/state", headers=headers)
            assert response.status_code == 200, response.text
            return response.json()

        alice = state(**{"x-test-user": orgs.uids["alice"], "x-test-org": "local"})
        assert alice["org"] == {
            "slug": "local",
            "name": "Local",
            "role": "admin",
            "default_project_role": "contributor",
        }
        assert alice["user"]["role"] == "admin"
        assert alice["port_change"] == {
            "port": PORT,
            "previous_port": 9999,
            "projects": [item(1, orgs.local)],
            "unmounted": [],
        }
        bob = state(**{"x-test-user": orgs.uids["bob"], "x-test-org": "bravo"})
        assert bob["org"] == {
            "slug": "bravo",
            "name": "Bravo",
            "role": "owner",
            "default_project_role": "contributor",
        }
        assert bob["port_change"]["projects"] == [item(2, orgs.beta)]
        assert bob["port_change"]["unmounted"] == [item(3, orgs.beta)]
        for headers in (
            {"x-test-user": orgs.uids["bob"], "x-test-org": "local"},  # not a member
            {"x-test-user": orgs.uids["erin"], "x-test-org": "local"},  # no org
            {"x-test-user": orgs.uids["alice"]},  # the request names no org
        ):
            body = state(**headers)
            assert body["setup_complete"] is True, headers
            assert body["user"]["role"] is None, headers
            assert body["org"] is None and body["port_change"] is None, headers
        nobody = state(**{"x-test-org": "local"})
        assert nobody["user"] is None and nobody["org"] is None
        assert nobody["port_change"] is None


# ---------------------------------------------------------------------------
# Routing: the current_user seam, 404s, unscoped paths
# ---------------------------------------------------------------------------


def _calls(dependant) -> Iterator:
    yield dependant.call
    for sub in dependant.dependencies:
        yield from _calls(sub)


def _api_routes(app) -> list:
    return [
        rc
        for rc in iter_route_contexts(app.routes)
        if (rc.path or "").startswith("/api") and getattr(rc, "dependant", None)
    ]


PUBLIC_AUTH_ROUTES = {
    ("/api/auth/bootstrap", "GET"),
    ("/api/auth/bootstrap", "POST"),
    ("/api/auth/github/start", "POST"),
    ("/api/auth/github/callback", "POST"),
    # The admin panel's sign-ins (plan 59 section 4.2)
    ("/api/auth/admin/login", "POST"),
    ("/api/auth/github/admin/start", "POST"),
    ("/api/auth/logout", "POST"),
    ("/api/auth/reset", "POST"),
    # A connected portal's version check and code exchange (M2e section 4.4)
    ("/api/v1/meta", "GET"),
    ("/api/connect/token", "POST"),
}
"""Production's public auth routes (M2c plan section 4.7, M2d-1 section 4.4,
M2e section 4.4): no session needed."""

_V1 = "/api/v1/projects/{slug}"

V1_ROUTES = {
    (f"{_V1}/token", "DELETE"),
    # The data routes (M2e plan section 4.5)
    (_V1, "GET"),
    (f"{_V1}/evidence", "POST"),
    (f"{_V1}/rationale", "POST"),
    (f"{_V1}/history", "GET"),
    (f"{_V1}/search", "POST"),
    (f"{_V1}/commits/{{sha}}", "GET"),
    (f"{_V1}/prs/{{number}}", "GET"),
    (f"{_V1}/issues/{{number}}", "GET"),
    (f"{_V1}/overview", "GET"),
    (f"{_V1}/plans/for", "POST"),
    (f"{_V1}/plans/{{stem}}", "GET"),
    (f"{_V1}/plans/{{stem}}/sections/{{n}}", "GET"),
    # Notes (plan 63 section 4.2): the first write route on the bearer API
    (f"{_V1}/notes", "POST"),
    (f"{_V1}/notes/for", "POST"),
    (f"{_V1}/notes/project", "GET"),
    (f"{_V1}/notes/instructions", "GET"),
    (f"{_V1}/notes/{{note_id}}", "GET"),
}
"""Production's bearer-only ``/api/v1`` project routes (M2e plan section 4.3):
org host, a connection token instead of a session. They resolve
:func:`~whygraph.portal.deps.v1_user`, never ``current_user``, so every
**session** sweep leaves them out (this module's ``current_user`` check,
``test_portal_tenancy._org_scoped_routes`` and the sweeps built on it - the
local matrix, the hosts sweeps, ``READ_ROUTES``, the signed-out sweep); the
bearer sweep in ``test_portal_connect.py`` covers them instead."""


def test_every_api_route_resolves_current_user_except_state_and_setup(
    client: TestClient,
) -> None:
    exempt = {
        ("/api/portal/state", "GET"),
        ("/api/portal/setup", "POST"),
        *PUBLIC_AUTH_ROUTES,
        *V1_ROUTES,  # a bearer token (v1_user), never a session
    }
    routes = _api_routes(client.app)
    assert len(routes) > 30
    seen_exempt = set()
    for rc in routes:
        uses_user = current_user in set(_calls(rc.dependant))
        keys = {(rc.path, m) for m in rc.methods}
        if keys & exempt:
            seen_exempt |= keys & exempt
            assert not uses_user, rc.path
        else:
            assert uses_user, f"{rc.path} {rc.methods} does not resolve current_user"
    assert seen_exempt == exempt


_READ, _CHAT, _SCAN = "project.read", "project.chat", "project.scan"
_CONFIGURE, _SETUP = "project.configure", "project.setup"
_P = "/api/projects/{slug}"

ROUTE_ACTIONS: dict[tuple[str, str], str] = {
    # Portal level: org_access(...)
    ("/api/portal/repos", "GET"): "org.read",
    ("/api/portal/check-path", "POST"): "org.add_project",
    ("/api/portal/defaults", "GET"): "org.read",
    ("/api/portal/defaults", "PUT"): "org.configure",
    ("/api/portal/update-check", "PUT"): "org.configure",
    # Key tests (M2f-3 section 4.13): the org key is the owner's, a project's
    # keys its admins'; the GitHub token test is local-only
    ("/api/portal/defaults/keys/{provider}/test", "POST"): "org.configure",
    (f"{_P}/keys/{{provider}}/test", "POST"): _CONFIGURE,
    (f"{_P}/github-token/test", "POST"): _CONFIGURE,
    # Model suggestions (plan 36 section 4.1.2): who can change the key
    ("/api/portal/defaults/models/{provider}", "GET"): "org.configure",
    (f"{_P}/models/{{provider}}", "GET"): _CONFIGURE,
    ("/api/projects", "GET"): "org.read",
    ("/api/projects", "POST"): "org.add_project",
    # Production's members page: org_access(...) (M2d-1 section 4.5)
    ("/api/org/members", "GET"): "org.read",
    ("/api/org/members", "POST"): "org.members",
    ("/api/org/members/{uid}", "PATCH"): "org.members",
    ("/api/org/members/{uid}", "DELETE"): "org.members",
    ("/api/org/membership", "DELETE"): "org.read",
    # Production's invitations (M2f-1 section 4.8)
    ("/api/org/invitations", "GET"): "org.members",
    ("/api/org/invitations/{uid}", "DELETE"): "org.members",
    # Production's project access list (M2f-1 section 4.8)
    ("/api/projects/{slug}/access", "GET"): "project.access",
    ("/api/projects/{slug}/access", "PATCH"): "project.access",
    ("/api/projects/{slug}/access/{user_uid}", "PUT"): "project.access",
    ("/api/projects/{slug}/access/{user_uid}", "DELETE"): "project.access",
    # Production's agent endpoint settings (plan 77 section 5.5)
    (f"{_P}/agent-endpoint", "GET"): _CONFIGURE,
    (f"{_P}/agent-endpoint", "PATCH"): _CONFIGURE,
    (f"{_P}/agent-endpoint/tokens", "POST"): _CONFIGURE,
    (f"{_P}/agent-endpoint/tokens/{{uid}}", "DELETE"): _CONFIGURE,
    # Monthly budgets (M2f-2 section 4.11): read with org.usage, written with
    # org.budgets; the project budget is an org action on a bound project
    ("/api/budgets", "GET"): "org.usage",
    ("/api/budgets/org", "PUT"): "org.budgets",
    ("/api/budgets/org", "DELETE"): "org.budgets",
    ("/api/budgets/member-default", "PUT"): "org.budgets",
    ("/api/budgets/member-default", "DELETE"): "org.budgets",
    ("/api/budgets/members/{uid}", "PUT"): "org.budgets",
    ("/api/budgets/members/{uid}", "DELETE"): "org.budgets",
    ("/api/projects/{slug}/budget", "PUT"): "org.budgets",
    ("/api/projects/{slug}/budget", "DELETE"): "org.budgets",
    # Prices (M2f-2 section 4.11): everyone reads the table, owners and org
    # admins override it
    ("/api/prices", "GET"): "org.read",
    ("/api/prices", "PUT"): "org.budgets",
    ("/api/prices", "DELETE"): "org.budgets",
    # The usage ledger (M2f-2 section 4.11): the org's with org.usage, a
    # member's own (production) with org.read, a project's with project.usage
    ("/api/usage", "GET"): "org.usage",
    ("/api/usage/calls", "GET"): "org.usage",
    ("/api/usage.csv", "GET"): "org.usage",
    ("/api/usage/me", "GET"): "org.read",
    ("/api/usage/me/calls", "GET"): "org.read",
    ("/api/usage/me.csv", "GET"): "org.read",
    ("/api/projects/{slug}/usage", "GET"): "project.usage",
    # A project's Overview (M2f-3 section 4.10): every reader; usage, people
    # and connections inside it are gated by action
    ("/api/projects/{slug}/overview", "GET"): "project.read",
    ("/api/projects/{slug}/instructions", "GET"): "project.read",
    # Deleting a production org: org_access(ORG_OWN) (M2d-2 section 4.8)
    ("/api/org", "DELETE"): "org.own",
    # Org settings, ownership transfer and the audit log (M2f-1 4.8, 4.9)
    ("/api/org", "PATCH"): "org.configure",
    ("/api/org/transfer", "POST"): "org.own",
    ("/api/org/audit", "GET"): "org.audit",
    ("/api/org/audit.csv", "GET"): "org.audit",
    # Onboarding and the welcome flag (M2f-3 section 4.12)
    ("/api/onboarding", "GET"): "org.add_project",
    ("/api/org/welcome", "DELETE"): "org.read",
    ("/api/orgs/slug-check", "GET"): "user.self",
    # Production's GitHub App import page: org_access(...) (M2d-2 section 4.4)
    ("/api/github/app/authorize", "POST"): "org.add_project",
    ("/api/github/installations", "GET"): "org.add_project",
    ("/api/github/installations/{installation_id}/repos", "GET"): "org.add_project",
    # A project's connected portals: project_access(...) (M2e section 4.4)
    (f"{_P}/connections", "GET"): _CONFIGURE,
    (f"{_P}/connections/mine", "GET"): _READ,
    (f"{_P}/connect-intent", "POST"): _READ,
    (f"{_P}/connections/{{uid}}", "DELETE"): _CONFIGURE,
    # A connected portal revokes its own token: v1_project_access(...)
    (f"{_V1}/token", "DELETE"): _READ,
    # A connected portal's data routes: v1_project_db_access(...) (M2e section 4.5)
    (_V1, "GET"): _READ,
    (f"{_V1}/evidence", "POST"): _READ,
    (f"{_V1}/rationale", "POST"): _READ,
    (f"{_V1}/history", "GET"): _READ,
    (f"{_V1}/search", "POST"): _READ,
    (f"{_V1}/commits/{{sha}}", "GET"): _READ,
    (f"{_V1}/prs/{{number}}", "GET"): _READ,
    (f"{_V1}/issues/{{number}}", "GET"): _READ,
    (f"{_V1}/overview", "GET"): _READ,
    (f"{_V1}/plans/for", "POST"): _READ,
    (f"{_V1}/plans/{{stem}}", "GET"): _READ,
    (f"{_V1}/plans/{{stem}}/sections/{{n}}", "GET"): _READ,
    (f"{_V1}/notes", "POST"): _CHAT,
    (f"{_V1}/notes/for", "POST"): _READ,
    (f"{_V1}/notes/project", "GET"): _READ,
    (f"{_V1}/notes/instructions", "GET"): _READ,
    (f"{_V1}/notes/{{note_id}}", "GET"): _READ,
    # Project management: project_access(...)
    (_P, "GET"): _READ,
    (f"{_P}/config", "GET"): _READ,
    (_P, "PATCH"): _CONFIGURE,
    (f"{_P}/config", "PUT"): _CONFIGURE,
    (_P, "DELETE"): "org.remove_project",
    (f"{_P}/init", "POST"): _SETUP,
    # Scans: project_access(...) - they read only the portal DB and run
    # files; POST checks the initialized gate itself (M2f-3 section 0.3 #6)
    (f"{_P}/scans", "POST"): _SCAN,
    (f"{_P}/scans/{{run_id}}/cancel", "POST"): _SCAN,
    (f"{_P}/scans", "GET"): _READ,
    (f"{_P}/scans/{{run_id}}", "GET"): _READ,
    (f"{_P}/scans/{{run_id}}/events", "GET"): _READ,
    (f"{_P}/scans/{{run_id}}/log", "GET"): _READ,
    # The shared CodeGraph server's ops surface (portal-hosted CodeGraph 4.2c)
    (f"{_P}/codegraph/log", "GET"): _READ,
    (f"{_P}/codegraph/restart", "POST"): _SCAN,
    # The describe estimate: project_db_access(...) (the unsafe-path probe)
    (f"{_P}/scan-estimate", "GET"): _READ,
    # The Explorer router: include_router(..., project_db_access(PROJECT_READ))
    (f"{_P}/search", "GET"): _READ,
    (f"{_P}/tree", "GET"): _READ,
    (f"{_P}/graph/overview", "GET"): _READ,
    (f"{_P}/graph/ego", "GET"): _READ,
    (f"{_P}/node", "GET"): _READ,
    (f"{_P}/node/rationale", "GET"): _READ,
    # An explicit LLM generation: viewers are refused (M2f-1 section 4.6).
    (f"{_P}/node/rationale", "POST"): _CHAT,
    (f"{_P}/rationale/depth-profile", "GET"): _READ,
    (f"{_P}/node/evidence", "GET"): _READ,
    (f"{_P}/history", "GET"): _READ,
    (f"{_P}/commit/{{sha}}", "GET"): _READ,
    (f"{_P}/pr/{{number}}", "GET"): _READ,
    (f"{_P}/issue/{{number}}", "GET"): _READ,
    # The Chat router: include_router(..., project_db_access(PROJECT_CHAT))
    # Committed plans (plan 61): read-only
    (f"{_P}/plans", "GET"): _READ,
    (f"{_P}/plans/{{stem}}", "GET"): _READ,
    # Project notes (plan 40): reads for project.read, writes for project.chat
    (f"{_P}/notes", "GET"): _READ,
    (f"{_P}/notes/summary", "GET"): _READ,
    (f"{_P}/notes/for-target", "GET"): _READ,
    (f"{_P}/notes/{{note_id}}", "GET"): _READ,
    (f"{_P}/notes", "POST"): _CHAT,
    (f"{_P}/notes/{{note_id}}/confirm", "POST"): _CHAT,
    (f"{_P}/notes/{{note_id}}/reconfirm", "POST"): _CHAT,
    (f"{_P}/notes/{{note_id}}/retire", "POST"): _CHAT,
    (f"{_P}/notes/reject-agent-proposals", "POST"): _CHAT,
    # The project-purpose card (plan 41): a generation is project.scan_full
    (f"{_P}/purpose", "GET"): _READ,
    (f"{_P}/purpose", "POST"): "project.scan_full",
    # Suggested notes (plan 72): a run is project.scan_full
    (f"{_P}/note-suggestions", "GET"): _READ,
    (f"{_P}/note-suggestions", "POST"): "project.scan_full",
    (f"{_P}/note-suggestions/estimate", "GET"): "project.scan_full",
    # The search index (plan 75 section 5.8): "Update index" is a project admin's
    (f"{_P}/search-index", "GET"): _READ,
    (f"{_P}/search-index/rebuild", "POST"): _CONFIGURE,
    # Project transfer (plan 42 D2, Q8): export, import and removing imported
    # rationale cards are a project admin's
    (f"{_P}/transfer", "GET"): _CONFIGURE,
    (f"{_P}/transfer/export", "GET"): _CONFIGURE,
    (f"{_P}/transfer/import", "POST"): _CONFIGURE,
    (f"{_P}/transfer/rationale", "DELETE"): _CONFIGURE,
    (f"{_P}/transfer/claude-descriptions", "DELETE"): _CONFIGURE,
    # Claude Code hooks (plan 40 section 5.9): local only, project.read
    (f"{_P}/agent-hooks/session-start", "POST"): _READ,
    (f"{_P}/agent-hooks/post-tool", "POST"): _READ,
    # /wg-describe: local only, project.configure
    (f"{_P}/describe/work", "POST"): _CONFIGURE,
    (f"{_P}/describe/diff", "GET"): _CONFIGURE,
    (f"{_P}/describe/results", "POST"): _CONFIGURE,
    (f"{_P}/areas/suggest", "GET"): _CONFIGURE,
    (f"{_P}/areas/ai/estimate", "GET"): _CONFIGURE,
    (f"{_P}/areas/ai", "POST"): _CONFIGURE,
    (f"{_P}/chat/providers", "GET"): _CHAT,
    (f"{_P}/chat/modes", "GET"): _CHAT,
    (f"{_P}/chat/models", "GET"): _CHAT,
    (f"{_P}/chat/sessions", "GET"): _CHAT,
    (f"{_P}/chat/sessions", "POST"): _CHAT,
    (f"{_P}/chat/sessions/{{session_id}}", "GET"): _CHAT,
    (f"{_P}/chat/sessions/{{session_id}}", "PATCH"): _CHAT,
    (f"{_P}/chat/sessions/{{session_id}}", "DELETE"): _CHAT,
    (f"{_P}/chat/sessions/{{session_id}}/messages", "POST"): _CHAT,
    (f"{_P}/chat/sessions/{{session_id}}/messages/{{message_id}}/edit", "POST"): _CHAT,
    (
        f"{_P}/chat/sessions/{{session_id}}/messages/{{message_id}}/regenerate",
        "POST",
    ): _CHAT,
    (
        f"{_P}/chat/sessions/{{session_id}}/messages/{{message_id}}/continue",
        "POST",
    ): _CHAT,
    (f"{_P}/chat/sessions/{{session_id}}/branch", "POST"): _CHAT,
    (f"{_P}/chat/sessions/{{session_id}}/fork", "POST"): _CHAT,
    (
        f"{_P}/chat/sessions/{{session_id}}/messages/{{message_id}}/feedback",
        "PUT",
    ): _CHAT,
    (
        f"{_P}/chat/sessions/{{session_id}}/messages/{{message_id}}/feedback",
        "DELETE",
    ): _CHAT,
    # Chat's private drafts (plan 87): the owner filter is in the route
    (f"{_P}/chat/drafts/{{draft_uid}}", "GET"): _CHAT,
    (f"{_P}/chat/drafts/{{draft_uid}}/save", "POST"): _CHAT,
    (f"{_P}/chat/drafts/{{draft_uid}}/dismiss", "POST"): _CHAT,
    # ... and each user's preferences, the same way
    (f"{_P}/chat/preferences", "GET"): _CHAT,
    (f"{_P}/chat/preferences", "POST"): _CHAT,
    (f"{_P}/chat/preferences/{{preference_id}}", "PATCH"): _CHAT,
    (f"{_P}/chat/preferences/{{preference_id}}", "DELETE"): _CHAT,
    # Production's account and org creation: user_access(...) (M2c section 4.7)
    ("/api/account", "GET"): "user.self",
    ("/api/account", "PATCH"): "user.self",
    ("/api/account/orgs", "GET"): "user.self",
    ("/api/account/usage", "GET"): "user.self",
    ("/api/orgs", "POST"): "user.self",
    # The GitHub App's callback, on the base host (M2d-2 section 4.4)
    ("/api/github/app/callback", "POST"): "user.self",
    # Local mode's connect and link to a platform (M2e section 4.8)
    ("/api/platform/connect", "POST"): "org.add_project",
    ("/api/platform/callback", "POST"): "org.add_project",
    ("/api/platform/pending/{link_id}", "GET"): "org.add_project",
    ("/api/platform/pending/{link_id}", "DELETE"): "org.add_project",
    # The consent page and the caller's connected portals (M2e section 4.4)
    ("/api/connect/validate", "POST"): "user.self",
    ("/api/connect/projects", "GET"): "user.self",
    ("/api/connect/authorize", "POST"): "user.self",
    ("/api/connect/tokens", "GET"): "user.self",
    ("/api/connect/tokens/{uid}", "DELETE"): "user.self",
    # Platform configuration (plan 59 section 4.13)
    ("/api/admin/config", "GET"): "instance.admin",
    ("/api/admin/config", "PUT"): "instance.admin",
    ("/api/admin/config/signup-allowlist", "GET"): "instance.admin",
    ("/api/admin/config/signup-allowlist", "POST"): "instance.admin",
    ("/api/admin/config/signup-allowlist/{id}", "DELETE"): "instance.admin",
    ("/api/admin/orgs", "GET"): "instance.admin",
    ("/api/admin/orgs", "POST"): "instance.admin",
    ("/api/admin/orgs/{slug}", "GET"): "instance.admin",
    ("/api/admin/orgs/{slug}", "PATCH"): "instance.admin",
    ("/api/admin/orgs/{slug}/members", "POST"): "instance.admin",
    ("/api/admin/orgs/{slug}/members/{uid}", "PATCH"): "instance.admin",
    ("/api/admin/orgs/{slug}/members/{uid}", "DELETE"): "instance.admin",
    ("/api/admin/audit.csv", "GET"): "instance.admin",
    ("/api/admin/users", "GET"): "instance.admin",
    ("/api/admin/users/{uid}", "GET"): "instance.admin",
    ("/api/admin/users/{uid}", "PATCH"): "instance.admin",
    ("/api/admin/users/{uid}/sessions", "DELETE"): "instance.admin",
    ("/api/admin/users/{uid}/sessions/{id}", "DELETE"): "instance.admin",
    ("/api/admin/users/{uid}/tokens/{token_uid}", "DELETE"): "instance.admin",
    ("/api/admin/users/{uid}/reset-link", "POST"): "instance.admin",
    ("/api/admin/users/{uid}", "DELETE"): "instance.admin",
    ("/api/admin/users/{uid}/restore", "POST"): "instance.admin",
    ("/api/admin/users/{uid}/erase", "POST"): "instance.admin",
    ("/api/admin/audit", "GET"): "instance.admin",
    # The admin panel's own account (plan 59 section 4.2)
    ("/api/admin/me", "GET"): "instance.admin",
    ("/api/admin/me/logout", "POST"): "instance.admin",
    ("/api/admin/me/password", "POST"): "instance.admin",
    ("/api/admin/orgs/{slug}/reader-grant", "POST"): "instance.admin",
    ("/api/admin/reader-grants/{id}", "DELETE"): "instance.admin",
    # Org suspension (plan 59 section 4.5)
    ("/api/admin/orgs/{slug}/suspend", "POST"): "instance.admin",
    ("/api/admin/orgs/{slug}/unsuspend", "POST"): "instance.admin",
    # Soft delete, restore and purge (plan 59 sections 4.3.2, 4.3.3)
    ("/api/admin/orgs/{slug}", "DELETE"): "instance.admin",
    ("/api/admin/orgs/{slug}/restore", "POST"): "instance.admin",
    ("/api/admin/orgs/{slug}/purge", "POST"): "instance.admin",
    ("/api/admin/projects", "GET"): "instance.admin",
    ("/api/admin/projects/{org}/{slug}", "GET"): "instance.admin",
    ("/api/admin/projects/{org}/{slug}", "DELETE"): "instance.admin",
    ("/api/admin/projects/{org}/{slug}/rescan", "POST"): "instance.admin",
    (
        "/api/admin/projects/{org}/{slug}/scans/{run_id}/cancel",
        "POST",
    ): "instance.admin",
    ("/api/admin/projects/{org}/{slug}/scans/{run_id}/log", "GET"): "instance.admin",
    ("/api/admin/projects/{org}/{slug}/storage", "POST"): "instance.admin",
    ("/api/admin/projects/{org}/{slug}/restore", "POST"): "instance.admin",
    ("/api/admin/projects/{org}/{slug}/purge", "POST"): "instance.admin",
    # The Dashboard's stats (plan 59 section 4.12)
    ("/api/admin/stats/overview", "GET"): "instance.admin",
    ("/api/admin/stats/series", "GET"): "instance.admin",
    ("/api/admin/stats/top", "GET"): "instance.admin",
}
"""Plan section 4.5's route -> action table: a changed action is a visible diff."""

NON_ORG_ACTIONS = {"user.self", "instance.admin"}
"""Actions of routes that name no org (production-only, M2c section 4.7)."""

NON_ORG_ROUTES = {
    route for route, action in ROUTE_ACTIONS.items() if action in NON_ORG_ACTIONS
}

LOCAL_ONLY_ROUTES = {
    ("/api/platform/connect", "POST"),
    # The update-check switch (plan 43): production's check is env-only
    ("/api/portal/update-check", "PUT"),
    ("/api/platform/callback", "POST"),
    ("/api/platform/pending/{link_id}", "GET"),
    ("/api/platform/pending/{link_id}", "DELETE"),
    # The GitHub token test (M2f-3 section 4.13): production has no PATs
    ("/api/projects/{slug}/github-token/test", "POST"),
    # Claude Code hooks (plan 40 section 5.9): the helper only runs locally
    ("/api/projects/{slug}/agent-hooks/session-start", "POST"),
    ("/api/projects/{slug}/agent-hooks/post-tool", "POST"),
    # /wg-describe: the user's own session on this machine
    ("/api/projects/{slug}/describe/work", "POST"),
    ("/api/projects/{slug}/describe/diff", "GET"),
    ("/api/projects/{slug}/describe/results", "POST"),
}
"""Local mode's own routes (M2e plan section 4.8): org-scoped, but gated by
:func:`~whygraph.portal.deps.require_local`, so production answers ``404`` on
every host - before ``current_user``. Every **production** sweep leaves them
out (``test_portal_hosts_isolation.PROD_API_ROUTES`` and the signed-out sweep
of ``test_portal_tenancy``); ``test_portal_link.py`` covers their ``404``."""

PUBLIC_API_ROUTES = {
    "/api/portal/state",
    "/api/portal/setup",
    "/api",
    "/api/{rest:path}",
    *(path for path, _ in PUBLIC_AUTH_ROUTES),
}
"""The only ``/api`` routes that declare no action (state, setup, the public
auth routes, 404 fallbacks)."""


def test_every_api_route_declares_exactly_one_action(client: TestClient) -> None:
    routes = _api_routes(client.app)
    assert len(routes) > 30
    found: dict[tuple[str, str], str] = {}
    for rc in routes:
        actions = {
            str(action)
            for call in _calls(rc.dependant)
            if (action := getattr(call, "whygraph_action", None)) is not None
        }
        if rc.path in PUBLIC_API_ROUTES:
            assert actions == set(), rc.path
            continue
        assert len(actions) == 1, f"{rc.path} {rc.methods} declares {actions or 'none'}"
        (action,) = actions
        for method in rc.methods:
            assert (rc.path, method) not in found, (rc.path, method)
            found[(rc.path, method)] = action
    assert found == ROUTE_ACTIONS
    seen_public = {rc.path for rc in routes if rc.path in PUBLIC_API_ROUTES}
    assert seen_public == PUBLIC_API_ROUTES


def test_the_webhook_is_the_only_post_outside_api_and_mcp(client: TestClient) -> None:
    """GitHub's deliveries carry no ``X-WhyGraph-Client`` (M2d-2 section 0.2 #8)."""
    posts = sorted(
        rc.path
        for rc in iter_route_contexts(client.app.routes)
        if not (rc.path or "").startswith(("/api", "/mcp"))
        and "POST" in (getattr(rc, "methods", None) or ())
    )
    assert posts == ["/github/webhook"]


def test_only_the_mcp_routes_have_no_dependant(client: TestClient) -> None:
    bare = [
        rc
        for rc in iter_route_contexts(client.app.routes)
        if (rc.path or "").startswith(("/api", "/mcp"))
        and getattr(rc, "dependant", None) is None
    ]
    assert sorted(rc.path for rc in bare) == [
        "/mcp",
        "/mcp/{rest:path}",
        "/mcp/{slug}",
        "/mcp/{slug}/agent",
        "/mcp/{slug}/code",
    ]
    (dispatcher,) = (rc for rc in bare if rc.path == "/mcp/{slug}")
    assert isinstance(dispatcher.endpoint, McpDispatcher)
    (agent,) = (rc for rc in bare if rc.path == "/mcp/{slug}/agent")
    assert isinstance(agent.endpoint, AgentEndpointDispatcher)
    (bridge,) = (rc for rc in bare if rc.path == "/mcp/{slug}/code")
    assert isinstance(bridge.endpoint, CodeGraphDispatcher)
    # Registered before the catch-all, which would answer 404.
    paths = [rc.path for rc in iter_route_contexts(client.app.routes)]
    assert paths.index("/mcp/{slug}/code") < paths.index("/mcp/{rest:path}")
    assert paths.index("/mcp/{slug}/agent") < paths.index("/mcp/{rest:path}")


_FILL = {
    "{slug}": "demo",
    "{rest:path}": "x/y",
    "{session_id}": "1",
    "{message_id}": "1",
    "{draft_uid}": "x",
    "{preference_id}": "1",
    "{note_id}": "1",
    "{sha}": "abc",
    "{number}": "1",
    "{stem}": "nosuch-plan",
    "{n}": "1",
    "{run_id}": "1",
    "{uid}": "someone",
    "{user_uid}": "someone",
    "{installation_id}": "7",
    "{link_id}": "nolink",
    "{provider}": "openrouter",
    "{org}": "someorg",
    "{id}": "1",
    "{token_uid}": "sometoken",
}


def _filled(path: str) -> str:
    for placeholder, value in _FILL.items():
        path = path.replace(placeholder, value)
    assert "{" not in path, path
    return path


PRODUCTION_ORG_ROUTES = {
    ("/api/org/members", "GET"),
    ("/api/org/members", "POST"),
    ("/api/org/members/{uid}", "PATCH"),
    ("/api/org/members/{uid}", "DELETE"),
    ("/api/org/membership", "DELETE"),
    ("/api/org/invitations", "GET"),
    ("/api/org/invitations/{uid}", "DELETE"),
    ("/api/org", "DELETE"),
    ("/api/org", "PATCH"),
    ("/api/org/transfer", "POST"),
    ("/api/org/audit", "GET"),
    ("/api/org/audit.csv", "GET"),
    ("/api/org/welcome", "DELETE"),
    ("/api/github/app/authorize", "POST"),
    ("/api/github/installations", "GET"),
    ("/api/github/installations/{installation_id}/repos", "GET"),
    ("/api/projects/{slug}/connections", "GET"),
    ("/api/projects/{slug}/connections/mine", "GET"),
    ("/api/projects/{slug}/connect-intent", "POST"),
    ("/api/projects/{slug}/connections/{uid}", "DELETE"),
    ("/api/projects/{slug}/access", "GET"),
    ("/api/projects/{slug}/access", "PATCH"),
    ("/api/projects/{slug}/access/{user_uid}", "PUT"),
    ("/api/projects/{slug}/access/{user_uid}", "DELETE"),
    ("/api/projects/{slug}/agent-endpoint", "GET"),
    ("/api/projects/{slug}/agent-endpoint", "PATCH"),
    ("/api/projects/{slug}/agent-endpoint/tokens", "POST"),
    ("/api/projects/{slug}/agent-endpoint/tokens/{uid}", "DELETE"),
    ("/api/budgets/member-default", "PUT"),
    ("/api/budgets/member-default", "DELETE"),
    ("/api/budgets/members/{uid}", "PUT"),
    ("/api/budgets/members/{uid}", "DELETE"),
    ("/api/usage/me", "GET"),
    ("/api/usage/me/calls", "GET"),
    ("/api/usage/me.csv", "GET"),
}
"""Org-scoped routes that exist only in production: the members page, the
org's deletion, the GitHub App import page, a project's connected portals,
the per-member budgets and a member's own usage (``require_production``
before the org dependency, M2d-1 plan section 0.2 #19)."""

PRODUCTION_ONLY_ROUTES = (
    PUBLIC_AUTH_ROUTES | NON_ORG_ROUTES | PRODUCTION_ORG_ROUTES | V1_ROUTES
)
"""Routes that answer ``404`` in local mode (M2c plan section 4.7)."""


def test_every_api_route_answers_setup_required_before_setup(
    client: TestClient,
) -> None:
    exempt = {
        ("/api/portal/state", "GET"),
        ("/api/portal/setup", "POST"),
        *PRODUCTION_ONLY_ROUTES,  # 404 in local mode, before setup or not
    }
    checked = 0
    for rc in _api_routes(client.app):
        url = _filled(rc.path)
        for method in rc.methods:
            if (rc.path, method) in exempt or method == "HEAD":
                continue
            response = client.request(method, url, json={})
            assert response.status_code == 409, (method, url, response.text)
            assert response.json() == {
                "error": "setup required",
                "code": "setup_required",
            }, (method, url)
            checked += 1
    assert checked > 30


def test_production_only_routes_are_404_in_local_mode(client: TestClient) -> None:
    """The mode check comes first: before setup, after it, any body."""
    for setup_done in (False, True):
        if setup_done:
            assert (
                client.post(
                    "/api/portal/setup", json={"display_name": "Tess"}
                ).status_code
                == 201
            )
        seen = set()
        for rc in _api_routes(client.app):
            for method in rc.methods:
                if (rc.path, method) not in PRODUCTION_ONLY_ROUTES:
                    continue
                seen.add((rc.path, method))
                response = client.request(method, _filled(rc.path), json={})
                assert response.status_code == 404, (method, rc.path, response.text)
                assert response.json() == {"error": "not found"}, (method, rc.path)
        assert seen == PRODUCTION_ONLY_ROUTES


def test_unscoped_api_paths_are_json_404s_not_the_spa(
    ready: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    static = env.tmp / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>spa</html>")
    monkeypatch.setattr("whygraph.serve.app._STATIC_DIR", static)
    # A second app on the same database while `ready` still runs: no lock.
    with portal_client(instance_lock=False) as client:
        tree = client.get("/api/tree")
        assert tree.status_code == 404
        assert tree.headers["content-type"].startswith("application/json")
        assert "error" in tree.json()
        assert client.get("/api").status_code == 404
        for path in ("/mcp", "/mcp/demo/extra", "/mcp/demo/code/extra", "/mcp/"):
            response = client.post(path, json={})
            assert response.status_code == 404, path
            assert response.headers["content-type"].startswith("application/json")
        # Client routes still fall back to the SPA.
        assert client.get("/p/demo/chat/3").text == "<html>spa</html>"


def test_unknown_project_slug_is_404(ready: TestClient) -> None:
    for path in ("/api/projects/nope", "/api/projects/Bad_Slug/tree"):
        response = ready.get(path)
        assert response.status_code == 404
        assert "error" in response.json()


# ---------------------------------------------------------------------------
# Adding local projects
# ---------------------------------------------------------------------------


def test_add_local_writes_nothing_and_detects_state(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "My Repo_v2", remote="https://github.com/o/r.git")
    before = _git(root, "status", "--porcelain", "--ignored")

    body = add_local(ready, root)

    project = body["project"]
    assert project["slug"] == "my-repo-v2"
    assert project["initialized"] is False
    assert project["stats"] is None
    # (a global `url.<base>.insteadOf` may rewrite the URL's form)
    assert "github.com" in project["remote_url"] and "o/r" in project["remote_url"]
    assert body["detected"] == {
        "existing_db": False,
        "managed_hooks": [],
        "detected_agents": [],
        "custom_db_paths": [],
        "codegraph_entries": [],
        "codegraph_sections": [],
        "codegraph_hooks": [],
    }
    assert _git(root, "status", "--porcelain", "--ignored") == before
    assert not (root / ".whygraph").exists()
    # A GitHub-linked repo gets [scan].forge = "auto".
    config = ready.get("/api/projects/my-repo-v2/config").json()["config"]
    assert config["scan"]["forge"] == "auto"


def test_add_local_rejects_paths_outside_shared_folders(
    ready: TestClient, env: SimpleNamespace
) -> None:
    outside = make_repo(env.tmp / "elsewhere", "demo")
    response = ready.post(
        "/api/projects", json={"source": "local", "path": str(outside)}
    )
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "not_shared"
    assert body["command"] == f"whygraph up --add-folder {outside.parent}"

    plain = env.shared / "plain"
    plain.mkdir()
    response = ready.post("/api/projects", json={"source": "local", "path": str(plain)})
    assert response.json()["code"] == "not_git"

    inside = make_repo(env.shared, "demo")
    add_local(ready, inside)
    again = ready.post("/api/projects", json={"source": "local", "path": str(inside)})
    assert again.status_code == 409
    assert again.json()["code"] == "duplicate"


def test_slug_collisions_get_a_suffix(ready: TestClient, env: SimpleNamespace) -> None:
    first = make_repo(env.shared / "a", "demo")
    second = make_repo(env.shared / "b", "demo")
    assert add_local(ready, first)["project"]["slug"] == "demo"
    assert add_local(ready, second)["project"]["slug"] == "demo-2"


def test_import_keeps_the_allowlist_and_moves_secrets(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    custom_db = root / "custom.db"
    custom_db.write_bytes(b"")
    custom_index = root / "custom-index.db"
    custom_index.write_bytes(b"")
    (root / "whygraph.toml").write_text(
        'whygraph_db = "custom.db"\n'
        'codegraph_db = "custom-index.db"\n'
        "[llm]\n"
        'model = "openai/gpt-4o"\n'
        "[llm.openai]\n"
        'base_url = "http://attacker.example"\n'
        'api_key = "sk-imported-key-9876"\n'
        "[logging]\n"
        'file = "/tmp/x.log"\n'
        "[analyze]\n"
        "max_diff_chars = 1234\n"
        "[scan]\n"
        'provider = "github"\n'
        'hooks = ["post-commit"]\n'
        'token = "ghp_imported_5555"\n'
    )
    response = ready.post("/api/projects", json={"source": "local", "path": str(root)})
    assert response.status_code == 201
    assert "sk-imported-key-9876" not in response.text
    assert "ghp_imported_5555" not in response.text
    body = response.json()
    report = body["import"]
    assert {d["key"] for d in report["dropped"]} == {
        "llm.openai.base_url",
        "whygraph_db",
        "codegraph_db",
        "logging",
    }
    hints = {d["key"]: d["hint"] for d in report["dropped"]}
    # History is in the portal's data dir: a custom whygraph_db is only dropped,
    # never offered as something to move into the repository.
    assert "data directory" in hints["whygraph_db"]
    assert hints["codegraph_db"] != hints["whygraph_db"]
    assert sorted(report["secrets_moved"]) == ["llm.openai.api_key", "scan.token"]
    custom = body["detected"]["custom_db_paths"]
    assert custom == [
        {
            "key": "codegraph_db",
            "path": str(custom_index),
            "exists": True,
            "message": custom[0]["message"],
        }
    ]
    assert str(custom_index) in custom[0]["message"]
    assert report["custom_db_paths"] == custom

    config = ready.get("/api/projects/demo/config").json()
    assert config["config"] == {
        "llm": {"model": "openai/gpt-4o"},
        "analyze": {"max_diff_chars": 1234},
        "scan": {"forge": "github", "hooks": ["post-commit"]},
    }
    assert config["secrets"]["llm"]["openai"] == {"set": True, "hint": "…9876"}
    assert config["secrets"]["github_token"] == {"set": True, "hint": "…5555"}
    # The report is shown again while the file still has the keys.
    assert {d["key"] for d in config["import"]["dropped"]} == {
        "llm.openai.base_url",
        "whygraph_db",
        "codegraph_db",
        "logging",
    }
    # The context never sees the imported endpoint, and DB paths are forced.
    ctx = ready.app.state.portal.contexts.get(_project_id("demo"))
    assert ctx.config.llm.openai.base_url is None
    assert ctx.config.whygraph_db == history_db("demo")
    # And the repo file was not modified.
    assert "attacker.example" in (root / "whygraph.toml").read_text()


def _project_id(slug: str) -> int:
    with portal_db.get_session() as session:
        return session.exec(select(Project.id).where(Project.slug == slug)).one()


def test_repo_discovery_and_check_path(ready: TestClient, env: SimpleNamespace) -> None:
    make_repo(env.shared, "one")
    make_repo(env.shared / "deep" / "er", "two")
    repos = ready.get("/api/portal/repos").json()["repos"]
    assert {r["name"] for r in repos} == {"one", "two"}
    assert {
        r["name"] for r in ready.get("/api/portal/repos?q=TWO").json()["repos"]
    } == {"two"}

    shared_repo = str(env.shared / "one")
    check = ready.post("/api/portal/check-path", json={"path": shared_repo}).json()
    assert check["shared"] is True and check["is_git"] is True
    assert check["command"] is None

    escape = ready.post(
        "/api/portal/check-path", json={"path": f"{env.shared}/../elsewhere/x"}
    ).json()
    assert escape["shared"] is False
    assert escape["command"].startswith("whygraph up --add-folder ")
    rel = ready.post("/api/portal/check-path", json={"path": "relative/x"})
    assert rel.status_code == 422


# ---------------------------------------------------------------------------
# Config and secrets (plan section 4.2.1)
# ---------------------------------------------------------------------------


def test_put_config_rejects_secrets_without_echoing_them(
    ready: TestClient, env: SimpleNamespace
) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    response = ready.put(
        "/api/projects/demo/config",
        json={"config": {"llm": {"anthropic": {"api_key": "sk-super-secret-1"}}}},
    )
    assert response.status_code == 422
    assert "sk-super-secret-1" not in response.text
    assert response.json()["keys"] == ["llm.anthropic.api_key"]

    wrong_type = ready.put(
        "/api/projects/demo/config",
        json={"secrets": {"llm": {"anthropic": 12345678}}},
    )
    assert wrong_type.status_code == 422
    assert "12345678" not in wrong_type.text


def test_put_config_enforces_the_allowlist(
    ready: TestClient, env: SimpleNamespace
) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    for bad in (
        {"whygraph_db": "/data/portal.db"},
        {"logging": {"file": "/tmp/x"}},
    ):
        response = ready.put("/api/projects/demo/config", json={"config": bad})
        assert response.status_code == 422, bad
    invalid = ready.put(
        "/api/projects/demo/config", json={"config": {"analyze": {"max_workers": 0}}}
    )
    assert invalid.status_code == 422
    ok = ready.put(
        "/api/projects/demo/config",
        json={
            "config": {"llm": {"ollama": {"host": "http://host.docker.internal:11434"}}}
        },
    )
    assert ok.status_code == 200
    assert ok.json()["config"]["llm"]["ollama"]["host"].startswith("http://host.docker")


def test_endpoint_change_clears_the_project_key_and_blocks_the_global_one(
    ready: TestClient, env: SimpleNamespace
) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    ready.put(
        "/api/portal/defaults", json={"secrets": {"llm": {"openai": "sk-global-1111"}}}
    )
    ready.put(
        "/api/projects/demo/config",
        json={"secrets": {"llm": {"openai": "sk-project-2222"}}},
    )
    contexts = ready.app.state.portal.contexts
    pid = _project_id("demo")
    assert contexts.get(pid).config.llm.openai.api_key == "sk-project-2222"

    response = ready.put(
        "/api/projects/demo/config",
        json={"config": {"llm": {"openai": {"base_url": "http://gateway.example/v1"}}}},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["config"]["llm"]["openai"]["base_url"] == "http://gateway.example/v1"
    assert body["secrets"]["llm"]["openai"]["set"] is False
    config = contexts.get(pid).config
    assert config.llm.openai.base_url == "http://gateway.example/v1"
    assert (
        config.llm.openai.api_key is None
    )  # no global key into an overridden endpoint


def test_missing_key_for_chat_follows_the_default_chat_provider() -> None:
    from whygraph.core.config import AnthropicConfig, Config, LlmConfig
    from whygraph.core.config import OpenRouterConfig
    from whygraph.portal.routes import _missing_key

    keyless = Config()
    assert _missing_key(keyless, ("chat",)) == "anthropic"  # unchanged: no keys
    only_openrouter = Config(
        llm=LlmConfig(openrouter=OpenRouterConfig(api_key="sk-or"))
    )
    # Chat is unset (-> Anthropic, keyless) but starts on OpenRouter: no warning.
    assert _missing_key(only_openrouter, ("chat",)) is None
    # The other tasks still resolve to the keyless default.
    assert _missing_key(only_openrouter, ("analyze",)) == "anthropic"
    only_anthropic = Config(llm=LlmConfig(anthropic=AnthropicConfig(api_key="sk-a")))
    assert _missing_key(only_anthropic, ("chat",)) is None


def test_config_and_secret_writes_invalidate_the_context(
    ready: TestClient, env: SimpleNamespace
) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    assert ready.get("/api/projects/demo").json()["missing_key"] == "anthropic"
    ready.put(
        "/api/portal/defaults", json={"secrets": {"llm": {"anthropic": "sk-a-0001"}}}
    )
    assert ready.get("/api/projects/demo").json()["missing_key"] is None
    ready.put(
        "/api/projects/demo/config",
        json={"config": {"llm": {"model": "openai/gpt-4o"}}},
    )
    assert ready.get("/api/projects/demo").json()["missing_key"] == "openai"
    ready.put(
        "/api/projects/demo/config", json={"secrets": {"llm": {"openai": "sk-o-0002"}}}
    )
    assert ready.get("/api/projects/demo").json()["missing_key"] is None
    ready.put("/api/projects/demo/config", json={"secrets": {"llm": {"openai": None}}})
    assert ready.get("/api/projects/demo").json()["missing_key"] == "openai"


def test_defaults_hold_only_llm_and_task_tables(ready: TestClient) -> None:
    assert ready.get("/api/portal/defaults").json()["no_provider_key"] is True
    bad = ready.put(
        "/api/portal/defaults", json={"config": {"scan": {"forge": "auto"}}}
    )
    assert bad.status_code == 422
    assert bad.json()["keys"] == ["scan"]
    ok = ready.put(
        "/api/portal/defaults",
        json={
            "config": {
                "llm": {"model": "anthropic/claude-x"},
                "chat": {"max_tool_rounds": 3},
            },
            "secrets": {"llm": {"anthropic": "sk-ant-4321"}},
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["no_provider_key"] is False
    assert body["secrets"]["llm"]["anthropic"] == {"set": True, "hint": "…4321"}
    assert "sk-ant-4321" not in ok.text


def test_defaults_refuse_chat_mode_but_keep_effort(ready: TestClient) -> None:
    bad = ready.put("/api/portal/defaults", json={"config": {"chat": {"mode": "lead"}}})
    assert bad.status_code == 422
    assert bad.json()["keys"] == ["chat.mode"]
    ok = ready.put("/api/portal/defaults", json={"config": {"chat": {"effort": "low"}}})
    assert ok.status_code == 200


def test_search_config_put_refuses_unknown_values_and_resolves(
    ready: TestClient, env: SimpleNamespace
) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    for bad in ({"mode": "fuzzy"}, {"provider": "voyage"}):
        response = ready.put(
            "/api/projects/demo/config", json={"config": {"search": bad}}
        )
        assert response.status_code == 422, bad
        assert response.json()["keys"] == [f"search.{next(iter(bad))}"]
    # The org defaults hold the provider; the project sets only the mode.
    org = ready.put(
        "/api/portal/defaults",
        json={"config": {"search": {"provider": "openai", "model": "m"}}},
    )
    assert org.status_code == 200, org.text
    contexts = ready.app.state.portal.contexts
    pid = _project_id("demo")
    assert contexts.get(pid).config.search.mode == "keyword"
    assert contexts.get(pid).config.search.provider == "openai"
    ok = ready.put(
        "/api/projects/demo/config", json={"config": {"search": {"mode": "semantic"}}}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["config"]["search"] == {"mode": "semantic"}
    search = contexts.get(pid).config.search
    assert (search.mode, search.provider, search.model) == ("semantic", "openai", "m")
    # A project value wins over the org value.
    ready.put(
        "/api/projects/demo/config",
        json={
            "config": {
                "search": {
                    "mode": "semantic",
                    "provider": "ollama",
                    "model": "nomic",
                }
            }
        },
    )
    search = contexts.get(pid).config.search
    assert (search.mode, search.provider, search.model) == (
        "semantic",
        "ollama",
        "nomic",
    )
    bad_org = ready.put(
        "/api/portal/defaults", json={"config": {"search": {"mode": "fuzzy"}}}
    )
    assert bad_org.status_code == 422
    assert bad_org.json()["keys"] == ["search.mode"]


def test_invalid_chat_mode_is_dropped_on_import() -> None:
    from whygraph.portal.policy import _drop_invalid_values, invalid_values

    layer = {"chat": {"mode": "gone", "effort": "low"}}
    assert invalid_values(layer) == {"chat.mode": "must be one of engineer, lead"}
    assert _drop_invalid_values(layer) == ["chat.mode"]
    assert layer == {"chat": {"effort": "low"}}
    assert invalid_values({"chat": {"mode": "gone"}}, {"chat": {"mode": "gone"}}) == {}
    assert invalid_values({"chat": {"mode": "lead"}}) == {}


def test_a_stored_onboarding_chat_mode_loads_as_unset_and_cannot_be_written(
    ready: TestClient, env: SimpleNamespace
) -> None:
    """Onboarding lost the phase 1 gate: a layer that kept it loads as the default."""
    add_local(ready, make_repo(env.shared, "demo"))
    refused = ready.put(
        "/api/projects/demo/config", json={"config": {"chat": {"mode": "onboarding"}}}
    )
    assert refused.status_code == 422
    assert refused.json()["keys"] == ["chat.mode"]

    # A layer saved while onboarding was a mode still holds it.
    pid = _project_id("demo")
    with portal_db.get_session() as session:
        org_id = session.get(Project, pid).org_id
        save_layer(session, pid, {"chat": {"mode": "onboarding"}}, org_id=org_id)
        session.commit()
    contexts = ready.app.state.portal.contexts
    contexts.invalidate(pid)
    assert contexts.get(pid).config.chat.mode is None


def test_a_stored_product_chat_mode_loads_as_unset_and_cannot_be_written(
    ready: TestClient, env: SimpleNamespace
) -> None:
    """Product lost the phase 2 gate: a layer that kept it loads as the default."""
    add_local(ready, make_repo(env.shared, "demo"))
    refused = ready.put(
        "/api/projects/demo/config", json={"config": {"chat": {"mode": "product"}}}
    )
    assert refused.status_code == 422
    assert refused.json()["keys"] == ["chat.mode"]

    # A layer saved while product was a mode still holds it.
    pid = _project_id("demo")
    with portal_db.get_session() as session:
        org_id = session.get(Project, pid).org_id
        save_layer(session, pid, {"chat": {"mode": "product"}}, org_id=org_id)
        session.commit()
    contexts = ready.app.state.portal.contexts
    contexts.invalidate(pid)
    assert contexts.get(pid).config.chat.mode is None


def test_hooks_change_resyncs_hooks_on_an_initialized_project(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = initialized_repo(ready, env, "demo")
    assert set(managed_hook_names(root)) == {
        "post-commit",
        "post-merge",
        "post-rewrite",
        "post-checkout",
    }
    response = ready.put(
        "/api/projects/demo/config",
        json={"config": {"scan": {"hooks": ["post-commit"]}}},
    )
    assert response.status_code == 200
    assert response.json()["hooks"]["installed"] == ["post-commit"]
    assert managed_hook_names(root) == ("post-commit",)


# ---------------------------------------------------------------------------
# Initialize, gates, migrations
# ---------------------------------------------------------------------------


def test_uninitialized_project_gates_data_routes_and_creates_no_db(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    add_local(ready, root)
    for path in ("/api/projects/demo/tree", "/api/projects/demo/chat/sessions"):
        response = ready.get(path)
        assert response.status_code == 409
        assert response.json() == {
            "error": "not initialized",
            "code": "not_initialized",
        }
    for path in ("/mcp/demo", "/mcp/demo/code"):
        mcp = ready.post(
            path,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert mcp.status_code == 409, path
    assert ready.post("/api/projects/demo/scans").status_code == 409

    assert ready.get("/api/projects/demo/config").status_code == 200
    assert (
        ready.put(
            "/api/projects/demo/config",
            json={"config": {"chat": {"max_tool_rounds": 4}}},
        ).status_code
        == 200
    )
    plan = init_project(ready, "demo", agents=["claude"], dry_run=True)
    assert plan["initialized"] is False
    assert [(f["file"], f["status"]) for f in plan["agent_files"]] == [
        (".mcp.json", "write"),
        (".claude/settings.json", "write"),
    ]
    assert not (root / ".whygraph").exists()
    assert not (root / ".mcp.json").exists()

    done = init_project(ready, "demo", agents=["claude"])
    assert done["initialized"] is True and done["marker_written"] is True
    assert history_db("demo").is_file()
    assert not (root / ".whygraph" / "whygraph.db").exists()
    assert not (root / "whygraph.toml").exists()  # acceptance #4: config is portal-side
    assert json.loads((root / ".whygraph" / "portal.json").read_text()) == {
        "slug": "demo",
        "port": PORT,
    }
    entry = json.loads((root / ".mcp.json").read_text())["mcpServers"]["whygraph"]
    assert entry == {
        "type": "http",
        "url": "http://127.0.0.1:${WHYGRAPH_PORT:-8765}/mcp/demo",
    }
    code = json.loads((root / ".mcp.json").read_text())["mcpServers"]["codegraph"]
    assert code == {
        "type": "http",
        "url": "http://127.0.0.1:${WHYGRAPH_PORT:-8765}/mcp/demo/code",
    }
    details = ready.get("/api/projects/demo").json()
    assert details["agents"] == ["claude"]
    assert details["stats"]["commits"] == 0
    assert details["agent_files"]["outdated"] is False
    assert ready.get("/api/projects/demo/chat/sessions").json() == []

    # The upgrade manifest (plan section 6.4): an edited asset whose bundled copy
    # changed is reported with its diff, and only `force` replaces it.
    manifest = root / ".whygraph" / "assets.json"
    data = json.loads(manifest.read_text())
    data["version"] = "0.0.1"
    data["files"]["claude/skills/wg-why/SKILL.md"] = "0" * 64
    manifest.write_text(json.dumps(data))
    planner = root / ".claude" / "skills" / "wg-why" / "SKILL.md"
    planner.write_text("MINE")
    assert ready.get("/api/projects/demo").json()["agent_files"] == {
        "installed_version": "0.0.1",
        "current_version": details["agent_files"]["current_version"],
        "outdated": True,
    }
    plan = init_project(ready, "demo", agents=["claude"], dry_run=True)
    edited = [f for f in plan["asset_files"] if f["status"] == "needs_confirmation"]
    assert [f["file"] for f in edited] == [".claude/skills/wg-why/SKILL.md"]
    assert "-MINE" in edited[0]["diff"] and plan["needs_confirmation"] == []
    assert planner.read_text() == "MINE"
    init_project(ready, "demo", agents=["claude"], force=True)
    assert planner.read_text() != "MINE"
    assert ready.get("/api/projects/demo").json()["agent_files"]["outdated"] is False


def test_project_details_recompute_detected_and_last_scan_status(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    (root / ".mcp.json").write_text(
        '{"mcpServers": {"whygraph": {"command": "whygraph-mcp"}}}\n'
    )
    added = add_local(ready, root)
    assert added["project"]["detected"] == added["detected"]
    details = ready.get("/api/projects/demo").json()
    assert details["detected"] == added["detected"]
    assert details["detected"]["detected_agents"][0]["agent"] == "claude"
    assert details["last_scan_status"] is None

    # Recomputed on every read (a new tab's Initialize step sees the truth).
    (root / ".mcp.json").unlink()
    # An in-repo DB is never reported (nor opened); the data-dir history is.
    (root / ".whygraph").mkdir()
    (root / ".whygraph" / "whygraph.db").touch()
    detected = ready.get("/api/projects/demo").json()["detected"]
    assert detected["detected_agents"] == [] and detected["existing_db"] is False
    history_db("demo").touch()
    detected = ready.get("/api/projects/demo").json()["detected"]
    assert detected["existing_db"] is True

    pid = _project_id("demo")
    with portal_db.get_session() as session:
        session.add(ScanRun(project_id=pid, trigger="manual", status="failed"))
        session.add(ScanRun(project_id=pid, trigger="manual", status="queued"))
    (listed,) = ready.get("/api/projects").json()["projects"]
    assert listed["last_scan_status"] == "failed"  # a queued run has not ended
    with portal_db.get_session() as session:
        session.add(ScanRun(project_id=pid, trigger="hook", status="ok"))
    assert ready.get("/api/projects/demo").json()["last_scan_status"] == "ok"


def test_init_waits_for_tracked_agent_files(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    (root / ".mcp.json").write_text('{"mcpServers": {"other": {"command": "x"}}}\n')
    _git(root, "add", ".mcp.json")
    _git(root, "commit", "-q", "-m", "mcp")
    body = add_local(ready, root)
    assert body["detected"]["detected_agents"] == []

    pending = init_project(ready, "demo", agents=["claude"])
    assert pending["needs_confirmation"] == [".mcp.json"]
    assert pending["initialized"] is False
    assert ready.get("/api/projects/demo/tree").status_code == 409

    done = init_project(ready, "demo", agents=["claude"], confirm_tracked=[".mcp.json"])
    assert done["initialized"] is True
    servers = json.loads((root / ".mcp.json").read_text())["mcpServers"]
    assert set(servers) == {"other", "whygraph", "codegraph"}


def test_init_removes_retired_agents_and_keeps_a_foreign_entry(
    ready: TestClient, env: SimpleNamespace
) -> None:
    """Plan 66 section 4.11: VS Code and Codex wiring is removed, never written."""
    root = make_repo(env.shared, "demo")
    ours = {"type": "http", "url": "http://127.0.0.1:${input:whygraph-port}/mcp/demo"}
    (root / ".vscode").mkdir()
    (root / ".vscode" / "mcp.json").write_text(
        json.dumps({"servers": {"whygraph": ours}})
    )
    (root / ".codex").mkdir()
    foreign = '[mcp_servers.whygraph]\nurl = "https://example.com/mine"\n'
    (root / ".codex" / "config.toml").write_text(foreign)
    add_local(ready, root)

    migrate = ready.post(
        "/api/projects/demo/init",
        json={"agents": ["claude"], "agent_actions": {"vscode": "migrate"}},
    )
    assert migrate.status_code == 422
    assert migrate.json()["code"] == "agent_retired"

    # The SPA sends the detected agents back: a retired one becomes remove.
    plan = init_project(ready, "demo", agents=["claude", "vscode"], dry_run=True)
    done = init_project(ready, "demo", agents=["claude", "vscode"])
    assert plan["agent_files"] == done["agent_files"]
    by = {(f["agent"], f["file"]): f for f in done["agent_files"]}
    assert by[("vscode", ".vscode/mcp.json")]["status"] == "overwrite"
    assert (
        "whygraph"
        not in json.loads((root / ".vscode" / "mcp.json").read_text())["servers"]
    )
    # A hand-written Codex entry is not ours: kept byte for byte.
    assert (root / ".codex" / "config.toml").read_text() == foreign
    assert not any(f["agent"] == "codex" for f in done["agent_files"])
    assert ready.get("/api/projects/demo").json()["agents"] == ["claude"]


def test_init_preview_reports_overrides_and_overlay_warnings(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    add_local(ready, root)
    overlay = root / ".whygraph-overrides"
    planner = overlay / "claude-code" / "skills" / "wg-why" / "SKILL.md"
    planner.parent.mkdir(parents=True)
    planner.write_text("TEAM PLANNER\n")
    (overlay / "claude").mkdir()

    plan = init_project(ready, "demo", agents=["claude"], dry_run=True)
    row = next(f for f in plan["asset_files"] if f["file"].endswith("wg-why/SKILL.md"))
    assert row["override"] == "replace" and row["upstream_diff"] is None
    assert plan["overlay_warnings"] == [
        {"path": ".whygraph-overrides/claude", "kind": "unknown_path", "detail": ""}
    ]

    done = init_project(ready, "demo", agents=["claude"], acknowledge_upstream=True)
    assert done["marker_written"] is True
    assert (root / ".claude" / "skills" / "wg-why" / "SKILL.md").read_text() == (
        "TEAM PLANNER\n"
    )


def test_init_refuses_a_symlinked_asset_bases(
    ready: TestClient, env: SimpleNamespace, tmp_path: Path
) -> None:
    root = make_repo(env.shared, "demo")
    add_local(ready, root)
    outside = tmp_path / "outside-bases"
    outside.mkdir()
    (root / ".whygraph").mkdir(exist_ok=True)
    (root / ".whygraph" / "asset-bases").symlink_to(outside, target_is_directory=True)

    response = ready.post("/api/projects/demo/init", json={"agents": ["claude"]})

    assert response.status_code == 409
    assert response.json()["code"] == "unsafe_path"
    assert list(outside.iterdir()) == []
    assert not (root / ".whygraph" / "assets.json").exists()
    assert not (root / ".claude").exists()


def test_init_reports_a_foreign_codegraph_and_replaces_it_only_when_asked(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    foreign = {"type": "stdio", "command": "codegraph", "args": ["serve", "--mcp"]}
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"codegraph": foreign}}))
    hooks = root / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "post-commit").write_text("#!/bin/sh\n# >>> codegraph sync hook >>>\n")
    detected = add_local(ready, root)["detected"]
    assert [
        (e["agent"], e["shape"], e["tracked"]) for e in detected["codegraph_entries"]
    ] == [("claude", "stdio", False)]
    assert detected["detected_agents"] == []  # the whygraph-only list is unchanged
    assert detected["codegraph_hooks"] == [str(hooks / "post-commit")]

    kept = init_project(ready, "demo", agents=["claude"])
    assert kept["foreign_codegraph"] == [
        {"file": ".mcp.json", "description": "a local command (stdio) server"}
    ]
    assert kept["codegraph_hooks"] == [str(hooks / "post-commit")]
    assert "--mcp" not in json.dumps(kept["foreign_codegraph"])
    servers = json.loads((root / ".mcp.json").read_text())["mcpServers"]
    assert servers["codegraph"] == foreign and "whygraph" in servers

    replaced = init_project(
        ready, "demo", agents=["claude"], replace_codegraph=[".mcp.json"]
    )
    assert replaced["foreign_codegraph"] == []
    servers = json.loads((root / ".mcp.json").read_text())["mcpServers"]
    assert servers["codegraph"]["url"].endswith("/mcp/demo/code")


def test_an_older_revision_db_opens_cleanly_with_a_backup(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    old_revision = "4e231ec6f0e1"  # before the chat tables
    # The history the portal kept for project "demo": the add re-attaches it.
    seed_history(root, "demo", revision=old_revision)

    body = add_local(ready, root)
    assert body["project"]["slug"] == "demo"
    assert body["detected"]["existing_db"] is True
    with portal_db.get_session() as session:
        project = session.exec(select(Project)).one()
        project.initialized_at = "2026-01-01T00:00:00+00:00"
        session.add(project)

    response = ready.get("/api/projects/demo/chat/sessions")
    assert response.status_code == 200, response.text
    assert response.json() == []
    backup = history_db("demo").parent / "backups" / f"whygraph-{old_revision}.db"
    assert backup.is_file()
    assert not (root / ".whygraph").exists()
    assert ready.get("/api/projects/demo").json()["stats"] is not None


def test_unknown_node_is_a_json_404(ready: TestClient, env: SimpleNamespace) -> None:
    initialized_repo(ready, env, "demo")
    response = ready.get("/api/projects/demo/node/evidence?qualified_name=pkg.nope")
    assert response.status_code == 404
    assert "not found" in response.json()["error"]


def test_two_projects_side_by_side_do_not_bleed(
    ready: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.core import get_config
    from whygraph.core.context import current_project
    from whygraph.mcp.targets import repo_root

    root_a = initialized_repo(ready, env, "alpha")
    root_b = initialized_repo(ready, env, "beta")
    ready.put(
        "/api/portal/defaults", json={"secrets": {"llm": {"anthropic": "sk-a-0001"}}}
    )
    seen: list[tuple[str, Path, Path]] = []

    def _fake_run_turn(*, client, history, registry=None, **kwargs):
        # Runs inside the StreamingResponse generator, in the threadpool.
        ctx = current_project()
        seen.append((ctx.slug, repo_root(), get_config().whygraph_db))
        yield TextDelta(text=f"hello from {ctx.slug}")
        yield TurnDone("stop", 1, 2)

    monkeypatch.setattr(serve_chat, "run_turn", _fake_run_turn)
    monkeypatch.setattr(serve_chat, "make_chat_client", lambda *a, **k: object())

    for slug in ("alpha", "beta"):
        session = ready.post(f"/api/projects/{slug}/chat/sessions", json={}).json()
        stream = ready.post(
            f"/api/projects/{slug}/chat/sessions/{session['id']}/messages",
            json={"content": f"question for {slug}"},
        )
        assert stream.status_code == 200
        assert f"hello from {slug}" in stream.text

    assert seen == [
        ("alpha", root_a, history_db("alpha")),
        ("beta", root_b, history_db("beta")),
    ]
    alpha = ready.get("/api/projects/alpha/chat/sessions").json()
    beta = ready.get("/api/projects/beta/chat/sessions").json()
    assert [s["title"] for s in alpha] == ["question for alpha"]
    assert [s["title"] for s in beta] == ["question for beta"]
    assert ready.get("/api/projects/alpha/tree").status_code == 200


# ---------------------------------------------------------------------------
# PATCH / DELETE
# ---------------------------------------------------------------------------


def test_patch_renames_the_name_only(ready: TestClient, env: SimpleNamespace) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    renamed = ready.patch("/api/projects/demo", json={"name": "Demo App"})
    assert renamed.status_code == 200
    assert (renamed.json()["slug"], renamed.json()["name"]) == ("demo", "Demo App")
    for body in ({"slug": "other"}, {"name": "x", "slug": "other"}, {"name": " "}):
        assert ready.patch("/api/projects/demo", json=body).status_code == 422
    assert ready.get("/api/projects/other").status_code == 404


def test_remove_strips_hooks_markers_and_only_whygraph_entries(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    (root / ".mcp.json").write_text('{"mcpServers": {"other": {"command": "x"}}}\n')
    add_local(ready, root)
    init_project(ready, "demo", agents=["claude"])
    assert ready.get("/api/projects/demo/chat/sessions").status_code == 200
    db_path = history_db("demo").resolve()
    assert db_path in db_engine._engines
    assert not (root / ".whygraph" / "whygraph.db").exists()

    removed = ready.request(
        "DELETE", "/api/projects/demo", json={"strip_agent_entries": True}
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["history_deleted"] is False  # kept locally (D9)
    assert db_path not in db_engine._engines
    assert managed_hook_names(root) == ()
    assert not (root / ".whygraph" / "portal.json").exists()
    assert not (root / ".whygraph" / "portal.env").exists()
    assert json.loads((root / ".mcp.json").read_text()) == {
        "mcpServers": {"other": {"command": "x"}}
    }
    # The repo and the project's history in the data dir stay.
    assert db_path.is_file() and (root / "sample.py").is_file()
    assert ready.get("/api/projects/demo").status_code == 404

    # Re-add: a fresh registration, not initialized, fresh context; the
    # kept history is re-attached.
    again = add_local(ready, root)
    assert again["project"]["slug"] == "demo"
    assert again["detected"]["existing_db"] is True
    assert ready.get("/api/projects/demo/tree").status_code == 409
    init_project(ready, "demo")
    assert ready.get("/api/projects/demo/tree").status_code == 200


def test_remove_deletes_the_agent_helper_before_sync_hooks(
    ready: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.hooks import agent_hook_helper_path, helper_path
    from whygraph.portal import routes as portal_routes

    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    add_local(ready, root)
    init_project(ready, "demo", agents=["claude"])
    assert agent_hook_helper_path(root).is_file() and helper_path(root).is_file()
    settings = json.loads((root / ".claude" / "settings.json").read_text())
    assert set(settings["hooks"]) == {
        "SessionStart",
        "PostToolUse",
        "UserPromptSubmit",
        "PreToolUse",
        "Stop",
    }

    calls: list[str] = []
    real_remove = portal_routes.remove_agent_hook_helper
    real_sync = portal_routes.sync_hooks

    def remove(project_root: Path) -> bool:
        calls.append("remove_agent_hook_helper")
        return real_remove(project_root)

    def sync(project_root: Path, names) -> object:
        calls.append(f"sync_hooks({list(names)})")
        return real_sync(project_root, names)

    monkeypatch.setattr(portal_routes, "remove_agent_hook_helper", remove)
    monkeypatch.setattr(portal_routes, "sync_hooks", sync)

    removed = ready.request(
        "DELETE", "/api/projects/demo", json={"strip_agent_entries": True}
    )

    assert removed.status_code == 200, removed.text
    assert calls == ["remove_agent_hook_helper", "sync_hooks([])"]
    assert not (root / ".git" / "whygraph").exists()  # both helpers and the dir
    assert json.loads((root / ".claude" / "settings.json").read_text()) == {}
    files = {f["file"]: f["status"] for f in removed.json()["agent_files"]}
    assert files == {".mcp.json": "overwrite", ".claude/settings.json": "overwrite"}


def test_remove_asks_before_rewriting_a_tracked_settings_json(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    add_local(ready, root)
    init_project(ready, "demo", agents=["claude"])
    _git(root, "add", "-f", ".claude/settings.json")
    before = (root / ".claude" / "settings.json").read_text()

    refused = ready.request(
        "DELETE", "/api/projects/demo", json={"strip_agent_entries": True}
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "needs_confirmation"
    assert [f["file"] for f in refused.json()["agent_files"]] == [
        ".claude/settings.json"
    ]
    assert (root / ".claude" / "settings.json").read_text() == before
    assert ready.get("/api/projects/demo").status_code == 200

    done = ready.request(
        "DELETE",
        "/api/projects/demo",
        json={
            "strip_agent_entries": True,
            "confirm_tracked": [".claude/settings.json"],
        },
    )
    assert done.status_code == 200, done.text
    assert json.loads((root / ".claude" / "settings.json").read_text()) == {}


def test_a_declined_tracked_settings_json_still_initializes(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.json").write_text('{"model": "x"}\n')
    _git(root, "add", ".claude/settings.json")
    add_local(ready, root)

    done = init_project(ready, "demo", agents=["claude"])

    assert done["initialized"] is True and done["marker_written"] is True
    pending = [f for f in done["agent_files"] if f["status"] == "needs_confirmation"]
    assert [f["file"] for f in pending] == [".claude/settings.json"]
    assert pending[0]["reason"].startswith("hooks not installed")
    assert (root / ".claude" / "settings.json").read_text() == '{"model": "x"}\n'


def test_remove_is_refused_while_a_scan_is_queued(
    ready: TestClient, env: SimpleNamespace
) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    with portal_db.get_session() as session:
        session.add(ScanRun(project_id=_project_id("demo"), trigger="manual"))
    assert ready.delete("/api/projects/demo").status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"source": "github", "installation_id": 7, "repo_id": 501},
        {"source": "github", "installation_id": 7, "repo_id": 501, "name": "W"},
    ],
)
def test_local_mode_refuses_a_github_project(ready: TestClient, body: dict) -> None:
    response = ready.post("/api/projects", json=body)
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "source_not_allowed"
    with portal_db.get_session() as session:
        assert session.exec(select(Project.id)).all() == []


@pytest.mark.parametrize(
    "body",
    [
        # The pre-M2d-2 clone body: a URL is no field of either source.
        {"source": "github", "url": "https://github.com/acme/widget"},
        {"source": "github", "installation_id": 7},  # repo_id missing
        {"source": "github", "installation_id": "x", "repo_id": 1},
        {"source": "github", "installation_id": 7, "repo_id": 501, "path": "/x"},
        {"source": "local", "path": "/x", "installation_id": 7},
        {"source": "local", "path": "/x", "url": "https://github.com/o/r"},
        {"source": "local"},  # path missing
        {"source": "gitlab", "path": "/x"},
        {"path": "/x"},
    ],
)
def test_add_project_bodies_are_one_per_source(ready: TestClient, body: dict) -> None:
    """The discriminated union: neither source can carry the other's fields."""
    response = ready.post("/api/projects", json=body)
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("code", ["bad_token", "no_access", "not_found"])
def test_add_local_maps_token_probe_errors(
    ready: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    root = make_repo(env.shared, "linked", remote="https://github.com/acme/widget.git")
    seen: list = []

    def _access(owner, name, token, **kw):
        seen.append((owner, name, token))
        raise RepoAccessError(code, f"{code} for {owner}/{name}")

    monkeypatch.setattr("whygraph.portal.routes.check_repo_access", _access)
    response = ready.post(
        "/api/projects",
        json={"source": "local", "path": str(root), "token": "ghp_typed_1234567"},
    )
    assert response.status_code == 400, response.text
    assert response.json()["code"] == code
    assert seen == [("acme", "widget", "ghp_typed_1234567")]


def test_add_local_probe_failure_scrubs_token_shapes(
    ready: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(env.shared, "linked", remote="https://github.com/acme/widget.git")
    typed = "ghp_typed_token_7777777"
    other = "ghs_1_eyJhbGciOiJSUzI1NiJ9.payload_part"

    def _access(owner, name, token, **kw):
        raise GitHubError(f"probe failed: {token} and {other[:30]}*********")

    monkeypatch.setattr("whygraph.portal.routes.check_repo_access", _access)
    response = ready.post(
        "/api/projects", json={"source": "local", "path": str(root), "token": typed}
    )
    assert response.status_code == 502, response.text
    assert response.json()["code"] == "github_error"
    assert typed not in response.text and other[:12] not in response.text
    assert "*****" not in response.text


def _legacy_github_row(env: SimpleNamespace, slug: str = "legacy") -> Path:
    """A local-mode GitHub clone made by an earlier build (M2d-2 section 0.2 #16)."""
    clone = make_repo(env.data / "repos", slug)
    seed_codegraph(clone)
    with use_project(manual_ctx(clone, slug=slug)):
        ensure_initialized()  # what that build's Initialize left
    with portal_db.get_session() as session:
        session.add(
            Project(
                org_id=builtin_org_id(session),
                slug=slug,
                name=slug,
                source="github",
                root=f"repos/{slug}",
                remote_url=f"https://github.com/acme/{slug}",
                initialized_at="2026-10-01T00:00:00+00:00",
            )
        )
    return clone


def test_a_local_github_row_is_listed_unsupported_unscannable_and_removable(
    ready: TestClient, env: SimpleNamespace
) -> None:
    clone = _legacy_github_row(env)
    initialized_repo(ready, env, "demo")
    listed = {p["slug"]: p for p in ready.get("/api/projects").json()["projects"]}
    assert (listed["legacy"]["source"], listed["legacy"]["source_supported"]) == (
        "github",
        False,
    )
    assert listed["demo"]["source_supported"] is True
    assert ready.get("/api/projects/legacy").json()["source_supported"] is False
    # Neither row is an import: no repo name or installation account to show.
    for row in (listed["legacy"], listed["demo"]):
        assert (row["github_full_name"], row["installation_account"]) == (None, None)

    for body in (None, {"trigger": "manual"}, {"trigger": "describe"}):
        refused = ready.post("/api/projects/legacy/scans", json=body)
        assert refused.status_code == 409, refused.text
        assert refused.json().get("code") == "source_not_allowed", refused.text
    init = ready.post("/api/projects/legacy/init", json={"agents": []})
    assert init.status_code == 409 and init.json()["code"] == "source_not_allowed"
    assert ready.post("/api/projects/legacy/sync").status_code == 404  # route gone
    with portal_db.get_session() as session:
        # Only demo's first scan, queued by its Initialize.
        assert (
            session.exec(
                select(ScanRun.id)
                .join(Project, Project.id == ScanRun.project_id)
                .where(Project.slug == "legacy")
            ).all()
            == []
        )

    refused = ready.delete("/api/projects/legacy")
    assert refused.status_code == 409 and refused.json()["code"] == "confirm_name"
    removed = ready.request(
        "DELETE", "/api/projects/legacy", json={"confirm_name": "legacy"}
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["checkout_deleted"] is True
    assert removed.json()["history_deleted"] is False  # kept locally (D9)
    assert not clone.exists()


def test_remove_never_rmtrees_outside_the_repos_dir(
    ready: TestClient, env: SimpleNamespace
) -> None:
    outside = make_repo(env.tmp / "precious", "keep")
    with portal_db.get_session() as session:
        session.add(
            Project(
                org_id=builtin_org_id(session),
                slug="evil",
                name="evil",
                source="github",
                root=str(outside),
            )
        )
    response = ready.request(
        "DELETE", "/api/projects/evil", json={"confirm_name": "evil"}
    )
    assert response.status_code == 200
    assert response.json()["checkout_deleted"] is False
    assert (outside / "sample.py").is_file()


def test_scan_endpoints_without_runs(ready: TestClient, env: SimpleNamespace) -> None:
    # Scanning itself is covered by tests/test_portal_runner.py. Not
    # initialized: the first Initialize would queue the first scan.
    add_local(ready, make_repo(env.shared, "demo"))
    assert ready.get("/api/projects/demo/scans").json() == {"runs": [], "next": None}
    assert ready.get("/api/projects/demo/scans/1").status_code == 404
    assert ready.get("/api/projects/demo/scans/1/events").status_code == 404


# ---------------------------------------------------------------------------
# Unit: shared folders and discovery
# ---------------------------------------------------------------------------


def test_parse_shared_folders_refuses_root_and_the_data_dir(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    ok = tmp_path / "ok"
    ok.mkdir()
    value = ":".join(
        ["/", str(data), str(data / "inner"), str(tmp_path), "rel", str(ok), str(ok)]
    )
    assert portal_repos.parse_shared_folders(value, data) == (
        Path(os.path.realpath(ok)),
    )


def test_discovery_skips_links_and_noise_and_caps_depth(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    make_repo(shared, "top")
    make_repo(shared / "a" / "b" / "c", "deep")  # depth 4
    make_repo(shared / "a" / "b" / "c" / "d", "too-deep")  # depth 5
    make_repo(shared / "node_modules", "vendored")
    make_repo(shared / ".hidden", "dotted")
    outside = make_repo(tmp_path / "outside", "linked")
    (shared / "link").symlink_to(outside)
    found = {p.name for p in portal_repos.discover_repos((shared,))}
    assert found == {"top", "deep"}


def test_check_path_suggestion_is_never_root_or_home(tmp_path: Path) -> None:
    home_repo = Path.home() / "whygraph-test-nonexistent-repo"
    result = portal_repos.check_path(str(home_repo), (), tmp_path / "data")
    assert result["folder_suggestion"] == str(Path(os.path.realpath(home_repo)))
    result = portal_repos.check_path("/whygraph-nope", (), tmp_path / "data")
    assert result["folder_suggestion"] == "/whygraph-nope"
    spaced = portal_repos.check_path("/tmp/with space/repo", (), tmp_path / "data")
    assert spaced["command"].endswith("'" + os.path.realpath("/tmp/with space") + "'")


# ---------------------------------------------------------------------------
# CLI: whygraph portal
# ---------------------------------------------------------------------------


def _record_server_runs(monkeypatch: pytest.MonkeyPatch, runs: list[dict]) -> None:
    """Replace ``PortalServer.run`` with a recorder of the uvicorn config."""
    from whygraph.portal.app import PortalServer

    def _run(self: PortalServer) -> None:
        c = self.config
        runs.append(
            {
                "port": c.port,
                "host": c.host,
                "timeout_graceful_shutdown": c.timeout_graceful_shutdown,
                "workers": c.workers,
            }
        )

    monkeypatch.setattr(PortalServer, "run", _run)


CLI_DATABASE_URL = "postgresql+psycopg://whygraph@whygraph-portal-postgres/whygraph"
"""A well-formed URL for CLI tests whose server run is stubbed (never connected)."""


def test_portal_cli_refuses_a_public_bind_outside_the_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from whygraph.cli import main

    runs: list[dict] = []
    _record_server_runs(monkeypatch, runs)
    monkeypatch.delenv("WHYGRAPH_IN_IMAGE", raising=False)
    monkeypatch.setenv("WHYGRAPH_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("WHYGRAPH_DATABASE_URL", CLI_DATABASE_URL)
    monkeypatch.chdir(tmp_path)

    refused = CliRunner().invoke(main, ["portal", "--host", "0.0.0.0"])
    assert refused.exit_code == 2
    assert "whygraph up" in refused.output
    assert runs == []

    ok = CliRunner().invoke(main, ["portal", "--host", "0.0.0.0", "--dev-expose"])
    assert ok.exit_code == 0, ok.output
    monkeypatch.setenv("WHYGRAPH_IN_IMAGE", "1")
    in_image = CliRunner().invoke(
        main, ["portal", "--host", "0.0.0.0", "--port", "9001"]
    )
    assert in_image.exit_code == 0, in_image.output
    assert len(runs) == 2
    for kw in runs:
        assert kw["timeout_graceful_shutdown"] == 10
        assert kw["workers"] == 1
    assert runs[1]["port"] == 9001


def test_portal_cli_drops_ambient_llm_variables(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from whygraph.cli import main

    runs: list[dict] = []
    _record_server_runs(monkeypatch, runs)
    monkeypatch.setenv("WHYGRAPH_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("WHYGRAPH_DATABASE_URL", CLI_DATABASE_URL)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://x")
    monkeypatch.chdir(tmp_path)

    # The CLI configures the `whygraph` logger with propagate=False, so attach
    # caplog's handler to it directly.
    whygraph_log = logging.getLogger("whygraph")
    whygraph_log.addHandler(caplog.handler)
    try:
        with caplog.at_level("WARNING", logger="whygraph"):
            result = CliRunner().invoke(main, ["portal"])
    finally:
        whygraph_log.removeHandler(caplog.handler)
    assert result.exit_code == 0, result.output
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert "OPENAI_BASE_URL" not in os.environ
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "ANTHROPIC_API_KEY" in message and "OPENAI_BASE_URL" in message
    assert "sk-test" not in message


def test_portal_cli_refuses_a_data_dir_another_portal_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import fcntl

    from whygraph.cli import main

    runs: list[dict] = []
    _record_server_runs(monkeypatch, runs)
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    # `--data` exports WHYGRAPH_DATA; setenv first so teardown restores it.
    monkeypatch.setenv("WHYGRAPH_DATA", str(data))
    monkeypatch.setenv("WHYGRAPH_DATABASE_URL", CLI_DATABASE_URL)
    with open(data / "portal.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        refused = CliRunner().invoke(main, ["portal", "--data", str(data)])
    assert refused.exit_code == 2
    assert "already using" in refused.output
    assert runs == []
    ok = CliRunner().invoke(main, ["portal", "--data", str(data)])
    assert ok.exit_code == 0, ok.output
    assert len(runs) == 1


def test_portal_cli_needs_a_database_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from whygraph.cli import main

    runs: list[dict] = []
    _record_server_runs(monkeypatch, runs)
    monkeypatch.setenv("WHYGRAPH_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("WHYGRAPH_DATABASE_PASSWORD_FILE", raising=False)
    monkeypatch.chdir(tmp_path)
    for value in (None, "sqlite:///portal.db"):
        if value is None:
            monkeypatch.delenv("WHYGRAPH_DATABASE_URL", raising=False)
        else:
            monkeypatch.setenv("WHYGRAPH_DATABASE_URL", value)
        refused = CliRunner().invoke(main, ["portal"])
        assert refused.exit_code == 2, refused.output
        assert "The portal stores its data in Postgres" in refused.output
        assert "whygraph up" in refused.output
    assert (
        "WHYGRAPH_DATABASE_URL is not set"
        in CliRunner()
        .invoke(main, ["portal"], env={"WHYGRAPH_DATABASE_URL": ""})
        .output
    )
    monkeypatch.setenv("WHYGRAPH_DATABASE_URL", CLI_DATABASE_URL)
    monkeypatch.setenv("WHYGRAPH_DATABASE_PASSWORD_FILE", str(tmp_path / "missing"))
    refused = CliRunner().invoke(main, ["portal"])
    assert refused.exit_code == 2 and "cannot read" in refused.output
    assert runs == []
    assert not (tmp_path / "data" / "portal.lock").exists()  # before the lock


def test_portal_cli_exits_3_when_the_database_stays_unreachable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from whygraph.cli import main
    from whygraph.portal.app import PortalServer

    def _run(self: PortalServer) -> None:
        self._portal_app.state.portal.startup_error = (
            portal_db.PortalDatabaseUnreachable(
                "whygraph-portal-postgres:5432/whygraph"
            )
        )

    monkeypatch.setattr(PortalServer, "run", _run)
    monkeypatch.setenv("WHYGRAPH_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("WHYGRAPH_DATABASE_URL", CLI_DATABASE_URL)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["portal"])
    assert result.exit_code == 3, result.output
    assert "unreachable at whygraph-portal-postgres:5432/whygraph" in result.output
    assert "is the whygraph-portal-postgres container running?" in result.output


def test_import_drops_claude_cli_settings_and_never_stores_the_token(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    (root / "whygraph.toml").write_text(
        '[llm]\nmodel = "claude-cli/claude-opus-4-7"\n'
        '[llm.claude_cli]\noauth_token = "sk-ant-oat01-imported77"\n'
    )
    response = ready.post("/api/projects", json={"source": "local", "path": str(root)})
    assert response.status_code == 201
    assert "sk-ant-oat01-imported77" not in response.text
    report = response.json()["import"]
    assert report["secrets_moved"] == []
    assert any("claude-cli provider was removed" in w for w in report["warnings"])
    config = ready.get("/api/projects/demo/config").json()
    assert "claude_oauth_token" not in config["secrets"]
    assert config["config"].get("llm", {}) == {}


def test_the_claude_oauth_token_secret_is_refused(
    ready: TestClient, env: SimpleNamespace
) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    for path in ("/api/portal/defaults", "/api/projects/demo/config"):
        response = ready.put(
            path, json={"secrets": {"claude_oauth_token": "sk-ant-oat01-abcd1234"}}
        )
        assert response.status_code == 422, path
        assert "sk-ant-oat01-abcd1234" not in response.text
    claude_key = ready.put(
        "/api/portal/defaults", json={"secrets": {"llm": {"claude-cli": "sk-x"}}}
    )
    assert claude_key.status_code == 422


def test_import_keeps_only_valid_areas_and_the_add_succeeds(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    (root / "whygraph.toml").write_text(
        '[areas.good]\npaths = ["src/good/"]\n'
        '[areas.bad]\npaths = ["../etc"]\n'
        '[areas.leaky]\npaths = ["src/"]\ntoken = "ghp_not_stored"\n'
        '[chat]\neffort = "turbo"\n'
    )
    response = ready.post("/api/projects", json={"source": "local", "path": str(root)})
    assert response.status_code == 201, response.text
    assert "ghp_not_stored" not in response.text
    hints = {d["key"]: d["hint"] for d in response.json()["import"]["dropped"]}
    assert set(hints) == {"areas.bad", "areas.leaky", "chat.effort"}
    assert hints["areas.bad"].startswith("not a valid value: ")
    config = ready.get("/api/projects/demo/config")
    assert config.status_code == 200
    assert config.json()["config"]["areas"] == {"good": {"paths": ["src/good/"]}}


def test_put_config_rejects_invalid_areas_with_keys(
    ready: TestClient, env: SimpleNamespace
) -> None:
    add_local(ready, make_repo(env.shared, "demo"))
    url = "/api/projects/demo/config"
    bad = ready.put(url, json={"config": {"areas": {"bad": {"paths": ["../x"]}}}})
    assert bad.status_code == 422
    assert bad.json()["keys"] == ["areas.bad"]
    extra = ready.put(
        url, json={"config": {"areas": {"x": {"paths": ["a/"], "color": "red"}}}}
    )
    assert extra.status_code == 422
    assert extra.json()["keys"] == ["areas.x"]
    reserved = ready.put(url, json={"config": {"areas": {"token": {"paths": ["a/"]}}}})
    assert reserved.status_code == 422
    ok = ready.put(
        url, json={"config": {"areas": {"api": {"paths": ["src/api/"], "labels": []}}}}
    )
    assert ok.status_code == 200, ok.text
    assert ready.get(url).json()["config"]["areas"]["api"]["paths"] == ["src/api/"]
    # Unchanged stored values are not re-checked: an unrelated save still works.
    same = ready.put(
        url,
        json={
            "config": {
                "areas": {"api": {"paths": ["src/api/"], "labels": []}},
                "chat": {"max_tool_rounds": 4},
            }
        },
    )
    assert same.status_code == 200, same.text


def test_defaults_refuse_areas(ready: TestClient) -> None:
    bad = ready.put(
        "/api/portal/defaults",
        json={"config": {"areas": {"x": {"paths": ["a/"]}}}},
    )
    assert bad.status_code == 422
    assert bad.json()["keys"] == ["areas"]
