"""Named ``git`` invocations as :class:`ShellCommand` argv+parser pairs.

Each command pairs an argv list with a typed parser so call sites can
do ``shell.run(GitFooCmd(...), cwd=...)`` and get a typed result back.
This is the single place to look for "which git commands does whygraph
run?" — the per-class docstring documents the underlying ``git`` syntax.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess

from whygraph.core import ShellCommand

from .blame import BlameHunk
from .commit import Commit
from .credentials import (
    TOKEN_ENV_VAR,
    TOKEN_FILE_ENV,
    github_git_config,
    local_credential_config,
    local_git_token,
)
from .file_change import FileChange
from .tag import GitTag

TAGS_SOURCE_PREFIX = "refs/tags/"
"""Where a repository keeps its tags (a local folder's, and the remote's)."""

PRIVATE_TAGS_PREFIX = "refs/whygraph/tags/"
"""Where :class:`GitFetchDefaultCmd` puts the remote's tags on a portal clone."""

GitRevParseCmd = ShellCommand(
    argv=["git", "rev-parse", "--show-toplevel"],
    parse=lambda r: Path(r.stdout.strip()),
)
"""``git rev-parse --show-toplevel`` — the absolute path of the working tree root."""


GitCurrentBranchCmd = ShellCommand(
    argv=["git", "rev-parse", "--abbrev-ref", "HEAD"],
    parse=lambda r: r.stdout.strip(),
)
"""``git rev-parse --abbrev-ref HEAD`` — the current branch name, or ``"HEAD"`` if detached."""


GitIsShallowCmd = ShellCommand(
    argv=["git", "rev-parse", "--is-shallow-repository"],
    parse=lambda r: r.stdout.strip() == "true",
)
"""``git rev-parse --is-shallow-repository`` — ``True`` for a shallow clone.

A shallow clone's reachability is truncated, so ``git rev-list`` over the
default branch returns only the grafted tip. Callers that judge branch
membership must skip that judgement entirely rather than act on a
partial answer.
"""


def _parse_remote_url(result: CompletedProcess[str]) -> str | None:
    """Parse ``git remote get-url <remote>`` into a URL or ``None``.

    Returns ``None`` for a non-zero exit (no such remote, not a repo) or
    empty stdout; the trimmed URL otherwise. Designed to be paired with
    ``check=False`` at the call site so a missing remote is a value, not
    an exception.
    """
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


class GitRemoteUrlCmd(ShellCommand[str | None]):
    """``git remote get-url -- <remote>`` — the remote's URL, or ``None`` if unset.

    Must be run with ``check=False`` so the "no such remote" exit
    collapses to ``None`` rather than raising
    :class:`whygraph.core.ShellError`.

    Parameters
    ----------
    remote : str, optional
        Name of the git remote to read. Default ``"origin"``.
    """

    def __init__(self, remote: str = "origin") -> None:
        self.remote = remote

    def argv(self) -> list[str]:
        # `--` ends options: a remote read from config is never a flag.
        return ["git", "remote", "get-url", "--", self.remote]

    def parse(self, result: CompletedProcess[str]) -> str | None:
        return _parse_remote_url(result)


class GitRevListCountCmd(ShellCommand[int]):
    """``git rev-list --count <ref>... --`` — commits reachable from the refs.

    Parameters
    ----------
    *refs : str
        One or more commit-ish ``git`` accepts (branch, tag, sha, ``HEAD``);
        the count is of their union. A trailing ``--`` keeps a ref named
        like a path from being ambiguous.
    """

    def __init__(self, *refs: str) -> None:
        self.refs = refs

    def argv(self) -> list[str]:
        return ["git", "rev-list", "--count", *self.refs, "--"]

    def parse(self, result: CompletedProcess[str]) -> int:
        return int(result.stdout.strip() or "0")


class GitRevListCountNotCmd(ShellCommand[int]):
    """``git rev-list --count <include>... --not <exclude>... --``.

    Counts the commits reachable from ``include`` but from none of
    ``exclude`` (the "ahead" / "behind" figures of a branch comparison).

    Parameters
    ----------
    include : Sequence[str]
        Commit-ish whose union is counted.
    exclude : Sequence[str]
        Commit-ish whose reachable commits are left out.
    """

    def __init__(self, include: Sequence[str], exclude: Sequence[str]) -> None:
        self.include = tuple(include)
        self.exclude = tuple(exclude)

    def argv(self) -> list[str]:
        return [
            "git",
            "rev-list",
            "--count",
            *self.include,
            "--not",
            *self.exclude,
            "--",
        ]

    def parse(self, result: CompletedProcess[str]) -> int:
        return int(result.stdout.strip() or "0")


class GitSymbolicRefCmd(ShellCommand[str | None]):
    """``git symbolic-ref --quiet <ref>`` — the ref it points at, or ``None``.

    Must be run with ``check=False``: an unset
    ``refs/remotes/<remote>/HEAD`` is a normal state — a plain
    ``git fetch`` does not create it — not an error. Follows the same
    "non-zero exit collapses to ``None``" idiom as
    :class:`GitRemoteUrlCmd`.

    Parameters
    ----------
    ref : str
        The symbolic ref to resolve, e.g.
        ``"refs/remotes/origin/HEAD"``.
    """

    def __init__(self, ref: str) -> None:
        self.ref = ref

    def argv(self) -> list[str]:
        return ["git", "symbolic-ref", "--quiet", self.ref]

    def parse(self, result: CompletedProcess[str]) -> str | None:
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None


class GitRefExistsCmd(ShellCommand[bool]):
    """``git rev-parse --verify --quiet <ref>^{commit}`` — does ``ref`` resolve?

    Must be run with ``check=False``: a ref that does not exist is the
    question being asked, so its non-zero exit is a value (``False``),
    not a failure. The ``^{commit}`` peel keeps a tag or a tree from
    answering ``True`` for a query that means "is there a commit here?".

    Parameters
    ----------
    ref : str
        The ref to probe, e.g. ``"origin/main"``.
    """

    def __init__(self, ref: str) -> None:
        self.ref = ref

    def argv(self) -> list[str]:
        return ["git", "rev-parse", "--verify", "--quiet", f"{self.ref}^{{commit}}"]

    def parse(self, result: CompletedProcess[str]) -> bool:
        return result.returncode == 0


