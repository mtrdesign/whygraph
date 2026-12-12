"""Building a :class:`~whygraph.core.context.ProjectContext` from portal rows.

The context a request (or MCP call) runs under is assembled from the
portal database:

1. Each config layer - the project's org defaults row, then its own row -
   goes through :func:`whygraph.core.config.normalize_v2`, then the two
   are deep-merged with :func:`~whygraph.core.config.merge_v2` (the
   project wins).
2. The DB paths are **forced** to the data directory's
   ``projects/<org>/<slug>/whygraph.db`` and ``<root>/.codegraph/codegraph.db``,
   whatever the rows say (plan rule 4.2.1 #2): a config pointing at another
   project's database, or at the portal's own, is never opened, and a
   repository cannot influence where its history lives. A *symlink* at
   those paths is refused where the DB is opened
   (:mod:`whygraph.portal.paths`).
3. Decrypted secrets are injected **in memory only**: the project's key
   for a provider, else its org's default (never another org's) - except
   that an org-default key is never injected into a project that
   overrides that provider's endpoint (rule 3), and a secret that no
   longer decrypts is skipped (never falling back to a different scope's
   key).
4. :meth:`whygraph.core.config.Config.from_dict` builds the frozen
   ``Config``. Its ``api_key`` / ``scan_token`` fields are excluded from
   ``repr``, so a traceback never prints a live key.
5. A ``platform`` project (one *linked* to a WhyGraph platform, M2e) gets
   a :class:`~whygraph.portal.linked.LinkedProject` as its ``remote``
   instead of any secrets - its history lives on the platform, and the
   presence of a ``remote`` is what makes :func:`whygraph.db.get_engine`
   refuse to open a local database for it.
6. Every other project gets ``request_embed_sync`` (plan 75 section 5.6):
   the seam through which a semantic search asks the portal for an
   embedding sync of this project. It is bound to the project's **id**
   and is ``None`` for a linked project.

:class:`ContextCache` keeps one built context per project; a cache miss
does its database and Fernet work on a worker thread
(:meth:`ContextCache.aget`), never on the event loop.
"""

from __future__ import annotations

import logging
import threading
from functools import partial
from pathlib import Path
from typing import Any, Callable

import anyio.to_thread
from cryptography.fernet import InvalidToken
from sqlalchemy import or_
from sqlmodel import Session, select

from whygraph.core.config import Config, merge_v2, normalize_v2
from whygraph.core.context import ProjectContext

from .config_layers import endpoint_of, load_layer
from .db import data_dir, get_session
from .linked import LinkedProject
from .models import Organization, PlatformLink, Project, Secret
from .paths import codegraph_db_path, project_db_path
from .platform_client import PlatformHttp
from .secrets import (
    GITHUB_TOKEN,
    LLM_API_KEY,
    LLM_KEY_PROVIDERS,
    decrypt,
)

_log = logging.getLogger(__name__)


class ProjectNotFound(LookupError):
    """No project row exists for the requested id."""


def resolve_root(project: Project) -> Path:
    """Return a project's absolute repository root.

    Parameters
    ----------
    project : Project
        A project row. A relative ``root`` (a GitHub clone, stored as
        ``repos/<org slug>/<slug>``) resolves against the data directory.

    Returns
    -------
    Path
        The absolute root.
    """
    root = Path(project.root)
    return root if root.is_absolute() else data_dir() / root


def build_project_context(
    session: Session,
    project: Project,
    *,
    transport: Any = None,
    embed_sync: Callable[[int], None] | None = None,
) -> ProjectContext:
    """Assemble a project's :class:`ProjectContext` from the portal DB.

    Parameters
    ----------
    session : Session
        A portal DB session.
    project : Project
        The project row (``project.id`` must be set).
    transport : httpx.BaseTransport, optional
        Replaces the network of a linked project's platform client (tests
        plug a fake platform in); ``None`` in a real run.
    embed_sync : callable, optional
        ``(project id) -> None``: asks the portal for an embedding sync of
        that project and returns at once. A project that is not linked
        gets it, bound to its id, as ``request_embed_sync``. ``None``
        (default) sets no seam.

    Returns
    -------
    ProjectContext
        ``slug``, the absolute ``root`` and a validated ``Config`` with
        forced DB paths and decrypted secrets injected (see the module
        docstring). A ``platform`` project also carries its ``remote``,
        and every other project its ``request_embed_sync``.

    Raises
    ------
    whygraph.core.config.ConfigError
        If the merged config fails validation.
    ValueError
        If a linked project's stored origins are no longer acceptable (an
        ``http`` platform without the development switch) - loudly, because
        a linked project without a ``remote`` would read a local database.
    """
    root = resolve_root(project)
    project_layer, merged = _merged_layer(session, project, root)
    remote = None
    key_scopes: dict[str, str] = {}
    request_embed_sync: Callable[[], None] | None = None
    if project.source == "platform":  # a linked project reads no secrets
        remote = _linked_remote(session, project, transport)
    else:
        key_scopes = _inject_secrets(session, project, project_layer, merged)
        if embed_sync is not None and project.id is not None:
            # By id, never by slug: a slug repeats across orgs.
            request_embed_sync = partial(embed_sync, project.id)
    return ProjectContext(
        slug=project.slug,
        root=root,
        config=Config.from_dict(merged, root),
        remote=remote,
        key_scopes=key_scopes,
        scanned_head=_scanned_head_reader(project.id),
        request_embed_sync=request_embed_sync,
    )


