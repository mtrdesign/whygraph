"""High-level read-only view of a git repository on disk."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from whygraph.core import Shell, ShellError
from whygraph.core.safe_paths import UnsafePathError, check_inside

from .blame import BlameHunk
from .commands import (
    PRIVATE_TAGS_PREFIX,
    TAGS_SOURCE_PREFIX,
    BlobInfo,
    GitBlameCmd,
    GitCatBlobCmd,
    GitCatFileBatchCmd,
    GitCheckMailmapCmd,
    GitCheckoutPathsCmd,
    GitCheckoutResetCmd,
    GitCloneCmd,
    GitCurrentBranchCmd,
    GitDiffCmd,
    GitDiffQuietBetweenCmd,
    GitDiffQuietCmd,
    GitDiffTreeFileChangesCmd,
    GitFastForwardCmd,
    GitFetchDefaultCmd,
    GitFetchRefsCmd,
    GitFirstParentNumstatCmd,
    GitHasCommitCmd,
    GitHeadShaCmd,
    GitIsAncestorCmd,
    GitIsShallowCmd,
    GitLogCommitCmd,
    GitLogPathsBetweenCmd,
    GitLsFilesTagsCmd,
    GitLsRemoteBranchCmd,
    GitLsRemoteRefsCmd,
    GitLsTreeLongCmd,
    GitLastTouchCmd,
    GitLsTreeNamesCmd,
    GitRefExistsCmd,
    GitRemoteRefsContainingCmd,
    GitRemoteUrlCmd,
    GitResolveCommitCmd,
    GitRevListCountNotCmd,
    GitRevListFirstNotCmd,
    GitRevListShasCmd,
    GitSetRemoteHeadCmd,
    GitSetConfigCmd,
    GitSetRemoteUrlCmd,
    GitSymbolicRefCmd,
    GitTagsCmd,
    TreeEntry,
)
from .commit import Commit
from .commits import Commits
from .credentials import (
    TOKEN_ENV_VAR,
    TOKEN_FILE_ENV,
    git_env,
    local_git_token,
    parse_github_url,
    redact_tokens,
)
from .exceptions import GitError
from .file_change import FileChange
from .tag import GitTag


@dataclass(frozen=True)
class BranchStatus:
    """The checkout's position relative to the default branch.

    Attributes
    ----------
    current : str or None
        The checked-out branch; ``None`` on a detached HEAD.
    default : str or None
        The resolved default branch; ``None`` when it does not resolve.
    ahead : int or None
        Commits on ``HEAD`` that the default branch lacks.
    behind : int or None
        Commits on the default branch that ``HEAD`` lacks.
    """

    current: str | None
    default: str | None
    ahead: int | None
    behind: int | None


# The ``ignore_revs_file`` default of :meth:`Repository.blame`: detect the
# work tree's ``.git-blame-ignore-revs`` (see
# :meth:`Repository.blame_ignore_revs_file`).
_AUTO = object()

# Git's well-known empty-tree object (SHA-1 repositories). Diffing a root
# commit against it yields exactly what that commit introduced. Note that
# ``git diff --root <sha>`` does NOT do this — ``--root`` is a no-op for
# plain ``git diff``, which then compares ``<sha>`` to the working tree.
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# Conventional filename for a project-level blame skip list. Git also reads
# it via the ``blame.ignoreRevsFile`` config setting, but WhyGraph wires it
# explicitly so behaviour does not depend on the user's local git config.
_BLAME_IGNORE_REVS_FILE = ".git-blame-ignore-revs"

IGNORE_REVS_MAX = 1_000
"""Entries a ``.git-blame-ignore-revs`` may hold before it is ignored (plan 49, I12)."""

_IGNORE_REVS_MAX_BYTES = 64 * 1024
"""Bytes a ``.git-blame-ignore-revs`` may hold before it is ignored (plan 49, I12)."""

# One ignore-revs entry once ``#...`` and whitespace are stripped: a full
# SHA-1 or SHA-256 object id, which is all git accepts there.
_IGNORE_REVS_ENTRY = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")

# ``.git-blame-ignore-revs`` paths already reported as unusable, so a
# repository with a bad file logs it once, not on every blame.
_ignore_revs_reported: set[Path] = set()

# Bytes of a blob :meth:`Repository.blob_info` checks for a NUL (git's own
# binary test reads the same prefix).
_BINARY_PROBE_BYTES = 8000

# Read size for streaming blob content in :meth:`Repository.blob_info`.
_BATCH_CHUNK = 1 << 16

_log = logging.getLogger(__name__)

# Contacts per ``git check-mailmap`` invocation. Keeps argv well under
# ARG_MAX on every platform even for a repository with thousands of
# distinct identities; the results are concatenated in input order.
_MAILMAP_CHUNK = 500

# SHAs per ``git log --no-walk`` of :meth:`Repository.first_parent_numstat`;
# 500 full SHAs is about 20 KB of argv.
_FIRST_PARENT_CHUNK = 500

# Paths per ``git checkout -- <paths>`` of :meth:`Repository.neutralize_symlinks`.
_PATHS_CHUNK = 500

# A tracked symbolic link's mode in ``git ls-files -s``.
_SYMLINK_MODE = "120000"

# Short branch names probed, in order, when ``refs/remotes/<remote>/HEAD``
# is unset — which is the common case, since a plain ``git clone`` sets it
# but a plain ``git fetch`` into an existing repo does not.
_DEFAULT_BRANCH_CANDIDATES = ("main", "master")

# Wall-clock cap for a clone or fetch. ``Shell.timeout`` defaults to 30 s,
# which kills a real clone of anything non-trivial.
_NETWORK_TIMEOUT = 900

# Tags :meth:`Repository.tags` lists by default: the newest few hundred.
_TAG_LIMIT = 500

# A full SHA-1 commit id, the only revision :meth:`Repository.range_shas` passes.
_FULL_SHA = re.compile(r"[0-9a-f]{40}")

# What :meth:`Repository.resolve_commit` passes to git: 7 to 40 hex characters.
_SHA_PREFIX = re.compile(r"[0-9a-fA-F]{7,40}")

# A regular file's modes in ``git ls-tree`` (not a symbolic link or submodule).
_REGULAR_MODES = ("100644", "100755")


class Repository:
    """A git repository rooted at a specific working tree on disk.

    All methods shell out to ``git`` via the bound :class:`Shell`
    instance (each command supplies its own argv; ``cwd`` is :attr:`root`).
    Instances are cheap and effectively stateless beyond ``root`` plus
    a per-instance cache for stable attributes (:attr:`current_branch`,
    :attr:`commits`). If you need fresh values for those, construct a
    new instance — discarding instances is the supported invalidation
    strategy.

    Notes
    -----
    Cached properties are not thread-safe: simultaneous first access from
    multiple threads may run the underlying ``git`` subprocess more than
    once. The result is still correct; only one of the racing computations
    is retained in the cache.

    Parameters
    ----------
    root : Path
        The repository working tree.
    origin_remote : str, optional
        Name of the git remote :attr:`origin_url` reads. Default
        ``"origin"``; override to inspect a differently-named remote
        (e.g. ``"upstream"``).
    default_branch : str or None, optional
        Short name of the branch to treat as the default (e.g.
        ``"develop"``), overriding :attr:`default_branch_refs`'
        auto-resolution outright. ``None`` (default) auto-resolves, which
        is right for the overwhelming majority of repositories — see
        that property for the chain.

    Attributes
    ----------
    root : Path
        The repository working tree (as supplied at construction).
    """

    def __init__(
        self,
        root: Path,
        *,
        origin_remote: str = "origin",
        default_branch: str | None = None,
    ) -> None:
        self.root = root
        self._origin_remote = origin_remote
        self._default_branch = default_branch
        self._shell = Shell()

    def __repr__(self) -> str:
        return f"Repository(root={self.root!r})"

    @cached_property
    def current_branch(self) -> str:
        """The name of the currently checked-out branch.

        Returns the literal string ``"HEAD"`` when the working tree is
        in a detached-HEAD state — that's still a valid commit-ish for
        :class:`Commits`, so callers rarely need to special-case it.

        Returns
        -------
        str
            The branch name (e.g. ``"main"``) or ``"HEAD"`` if detached.

        Raises
        ------
        GitError
            If ``git`` fails (not a repository, etc.).
        """
        try:
            return self._shell.run(GitCurrentBranchCmd, cwd=self.root)
        except ShellError as exc:
            raise GitError(f"failed to resolve current branch at {self.root}") from exc

    @cached_property
    def commits(self) -> Commits:
        """Reusable view of every commit reachable from the checkout or the default branch.

        The walk is the union of :attr:`current_branch` and
        :attr:`default_branch_refs`, so imports and describing cover the
        shipped history whatever branch is checked out (plan 64). With no
        resolvable default branch it is :attr:`current_branch` alone.
        For commits on a different ref, construct :class:`Commits`
        directly: ``Commits(repo.root, "other-ref")``.

        Returns
        -------
        Commits
            A :class:`~collections.abc.Collection` over
            :class:`~whygraph.services.git.commit.Commit` instances,
            bound to this repository's :attr:`root`.
        """
        extra = tuple(r for r in self.default_branch_refs if r != self.current_branch)
        return Commits(self.root, self.current_branch, *extra)

    @cached_property
    def default_branch_name(self) -> str | None:
        """Short name of the default branch, or ``None`` when it does not resolve.

        Like :attr:`default_branch_refs`, an override naming a branch that
        does not exist counts as unresolved.

        Returns
        -------
        str or None
            e.g. ``"main"``; ``None`` when :attr:`default_branch_refs` is empty.
        """
        if not self.default_branch_refs:
            return None
        return self._resolve_default_branch_name()

    def branch_status(self) -> BranchStatus:
        """Where the checkout stands relative to the default branch.

        Returns
        -------
        BranchStatus
            ``current`` is ``None`` on a detached HEAD; ``default`` is
            :attr:`default_branch_name`; ``ahead`` / ``behind`` count the
            commits only ``HEAD`` / only the default refs have, and are
            ``None`` when the default is unresolved or ``git`` fails.

        Notes
        -----
        Never raises: any ``git`` failure degrades to ``None`` fields,
        mirroring :attr:`default_branch_refs`.
        """
        try:
            current: str | None = self.current_branch
        except GitError:
            current = None
        if current == "HEAD":
            current = None
        default = self.default_branch_name
        ahead: int | None = None
        behind: int | None = None
        if default is not None:
            refs = self.default_branch_refs
            try:
                ahead = self._shell.run(
                    GitRevListCountNotCmd(["HEAD"], refs), cwd=self.root
                )
                behind = self._shell.run(
                    GitRevListCountNotCmd(refs, ["HEAD"]), cwd=self.root
                )
            except (ShellError, ValueError):
                ahead = behind = None
        return BranchStatus(
            current=current, default=default, ahead=ahead, behind=behind
        )

    @cached_property
    def origin_url(self) -> str | None:
        """The configured remote URL, or ``None`` if unset.

        Reads the remote named by ``origin_remote`` (default ``origin``,
        set at construction). Used downstream by
        :meth:`whygraph.services.github.GitHubClient.for_repository` to
        derive ``owner/name``. A missing remote is a normal state (forks,
        local-only repos), not an error — so the property returns ``None``
        instead of raising. Genuine git failures (the ``git`` binary is
        missing, ``self.root`` is not a repository at all) still surface
        as :class:`GitError`.

        Returns
        -------
        str or None
            The remote URL exactly as configured (no normalization), or
            ``None`` when the remote is not set.

        Raises
        ------
        GitError
            If ``git`` itself cannot be invoked.
        """
        try:
            return self._shell.run(
                GitRemoteUrlCmd(self._origin_remote), cwd=self.root, check=False
            )
        except ShellError as exc:
            raise GitError(f"failed to resolve origin URL at {self.root}") from exc

    @cached_property
    def default_branch_refs(self) -> tuple[str, ...]:
        """Refs whose union defines "on the default branch".

        Resolution order — the first step that yields a short branch
        name wins:

        1. ``default_branch`` from construction, when supplied. It
           **replaces** the probing below outright, for repos on
           ``develop`` / ``trunk``.
        2. ``git symbolic-ref refs/remotes/<remote>/HEAD``, which a
           plain ``git clone`` sets to the forge's real default branch.
        3. ``<remote>/main``, then ``<remote>/master``.

        The resulting short name is then expanded into **both** the
        remote-tracking ref and the same-named *local* branch, as full
        refnames, when each exists — so the answer is typically
        ``("refs/remotes/origin/main", "refs/heads/main")``. Full names
        keep a tag called ``main`` or ``origin/main`` from shadowing the
        branch.
        The union matters in both directions: unpushed commits on local
        ``main`` are absent from ``origin/main``, and a colleague's
        fetched-but-unmerged work is absent from local ``main``. Judging
        against only one of the two would misclassify one of those
        populations.

        Returns
        -------
        tuple[str, ...]
            Refs to pass to ``git rev-list``, or an empty tuple when
            nothing resolves — an unborn HEAD, no remote, or exotic
            branch naming with no configured override. Callers must read
            the empty tuple as "cannot judge" and leave flags alone
            rather than treating every commit as off-branch.

        Notes
        -----
        Never raises: any ``git`` failure degrades to the empty tuple,
        because a wrong answer here would mass-reflag the database while
        no answer merely preserves the status quo.
        """
        short = self._resolve_default_branch_name()
        if short is None:
            return ()
        refs = []
        remote_ref = f"refs/remotes/{self._origin_remote}/{short}"
        if self._ref_exists(remote_ref):
            refs.append(remote_ref)
        local_ref = f"refs/heads/{short}"
        if self._ref_exists(local_ref):
            refs.append(local_ref)
        return tuple(refs)

    @cached_property
    def default_branch_shas(self) -> frozenset[str]:
        """Every SHA reachable from :attr:`default_branch_refs`.

        One ``git rev-list`` over the whole ref union, so membership
        testing is O(1) per commit afterwards. Full reachability, **not**
        ``--first-parent``: a commit merged into the default branch via a
        merge commit is on that branch and must be counted.

        Returns
        -------
        frozenset[str]
            The reachable SHAs, or an empty set when
            :attr:`default_branch_refs` is empty or ``git`` fails.
        """
        refs = self.default_branch_refs
        if not refs:
            return frozenset()
        try:
            return self._shell.run(GitRevListShasCmd(refs), cwd=self.root)
        except ShellError:
            return frozenset()

    @cached_property
    def is_shallow(self) -> bool:
        """``True`` for a shallow clone, whose reachability is truncated.

        In a ``--depth=1`` clone (the GitHub Actions default)
        ``git rev-list origin/main`` returns a single SHA, so any caller
        that judges branch membership from it would conclude that the
        entire history is off-branch. Such callers must skip the
        judgement when this is ``True``.

        Returns
        -------
        bool
            Whether the repository is shallow. A ``git`` failure returns
            ``True`` — an unreadable answer is treated as truncated,
            since skipping a reconcile is recoverable and a mass-reflag
            is not.
        """
        try:
            return self._shell.run(GitIsShallowCmd, cwd=self.root)
        except ShellError:
            return True

    def _resolve_default_branch_name(self) -> str | None:
        """Short name of the default branch, or ``None`` if unresolvable.

        Implements steps 1-3 of :attr:`default_branch_refs`' chain. The
        configured override is returned verbatim without probing — an
        unresolvable value then falls out as an empty ref tuple, which
        the scan panel reports.
        """
        if self._default_branch:
            return self._default_branch
        pointee = self._symbolic_ref(f"refs/remotes/{self._origin_remote}/HEAD")
        if pointee:
            prefix = f"refs/remotes/{self._origin_remote}/"
            if pointee.startswith(prefix):
                return pointee[len(prefix) :]
        for candidate in _DEFAULT_BRANCH_CANDIDATES:
            if self._ref_exists(f"{self._origin_remote}/{candidate}"):
                return candidate
        return None

    def _symbolic_ref(self, ref: str) -> str | None:
        """Resolve a symbolic ref, or ``None`` if unset or unreadable."""
        try:
            return self._shell.run(GitSymbolicRefCmd(ref), cwd=self.root, check=False)
        except ShellError:
            return None

    def tracked_paths(self, ref: str, *paths: str) -> tuple[str, ...]:
        """List the files ``ref`` tracks under ``paths`` (purely local).

        Parameters
        ----------
        ref : str
            The commit-ish to read, e.g. ``"HEAD"`` or ``"origin/main"``.
        *paths : str
            Directories or files relative to the root, e.g. ``".whygraph"``.

        Returns
        -------
        tuple of str
            The tracked file paths; empty when ``ref`` tracks nothing there.

        Raises
        ------
        GitError
            If ``git`` fails (an unknown ``ref``, not a repository).
        """
        try:
            return self._shell.run(GitLsTreeNamesCmd(ref, paths), cwd=self.root)
        except ShellError as exc:
            raise GitError(f"failed to list the files {ref} tracks") from exc

    def touched(self, ref: str, path: str) -> bool:
        """Whether a commit in the history of ``ref`` touched ``path`` (purely local).

        A path that was deleted is no longer tracked at ``ref`` but is still
        named by the commits that held it.

        Parameters
        ----------
        ref : str
            The commit-ish whose history is read, e.g. ``"origin/main"``.
        path : str
            A repository-relative path.

        Returns
        -------
        bool
            ``True`` when such a commit exists; ``False`` otherwise.

        Raises
        ------
        GitError
            If ``git`` fails (an unknown ``ref``, not a repository).
        """
        try:
            return (
                self._shell.run(GitLastTouchCmd(ref, path), cwd=self.root) is not None
            )
        except ShellError as exc:
            raise GitError(f"failed to read the history of {ref}") from exc

    def head_commit(self) -> str | None:
        """The commit ``HEAD`` names, or ``None`` (an unborn branch, or git fails).

        Purely local, with global and system git config ignored
        (:func:`~.credentials.git_env`).

        Returns
        -------
        str or None
            The full SHA.
        """
        try:
            return self._shell.run(
                GitResolveCommitCmd("HEAD"), cwd=self.root, check=False, env=git_env()
            )
        except ShellError:
            return None

    def tree_entries(
        self, ref: str, *paths: str, recursive: bool = False
    ) -> tuple[TreeEntry, ...]:
        """``git ls-tree -z -l`` of ``ref``: exact ``paths``, or the top level.

        Reads the object store only, never the working tree; global and
        system git config are ignored (:func:`~.credentials.git_env`). Paths
        are literal (no globbing); a path under a symbolic link or a file
        lists nothing.

        Parameters
        ----------
        ref : str
            The commit-ish to read (a full SHA, or ``"HEAD"``).
        *paths : str
            Root-relative paths; none lists the top-level entries.
        recursive : bool, optional
            ``True`` lists every blob and submodule below (``-r``), with no
            tree entries. Default ``False``.

        Returns
        -------
        tuple of TreeEntry
            The entries, in git's order; empty when ``ref`` has none there.

        Raises
        ------
        GitError
            If ``ref`` is unusable or ``git`` fails.
        """
        if not ref or ref.startswith("-"):
            raise GitError(f"unusable ref {ref!r}")
        cmd = GitLsTreeLongCmd(ref, paths, recursive=recursive)
        try:
            result = subprocess.run(
                cmd.argv(),
                cwd=self.root,
                capture_output=True,
                timeout=self._shell.timeout,
                check=False,
                env=git_env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError("failed to list the tree") from exc
        if result.returncode != 0:
            lines = os.fsdecode(result.stderr).strip().splitlines()
            detail = lines[-1] if lines else f"exit {result.returncode}"
            raise GitError(f"failed to list the tree: {detail}")
        return cmd.parse_bytes(result.stdout)

    def blob_prefix(self, sha: str, max_bytes: int) -> tuple[bytes, bool]:
        """At most ``max_bytes`` of blob ``sha``, read from the object store.

        ``git cat-file blob`` is streamed and stopped once ``max_bytes`` are
        read, so an oversized blob is never held whole. Global and system
        git config are ignored (:func:`~.credentials.git_env`).

        Parameters
        ----------
        sha : str
            A blob id from :meth:`tree_entries`.
        max_bytes : int
            The most bytes to return (``>= 0``).

        Returns
        -------
        tuple of (bytes, bool)
            The bytes, and whether the blob was longer (truncated).

        Raises
        ------
        GitError
            If ``sha`` is unusable or ``git`` fails.
        """
        if not sha or sha.startswith("-") or max_bytes < 0:
            raise GitError(f"unusable blob {sha!r}")
        try:
            proc = subprocess.Popen(
                GitCatBlobCmd(sha).argv(),
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=git_env(),
            )
        except OSError as exc:
            raise GitError("failed to read a blob") from exc
        assert proc.stdout is not None
        try:
            data = proc.stdout.read(max_bytes)
            truncated = bool(proc.stdout.read(1))
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
            try:
                code = proc.wait(timeout=self._shell.timeout)
            except subprocess.TimeoutExpired as exc:
                raise GitError("failed to read a blob: timed out") from exc
        if not truncated and code != 0:
            raise GitError(f"failed to read a blob: exit {code}")
        return data, truncated

    def paths_changed_between(self, a: str, b: str) -> set[str]:
        """Every path a commit in ``a...b`` touched (purely local).

        ``git log --format= --name-only --no-renames -m -z a...b``: the
        symmetric difference, so a fast-forward, a merge, a squash, a revert
        pair, a rebase and a branch switch all name the paths they changed;
        merges are diffed against each parent, and a rename names both
        paths. Read as bytes with ``-z``, so a non-ASCII name is not
        C-quoted. Global and system git config are ignored
        (:func:`~.credentials.git_env`).

        Parameters
        ----------
        a, b : str
            The two commit-ishes, e.g. a stored SHA and ``"HEAD"``.

        Returns
        -------
        set of str
            The paths, decoded as UTF-8 with replacement characters.

        Raises
        ------
        GitError
            If a revision is unusable (a missing SHA makes the log fatal),
            ``git`` fails or times out.
        """
        for ref in (a, b):
            if not ref or ref.startswith("-"):
                raise GitError(f"unusable ref {ref!r}")
        cmd = GitLogPathsBetweenCmd(a, b)
        try:
            result = subprocess.run(
                cmd.argv(),
                cwd=self.root,
                capture_output=True,
                timeout=self._shell.timeout,
                check=False,
                env=git_env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError("failed to list the changed paths") from exc
        if result.returncode != 0:
            lines = os.fsdecode(result.stderr).strip().splitlines()
            detail = lines[-1] if lines else f"exit {result.returncode}"
            raise GitError(f"failed to list the changed paths: {detail}")
        return cmd.parse_bytes(result.stdout)

    def blob_info(self, objects: Sequence[str]) -> dict[str, BlobInfo | None]:
        """Size, binary test and line count of blobs, in one ``git cat-file --batch``.

        The names are fed to git's stdin from a separate thread while this
        one reads stdout, so a large batch cannot deadlock on full pipes.
        Content is streamed, never held whole. Global and system git config
        are ignored (:func:`~.credentials.git_env`).

        Parameters
        ----------
        objects : Sequence[str]
            Object names: a blob id, or ``"<commit>:<path>"``. A name
            holding a newline or a NUL cannot be sent and maps to ``None``.

        Returns
        -------
        dict of str to BlobInfo or None
            One entry per distinct name: ``None`` when the object is
            missing, ambiguous, not a blob, or cannot be named.

        Raises
        ------
        GitError
            If ``git`` cannot be started or its output ends early.
        """
        names = list(dict.fromkeys(objects))
        out: dict[str, BlobInfo | None] = dict.fromkeys(names)
        sendable = [n for n in names if n and "\n" not in n and "\0" not in n]
        if not sendable:
            return out
        try:
            proc = subprocess.Popen(
                GitCatFileBatchCmd().argv(),
                cwd=self.root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=git_env(),
            )
        except OSError as exc:
            raise GitError("failed to read blobs") from exc
        assert proc.stdin is not None and proc.stdout is not None
        writer = threading.Thread(
            target=_feed_names, args=(proc.stdin, sendable), daemon=True
        )
        writer.start()
        try:
            for name in sendable:
                out[name] = _read_batch_entry(proc.stdout)
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            writer.join()
        return out

    def _ref_exists(self, ref: str) -> bool:
        """Whether ``ref`` resolves to a commit; ``False`` if git fails."""
        try:
            return self._shell.run(GitRefExistsCmd(ref), cwd=self.root, check=False)
        except ShellError:
            return False

    def diff(self, commit: Commit, *, pathspec: str | None = None) -> str:
        """Raw unified-diff text for ``commit`` against its first parent.

        Root commits (no parents) are diffed against git's empty-tree
        object, so the result is exactly what the commit introduced.
        Merge commits diff against their first parent. Note that
        :attr:`Commit.stats` is zero for a merge (``git log --shortstat``
        prints no stat line for one); :meth:`first_parent_numstat` gives
        the size of the diff this method returns.

        Parameters
        ----------
        commit : Commit
            The commit to diff. Only :attr:`Commit.sha` and
            :attr:`Commit.parent_shas` are read.
        pathspec : str or None, optional
            When set, limit the diff to a single path (``git diff … --
            <pathspec>``). ``None`` (default) returns the whole commit
            diff. Used by the per-file lazy description path to slice a
            bulk commit down to the one file being queried — for a root
            commit that slice is the file's full contents.

        Returns
        -------
        str
            The raw ``git diff`` output. May be empty for a commit that
            touched no files (e.g. an empty merge), or — when
            ``pathspec`` is set — a commit that did not touch that path;
            callers can treat ``""`` as "nothing to describe".

        Raises
        ------
        GitError
            If ``git`` itself fails (unknown sha, repository broken).
        """
        if not commit.parent_shas:
            argv = (f"{_EMPTY_TREE}..{commit.sha}",)
        else:
            argv = (f"{commit.parent_shas[0]}..{commit.sha}",)
        try:
            return self._shell.run(GitDiffCmd(*argv, pathspec=pathspec), cwd=self.root)
        except ShellError as exc:
            raise GitError(
                f"failed to diff {commit.sha[:7]} against its parent"
            ) from exc

    def blame_ignore_revs_file(self) -> Path | None:
        """The work tree's ``.git-blame-ignore-revs``, when it is safe to read.

        The file is repository content, so it goes through
        :func:`~whygraph.core.safe_paths.check_inside`: a symlink (or a
        path resolving outside :attr:`root`) is ignored, as is anything
        that is not a regular file. Its content is checked too, because
        one bad line makes every ``git blame`` exit 128 and a huge list
        slows every call: a file over 64 KiB, over :data:`IGNORE_REVS_MAX`
        entries, not UTF-8, or with a line that is not a full 40 or
        64-hex object id once ``#...`` and whitespace are stripped, is
        ignored (and logged once).

        Returns
        -------
        Path or None
            The absolute path to pass to ``--ignore-revs-file``, or
            ``None`` when there is no usable file.
        """
        try:
            path = check_inside(self.root, _BLAME_IGNORE_REVS_FILE)
        except UnsafePathError:
            return None
        if not path.is_file():
            return None
        problem = _ignore_revs_problem(path)
        if problem is None:
            return path
        if path not in _ignore_revs_reported:
            _ignore_revs_reported.add(path)
            _log.warning("ignoring %s: %s", path, problem)
        return None

    def blame(
        self,
        path: str,
        line_start: int | None = None,
        line_end: int | None = None,
        *,
        ignore_revs: tuple[str, ...] | None = None,
        rev: str | None = None,
        ranges: Sequence[tuple[int, int]] | None = None,
        ignore_revs_file: Any = _AUTO,
        whole_file: bool = False,
        timeout: int | None = None,
    ) -> tuple[BlameHunk, ...]:
        """Blame a line range (or several) of one file.

        Reports which commit owns each line of ``path`` between
        ``line_start`` and ``line_end`` (both 1-based, inclusive) - or in
        each of ``ranges`` - aggregated into one :class:`BlameHunk` per
        commit.

        The underlying ``git blame`` invocation always runs with
        whitespace-blind and move/copy detection enabled (see
        :class:`GitBlameCmd`). When the working tree contains a
        ``.git-blame-ignore-revs`` file at :attr:`root`, that file is
        passed through too — so checked-in skip lists work without
        requiring per-user ``blame.ignoreRevsFile`` config. The file is
        found by :meth:`blame_ignore_revs_file` (a symlink is ignored)
        unless the caller passes ``ignore_revs_file`` explicitly.

        Parameters
        ----------
        path : str
            File to blame, relative to :attr:`root`.
        line_start : int or None, optional
            First line of the range (1-based, inclusive).
        line_end : int or None, optional
            Last line of the range (1-based, inclusive).
        ignore_revs : tuple[str, ...] or None, optional
            Extra commit SHAs to walk past for this single call. The
            project-level ``.git-blame-ignore-revs`` file (when present)
            still applies on top.
        rev : str or None, optional
            Revision to blame against. ``None`` (default) blames the
            **working tree**, uncommitted edits included (they come back
            as git's all-zero "Not Committed Yet" SHA). Pass a commit SHA
            to blame the file as of that commit — used by the
            predecessor-blame bridge to reach commits that touched a file
            at its pre-rename name.
        ranges : Sequence[tuple[int, int]] or None, optional
            Several ``(start, end)`` ranges (1-based, inclusive), one
            ``-L`` each, in place of ``line_start`` / ``line_end`` (the two
            forms are exclusive).
        ignore_revs_file : Path, str or None, optional
            The skip-list file to pass, already resolved by the caller
            (:meth:`blame_ignore_revs_file`), or ``None`` for none. Omitted,
            the file is detected for this call.
        whole_file : bool, optional
            ``True`` blames every line of the file (no range may be given).
            Default ``False``.
        timeout : int or None, optional
            Seconds the call may take; ``None`` (default) uses the shell's
            default.

        Returns
        -------
        tuple[BlameHunk, ...]
            One hunk per commit owning lines in the range, in
            first-appearance order. Uncommitted lines surface as a hunk
            with the all-zero SHA — see :attr:`BlameHunk.is_uncommitted`.

        Raises
        ------
        GitError
            If ``git`` fails (an unknown path, a range outside the file) or
            the call times out.
        ValueError
            If both or neither of ``ranges`` and ``line_start`` /
            ``line_end`` are given, or a range is given with ``whole_file``.

        Notes
        -----
        Output is decoded with replacement characters, so a file in another
        encoding (Latin-1, say) blames instead of raising.
        """
        if ignore_revs_file is _AUTO:
            ignore_revs_file = self.blame_ignore_revs_file()
        cmd = GitBlameCmd(
            path,
            line_start,
            line_end,
            ignore_revs_file=None
            if ignore_revs_file is None
            else str(ignore_revs_file),
            ignore_revs=ignore_revs,
            rev=rev,
            ranges=ranges,
            whole_file=whole_file,
        )
        spans = ",".join(f"{a}-{b}" for a, b in cmd.ranges)
        where = f"{path}:{spans}" if spans else path
        try:
            return self._shell.run(
                cmd, cwd=self.root, timeout=timeout, errors="replace"
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"blame of {where} timed out") from exc
        except ShellError as exc:
            raise GitError(f"failed to blame {where}") from exc

    def has_commit(self, sha: str) -> bool:
        """Whether ``sha`` names a commit present in this repository.

        Purely local (``git cat-file -e <sha>^{commit}``).

        Parameters
        ----------
        sha : str
            A full commit SHA.

        Returns
        -------
        bool
            ``False`` for an unknown object, a non-commit, or an unusable
            argument (empty, or starting with ``-``).
        """
        if not sha or sha.startswith("-"):
            return False
        try:
            return self._shell.run(
                GitHasCommitCmd(sha), cwd=self.root, check=False, env=git_env()
            )
        except ShellError:
            return False

    def resolve_commit(self, prefix: str) -> str | None:
        """The full SHA of the one commit a hex ``prefix`` names (purely local).

        Only 7 to 40 hex characters reach git (``git rev-parse --verify
        --quiet <prefix>^{commit}``), so an option-like or ref-like string
        never does. An answer that does not start with the prefix (a ref
        that happens to be spelled in hex) is refused too.

        Parameters
        ----------
        prefix : str
            An abbreviated or full commit SHA.

        Returns
        -------
        str or None
            The full lower-case SHA; ``None`` for an unusable argument, an
            unknown or ambiguous prefix, a non-commit, or a git failure.
        """
        if not isinstance(prefix, str) or not _SHA_PREFIX.fullmatch(prefix):
            return None
        prefix = prefix.lower()
        try:
            sha = self._shell.run(
                GitResolveCommitCmd(prefix), cwd=self.root, check=False, env=git_env()
            )
        except ShellError:
            return None
        if sha is None or not _FULL_SHA.fullmatch(sha) or not sha.startswith(prefix):
            return None
        return sha

    def worktree_matches(self, ref: str, path: str) -> bool:
        """Whether the working-tree file ``path`` is identical to ``ref``'s (local).

        All three must hold:

        * ``ref`` tracks ``path`` as a regular file (``ls-tree``, literal);
        * ``git --literal-pathspecs diff --no-ext-diff --no-textconv --quiet
          <ref> -- <path>`` exits ``0``;
        * the index holds ``path`` as one plain entry (``ls-files -v`` tag
          ``H``): an assume-unchanged (lower-case tag) or skip-worktree
          (``S``) entry makes ``git diff`` skip the file, so it would read
          as identical whatever the disk holds.

        Parameters
        ----------
        ref : str
            The commit-ish to compare against (a remote-tracking ref).
        path : str
            A repository-relative file path.

        Returns
        -------
        bool
            ``False`` for any doubt: an unusable argument, an untracked or
            differing file, a flagged index entry, or a git failure.
        """
        if not ref or ref.startswith("-") or not path or "\x00" in path:
            return False
        try:
            entries = self.tree_entries(ref, path)
        except GitError:
            return False
        if not any(
            e.name == path and e.type == "blob" and e.mode in _REGULAR_MODES
            for e in entries
        ):
            return False
        try:
            same = self._shell.run(
                GitDiffQuietCmd(ref, path), cwd=self.root, check=False, env=git_env()
            )
        except ShellError:
            return False
        if same is not True:
            return False
        cmd = GitLsFilesTagsCmd(path)
        try:
            result = subprocess.run(
                cmd.argv(),
                cwd=self.root,
                capture_output=True,
                timeout=self._shell.timeout,
                check=False,
                env=git_env(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode != 0:
            return False
        return cmd.parse_bytes(result.stdout) == (("H", path),)

    def remote_refs_containing(self, sha: str) -> tuple[str, ...]:
        """The origin remote's tracking refs whose history contains ``sha``.

        Purely local: reads ``refs/remotes/<origin>/`` as the last fetch
        left them (``git for-each-ref --contains``).

        Parameters
        ----------
        sha : str
            A full commit SHA.

        Returns
        -------
        tuple[str, ...]
            Full ref names (``refs/remotes/origin/main``), empty when no
            remote-tracking ref contains ``sha``, ``sha`` is unknown, or the
            argument is unusable (empty, or starting with ``-``).
        """
        if not sha or sha.startswith("-"):
            return ()
        try:
            return self._shell.run(
                GitRemoteRefsContainingCmd(sha, f"refs/remotes/{self._origin_remote}/"),
                cwd=self.root,
                check=False,
                env=git_env(),
            )
        except ShellError:
            return ()

    def tags(self, limit: int = _TAG_LIMIT) -> tuple[GitTag, ...]:
        """The newest ``limit`` tags, by creator date, newest first (purely local).

        Reads ``refs/whygraph/tags/`` when it holds any tag (a portal
        clone, where :meth:`fetch_default` mirrors the remote's tags
        there), else ``refs/tags/`` (a local folder, which never fetches
        into the private namespace). Tag names are data: none reaches
        ``git`` argv.

        Parameters
        ----------
        limit : int, optional
            The most tags to return. Default ``500``.

        Returns
        -------
        tuple[GitTag, ...]
            The tags that point at a commit, newest first; empty when the
            repository has none.

        Raises
        ------
        GitError
            If ``git`` fails or times out.
        """
        for prefix in (PRIVATE_TAGS_PREFIX, TAGS_SOURCE_PREFIX):
            cmd = GitTagsCmd(prefix, limit)
            try:
                result = subprocess.run(
                    cmd.argv(),
                    cwd=self.root,
                    capture_output=True,
                    timeout=self._shell.timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise GitError("failed to list the tags") from exc
            if result.returncode != 0:
                lines = os.fsdecode(result.stderr).strip().splitlines()
                detail = lines[-1] if lines else f"exit {result.returncode}"
                raise GitError(f"failed to list the tags: {detail}")
            if result.stdout:
                return cmd.parse_bytes(result.stdout)
        return ()

    def commit_file_changes(self, commit: Commit) -> tuple[FileChange, ...]:
        """Per-file structural changes recorded by ``commit``.

        Powers WhyGraph's per-commit path index (``commit_file_change``
        rows). The underlying ``git diff-tree`` invocation enables
        rename and copy detection (``-M -C``) so renames surface with
        :attr:`FileChange.renamed_from` populated rather than collapsing
        into the artificial "delete + add" pair git emits without it.
        Merge commits are diffed against their first parent and root
        commits against the empty tree, matching the convention
        :meth:`diff` already uses.

        Parameters
        ----------
        commit : Commit
            The commit to inspect. Only its :attr:`Commit.sha` is used —
            the rest of the value object is accepted to keep the call
            site symmetric with :meth:`diff`.

        Returns
        -------
        tuple[FileChange, ...]
            One entry per touched file, empty for an empty merge commit.

        Raises
        ------
        GitError
            If ``git diff-tree`` fails (unknown sha, broken repo).
        """
        try:
            return self._shell.run(GitDiffTreeFileChangesCmd(commit.sha), cwd=self.root)
        except ShellError as exc:
            raise GitError(
                f"failed to inspect file changes for {commit.sha[:7]}"
            ) from exc

    def diff_range(self, base: str, head: str) -> str:
        """Raw unified-diff text for the range ``base..head``.

        Unlike :meth:`diff` — which always compares a commit to its first
        parent — this compares two arbitrary commit-ishes. Used by callers
        that want "what changed between these two commits" rather than
        "what this commit introduced".

        Parameters
        ----------
        base : str
            Commit-ish on the left of the ``..`` range — the state being
            compared *from*.
        head : str
            Commit-ish on the right — the state being compared *to*.

        Returns
        -------
        str
            The raw ``git diff base..head`` output. Empty when the two
            trees are identical (e.g. ``base == head``).

        Raises
        ------
        GitError
            If ``git`` itself fails (unknown commit-ish, broken repo).
        """
        try:
            return self._shell.run(GitDiffCmd(f"{base}..{head}"), cwd=self.root)
        except ShellError as exc:
            raise GitError(f"failed to diff {base[:7]}..{head[:7]}") from exc

    def fetch_refs(self, refspecs: list[str], *, remote: str | None = None) -> None:
        """Fetch one or more refspecs from ``remote`` in a single round-trip.

        The only network-touching method on :class:`Repository`. It writes
        refs and objects into the local store (not the working tree), so
        the squash-origin enricher can pin a batch of PR refs
        (``refs/pull/<N>/head:refs/whygraph/pull/<N>``) against local GC
        with one ``git fetch`` rather than one per PR — keeping later
        blame/diff offline. ``--no-tags`` keeps the fetch from dragging in
        the remote's tag set.

        Parameters
        ----------
        refspecs : list[str]
            ``<src>:<dst>`` refspecs to fetch. An empty list is a no-op
            (no ``git`` is invoked).
        remote : str or None, optional
            Remote to fetch from. ``None`` (default) uses the remote this
            repository was constructed with (``origin_remote``).

        Raises
        ------
        GitError
            If ``git fetch`` fails — an unknown remote, a missing/GC'd
            source ref, or no network. Callers that treat enrichment as
            best-effort should catch this.

        Notes
        -----
        In a portal scan child with a token file
        (:data:`~.credentials.TOKEN_FILE_ENV`), the file is re-read for
        this fetch and its token handed to the credential helper through
        this one process's environment. A local scan child's ``GH_TOKEN``
        (:func:`~.credentials.local_git_token`) is handed over the same way.
        The error carries git's last output line, tokens scrubbed.
        """
        if not refspecs:
            return
        target = remote or self._origin_remote
        env = _pr_ref_env()
        try:
            self._shell.run(
                GitFetchRefsCmd(*refspecs, remote=target), cwd=self.root, env=env
            )
        except ShellError as exc:
            raise GitError(
                f"failed to fetch {len(refspecs)} refspec(s) from {target!r}: "
                f"{_failure_detail(exc, env)}"
            ) from exc

    def remote_refs(self, refs: list[str]) -> set[str]:
        """Return which of ``refs`` exist on the origin remote.

        One ``git ls-remote`` (it downloads the remote's whole ref list and
        filters on the client). The squash-origin enricher calls it after a
        failed batched fetch to tell a ref that is gone upstream from a
        network failure.

        Parameters
        ----------
        refs : list[str]
            Full ref names, e.g. ``refs/pull/12/head``. An empty list
            returns an empty set (no ``git`` is invoked).

        Returns
        -------
        set[str]
            The subset of ``refs`` the remote has (exact matches only).

        Raises
        ------
        GitError
            If ``git ls-remote`` fails - an unknown remote or no network.

        Notes
        -----
        In a portal scan child with a token file
        (:data:`~.credentials.TOKEN_FILE_ENV`), the file is re-read for
        this call and its token handed to the credential helper through
        this one process's environment, as in :meth:`fetch_refs` (and a
        local scan child's ``GH_TOKEN`` likewise). The error carries git's
        last output line, tokens scrubbed.
        """
        if not refs:
            return set()
        target = self._origin_remote
        env = _pr_ref_env()
        try:
            return self._shell.run(
                GitLsRemoteRefsCmd(*refs, remote=target), cwd=self.root, env=env
            )
        except ShellError as exc:
            raise GitError(
                f"failed to list {len(refs)} ref(s) on {target!r}: "
                f"{_failure_detail(exc, env)}"
            ) from exc

    @classmethod
    def clone(
        cls,
        url: str,
        dest: Path,
        *,
        env: Mapping[str, str] | None = None,
        timeout: int = _NETWORK_TIMEOUT,
    ) -> Repository:
        """Clone a GitHub repository into ``dest`` without persisting any credential.

        ``url`` must be a plain ``<GitHub URL>/<owner>/<repo>`` URL on the
        configured host (see :func:`~.credentials.parse_github_url`); it is stored as
        ``origin`` exactly as given, so no token can end up in
        ``.git/config``. Credentials come only from ``env`` (build it with
        :func:`~.credentials.git_env`) via a host-scoped inline helper.

        Parameters
        ----------
        url : str
            The GitHub clone URL.
        dest : Path
            Directory to clone into. Git creates it and refuses a non-empty one.
        env : Mapping[str, str], optional
            The complete child environment. ``None`` (default) means an
            anonymous, allowlisted one (:func:`~.credentials.git_env`).
        timeout : int, optional
            Seconds before the clone is killed. Default ``900``.

        Returns
        -------
        Repository
            A view of the fresh clone rooted at ``dest``.

        Raises
        ------
        InvalidRepoUrlError
            If ``url`` is not a plain GitHub URL (nothing is run).
        GitError
            If git fails, is missing, or the clone exceeds ``timeout``.
        """
        parse_github_url(url)
        _run_network(
            Shell(),
            GitCloneCmd(url, dest),
            cwd=None,
            env=env,
            timeout=timeout,
            what=f"clone of {url}",
        )
        return cls(dest)

    def fetch_default(
        self,
        *,
        env: Mapping[str, str] | None = None,
        timeout: int = _NETWORK_TIMEOUT,
    ) -> None:
        """Fetch the origin remote under the same protocol and credential rules as :meth:`clone`.

        Updates remote-tracking refs only; the working tree does not move
        (see :meth:`fast_forward`).

        Parameters
        ----------
        env : Mapping[str, str], optional
            The complete child environment. ``None`` (default) means an
            anonymous, allowlisted one.
        timeout : int, optional
            Seconds before the fetch is killed. Default ``900``.

        Raises
        ------
        GitError
            If git fails, is missing, or the fetch exceeds ``timeout``.
        """
        _run_network(
            self._shell,
            GitFetchDefaultCmd(self._origin_remote),
            cwd=self.root,
            env=env,
            timeout=timeout,
            what=f"fetch in {self.root}",
        )

    def remote_branch_head(
        self,
        branch: str,
        *,
        env: Mapping[str, str] | None = None,
        timeout: int = _NETWORK_TIMEOUT,
    ) -> str | None:
        """Ask the origin remote where ``branch`` points (``git ls-remote``).

        Same protocol and credential rules as :meth:`fetch_default`, but
        nothing is fetched and no ref moves.

        Parameters
        ----------
        branch : str
            The branch's short name.
        env : Mapping[str, str], optional
            The complete child environment. ``None`` (default) means an
            anonymous, allowlisted one.
        timeout : int, optional
            Seconds before git is killed. Default ``900``.

        Returns
        -------
        str or None
            The full SHA, or ``None`` when the remote has no such branch.

        Raises
        ------
        GitError
            If ``branch`` starts with ``-``, or git fails, is missing or
            exceeds ``timeout``.
        """
        if not branch or branch.startswith("-"):
            raise GitError(f"refusing the branch name {branch!r}")
        return _run_network(
            self._shell,
            GitLsRemoteBranchCmd(branch, self._origin_remote),
            cwd=self.root,
            env=env,
            timeout=timeout,
            what=f"ls-remote in {self.root}",
        )

    def fast_forward(self) -> bool:
        """Fast-forward the checked-out branch to its upstream, with git hooks disabled.

        Purely local (run it after :meth:`fetch_default`). A diverged
        branch is refused rather than merged.

        Returns
        -------
        bool
            ``True`` when ``HEAD`` moved.

        Raises
        ------
        GitError
            If the branch cannot fast-forward (diverged, detached, no upstream).
        """
        try:
            before = self._shell.run(GitHeadShaCmd, cwd=self.root)
            self._shell.run(GitFastForwardCmd, cwd=self.root)
            after = self._shell.run(GitHeadShaCmd, cwd=self.root)
        except ShellError as exc:
            raise GitError(f"failed to fast-forward {self.root}") from exc
        return before != after

    def set_remote_url(self, url: str) -> None:
        """Point the origin remote at ``url`` (purely local).

        ``url`` must be a plain ``<GitHub URL>/<owner>/<repo>`` URL on the
        configured host, as for :meth:`clone`, so no credential and no other
        host can end up in ``.git/config``.

        Parameters
        ----------
        url : str
            The new URL.

        Raises
        ------
        InvalidRepoUrlError
            If ``url`` is not a plain GitHub URL (nothing is run).
        GitError
            If git fails (e.g. no such remote).
        """
        parse_github_url(url)
        try:
            self._shell.run(GitSetRemoteUrlCmd(self._origin_remote, url), cwd=self.root)
        except ShellError as exc:
            raise GitError(f"failed to set the {self._origin_remote} URL") from exc

    def remote_branch_commit(self, branch: str) -> str | None:
        """The commit ``refs/remotes/<origin>/<branch>`` names, or ``None``.

        Parameters
        ----------
        branch : str
            The branch's short name.

        Returns
        -------
        str or None
            The full SHA, or ``None`` when the remote-tracking branch does
            not exist (or the name is unusable).
        """
        if not branch or branch.startswith("-"):
            return None
        try:
            return self._shell.run(
                GitResolveCommitCmd(f"refs/remotes/{self._origin_remote}/{branch}"),
                cwd=self.root,
                check=False,
            )
        except ShellError:
            return None

    def checkout_reset(self, branch: str, commit: str) -> None:
        """Create or reset ``branch`` to ``commit`` and check it out, hooks disabled.

        Purely local (run it after :meth:`fetch_default`). Unlike
        :meth:`fast_forward` it follows a rewritten history; git still
        refuses to overwrite untracked files in the way.

        Parameters
        ----------
        branch : str
            The local branch name.
        commit : str
            The commit to reset it to.

        Raises
        ------
        GitError
            If ``branch`` starts with ``-`` or git fails.
        """
        if not branch or branch.startswith("-"):
            raise GitError(f"refusing the branch name {branch!r}")
        try:
            self._shell.run(GitCheckoutResetCmd(branch, commit), cwd=self.root)
        except ShellError as exc:
            raise GitError(f"failed to check out {branch} at {commit[:9]}") from exc

    def neutralize_symlinks(self) -> tuple[str, ...]:
        """Leave no symbolic link git tracks in the working tree (purely local).

        Sets ``core.symlinks=false`` in the repository's own config, so every
        later checkout writes a tracked link as a plain file holding its
        target, then rewrites each tracked link already on disk that way:
        the link is removed (never what it points to) and the path checked
        out again from the index, hooks disabled. A clone made before
        clones set ``core.symlinks=false`` is fixed by one call; on a clean
        clone it changes nothing. A link whose folder is itself a link is
        skipped (that folder is a tracked link too and is rewritten).

        Returns
        -------
        tuple of str
            The root-relative paths rewritten, in ``git ls-files`` order;
            empty when there were none.

        Raises
        ------
        GitError
            If git fails (not a repository, an unreadable index).
        """
        try:
            self._shell.run(GitSetConfigCmd("core.symlinks", "false"), cwd=self.root)
        except ShellError as exc:
            raise GitError("failed to set core.symlinks") from exc
        rewritten: list[str] = []
        for entry in self._ls_files_z("-s"):
            meta, tab, rel = entry.partition("\t")
            if not tab or meta.split(" ", 1)[0] != _SYMLINK_MODE:
                continue
            try:
                check_inside(self.root, Path(rel).parent)
            except UnsafePathError:
                continue
            path = self.root / rel
            if path.is_symlink():
                path.unlink()
                rewritten.append(rel)
        for start in range(0, len(rewritten), _PATHS_CHUNK):
            chunk = rewritten[start : start + _PATHS_CHUNK]
            try:
                self._shell.run(GitCheckoutPathsCmd(chunk), cwd=self.root)
            except ShellError as exc:
                raise GitError("failed to rewrite tracked links as files") from exc
        return tuple(rewritten)

    def index_paths(self, *paths: str, timeout: float | None = None) -> list[str]:
        """The files git's index tracks under ``paths`` (``git ls-files -z -- <paths>``).

        Purely local; read as bytes, so any file name decodes.

        Parameters
        ----------
        *paths : str
            Root-relative pathspecs, e.g. ``".codegraph/"``.
        timeout : float, optional
            Seconds git may take; the shell's default when left out.

        Returns
        -------
        list of str
            The tracked paths; empty when nothing under ``paths`` is tracked.

        Raises
        ------
        GitError
            If ``git`` fails or times out.
        """
        return self._ls_files_z("--", *paths, timeout=timeout)

    def _ls_files_z(self, *args: str, timeout: float | None = None) -> list[str]:
        """``git ls-files -z <args>`` as a list, read as bytes so any file name decodes."""
        try:
            result = subprocess.run(
                ["git", "ls-files", "-z", *args],
                cwd=self.root,
                capture_output=True,
                timeout=self._shell.timeout if timeout is None else timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError("failed to list the tracked files") from exc
        if result.returncode != 0:
            lines = os.fsdecode(result.stderr).strip().splitlines()
            detail = lines[-1] if lines else f"exit {result.returncode}"
            raise GitError(f"failed to list the tracked files: {detail}")
        return [os.fsdecode(e) for e in result.stdout.split(b"\0") if e]

    def set_remote_head(self, branch: str) -> None:
        """Record ``branch`` as the origin remote's default (``refs/remotes/<origin>/HEAD``).

        Parameters
        ----------
        branch : str
            The remote's default branch.

        Raises
        ------
        GitError
            If git fails (e.g. the remote-tracking branch does not exist).
        """
        try:
            self._shell.run(
                GitSetRemoteHeadCmd(self._origin_remote, branch), cwd=self.root
            )
        except ShellError as exc:
            raise GitError(f"failed to set {self._origin_remote}/HEAD") from exc

    def is_ancestor(self, old: str, new: str) -> bool | None:
        """Whether ``old`` is in ``new``'s history (purely local).

        Parameters
        ----------
        old, new : str
            Two commits.

        Returns
        -------
        bool or None
            ``None`` when git cannot tell (an unknown commit).
        """
        try:
            return self._shell.run(
                GitIsAncestorCmd(old, new), cwd=self.root, check=False
            )
        except ShellError:
            return None

    def reachable_from_head(self, shas: Sequence[str]) -> bool:
        """Whether every commit of ``shas`` is in ``HEAD``'s history (purely local).

        One ``git rev-list --max-count=1 <shas...> --not HEAD``: empty
        output means none of ``shas`` lies outside ``HEAD``'s history.

        Parameters
        ----------
        shas : Sequence[str]
            Full 40-hex commit SHAs. Anything else is refused before ``git``
            runs, so no caller-supplied text reaches argv.

        Returns
        -------
        bool
            ``True`` when each SHA is ``HEAD`` or one of its ancestors
            (also for an empty ``shas``).

        Raises
        ------
        GitError
            If an argument is not a full SHA, or ``git`` fails (an unknown
            object, a shallow boundary, a broken repository).
        """
        if not shas:
            return True
        for sha in shas:
            if not _FULL_SHA.fullmatch(sha or ""):
                raise GitError("reachable_from_head takes full 40-hex commit SHAs")
        try:
            first = self._shell.run(
                GitRevListFirstNotCmd(tuple(shas), ("HEAD",)),
                cwd=self.root,
                env=git_env(),
            )
        except ShellError as exc:
            raise GitError("failed to test commits against HEAD") from exc
        return not first

    def unchanged_between(self, a: str, b: str, paths: Sequence[str]) -> bool:
        """Whether ``paths`` hold the same content in commits ``a`` and ``b`` (purely local).

        One ``git diff --quiet <a> <b> -- <paths>``: exit ``0`` is
        ``True``, ``1`` is ``False``. A path neither commit tracks counts as
        unchanged.

        Parameters
        ----------
        a, b : str
            Full 40-hex commit SHAs. Anything else is refused before ``git``
            runs, so no caller-supplied text reaches argv as a revision.
        paths : Sequence[str]
            Repository-relative paths; at least one.

        Returns
        -------
        bool
            ``True`` when no path differs between the two commits.

        Raises
        ------
        GitError
            If a SHA is not a full SHA, ``paths`` is empty, or ``git`` fails
            with anything but the "differs" exit code (an unknown commit, a
            broken repository).
        """
        for sha in (a, b):
            if not _FULL_SHA.fullmatch(sha or ""):
                raise GitError("unchanged_between takes full 40-hex commit SHAs")
        if not paths:
            raise GitError("unchanged_between needs at least one path")
        try:
            same = self._shell.run(
                GitDiffQuietBetweenCmd(a, b, tuple(paths)),
                cwd=self.root,
                check=False,
                env=git_env(),
            )
        except ShellError as exc:
            raise GitError("failed to compare two commits") from exc
        if same is None:
            raise GitError(f"failed to compare {a[:7]} and {b[:7]}")
        return same

    def range_shas(self, base: str, head: str) -> frozenset[str]:
        """Commits reachable from ``head`` but not from ``base`` (purely local).

        ``git rev-list --end-of-options <head> ^<base>``: the commits ``head``
        adds on top of ``base``, as in ``base..head``.

        Parameters
        ----------
        base, head : str
            Full 40-hex commit SHAs. Anything else is refused before ``git``
            runs, so no caller-supplied text reaches argv.

        Returns
        -------
        frozenset[str]
            The SHAs, unordered; empty when ``head`` adds nothing.

        Raises
        ------
        GitError
            If either argument is not a full SHA, or ``git`` fails (an unknown
            commit, a broken repository).
        """
        for sha in (base, head):
            if not _FULL_SHA.fullmatch(sha or ""):
                raise GitError("range_shas takes full 40-hex commit SHAs")
        try:
            return self._shell.run(
                GitRevListShasCmd((head, f"^{base}")), cwd=self.root, env=git_env()
            )
        except ShellError as exc:
            raise GitError(f"failed to list {base[:7]}..{head[:7]}") from exc

    def check_mailmap(self, contacts: Sequence[str]) -> tuple[str, ...]:
        """Canonicalize ``Name <email>`` contacts through the repo's mailmap.

        Shelling out to ``git check-mailmap`` rather than parsing a file
        is deliberate: git honours ``./.mailmap``, ``mailmap.file`` and
        ``mailmap.blob`` alike, so a mailmap deliberately kept *outside*
        a public repository (the usual arrangement when a contributor
        wants their address private) is still applied. A ``./.mailmap``
        parser would silently see nothing.

        Batched via argv — one subprocess per :data:`_MAILMAP_CHUNK`
        contacts — because ``git check-mailmap A B C`` emits one line per
        contact **in input order**. Callers therefore zip the result back
        onto their inputs positionally, and should treat a ragged result
        as a no-op.

        Parameters
        ----------
        contacts : Sequence[str]
            ``Name <email>`` strings. An empty sequence is a no-op — no
            ``git`` is invoked.

        Returns
        -------
        tuple[str, ...]
            One canonicalized ``Name <email>`` line per input contact, in
            input order. A contact the mailmap does not mention is echoed
            back unchanged — no mailmap at all is therefore *not* a
            failure, just an identity mapping.

        Raises
        ------
        GitError
            If ``git`` itself fails — the binary is missing, ``root`` is
            not a work tree, or the mailmap is malformed.
        """
        if not contacts:
            return ()
        lines: list[str] = []
        for start in range(0, len(contacts), _MAILMAP_CHUNK):
            chunk = tuple(contacts[start : start + _MAILMAP_CHUNK])
            try:
                lines.extend(self._shell.run(GitCheckMailmapCmd(*chunk), cwd=self.root))
            except ShellError as exc:
                raise GitError(
                    f"failed to check-mailmap {len(chunk)} contact(s) at {self.root}"
                ) from exc
        return tuple(lines)

    def first_parent_numstat(self, shas: Sequence[str]) -> dict[str, tuple[int, ...]]:
        """Changed lines per file of each commit against its first parent.

        The size of what :meth:`diff` would return, file by file and in
        diff order, read without producing the diff; merges included.
        Batched via argv - one subprocess per :data:`_FIRST_PARENT_CHUNK`
        SHAs. Diffing every file of a huge merge is slow (seconds for a
        few thousand files): ask :meth:`first_parent_file_counts` first
        when only the small ones need line counts.

        Parameters
        ----------
        shas : Sequence[str]
            Full commit SHAs. An empty sequence is a no-op - no ``git``
            is invoked.

        Returns
        -------
        dict[str, tuple[int, ...]]
            One entry per SHA ``git`` printed: insertions plus deletions
            of each touched file (``0`` for a binary file). A merge whose
            first-parent diff is empty maps to ``()``.

        Raises
        ------
        GitError
            If ``git`` fails (an unknown SHA, a broken repository).
        """
        return self._first_parent(shas, names_only=False)

    def first_parent_file_counts(self, shas: Sequence[str]) -> dict[str, int]:
        """How many files each commit touches against its first parent.

        The file count of :meth:`first_parent_numstat` without its
        per-file line diff, so cheap even for a huge merge.

        Parameters
        ----------
        shas : Sequence[str]
            Full commit SHAs. An empty sequence is a no-op.

        Returns
        -------
        dict[str, int]
            One entry per SHA ``git`` printed (``0`` for an empty diff).

        Raises
        ------
        GitError
            If ``git`` fails (an unknown SHA, a broken repository).
        """
        return {
            sha: len(files)
            for sha, files in self._first_parent(shas, names_only=True).items()
        }

    def _first_parent(
        self, shas: Sequence[str], *, names_only: bool
    ) -> dict[str, tuple[int, ...]]:
        """Run :class:`GitFirstParentNumstatCmd` over ``shas`` in argv batches."""
        files: dict[str, tuple[int, ...]] = {}
        for start in range(0, len(shas), _FIRST_PARENT_CHUNK):
            chunk = tuple(shas[start : start + _FIRST_PARENT_CHUNK])
            cmd = GitFirstParentNumstatCmd(chunk, names_only=names_only)
            try:
                files.update(self._shell.run(cmd, cwd=self.root))
            except ShellError as exc:
                raise GitError(
                    f"failed to read first-parent stats of {len(chunk)} commit(s)"
                ) from exc
        return files

    def commit_metadata(self, ref: str) -> Commit:
        """Full :class:`Commit` value object for a single commit-ish.

        Reads one commit's message body and diff stats via
        ``git log -1 --shortstat`` and parses it with the same
        :meth:`Commit.from_git_log` the main history walk uses. The object
        must already be local (the enricher calls :meth:`fetch_refs`
        first); an unknown ``ref`` surfaces as :class:`GitError`.

        Parameters
        ----------
        ref : str
            Any commit-ish ``git`` accepts (typically a full oid).

        Returns
        -------
        Commit
            The parsed commit value object.

        Raises
        ------
        GitError
            If ``git`` fails — most commonly an unknown ``ref`` whose
            object is not in the local store.
        """
        try:
            return self._shell.run(GitLogCommitCmd(ref), cwd=self.root)
        except ShellError as exc:
            raise GitError(f"failed to read commit metadata for {ref[:7]}") from exc


def _ignore_revs_problem(path: Path) -> str | None:
    """Why ``path`` is not a usable ignore-revs file, or ``None`` when it is."""
    try:
        if path.stat().st_size > _IGNORE_REVS_MAX_BYTES:
            return "over 64 KiB"
        text = path.read_bytes().decode("utf-8")
    except OSError as exc:
        return f"unreadable ({exc.__class__.__name__})"
    except UnicodeDecodeError:
        return "not UTF-8"
    entries = 0
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        if not _IGNORE_REVS_ENTRY.fullmatch(entry):
            return "a line is not a full object id"
        entries += 1
        if entries > IGNORE_REVS_MAX:
            return f"over {IGNORE_REVS_MAX} entries"
    return None


def _feed_names(stdin: Any, names: Sequence[str]) -> None:
    """Write one object name per line to ``git cat-file --batch``, then close."""
    try:
        for name in names:
            stdin.write(name.encode("utf-8", "surrogateescape") + b"\n")
        stdin.close()
    except OSError:
        # git exited early (killed by the reader); the reader reports it.
        pass


def _read_batch_entry(stdout: Any) -> BlobInfo | None:
    """Read one ``git cat-file --batch`` answer, streaming past its content."""
    header = stdout.readline()
    if not header.endswith(b"\n"):
        raise GitError("failed to read blobs: output ended early")
    fields = header.split()
    if len(fields) != 3 or not fields[2].isdigit():
        # ``<name> missing`` / ``<name> ambiguous``: no content follows.
        return None
    oid, kind, size = fields[0].decode("ascii", "replace"), fields[1], int(fields[2])
    remaining = size
    newlines = 0
    binary = False
    probed = 0
    last = b""
    while remaining:
        chunk = stdout.read(min(_BATCH_CHUNK, remaining))
        if not chunk:
            raise GitError("failed to read blobs: output ended early")
        if probed < _BINARY_PROBE_BYTES:
            binary = binary or b"\0" in chunk[: _BINARY_PROBE_BYTES - probed]
            probed += len(chunk)
        newlines += chunk.count(b"\n")
        last = chunk[-1:]
        remaining -= len(chunk)
    if stdout.read(1) != b"\n":
        raise GitError("failed to read blobs: output ended early")
    if kind != b"blob":
        return None
    lines = newlines + (1 if size and last != b"\n" else 0)
    return BlobInfo(sha=oid, size=size, binary=binary, lines=lines)


def _run_network(
    shell: Shell,
    cmd: GitCloneCmd | GitFetchDefaultCmd | GitLsRemoteBranchCmd,
    *,
    cwd: Path | None,
    env: Mapping[str, str] | None,
    timeout: int,
    what: str,
) -> Any:
    """Run a network git command, mapping failures to :class:`GitError`.

    Returns the command's parsed result. The message carries git's last
    stderr line with the token (if any) and anything shaped like a GitHub
    token scrubbed, never the argv or the environment.
    """
    effective_env = git_env() if env is None else env
    try:
        return shell.run(cmd, cwd=cwd, env=effective_env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"{what} timed out after {timeout}s") from exc
    except FileNotFoundError as exc:
        raise GitError(f"{what} failed: git is not installed") from exc
    except ShellError as exc:
        raise GitError(f"{what} failed: {_failure_detail(exc, effective_env)}") from exc


def _failure_detail(exc: ShellError, env: Mapping[str, str] | None) -> str:
    """Git's last output line (or the exit code), with the call's token and token shapes scrubbed."""
    lines = (exc.stderr or exc.stdout or "").strip().splitlines()
    detail = lines[-1] if lines else f"exit {exc.returncode}"
    token = (env or {}).get(TOKEN_ENV_VAR)
    if token:
        detail = detail.replace(token, "***")
    return redact_tokens(detail)


def _pr_ref_env() -> dict[str, str] | None:
    """The env of one PR-ref git call: the current token for the helper, or ``None`` (inherit).

    A production child re-reads its token file
    (:func:`~whygraph.services.github.token.token_env`); a local scan child
    hands over its ``GH_TOKEN`` (:func:`~.credentials.local_git_token`).
    """
    if os.environ.get(TOKEN_FILE_ENV):
        # Imported here: the github service imports this package.
        from whygraph.services.github.token import token_env

        return token_env(TOKEN_ENV_VAR)
    token = local_git_token()
    if token:
        return {**os.environ, TOKEN_ENV_VAR: token}
    return None