class GitLsTreeNamesCmd(ShellCommand[tuple[str, ...]]):
    """``git ls-tree -r --name-only <ref> -- <path>...`` - the files ``ref`` tracks there.

    Parameters
    ----------
    ref : str
        The commit-ish to read (``HEAD``, ``origin/main``).
    paths : Sequence[str]
        The paths (directories or files) to list under.
    """

    def __init__(self, ref: str, paths: Sequence[str]) -> None:
        self.ref = ref
        self.paths = tuple(paths)

    def argv(self) -> list[str]:
        return ["git", "ls-tree", "-r", "--name-only", self.ref, "--", *self.paths]

    def parse(self, result: CompletedProcess[str]) -> tuple[str, ...]:
        return tuple(line for line in result.stdout.splitlines() if line)


class GitLastTouchCmd(ShellCommand[str | None]):
    """``git log -1 --format=%H <ref> -- <path>`` - the last commit of ``ref`` that touched ``path``.

    Purely local. A path that the history of ``ref`` never names answers
    ``None``. ``--literal-pathspecs`` reads the path as written: without it
    ``[ab].py`` or ``*.py`` would match a pushed ``a.py``.

    Parameters
    ----------
    ref : str
        The commit-ish whose history is read (``origin/main``).
    path : str
        A repository-relative path (a file or a directory).
    """

    def __init__(self, ref: str, path: str) -> None:
        self.ref = ref
        self.path = path

    def argv(self) -> list[str]:
        return [
            "git",
            "--literal-pathspecs",
            "log",
            "-1",
            "--format=%H",
            self.ref,
            "--",
            self.path,
        ]

    def parse(self, result: CompletedProcess[str]) -> str | None:
        return result.stdout.strip() or None


@dataclass(frozen=True)
class TreeEntry:
    """One entry of ``git ls-tree -l`` output.

    Attributes
    ----------
    mode : str
        The octal mode, e.g. ``"100644"``, ``"120000"`` (a symbolic link) or
        ``"160000"`` (a submodule).
    type : str
        ``"blob"``, ``"tree"`` or ``"commit"``.
    sha : str
        The object id.
    size : int or None
        The blob's size in bytes; ``None`` for a tree or a submodule.
    name : str
        The path as git prints it (``-z``, so never quoted), decoded as UTF-8
        with replacement characters for anything that is not.
    """

    mode: str
    type: str
    sha: str
    size: int | None
    name: str


class GitLsTreeLongCmd:
    """``git --literal-pathspecs ls-tree -z -l [-r] <ref> [-- <path>...]`` - tree entries with sizes.

    Run for its **bytes** (a file name need not be UTF-8), so it pairs its
    argv with :meth:`parse_bytes` instead of a :class:`ShellCommand` parser.
    ``--literal-pathspecs`` keeps a path with glob characters from matching
    other entries. Without paths it lists the top level of ``ref``'s tree.

    Parameters
    ----------
    ref : str
        The commit-ish to read (never starting with ``-``; the caller checks).
    paths : Sequence[str]
        Exact paths to list; empty lists the top level.
    recursive : bool, optional
        ``True`` adds ``-r``: every blob and submodule below, with no tree
        entries. Default ``False``.
    """

    def __init__(
        self, ref: str, paths: Sequence[str] = (), *, recursive: bool = False
    ) -> None:
        self.ref = ref
        self.paths = tuple(paths)
        self.recursive = recursive

    def argv(self) -> list[str]:
        args = ["git", "--literal-pathspecs", "ls-tree", "-z", "-l"]
        if self.recursive:
            args.append("-r")
        args.append(self.ref)
        if self.paths:
            args.extend(["--", *self.paths])
        return args

    def parse_bytes(self, stdout: bytes) -> tuple[TreeEntry, ...]:
        """Parse ``<mode> <type> <sha> <size>\\t<name>`` records separated by NUL."""
        entries: list[TreeEntry] = []
        for record in stdout.split(b"\0"):
            meta, tab, raw_name = record.partition(b"\t")
            fields = meta.split()
            if not tab or len(fields) != 4:
                continue
            mode, kind, sha, size = (f.decode("ascii", "replace") for f in fields)
            entries.append(
                TreeEntry(
                    mode=mode,
                    type=kind,
                    sha=sha,
                    size=int(size) if size.isdigit() else None,
                    name=raw_name.decode("utf-8", "replace"),
                )
            )
        return tuple(entries)


class GitCatBlobCmd:
    """``git cat-file blob <sha>`` - a blob's raw bytes, straight from the object store.

    No filters or textconv apply. Streamed by
    :meth:`Repository.blob_prefix`, which reads only a prefix.

    Parameters
    ----------
    sha : str
        A blob id (never starting with ``-``; the caller checks).
    """

    def __init__(self, sha: str) -> None:
        self.sha = sha

    def argv(self) -> list[str]:
        return ["git", "cat-file", "blob", self.sha]


@dataclass(frozen=True)
class BlobInfo:
    """What :meth:`Repository.blob_info` learned about one blob.

    Attributes
    ----------
    sha : str
        The blob's object id.
    size : int
        Its size in bytes.
    binary : bool
        Whether a NUL byte occurs in its first 8,000 bytes (git's own test).
    lines : int
        Its line count, as ``git blame`` counts lines: newlines, plus one
        for a last line without one.
    """

    sha: str
    size: int
    binary: bool
    lines: int


class GitCatFileBatchCmd:
    """``git cat-file --batch`` - one header plus raw content per object name on stdin.

    Streamed by :meth:`Repository.blob_info`, which feeds the names from a
    separate thread. No filters or textconv apply.
    """

    def argv(self) -> list[str]:
        return ["git", "cat-file", "--batch"]