def _scanned_head_reader(project_id: int | None) -> Callable[[], str | None]:
    """A reader of ``projects.last_scanned_head`` that is current on every call.

    The context is cached across scans, so the head is read from the row
    when asked (``whygraph://repo/overview``'s ``freshness``), never
    copied into the context.
    """

    def read() -> str | None:
        if project_id is None:
            return None
        with get_session() as session:
            project = session.get(Project, project_id)
            return None if project is None else project.last_scanned_head

    return read


def _linked_remote(
    session: Session, project: Project, transport: Any
) -> LinkedProject | None:
    """The platform a ``platform`` project's reads go to (M2e plan section 4.10).

    The connection token is decrypted into the client and never written
    anywhere else. A token that no longer decrypts is left out rather than
    guessed at: the platform then answers ``401 invalid_token`` and the
    link reads as revoked, which is the truth the user has to act on.
    """
    row = session.get(PlatformLink, project.id)
    if row is None:  # a platform project always has one; a bare row is inert
        _log.warning("project %s is linked but has no link row", project.slug)
        return None
    try:
        token: str | None = decrypt(row.token_ciphertext)
    except InvalidToken:
        _log.warning(
            "the connection token of project %s is unreadable; reconnect it",
            project.slug,
        )
        token = None
    return LinkedProject(
        PlatformHttp(
            platform_origin=row.platform_origin,
            api_origin=row.api_origin,
            token=token,
            transport=transport,
        ),
        slug=row.remote_slug,
        org=row.org_slug,
        platform_origin=row.platform_origin,
        status=row.status,
        reason=row.status_reason,
        # So every call persists what it learned about the link (M2e 4.11).
        project_id=project.id,
    )


def resolved_layer(session: Session, project: Project) -> dict:
    """The project's merged config v2 dict with forced DB paths and **no** secrets.

    This is what the scan child receives as
    ``WHYGRAPH_CONFIG_JSON``; secrets reach it only as environment
    variables (plan section 4.6).

    Parameters
    ----------
    session : Session
        A portal DB session.
    project : Project
        The project row.

    Returns
    -------
    dict
        The global layer deep-merged with the project layer (each
        normalized), with ``codegraph_db`` forced to the root's and
        ``whygraph_db`` to the project's data-dir DB - except that a linked
        (``platform``) project's has **no** ``whygraph_db``: its child never
        sees a history path (plan decision D23).
    """
    _, merged = _merged_layer(session, project, resolve_root(project))
    if project.source == "platform":
        merged.pop("whygraph_db", None)
    return merged


def _merged_layer(session: Session, project: Project, root: Path) -> tuple[dict, dict]:
    """Return ``(project_layer, merged)`` - normalized, merged, DB paths forced.

    A linked (``platform``) project is built from the ``Config`` defaults and
    the project layer's ``[scan]`` table only (hooks); its org layer is
    never read (M2e plan section 4.9).
    """
    if project.source == "platform":
        raw = load_layer(session, project.id, org_id=project.org_id)
        scan = raw.get("scan")
        org_layer: dict = {}
        project_raw = {"scan": scan} if isinstance(scan, dict) else {}
    else:
        org_layer = load_layer(session, None, org_id=project.org_id)
        project_raw = load_layer(session, project.id, org_id=project.org_id)
    global_layer, _ = normalize_v2(org_layer, root)
    project_layer, _ = normalize_v2(project_raw, root)
    merged = merge_v2(global_layer, project_layer)

    # Rule 4.2.1 #2: the DB paths are forced, never a row's value: the
    # history in the data directory (absolute, since data_dir() is), the
    # index in the root. .paths.check_project_db / check_project_paths
    # examine them before a DB is opened (the initialized gate, migrations,
    # the runner).
    org = session.get(Organization, project.org_id)
    if org is None:
        raise ProjectNotFound(f"the org of project {project.slug!r} is gone")
    merged["whygraph_db"] = str(project_db_path(data_dir(), org.slug, project.slug))
    merged["codegraph_db"] = str(codegraph_db_path(root))
    return project_layer, merged


