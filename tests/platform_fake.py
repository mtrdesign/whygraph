"""A fake WhyGraph platform for the connected portal's client (M2e step 5).

:class:`FakePlatform` holds an in-memory store and its
:meth:`FakePlatform.handle` is a pure ``httpx.Request -> httpx.Response``
function, which pytest plugs into ``httpx.MockTransport`` (the shape of
``tests/github_fake.py``'s ``FakeGitHub.handle``). It serves what
:class:`whygraph.portal.platform_client.PlatformHttp` calls:

* base host: ``GET /api/v1/meta`` (naming the base in ``base_origin``),
  ``POST /api/connect/token`` (single-use codes, S256 PKCE, byte-equal
  ``redirect_uri``);
* org host (``<org>.<base host>``): ``GET /api/v1/meta`` without credentials,
  as a platform serves it on every host, then, bearer only:
  ``GET /api/v1/projects/{slug}``,
  ``POST .../evidence`` and ``.../rationale``, ``GET .../history``,
  ``POST .../search``,
  ``.../commits/{sha}``, ``.../prs/{n}``, ``.../issues/{n}``, ``.../overview``,
  the notes routes (``POST .../notes``, ``POST .../notes/for``,
  ``GET .../notes/project``, ``GET .../notes/{id}``) and ``DELETE .../token``.

Replies are **table-driven**: :attr:`FakePlatform.responses` maps a route name
(``meta``, ``org_meta``, ``token``, ``status``, ``evidence``, ``rationale``, ``history``, ``search``,
``commit``, ``pr``, ``issue``, ``overview``, ``revoke``, ``notes_propose``, ``notes_for``,
``notes_project``, ``note``) to a
``(status, body)`` pair that replaces the hand-written default, so step 4's
contract recorder can swap in recorded fixtures (:meth:`FakePlatform.from_fixtures`).
Failure modes are set on :attr:`FakePlatform.failure` (``unreachable``,
``oversized``, ``not_json``, ``redirect``, ``timeout``, ``connect_timeout``) or per token with
:meth:`FakePlatform.revoke_token`.

Never imported by ``src/``.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx

from whygraph.api_v1 import API_VERSION
from whygraph.portal.platform_client import MAX_RESPONSE_BYTES

PLATFORM_ORIGIN = "https://wg.example.com"
ORG = "acme"
SLUG = "demo"
TOKEN = "wgc_" + "A1b2C3d4" * 5 + "xyz"
SHA = "a" * 40

FAILURES = (
    "unreachable",
    "oversized",
    "not_json",
    "redirect",
    "timeout",
    "connect_timeout",
)


def s256(verifier: str) -> str:
    """The S256 PKCE challenge of ``verifier``."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def status_body(slug: str = SLUG, **over: Any) -> dict:
    """A ``StatusOut``-shaped dict."""
    body = {
        "slug": slug,
        "name": "Demo",
        "github_full_name": "acme/demo",
        "clone_url": "https://github.com/acme/demo.git",
        "default_branch": "main",
        "last_scanned_head": SHA,
        "last_scan_at": "2026-10-05T10:00:00Z",
        "access_lost": False,
        "role": "member",
        "project_role": "contributor",
    }
    body.update(over)
    return body


def error_body(code: str, error: str = "refused", **extra: Any) -> dict:
    """An ``ErrorOut``-shaped dict."""
    return {"error": error, "code": code, **extra}