class GitLogPathsBetweenCmd:
    """``git log --format= --name-only --no-renames -m -z <a>...<b>`` - paths touched.

    Every path a commit in the symmetric difference of ``a`` and ``b``
    touched (merges diffed against each parent). Run for its **bytes**:
    ``-z`` keeps git from C-quoting a non-ASCII name, and the names are
    decoded by :meth:`parse_bytes`.

    Parameters
    ----------
    a, b : str
        The two commit-ishes (never starting with ``-``; the caller checks).
    """

    def __init__(self, a: str, b: str) -> None:
        self.a = a
        self.b = b

    def argv(self) -> list[str]:
        return [
            "git",
            "log",
            "--format=",
            "--name-only",
            "--no-renames",
            "-m",
            "-z",
            f"{self.a}...{self.b}",
            "--",
        ]

    def parse_bytes(self, stdout: bytes) -> set[str]:
        """The NUL-separated names, decoded as UTF-8 with replacement characters."""
        names: set[str] = set()
        for record in stdout.split(b"\0"):
            name = record.lstrip(b"\n")
            if name:
                names.add(name.decode("utf-8", "replace"))
        return names


class GitRevListFirstNotCmd(ShellCommand[str]):
    """``git rev-list --max-count=1 <include>... --not <exclude>... --``.

    The first commit reachable from ``include`` but from none of
    ``exclude``; empty output means every ``include`` commit is in the
    history of ``exclude``.

    Parameters
    ----------
    include : Sequence[str]
        Commit-ish to test. Callers pass validated full SHAs only.
    exclude : Sequence[str]
        Commit-ish whose reachable commits are left out.
    """

    def __init__(self, include: Sequence[str], exclude: Sequence[str]) -> None:
        self.include = tuple(include)
        self.exclude = tuple(exclude)

    def argv(self) -> list[str]:
        return [
            "git",
            "rev-list",
            "--max-count=1",
            *self.include,
            "--not",
            *self.exclude,
            "--",
        ]

    def parse(self, result: CompletedProcess[str]) -> str:
        return result.stdout.strip()


class GitRevListShasCmd(ShellCommand[frozenset[str]]):
    """``git rev-list --end-of-options <ref>...`` — every SHA reachable from the given refs.

    Multiple refs are **unioned**, which is exactly the semantics branch
    membership needs: a commit on either the local or the
    remote-tracking default branch counts as on the default branch.
    Deliberately not ``--first-parent`` — a commit merged in via a merge
    commit *is* reachable and must be included.

    Parameters
    ----------
    refs : Sequence[str]
        One or more commit-ishes. An empty sequence must not be passed:
        bare ``git rev-list`` is an error, and callers with no refs to
        offer have nothing to ask.
    """

    def __init__(self, refs: Sequence[str]) -> None:
        self.refs = tuple(refs)

    def argv(self) -> list[str]:
        return ["git", "rev-list", "--end-of-options", *self.refs]

    def parse(self, result: CompletedProcess[str]) -> frozenset[str]:
        return frozenset(result.stdout.split())


class GitDiffCmd(ShellCommand[str]):
    """``git diff --no-color <revspec...> [-- <pathspec>]`` — raw unified diff text.

    The argv after ``--no-color`` is passed verbatim; callers own the
    revspec semantics (``A..B``, ``<sha>^!``, ``--root <sha>``, …). The
    parser returns captured stdout unchanged — diff text *is* the
    interface, and any further structuring is the consumer's job.

    Parameters
    ----------
    revspec : tuple[str, ...]
        One or more arguments appended after ``--no-color``. Supplied
        as separate tokens so the call site does not have to worry
        about shell quoting (e.g. ``("--root", sha)`` for a root commit).
    pathspec : str or None, optional
        When set, limit the diff to a single path by appending
        ``-- <pathspec>``. ``None`` (default) diffs every touched file.
        Used by the per-file lazy description path to slice a bulk
        commit's diff down to the one file being queried.
    """

    def __init__(self, *revspec: str, pathspec: str | None = None) -> None:
        self.revspec = revspec
        self.pathspec = pathspec

    def argv(self) -> list[str]:
        args = ["git", "diff", "--no-color", *self.revspec]
        if self.pathspec is not None:
            args.extend(["--", self.pathspec])
        return args

    def parse(self, result: CompletedProcess[str]) -> str:
        return result.stdout


