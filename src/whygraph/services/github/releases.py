"""Reusable, lazy view of the newest releases of a GitHub repository.

One ``gh api graphql`` request returns the newest releases; there is no
paging, so an older release past the first page is not read. A query that
GitHub gives up on is sent again for half as many releases.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import dataclass

from whygraph.core import Shell, ShellError

from .commands import GhApiGraphqlCmd, is_gateway_timeout
from .exceptions import GitHubError
from .token import GH_TOKEN_ENV, token_env

_PAGE_SIZES = (100, 50, 25)
"""Releases asked for, tried in turn when the query times out upstream."""

_LIST_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    releases(first: %d, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes {
        tagName name description publishedAt
        isDraft isPrerelease url
        author { login }
      }
    }
  }
}
"""


@dataclass(frozen=True, slots=True)
class Release:
    """A published GitHub release.

    Attributes
    ----------
    tag_name : str
        The release's tag.
    name : str or None
        The release's title; ``None`` if empty.
    body : str or None
        The release notes (Markdown); ``None`` if empty.
    published_at : str or None
        ISO 8601 timestamp of the publication.
    prerelease : bool
        Whether it is marked as a pre-release.
    author : str or None
        Login of the publisher; ``None`` for a deleted account.
    html_url : str
        Browser URL.
    """

    tag_name: str
    name: str | None
    body: str | None
    published_at: str | None
    prerelease: bool
    author: str | None
    html_url: str

    @classmethod
    def from_graphql_node(cls, node: dict) -> "Release":
        """Parse one GraphQL release node into a :class:`Release`.

        Parameters
        ----------
        node : dict
            One node from the ``repository.releases`` connection.

        Returns
        -------
        Release
            The parsed release.
        """
        return cls(
            tag_name=node["tagName"],
            name=node.get("name") or None,
            body=node.get("description") or None,
            published_at=node.get("publishedAt"),
            prerelease=bool(node.get("isPrerelease")),
            author=(node.get("author") or {}).get("login"),
            html_url=node["url"],
        )


class Releases:
    """The newest releases of a repository; each iteration re-queries GitHub.

    Drafts are left out. At most one page (100 releases) is read, newest
    created first.

    Parameters
    ----------
    owner : str
        Repository owner (user or organization).
    name : str
        Repository name (without the ``.git`` suffix).
    shell : Shell, optional
        Override the subprocess wrapper used to run ``gh``.

    Raises
    ------
    GitHubError
        From iteration if ``gh`` fails or runs out of time, the response is
        malformed, or GitHub reports GraphQL errors.
    """

    def __init__(self, owner: str, name: str, *, shell: Shell | None = None) -> None:
        self.owner = owner
        self.name = name
        self._shell = shell or Shell()

    def __repr__(self) -> str:
        return f"Releases(owner={self.owner!r}, name={self.name!r})"

    def __iter__(self) -> Iterator[Release]:
        data = self._request()
        try:
            releases = [
                Release.from_graphql_node(node)
                for node in data["repository"]["releases"]["nodes"]
                if not node.get("isDraft")
            ]
        except (KeyError, TypeError, AttributeError) as exc:
            raise GitHubError("malformed GraphQL releases response") from exc
        yield from releases

    def _request(self) -> dict:
        """Run the query, at the next smaller size after a gateway timeout."""
        variables = {"owner": self.owner, "name": self.name}
        sizes = iter(_PAGE_SIZES)
        size = next(sizes)
        while True:
            try:
                return self._shell.run(
                    GhApiGraphqlCmd(_LIST_QUERY % size, variables),
                    env=token_env(GH_TOKEN_ENV),
                )
            except subprocess.TimeoutExpired as exc:
                raise GitHubError("gh api graphql timed out") from exc
            except ShellError as exc:
                smaller = next(sizes, None) if is_gateway_timeout(exc) else None
                if smaller is None:
                    detail = exc.stderr.strip() or exc.stdout.strip()
                    raise GitHubError(f"gh api graphql failed: {detail}") from exc
                size = smaller