class FakePlatform:
    """An in-memory platform; see the module docstring.

    Parameters
    ----------
    platform_origin : str
        The base origin it answers for (its org host is derived).
    api_version, min_client : int, str
        What ``meta`` reports.

    Attributes
    ----------
    requests : list[httpx.Request]
        Every request seen, in order.
    responses : dict[str, tuple[int, Any]]
        Route name -> ``(status, JSON body)`` overrides.
    failure : str or None
        One of :data:`FAILURES`; applies to every request.
    projects : dict[str, dict]
        Slug -> ``StatusOut`` dict.
    tokens : dict[str, dict]
        Token -> ``{"org", "slug", "revoked": reason or None}``.
    codes : dict[str, dict]
        Pending authorization codes.
    """

    def __init__(
        self,
        platform_origin: str = PLATFORM_ORIGIN,
        *,
        api_version: int = API_VERSION,
        min_client: str = "0.0.0",
        plans_supported: bool = True,
        depth_supported: bool = True,
        notes_supported: bool = True,
        instructions_supported: bool = True,
        search_supported: bool = True,
        fast_supported: bool = True,
    ) -> None:
        self.platform_origin = platform_origin
        self.host = httpx.URL(platform_origin).netloc.decode()
        self.api_version = api_version
        self.min_client = min_client
        self.plans_supported = plans_supported
        self.depth_supported = depth_supported
        self.notes_supported = notes_supported
        # Plan 74: ``instructions`` is what ``notes/instructions`` lists.
        self.instructions_supported = instructions_supported
        # Plan 76: whether ``meta`` lists ``search``.
        self.search_supported = search_supported
        # Plan 81: whether ``meta`` lists ``rationale_fast`` and ``/rationale``
        # takes ``fast`` (an older platform refuses it: ``422 bad_request``).
        self.fast_supported = fast_supported
        self.instructions: list[dict] = []
        # Canned notes replies (plan 63 step 4): ``notes`` is what ``notes/for``
        # and ``notes/project`` list, ``note_status`` / ``note_error`` make the
        # propose route (or every notes route) refuse with ``(status, code)``.
        self.notes: list[dict] = [note_body()]
        self.propose_reply: dict | None = None
        self.notes_refusal: tuple[int, str] | None = None
        self.proposals: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.responses: dict[str, tuple[int, Any]] = {}
        self.failure: str | None = None
        self.projects: dict[str, dict] = {SLUG: status_body()}
        self.tokens: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}

    # -- configuration ------------------------------------------------------

    @classmethod
    def from_fixtures(cls, directory: Path) -> FakePlatform:
        """Replay recorded ``tests/fixtures/api_v1/*.json`` (step 4's recorder).

        Each file is ``{"status": int, "body": <JSON or null>}`` and its stem
        is the route name, so the recording becomes the reply of that route
        (:attr:`responses`). The recorded ``status`` answer also replaces
        :attr:`projects`'s entry for :data:`SLUG`, so the ``project`` a reply
        nests and the one ``status`` returns are the same row.

        Parameters
        ----------
        directory : Path
            The folder holding the recordings.

        Returns
        -------
        FakePlatform
            A fake answering every recorded route from its file.
        """
        fake = cls()
        for path in sorted(Path(directory).glob("*.json")):
            recorded = json.loads(path.read_text())
            fake.responses[path.stem] = (int(recorded["status"]), recorded.get("body"))
        status = fake.responses.get("status")
        if status is not None and isinstance(status[1], dict):
            fake.projects[SLUG] = status[1]
        return fake

    def add_code(
        self,
        code: str,
        *,
        verifier: str,
        redirect_uri: str,
        org: str = ORG,
        slug: str = SLUG,
        token: str = TOKEN,
    ) -> None:
        """Register a valid authorization code (single use)."""
        self.codes[code] = {
            "challenge": s256(verifier),
            "redirect_uri": redirect_uri,
            "org": org,
            "slug": slug,
            "token": token,
        }

    def add_token(self, token: str = TOKEN, *, org: str = ORG, slug: str = SLUG):
        """Register a live connection token."""
        self.tokens[token] = {"org": org, "slug": slug, "revoked": None}

    def revoke_token(self, token: str = TOKEN, reason: str = "user_revoked") -> None:
        """Mark a token revoked; the next v1 call answers ``401 token_revoked``."""
        self.tokens[token]["revoked"] = reason

    # -- the handler --------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one request (a pure function of the store and the request)."""
        self.requests.append(request)
        if self.failure == "timeout":
            raise httpx.ReadTimeout("fake timeout", request=request)
        if self.failure == "connect_timeout":
            raise httpx.ConnectTimeout("fake connect timeout", request=request)
        if self.failure == "unreachable":
            return httpx.Response(503, json=error_body("unavailable"))
        if self.failure == "redirect":
            return httpx.Response(302, headers={"Location": "https://evil.example/"})
        if self.failure == "oversized":
            return httpx.Response(
                200, content=b"[" + b"0," * MAX_RESPONSE_BYTES + b"0]"
            )
        if self.failure == "not_json":
            return httpx.Response(200, content=b"<html>not json</html>")
        host = request.url.host
        port = request.url.port
        netloc = request.headers.get("host") or (f"{host}:{port}" if port else host)
        path = request.url.path
        if netloc == self.host:
            return self._base(request, path)
        if netloc.endswith("." + self.host):
            return self._org(request, netloc[: -len(self.host) - 1], path)
        return httpx.Response(404, json=error_body("not_found"))

    def _out(self, route: str, default_status: int, default_body: Any):
        status, body = self.responses.get(route, (default_status, default_body))
        return httpx.Response(status, json=body)

    def _meta(self) -> httpx.Response:
        return self._out(
            "meta",
            200,
            {
                "api_version": self.api_version,
                "min_client": self.min_client,
                "capabilities": [
                    "evidence",
                    "rationale",
                    "history",
                    "resources",
                    *(["plans"] if self.plans_supported else []),
                    *(["rationale_depth"] if self.depth_supported else []),
                    *(["notes"] if self.notes_supported else []),
                    *(
                        ["note_instructions"]
                        if self.notes_supported and self.instructions_supported
                        else []
                    ),
                    *(["search"] if self.search_supported else []),
                    *(["rationale_fast"] if self.fast_supported else []),
                ],
                "base_origin": self.platform_origin,
            },
        )

    def _base(self, request: httpx.Request, path: str) -> httpx.Response:
        if request.method == "GET" and path == "/api/v1/meta":
            return self._meta()
        if request.method == "POST" and path == "/api/connect/token":
            return self._token(request)
        return httpx.Response(404, json=error_body("not_found"))

    def _token(self, request: httpx.Request) -> httpx.Response:
        if "token" in self.responses:
            return self._out("token", 200, {})
        body = json.loads(request.content or b"{}")
        pending = self.codes.pop(str(body.get("code")), None)  # popped first
        if pending is None:
            return httpx.Response(400, json=error_body("invalid_grant"))
        if (
            s256(str(body.get("code_verifier"))) != pending["challenge"]
            or body.get("redirect_uri") != pending["redirect_uri"]
        ):
            return httpx.Response(400, json=error_body("invalid_grant"))
        self.add_token(pending["token"], org=pending["org"], slug=pending["slug"])
        return self._out(
            "token",
            200,
            {
                "token": pending["token"],
                "org": pending["org"],
                "project": self.projects[pending["slug"]],
                "api_version": self.api_version,
            },
        )

    def _org(self, request: httpx.Request, org: str, path: str) -> httpx.Response:
        if request.method == "GET" and path == "/api/v1/meta":
            # Public on every host; ``org_meta`` lets an org host disagree.
            if "org_meta" in self.responses:
                return self._out("org_meta", 200, None)
            return self._meta()
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        entry = self.tokens.get(token)
        if entry is None or entry["org"] != org:
            return httpx.Response(401, json=error_body("invalid_token"))
        if entry["revoked"]:
            return httpx.Response(
                401, json=error_body("token_revoked", reason=entry["revoked"])
            )
        prefix = f"/api/v1/projects/{entry['slug']}"
        if path != prefix and not path.startswith(prefix + "/"):
            return httpx.Response(404, json=error_body("not_found"))
        tail = path[len(prefix) :].strip("/")
        project = self.projects[entry["slug"]]
        method = request.method
        if method == "GET" and tail == "":
            return self._out("status", 200, project)
        if method == "DELETE" and tail == "token":
            entry["revoked"] = "removed_locally"
            return self._out("revoke", 200, {"ok": True})
        if method == "POST" and tail == "evidence":
            return self._out(
                "evidence",
                200,
                {"evidence": [], "unknown_shas": [], "project": project},
            )
        if method == "POST" and tail == "rationale":
            body = json.loads(request.content or b"{}")
            if "fast" in body and not self.fast_supported:
                return httpx.Response(
                    422, json=error_body("bad_request", "invalid request")
                )
            return self._out("rationale", 200, _rationale_body(project))
        if method == "GET" and tail == "history":
            return self._out("history", 200, {"commits": [], "project": project})
        if method == "POST" and tail == "search":
            body = json.loads(request.content or b"{}")
            return self._out(
                "search",
                200,
                {
                    "query": body.get("query"),
                    "count": 1,
                    "commits": [
                        {
                            "sha": "a" * 40,
                            "match": "all",
                            "subject": "fix: drop the cache",
                            "authored_at": "2026-01-01T00:00:00+00:00",
                            "linked_prs": [],
                        }
                    ],
                    "ranking": "relevance",
                    "search": {"mode": "keyword"},
                    "project": project,
                },
            )
        if method == "GET" and tail == "overview":
            return self._out("overview", 200, {"name": "Demo", "project": project})
        if tail == "plans/for" or tail.startswith("plans/"):
            return self._plans(method, tail, project)
        if tail == "notes" or tail.startswith("notes/"):
            return self._notes(request, tail, project)
        for route, noun in (("commit", "commits"), ("pr", "prs"), ("issue", "issues")):
            if method == "GET" and tail.startswith(noun + "/"):
                return self._out(
                    route, 200, {"id": tail.split("/", 1)[1], "project": project}
                )
        return httpx.Response(404, json=error_body("not_found"))

    def _plans(self, method: str, tail: str, project: dict) -> httpx.Response:
        """The three plans routes (plan 61 section 4.7).

        Knows one plan, :data:`PLAN_STEM` (section ``1``); any other stem or
        section is ``404 not_found``. Without ``plans_supported`` all three
        answer ``401 login_required``.
        """
        if not self.plans_supported:
            return httpx.Response(401, json=error_body("login_required"))
        parts = tail.split("/")
        if method == "POST" and parts == ["plans", "for"]:
            return self._out("plans_for", 200, {"plans": [], "project": project})
        if method != "GET":
            return httpx.Response(404, json=error_body("not_found"))
        recorded = "plan" in self.responses  # a replayed recording knows its own stem
        if len(parts) == 2 and (parts[1] == PLAN_STEM or recorded):
            return self._out("plan", 200, {**plan_body(), "project": project})
        if (
            len(parts) == 4
            and parts[2] == "sections"
            and (
                (parts[1] == PLAN_STEM and parts[3] == "1")
                or "plan_section" in self.responses
            )
        ):
            return self._out(
                "plan_section", 200, {**plan_section_body(), "project": project}
            )
        return httpx.Response(404, json=error_body("not_found"))

    def _notes(
        self, request: httpx.Request, tail: str, project: dict
    ) -> httpx.Response:
        """The four notes routes (plan 63 section 4.2).

        Without ``notes_supported`` all four answer ``401 login_required``
        (an older platform's catch-all). Request bodies are in
        :attr:`requests`; a propose body is also parsed into :attr:`proposals`.
        """
        if not self.notes_supported:
            return httpx.Response(401, json=error_body("login_required"))
        method = request.method
        parts = tail.split("/")
        if self.notes_refusal is not None:
            status, code = self.notes_refusal
            return httpx.Response(status, json=error_body(code))
        if method == "POST" and parts == ["notes"]:
            self.proposals.append(json.loads(request.content or b"{}"))
            reply = self.propose_reply or {
                "note_id": 7,
                "status": "proposed",
                "duplicate": False,
                "note": note_body(id=7, status="proposed"),
            }
            return self._out("notes_propose", 200, {**reply, "project": project})
        if method == "POST" and parts == ["notes", "for"]:
            return self._out(
                "notes_for", 200, {"notes": self.notes, "project": project}
            )
        if method == "GET" and parts == ["notes", "project"]:
            return self._out(
                "notes_project", 200, {"notes": self.notes, "project": project}
            )
        if method == "GET" and parts == ["notes", "instructions"]:
            if not self.instructions_supported:
                # A rolled-back platform: ``instructions`` is no note id.
                return httpx.Response(422, json=error_body("invalid_request"))
            return self._out(
                "notes_instructions",
                200,
                {"instructions": self.instructions, "project": project},
            )
        if method == "GET" and len(parts) == 2 and parts[1].isdigit():
            known = {n["id"]: n for n in self.notes}
            if int(parts[1]) in known or "note" in self.responses:
                return self._out(
                    "note",
                    200,
                    {**known.get(int(parts[1]), note_body()), "project": project},
                )
        return httpx.Response(404, json=error_body("not_found"))