class GitBlameCmd(ShellCommand[tuple[BlameHunk, ...]]):
    """``git blame -w -M -C [-L<a>,<b> ...] --porcelain [rev] -- <path>``.

    Blames a contiguous line range of one file (or several ranges, one
    ``-L`` each, or the whole file with no ``-L``) and parses the
    porcelain output into per-commit :class:`BlameHunk` records.

    The default flag set deliberately strengthens blame against three
    refactor-mask cases that the bare command misses:

    - ``-w`` collapses whitespace-only edits, so a formatter sweep does
      not steal attribution from the commit that wrote the actual code.
    - ``-M`` detects intra-file moves, so lines that were shuffled within
      the same file remain attributed to the commit that wrote them.
    - ``-C`` detects cross-file copies and moves originating from files
      changed in the same commit (a file split or extraction).

    When ``ignore_revs_file`` is supplied, ``--ignore-revs-file=<path>``
    is appended; git resolves the path relative to the shell ``cwd``, so
    callers typically pass the literal ``".git-blame-ignore-revs"`` and
    let :meth:`Repository.blame`'s ``cwd=self.root`` do the resolution.
    ``ignore_revs`` adds dynamic per-call ``--ignore-rev <sha>`` entries
    on top of the file (or instead of it) — used by the Phase 3 bridge
    to walk past refactor-heavy commits at query time.

    Passing ``rev`` blames against that revision instead of HEAD; the
    predecessor-blame path uses this to attribute lines inside a
    renamed-from file at the rename commit's parent.

    Parameters
    ----------
    path : str
        File to blame, relative to the repository root.
    line_start : int or None
        First line of the range (1-based, inclusive). ``None`` only with
        ``ranges``.
    line_end : int or None
        Last line of the range (1-based, inclusive). ``None`` only with
        ``ranges``.
    ignore_revs_file : str or None, optional
        Path to an ``.git-blame-ignore-revs``-style file. ``None``
        means no file-backed skip list, which is the default for repos
        without one.
    ignore_revs : tuple[str, ...] or None, optional
        Extra SHAs to ignore for this single call. Each is passed via
        ``--ignore-rev <sha>``. ``None`` adds none.
    rev : str or None, optional
        Revision to blame against. ``None`` (default) blames HEAD's
        working tree.
    ranges : Sequence[tuple[int, int]] or None, optional
        Several ``(start, end)`` line ranges (1-based, inclusive), one
        ``-L`` each, in place of ``line_start`` / ``line_end``. Git
        coalesces overlapping ranges.
    whole_file : bool, optional
        ``True`` blames every line (no ``-L``); no range may be given then.
        Default ``False``.

    Raises
    ------
    ValueError
        If both or neither of ``ranges`` and ``line_start`` / ``line_end``
        are given, or ``ranges`` is empty, or a range is given with
        ``whole_file``.
    """

    def __init__(
        self,
        path: str,
        line_start: int | None = None,
        line_end: int | None = None,
        ignore_revs_file: str | None = None,
        ignore_revs: tuple[str, ...] | None = None,
        rev: str | None = None,
        *,
        ranges: Sequence[tuple[int, int]] | None = None,
        whole_file: bool = False,
    ) -> None:
        if whole_file:
            if ranges is not None or line_start is not None or line_end is not None:
                raise ValueError("whole_file takes no line range")
            ranges = ()
        elif ranges is None:
            if line_start is None or line_end is None:
                raise ValueError("pass line_start and line_end, or ranges")
            ranges = ((line_start, line_end),)
        elif line_start is not None or line_end is not None:
            raise ValueError("pass line_start / line_end or ranges, not both")
        if not ranges and not whole_file:
            raise ValueError("ranges must not be empty")
        self.path = path
        self.line_start = line_start
        self.line_end = line_end
        self.ranges = tuple((int(a), int(b)) for a, b in ranges)
        self.ignore_revs_file = ignore_revs_file
        self.ignore_revs = ignore_revs
        self.rev = rev
        self.whole_file = whole_file

    def argv(self) -> list[str]:
        args = [
            "git",
            "blame",
            "-w",
            "-M",
            "-C",
            *(f"-L{a},{b}" for a, b in self.ranges),
            "--porcelain",
        ]
        if self.ignore_revs_file is not None:
            args.append(f"--ignore-revs-file={self.ignore_revs_file}")
        for sha in self.ignore_revs or ():
            args.extend(["--ignore-rev", sha])
        if self.rev is not None:
            args.append(self.rev)
        args.extend(["--", self.path])
        return args

    def parse(self, result: CompletedProcess[str]) -> tuple[BlameHunk, ...]:
        return BlameHunk.from_porcelain(result.stdout)


class GitHasCommitCmd(ShellCommand[bool]):
    """``git cat-file -e <sha>^{commit}`` - is ``sha`` a commit in this repository?

    Must be run with ``check=False``: a missing object is the question
    being asked, so its non-zero exit is a value (``False``). The
    ``^{commit}`` peel keeps a tree or blob from answering ``True``.

    Parameters
    ----------
    sha : str
        A full commit SHA (never starting with ``-``; the caller checks).
    """

    def __init__(self, sha: str) -> None:
        self.sha = sha

    def argv(self) -> list[str]:
        return ["git", "cat-file", "-e", f"{self.sha}^{{commit}}"]

    def parse(self, result: CompletedProcess[str]) -> bool:
        return result.returncode == 0


class GitRemoteRefsContainingCmd(ShellCommand[tuple[str, ...]]):
    """``git for-each-ref --contains <sha> --format=%(refname) <prefix>``.

    Lists the refs under ``prefix`` (the origin remote's tracking refs,
    ``refs/remotes/origin/``) whose history contains ``sha``. Must be run
    with ``check=False``: an unknown ``sha`` makes git exit non-zero, which
    parses as no refs.

    Parameters
    ----------
    sha : str
        A full commit SHA (never starting with ``-``; the caller checks).
    prefix : str
        The ref namespace to search, ending in ``/``.
    """

    def __init__(self, sha: str, prefix: str) -> None:
        self.sha = sha
        self.prefix = prefix

    def argv(self) -> list[str]:
        return [
            "git",
            "for-each-ref",
            f"--contains={self.sha}",
            "--format=%(refname)",
            self.prefix,
        ]

    def parse(self, result: CompletedProcess[str]) -> tuple[str, ...]:
        if result.returncode != 0:
            return ()
        return tuple(line for line in result.stdout.splitlines() if line)


class GitTagsCmd:
    """``git for-each-ref --sort=-creatordate --count=<n> --format=... <prefix>``.

    Lists the newest ``count`` tags under ``prefix`` by creator date (the
    tagger date of an annotated tag, the commit date of a lightweight
    one). Run for its **bytes** (tag names and messages need not be
    UTF-8), so it pairs its argv with :meth:`parse_bytes` instead of a
    :class:`ShellCommand` parser. The argv holds only constants: no tag
    name ever reaches it.

    Parameters
    ----------
    prefix : str
        :data:`TAGS_SOURCE_PREFIX` or :data:`PRIVATE_TAGS_PREFIX`.
    count : int
        The most tags to list.
    """

    def __init__(self, prefix: str, count: int) -> None:
        self.prefix = prefix
        self.count = count

    def argv(self) -> list[str]:
        return [
            "git",
            "for-each-ref",
            "--sort=-creatordate",
            f"--count={self.count}",
            f"--format={GitTag.FOR_EACH_REF_FORMAT}",
            self.prefix,
        ]

    def parse_bytes(self, stdout: bytes) -> tuple[GitTag, ...]:
        """Parse the raw listing; see :meth:`GitTag.from_for_each_ref`."""
        return GitTag.from_for_each_ref(stdout, self.prefix)