def _inject_secrets(
    session: Session, project: Project, project_layer: dict, merged: dict
) -> dict[str, str]:
    """Write decrypted keys and tokens into ``merged`` (in memory).

    Only the project's own org's secrets are read: its org defaults
    (the "global" scope below) and the project's. The GitHub token is a
    project secret when the project has one, else the org default.

    Returns the key decision per LLM provider (``project`` / ``org`` /
    ``none``): only stored keys count, never the portal's environment.
    """
    rows = session.exec(
        select(Secret).where(
            Secret.org_id == project.org_id,
            or_(Secret.project_id.is_(None), Secret.project_id == project.id),  # type: ignore[union-attr]
        )
    ).all()
    by_scope: dict[tuple[bool, str, str | None], Secret] = {
        (row.project_id is None, row.kind, row.provider): row for row in rows
    }

    def value(is_global: bool, kind: str, provider: str | None) -> str | None:
        row = by_scope.get((is_global, kind, provider))
        if row is None:
            return None
        try:
            return decrypt(row.ciphertext)
        except InvalidToken:
            _log.warning(
                "secret %s/%s (%s scope) is unreadable; re-enter it",
                kind,
                provider,
                "global" if is_global else "project",
            )
            return None

    llm = merged.setdefault("llm", {})
    key_scopes: dict[str, str] = {}
    for tag in LLM_KEY_PROVIDERS:
        attr = tag.replace("-", "_")
        if (False, LLM_API_KEY, tag) in by_scope:
            key, scope = value(False, LLM_API_KEY, tag), "project"
        elif endpoint_of(project_layer, attr) is not None:
            key, scope = None, "none"  # rule 3: the project overrides the endpoint
        else:
            key, scope = value(True, LLM_API_KEY, tag), "org"
        if key is not None:
            llm.setdefault(attr, {})["api_key"] = key
        else:
            scope = "none"
        key_scopes[tag] = scope

    if (False, GITHUB_TOKEN, None) in by_scope:
        token = value(False, GITHUB_TOKEN, None)
    else:
        token = value(True, GITHUB_TOKEN, None)
    if token is not None:
        merged.setdefault("scan", {})["token"] = token
    return key_scopes


class ContextCache:
    """A per-project cache of built contexts.

    Writes to a project's config or secrets (and to the global defaults or
    global secrets, which affect every project) must be followed by
    :meth:`invalidate`; the write helpers in
    :mod:`whygraph.portal.config_layers` and
    :mod:`whygraph.portal.secrets` do not know about the cache.

    Parameters
    ----------
    transport : callable, optional
        Returns the HTTP transport a linked project's platform client
        should use, read at build time (tests swap in a fake platform
        after start-up). ``None`` means the network.
    embed_sync : callable, optional
        ``(project id) -> None``, passed to every
        :func:`build_project_context` as the embedding-sync seam (plan 75
        section 5.6). ``None`` sets no seam.
    """

    def __init__(
        self,
        transport: Callable[[], Any] | None = None,
        embed_sync: Callable[[int], None] | None = None,
    ) -> None:
        self._contexts: dict[int, ProjectContext] = {}
        self._generation = 0
        self._lock = threading.Lock()
        self._transport = transport
        self._embed_sync = embed_sync

    def get(self, project_id: int) -> ProjectContext:
        """Return the project's context, building it on a miss (blocking).

        Parameters
        ----------
        project_id : int
            ``projects.id``.

        Returns
        -------
        ProjectContext
            The cached or freshly built context.

        Raises
        ------
        ProjectNotFound
            If there is no such project.
        """
        with self._lock:
            ctx = self._contexts.get(project_id)
            generation = self._generation
        if ctx is not None:
            return ctx
        with get_session() as session:
            project = session.get(Project, project_id)
            if project is None:
                raise ProjectNotFound(project_id)
            ctx = build_project_context(
                session,
                project,
                transport=None if self._transport is None else self._transport(),
                embed_sync=self._embed_sync,
            )
        with self._lock:
            # An invalidate() that ran while we built makes this result stale.
            if generation == self._generation:
                self._contexts[project_id] = ctx
        return ctx

    async def aget(self, project_id: int) -> ProjectContext:
        """Async :meth:`get`: a miss runs on a worker thread, not the event loop."""
        with self._lock:
            ctx = self._contexts.get(project_id)
        if ctx is not None:
            return ctx
        return await anyio.to_thread.run_sync(self.get, project_id)

    def invalidate(self, project_id: int | None = None) -> None:
        """Forget one project's context, or every context when ``None``."""
        with self._lock:
            self._generation += 1
            if project_id is None:
                self._contexts.clear()
            else:
                self._contexts.pop(project_id, None)


__all__ = [
    "ContextCache",
    "ProjectNotFound",
    "build_project_context",
    "resolve_root",
    "resolved_layer",
]