def note_body(**over: Any) -> dict:
    """A ``NoteOut``-shaped dict (a confirmed project-level decision by default)."""
    body = {
        "id": 1,
        "kind": "decision",
        "body": "Keep the demo offline.",
        "status": "confirmed",
        "anchor": {"kind": "project"},
        "anchor_state": "n/a",
        "source": "human",
        "confirmed_at": "2026-10-05T10:00:00Z",
        "edited_on_confirm": False,
        "refs": [],
        "resource": "whygraph://note/1",
    }
    body.update(over)
    return body


PLAN_STEM = "demo-plan"
"""The one plan the fake knows."""


def plan_body() -> dict:
    """The fake's ``PlanOut`` (digest form)."""
    return {
        "kind": "plan",
        "reading": "Intent when it was written. Commits and PRs say what was built.",
        "stem": PLAN_STEM,
        "title": "Build the demo",
        "status": "shipped",
        "uri": f"whygraph://plan/{PLAN_STEM}",
        "path": f"docs/plans/{PLAN_STEM}.md",
        "present": True,
        "objective": "Build the demo.",
        "line_count": 12,
        "redacted_lines": 0,
        "publishing_links": 0,
        "implementing_commits": [
            {"sha": SHA[:8], "subject": "Build it", "on_default_branch": True}
        ],
        "implementing_commits_total": 1,
        "pull_requests": [],
        "pull_requests_total": 0,
        "paths": ["a.py"],
        "paths_total": 1,
        "digest": "Objective: build the demo.",
        "contents": [{"n": 1, "title": "Steps", "chars": 40, "children": 0}],
    }