class GitDiffTreeFileChangesCmd(ShellCommand[tuple[FileChange, ...]]):
    """``git diff-tree -r -M -C --no-commit-id --root --raw --numstat <sha>``.

    Returns one :class:`FileChange` per file the commit touched, with
    rename and copy detection enabled. For merge commits ``diff-tree``
    defaults to the first parent, matching the convention the rest of
    WhyGraph uses (see :meth:`Repository.diff`). For root commits the
    ``--root`` flag emits a full diff against git's empty tree, so the
    very first commit in a history is recorded the same way every other
    commit is.

    Parameters
    ----------
    sha : str
        The commit SHA to inspect.
    """

    def __init__(self, sha: str) -> None:
        self.sha = sha

    def argv(self) -> list[str]:
        return [
            "git",
            "diff-tree",
            "-r",
            "-M",
            "-C",
            "--no-commit-id",
            "--root",
            "--raw",
            "--numstat",
            self.sha,
        ]

    def parse(self, result: CompletedProcess[str]) -> tuple[FileChange, ...]:
        return FileChange.from_diff_tree(result.stdout)


def _local_config() -> tuple[str, ...]:
    """The PR-ref calls' config outside production: the token helper, or nothing."""
    return local_credential_config() if local_git_token() else ()


class GitFetchRefsCmd(ShellCommand[None]):
    """``git fetch --no-tags -- <remote> <refspec...>`` — fetch refspecs in one call.

    Carries every refspec in a single ``git fetch`` invocation so the
    squash-origin enricher pins all its candidate PR refs with one network
    round-trip rather than one fetch per PR. The parser returns ``None`` —
    the command is run for its effect (objects + refs land in the local
    object store), not its stdout.

    When :data:`~.credentials.TOKEN_ENV_VAR` or
    :data:`~.credentials.TOKEN_FILE_ENV` is set in this process (a portal
    scan of a GitHub clone), the argv carries
    :func:`~.credentials.github_git_config` like :class:`GitFetchDefaultCmd`,
    so a private clone's PR refs are fetched with the token (read from the
    environment by the helper, never argv; :meth:`Repository.fetch_refs`
    puts a token file's current value there). Without either, a local
    repo's remote keeps its own transport and credentials; a local scan
    child holding ``GH_TOKEN`` (:func:`~.credentials.local_git_token`) only
    appends the token helper (:func:`~.credentials.local_credential_config`).

    Parameters
    ----------
    refspecs : tuple[str, ...]
        One or more ``<src>:<dst>`` refspecs, e.g.
        ``"refs/pull/12/head:refs/whygraph/pull/12"``. Passed as separate
        argv tokens, so no shell quoting is involved.
    remote : str, optional
        Name of the remote to fetch from. Default ``"origin"``.
    """

    def __init__(self, *refspecs: str, remote: str = "origin") -> None:
        self.refspecs = refspecs
        self.remote = remote

    def argv(self) -> list[str]:
        # `--` ends options: a remote read from config is never a flag
        # (`--upload-pack=<cmd>` would run a command).
        portal = os.environ.get(TOKEN_ENV_VAR) or os.environ.get(TOKEN_FILE_ENV)
        config = github_git_config() if portal else _local_config()
        return [
            "git",
            *config,
            "fetch",
            "--no-tags",
            "--",
            self.remote,
            *self.refspecs,
        ]

    def parse(self, result: CompletedProcess[str]) -> None:
        return None


class GitCloneCmd(ShellCommand[None]):
    """``git clone -c core.symlinks=false -- <url> <dest>``, https-only, with a host-scoped helper.

    The argv carries :func:`~.credentials.github_git_config`: every other
    protocol is refused (``file://``, ``ext::``, ``ssh``), inherited
    credential helpers are reset, and the one inline helper answers only
    for the configured GitHub host (``github.com`` over https by default).
    The token is read from the child
    environment, never argv. The command does not validate ``url`` -
    :meth:`Repository.clone` does, before building it. ``-c
    core.symlinks=false`` lands in the clone's own config, so this and
    every later checkout writes a tracked symbolic link as a plain file
    holding its target: a clone never has a link out of its folder.

    Parameters
    ----------
    url : str
        The already-validated clone URL.
    dest : Path
        Directory to clone into (created by git).
    """

    def __init__(self, url: str, dest: Path) -> None:
        self.url = url
        self.dest = dest

    def argv(self) -> list[str]:
        return [
            "git",
            *github_git_config(),
            "clone",
            "-c",
            "core.symlinks=false",
            "--",
            self.url,
            str(self.dest),
        ]

    def parse(self, result: CompletedProcess[str]) -> None:
        return None


class GitFetchDefaultCmd(ShellCommand[None]):
    """``git fetch --prune --no-tags -- <remote> <branches> <tags>``, https-only, host-scoped helper.

    Every remote-tracking branch (the default branch included) moves, and
    the remote's tags land in the private ``refs/whygraph/tags/``
    namespace rather than ``refs/tags/``, so a tag named like a branch
    never sits where git's short-name lookup would find it. Both
    refspecs are explicit because a refspec on the command line replaces
    the configured one. Both are forced (``+``): a tag moved upstream
    updates. ``--prune`` deletes only refs under the two destinations
    that the remote no longer has (a deleted tag or branch); the PR pins
    at ``refs/whygraph/pull/<N>`` (:class:`GitFetchRefsCmd`) and the
    ``refs/remotes/<remote>/HEAD`` symbolic ref are left alone. Same
    credential and protocol arguments as :class:`GitCloneCmd`.

    Parameters
    ----------
    remote : str, optional
        Remote to fetch. Default ``"origin"``. A validated remote name
        (``core.config.REMOTE_NAME_RE``), so it holds no ``*`` or ``:``.
    """

    def __init__(self, remote: str = "origin") -> None:
        self.remote = remote

    def argv(self) -> list[str]:
        return [
            "git",
            *github_git_config(),
            "fetch",
            "--prune",
            "--no-tags",
            "--",
            self.remote,
            f"+refs/heads/*:refs/remotes/{self.remote}/*",
            f"+{TAGS_SOURCE_PREFIX}*:{PRIVATE_TAGS_PREFIX}*",
        ]

    def parse(self, result: CompletedProcess[str]) -> None:
        return None


class GitLsRemoteBranchCmd(ShellCommand[str | None]):
    """``git ls-remote -- <remote> refs/heads/<branch>`` - a remote branch's commit.

    One small request, no objects fetched: the portal's reconcile compares
    it with the last scanned commit. Same credential and protocol
    arguments as :class:`GitCloneCmd`.

    Parameters
    ----------
    branch : str
        The branch's short name (never starting with ``-``; the caller checks).
    remote : str, optional
        Remote to ask. Default ``"origin"``.
    """

    def __init__(self, branch: str, remote: str = "origin") -> None:
        self.branch = branch
        self.remote = remote

    def argv(self) -> list[str]:
        return [
            "git",
            *github_git_config(),
            "ls-remote",
            "--",
            self.remote,
            f"refs/heads/{self.branch}",
        ]

    def parse(self, result: CompletedProcess[str]) -> str | None:
        # A pattern matches a ref's tail; keep only the exact ref.
        wanted = f"refs/heads/{self.branch}"
        for line in result.stdout.splitlines():
            sha, _, ref = line.partition("\t")
            if ref.strip() == wanted and sha.strip():
                return sha.strip()
        return None


class GitLsRemoteRefsCmd(ShellCommand[set[str]]):
    """``git ls-remote -- <remote> <ref...>`` - which of these refs exist upstream.

    Used when a batched PR-ref fetch fails, to tell a ref that is gone from
    one that is merely unreachable. Exits 0 when nothing matches (no
    ``--exit-code``). ``ls-remote`` patterns match a ref's tail on ``/``
    boundaries and the remote's whole ref list is sent, so :meth:`parse`
    keeps exact matches only.

    Like :class:`GitFetchRefsCmd` (and unlike :class:`GitLsRemoteBranchCmd`)
    the argv carries :func:`~.credentials.github_git_config` only when
    :data:`~.credentials.TOKEN_ENV_VAR` or :data:`~.credentials.TOKEN_FILE_ENV`
    is set: that config allows https only, so adding it unconditionally
    would break a local project's ssh / file remote. A local scan child
    holding ``GH_TOKEN`` gets only the appended token helper
    (:func:`~.credentials.local_credential_config`).

    Parameters
    ----------
    *refs : str
        Full ref names, e.g. ``"refs/pull/12/head"``.
    remote : str, optional
        Remote to ask. Default ``"origin"``.
    """

    def __init__(self, *refs: str, remote: str = "origin") -> None:
        self.refs = refs
        self.remote = remote

    def argv(self) -> list[str]:
        portal = os.environ.get(TOKEN_ENV_VAR) or os.environ.get(TOKEN_FILE_ENV)
        config = github_git_config() if portal else _local_config()
        return ["git", *config, "ls-remote", "--", self.remote, *self.refs]

    def parse(self, result: CompletedProcess[str]) -> set[str]:
        wanted = set(self.refs)
        found: set[str] = set()
        for line in result.stdout.splitlines():
            sha, _, ref = line.partition("\t")
            if ref.strip() in wanted and sha.strip():
                found.add(ref.strip())
        return found


class GitSetRemoteUrlCmd(ShellCommand[None]):
    """``git remote set-url -- <remote> <url>`` - point a remote somewhere else.

    Purely local. ``--`` ends options, so neither value is ever read as a
    flag. The command does not validate ``url`` -
    :meth:`Repository.set_remote_url` does, before building it.

    Parameters
    ----------
    remote : str
        The remote to change.
    url : str
        The already-validated URL.
    """

    def __init__(self, remote: str, url: str) -> None:
        self.remote = remote
        self.url = url

    def argv(self) -> list[str]:
        return ["git", "remote", "set-url", "--", self.remote, self.url]

    def parse(self, result: CompletedProcess[str]) -> None:
        return None


class GitSetRemoteHeadCmd(ShellCommand[None]):
    """``git remote set-head -- <remote> <branch>`` - record the remote's default branch.

    Purely local: writes ``refs/remotes/<remote>/HEAD``, which
    :attr:`Repository.default_branch_refs` resolves first.

    Parameters
    ----------
    remote : str
        The remote.
    branch : str
        The branch ``refs/remotes/<remote>/HEAD`` should point at.
    """

    def __init__(self, remote: str, branch: str) -> None:
        self.remote = remote
        self.branch = branch

    def argv(self) -> list[str]:
        return ["git", "remote", "set-head", "--", self.remote, self.branch]

    def parse(self, result: CompletedProcess[str]) -> None:
        return None


class GitResolveCommitCmd(ShellCommand[str | None]):
    """``git rev-parse --verify --quiet <ref>^{commit}`` - the commit ``ref`` names.

    Must be run with ``check=False``: an unknown ``ref`` collapses to
    ``None``.

    Parameters
    ----------
    ref : str
        A full ref, e.g. ``"refs/remotes/origin/main"``.
    """

    def __init__(self, ref: str) -> None:
        self.ref = ref

    def argv(self) -> list[str]:
        return ["git", "rev-parse", "--verify", "--quiet", f"{self.ref}^{{commit}}"]

    def parse(self, result: CompletedProcess[str]) -> str | None:
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None


class GitDiffQuietCmd(ShellCommand[bool | None]):
    """``git --literal-pathspecs diff --no-ext-diff --no-textconv --quiet <ref> -- <path>``.

    Does the working-tree file at ``path`` match ``ref``'s? Must be run with
    ``check=False``: exit ``0`` is ``True`` (identical), ``1`` is ``False``
    (differs), anything else (an unknown ref, a git failure) is ``None``.
    ``--literal-pathspecs`` keeps glob characters in ``path`` literal, and no
    external diff or textconv driver runs. Exit ``0`` also answers for a path
    that neither side tracks, so a caller must check that ``ref`` tracks it.

    Parameters
    ----------
    ref : str
        The commit-ish to compare against (never starting with ``-``; the
        caller checks).
    path : str
        A repository-relative path (after ``--``, so never an option).
    """

    def __init__(self, ref: str, path: str) -> None:
        self.ref = ref
        self.path = path

    def argv(self) -> list[str]:
        return [
            "git",
            "--literal-pathspecs",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--quiet",
            self.ref,
            "--",
            self.path,
        ]

    def parse(self, result: CompletedProcess[str]) -> bool | None:
        return {0: True, 1: False}.get(result.returncode)