def plan_section_body() -> dict:
    """The fake's ``PlanSectionOut``."""
    return {
        "kind": "plan",
        "reading": "Intent when it was written. Commits and PRs say what was built.",
        "stem": PLAN_STEM,
        "status": "shipped",
        "n": 1,
        "title": "Steps",
        "level": 2,
        "text": "## Steps\n\n1. Build it.\n",
        "chars": 24,
        "children": [],
        "prev": 0,
        "next": None,
        "version": "abababab",
    }


RATIONALE_ITEMS = (
    {
        "text": "keep it small",
        "basis": "quoted",
        "refs": [
            {"kind": "commit", "id": SHA},
            {"kind": "pr", "id": "7", "url": "https://github.com/acme/demo/pull/7"},
        ],
        "quote": "keep it small",
    },
    {"text": "no network here", "basis": "inferred", "refs": []},
)
"""The ``constraints`` of the fake's card (``risks`` holds the second)."""


def _rationale_body(project: dict) -> dict:
    return {
        "target": {"path": "a.py", "line_start": 1, "line_end": 2},
        "purpose": "p",
        "why": "w",
        "constraints": list(RATIONALE_ITEMS),
        "tradeoffs": [],
        "risks": [RATIONALE_ITEMS[1]],
        "model": "m",
        "provider": "x",
        "cached_at": "2026-10-05T10:00:00Z",
        "evidence_count": {"commits": 0, "prs": 0, "issues": 0},
        "project": project,
    }