class GitDiffQuietBetweenCmd(ShellCommand[bool | None]):
    """``git --literal-pathspecs diff --no-ext-diff --no-textconv --quiet <a> <b> -- <paths>``.

    Do ``paths`` hold the same content in commits ``a`` and ``b``? Must be
    run with ``check=False``: exit ``0`` is ``True`` (identical), ``1`` is
    ``False`` (differs), anything else (an unknown commit, a git failure) is
    ``None``. A path that neither commit tracks counts as identical.

    Parameters
    ----------
    a, b : str
        The two commits (the caller passes validated full SHAs).
    paths : Sequence[str]
        Repository-relative paths (after ``--``, so never an option).
    """

    def __init__(self, a: str, b: str, paths: Sequence[str]) -> None:
        self.a = a
        self.b = b
        self.paths = tuple(paths)

    def argv(self) -> list[str]:
        return [
            "git",
            "--literal-pathspecs",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--quiet",
            self.a,
            self.b,
            "--",
            *self.paths,
        ]

    def parse(self, result: CompletedProcess[str]) -> bool | None:
        return {0: True, 1: False}.get(result.returncode)


class GitLsFilesTagsCmd:
    """``git --literal-pathspecs ls-files -v -z -- <path>`` - index entries with their tags.

    Run for its **bytes** (a file name need not be UTF-8), like
    :class:`GitLsTreeLongCmd`. ``-v`` prefixes each entry with a status tag:
    ``H`` a plain cached entry, ``S`` skip-worktree, and a **lowercase**
    letter an assume-unchanged entry - the two flags that make ``git diff``
    skip the working-tree file.

    Parameters
    ----------
    path : str
        A repository-relative path (after ``--``, so never an option).
    """

    def __init__(self, path: str) -> None:
        self.path = path

    def argv(self) -> list[str]:
        return ["git", "--literal-pathspecs", "ls-files", "-v", "-z", "--", self.path]

    def parse_bytes(self, stdout: bytes) -> tuple[tuple[str, str], ...]:
        """Parse ``<tag> <name>`` records separated by NUL into ``(tag, name)``."""
        entries: list[tuple[str, str]] = []
        for record in stdout.split(b"\0"):
            tag, space, raw_name = record.partition(b" ")
            if not space:
                continue
            entries.append((tag.decode("ascii", "replace"), os.fsdecode(raw_name)))
        return tuple(entries)


class GitCheckoutResetCmd(ShellCommand[None]):
    """``git -c core.symlinks=false -c core.hooksPath=/dev/null checkout -q -B <branch> <commit> --``.

    Creates or resets ``branch`` to ``commit`` and checks it out, with git
    hooks disabled - purely local. Unlike ``merge --ff-only`` it follows a
    force-pushed history. Git still refuses to overwrite an untracked file
    in the way, which is what keeps a commit from replacing the portal's
    untracked ``.whygraph/`` / ``.codegraph/`` state. The trailing ``--``
    keeps ``commit`` from being read as a path. A tracked symbolic link is
    written as a plain file whatever the clone's config says.

    Parameters
    ----------
    branch : str
        The local branch name (never starting with ``-``; the caller checks).
    commit : str
        The commit to reset it to (a full SHA).
    """

    def __init__(self, branch: str, commit: str) -> None:
        self.branch = branch
        self.commit = commit

    def argv(self) -> list[str]:
        return [
            "git",
            "-c",
            "core.symlinks=false",
            "-c",
            "core.hooksPath=/dev/null",
            "checkout",
            "-q",
            "-B",
            self.branch,
            self.commit,
            "--",
        ]

    def parse(self, result: CompletedProcess[str]) -> None:
        return None


class GitSetConfigCmd(ShellCommand[None]):
    """``git config <key> <value>`` - set a value in the repository's own config.

    Parameters
    ----------
    key : str
        The config key (a constant of the caller, never user input).
    value : str
        Its value.
    """

    def __init__(self, key: str, value: str) -> None:
        self.key = key
        self.value = value

    def argv(self) -> list[str]:
        return ["git", "config", self.key, self.value]

    def parse(self, result: CompletedProcess[str]) -> None:
        return None


class GitCheckoutPathsCmd(ShellCommand[None]):
    """``git --literal-pathspecs -c core.symlinks=false -c core.hooksPath=/dev/null checkout -q -- <paths>``.

    Restores ``paths`` from the index, a tracked symbolic link as a plain
    file holding its target, with git hooks disabled. ``--literal-pathspecs``
    keeps a path with glob characters from matching other files.

    Parameters
    ----------
    paths : Sequence[str]
        Root-relative paths git tracks.
    """

    def __init__(self, paths: Sequence[str]) -> None:
        self.paths = tuple(paths)

    def argv(self) -> list[str]:
        return [
            "git",
            "--literal-pathspecs",
            "-c",
            "core.symlinks=false",
            "-c",
            "core.hooksPath=/dev/null",
            "checkout",
            "-q",
            "--",
            *self.paths,
        ]

    def parse(self, result: CompletedProcess[str]) -> None:
        return None


class GitIsAncestorCmd(ShellCommand[bool | None]):
    """``git merge-base --is-ancestor <old> <new>`` - is ``old`` in ``new``'s history?

    Must be run with ``check=False``: exit ``0`` is ``True``, ``1`` is
    ``False``, anything else (an unknown commit) is ``None``.

    Parameters
    ----------
    old, new : str
        Two commits.
    """

    def __init__(self, old: str, new: str) -> None:
        self.old = old
        self.new = new

    def argv(self) -> list[str]:
        return ["git", "merge-base", "--is-ancestor", self.old, self.new]

    def parse(self, result: CompletedProcess[str]) -> bool | None:
        return {0: True, 1: False}.get(result.returncode)


GitHeadShaCmd = ShellCommand(
    argv=["git", "rev-parse", "HEAD"],
    parse=lambda r: r.stdout.strip(),
)
"""``git rev-parse HEAD`` - the commit the working tree is on."""


GitFastForwardCmd = ShellCommand(
    argv=["git", "-c", "core.hooksPath=/dev/null", "merge", "--ff-only", "@{upstream}"],
    parse=lambda r: None,
)
"""``git merge --ff-only @{upstream}`` with hooks disabled - purely local, no network."""


class GitCheckMailmapCmd(ShellCommand[tuple[str, ...]]):
    """``git check-mailmap <contact...>`` — canonicalize contacts via the mailmap.

    Each contact is a ``Name <email>`` string; git emits **one line per
    contact, in input order**, so a whole repository's identity set costs
    a single subprocess. The ``--stdin`` form is deliberately unused:
    :meth:`whygraph.core.Shell.run` has no stdin support, and argv
    batching sidesteps that entirely.

    Contacts are passed as separate argv tokens — no shell is involved,
    so a hostile display name cannot inject.

    An unmapped contact is echoed back unchanged, so the worst case is a
    no-op rather than a wrong mapping. Note that git canonicalizes the
    *name* as well as the email when the mailmap supplies one.

    Parameters
    ----------
    contacts : tuple[str, ...]
        One or more ``Name <email>`` strings.
    """

    def __init__(self, *contacts: str) -> None:
        self.contacts = contacts

    def argv(self) -> list[str]:
        return ["git", "check-mailmap", *self.contacts]

    def parse(self, result: CompletedProcess[str]) -> tuple[str, ...]:
        return tuple(result.stdout.splitlines())


class GitLogCommitCmd(ShellCommand[Commit]):
    """``git log -1 --shortstat --pretty=format:Commit.LOG_FORMAT <ref>``.

    Reads a *single* commit's full metadata (message body + diff stats)
    and parses it via :meth:`Commit.from_git_log`. The ``-1`` is load
    bearing: ``git log <ref>`` without it walks ``ref`` and all its
    ancestors, so the cap restricts output to just ``ref``.

    Used by the squash-origin enricher to materialize a recovered PR
    commit from its oid once the object is local, reusing the same parser
    as the main history walk rather than inventing a second one.

    Parameters
    ----------
    ref : str
        Any commit-ish ``git`` accepts (typically a full oid).
    """

    def __init__(self, ref: str) -> None:
        self.ref = ref

    def argv(self) -> list[str]:
        return [
            "git",
            "log",
            "-1",
            f"--pretty=format:{Commit.LOG_FORMAT}",
            "--shortstat",
            self.ref,
        ]

    def parse(self, result: CompletedProcess[str]) -> Commit:
        for block in result.stdout.split("\x1e"):
            if block.strip():
                return Commit.from_git_log(block)
        raise ValueError(f"no commit record in git log output for {self.ref!r}")


class GitLogShortstatCmd(ShellCommand[Iterator[Commit]]):
    """``git log --shortstat --pretty=format:Commit.LOG_FORMAT <ref>... --``.

    Yields one :class:`Commit` per record in the captured stdout, newest
    first. Records are separated by :data:`Commit.LOG_FORMAT`'s leading
    ``\\x1e`` so ``str.split`` recovers them in one pass.

    Parameters
    ----------
    *refs : str
        One or more commit-ish ``git`` accepts; the walk is their union.
        A trailing ``--`` keeps a ref named like a path from being
        ambiguous.
    """

    def __init__(self, *refs: str) -> None:
        self.refs = refs

    def argv(self) -> list[str]:
        return [
            "git",
            "log",
            f"--pretty=format:{Commit.LOG_FORMAT}",
            "--shortstat",
            *self.refs,
            "--",
        ]

    def parse(self, result: CompletedProcess[str]) -> Iterator[Commit]:
        for block in result.stdout.split("\x1e"):
            if block.strip():
                yield Commit.from_git_log(block)


class GitFirstParentNumstatCmd(ShellCommand[dict[str, tuple[int, ...]]]):
    """``git log --no-walk=unsorted --diff-merges=first-parent --numstat <sha>...``.

    The changed lines of every file each named commit touches against its
    **first parent**, merges included, in diff order. The history walk
    (:class:`GitLogShortstatCmd`) prints no stat line for a merge, so a
    merge's stored stats are zero although :meth:`Repository.diff` (and
    therefore an LLM description) sees its whole first-parent diff; this
    command gives the size of that diff, file by file.

    ``--no-ext-diff`` and ``--no-textconv`` keep a repository's own
    config from running a program: the repo is untrusted input.

    Parameters
    ----------
    shas : Sequence[str]
        Full commit SHAs. An empty sequence must not be passed: ``git
        log --no-walk`` with no revision would show ``HEAD``.
    names_only : bool, optional
        List the files with ``--name-only`` instead: much faster on a
        huge merge (no per-file line diff), every file counting ``0``
        lines - for callers that need only the file count.
    """

    def __init__(self, shas: Sequence[str], *, names_only: bool = False) -> None:
        self.shas = tuple(shas)
        self.names_only = names_only

    def argv(self) -> list[str]:
        return [
            "git",
            "log",
            "--no-walk=unsorted",
            "--diff-merges=first-parent",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only" if self.names_only else "--numstat",
            "--pretty=format:%x00%H",
            "--end-of-options",
            *self.shas,
        ]

    def parse(self, result: CompletedProcess[str]) -> dict[str, tuple[int, ...]]:
        count = (lambda line: 0) if self.names_only else _numstat_lines
        files: dict[str, tuple[int, ...]] = {}
        for block in result.stdout.split("\x00"):
            sha, _, tail = block.strip().partition("\n")
            if sha:
                files[sha] = tuple(count(line) for line in tail.splitlines() if line)
        return files


def _numstat_lines(line: str) -> int:
    """Changed lines of one ``--numstat`` row (``-`` for a binary file counts 0)."""
    added, deleted, _ = line.split("\t", 2)
    return sum(int(n) for n in (added, deleted) if n.isdigit())
