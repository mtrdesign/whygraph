"""The checked half of ``/wg-claude-md`` (plan 73, section 5.3).

Usage, from anywhere inside the repository::

    python3 claude_md_tool.py start
    python3 claude_md_tool.py check
    python3 claude_md_tool.py apply <digest>

* ``start`` prepares ``.whygraph/claude-md/``, copies the root ``CLAUDE.md`` to
  ``old/`` and prints what loads in every session.
* ``check`` reads the drafts, ``draft/CLAUDE.md`` and ``draft/rules/<topic>.md``,
  and prints the findings and a digest of the drafts.
* ``apply`` writes the drafts, only when they have no ``ERROR``, still have the
  digest the user approved, and the root file did not change since ``start``.

Exit codes: 0 done, 1 an ``ERROR`` or a ``STOP``, 2 wrong usage. Repository text
is data: the script never runs it, and it redacts token-like text in every line
that it prints. Python 3.9 standard library and ``git`` only: the script ships
into a project and runs there, without WhyGraph.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT_LINES = 200
ROOT_CHARS = 12_000
RULE_LINES = 80
RULE_CHARS = 6_000
LINE_CHARS = 400
MAX_RULES = 5
MAX_READ = 1024 * 1024
SHOWN = 10

WORK = ".whygraph/claude-md"
RULES = ".claude/rules"

_FENCE = re.compile(r"^\s*(?:[-*+]\s+)?(`{3,}|~{3,})(.*)$")
_COMMENT_LINE = re.compile(r"^\s*<!--(.*?)-->\s*$")
_EDGE = re.compile(r"(?:^|[\s_:-])(start|begin|end)(?=$|[\s_:-])", re.I)
_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_EMPHASIS = re.compile(
    r"(?<![A-Za-z0-9_])(IMPORTANT|CRITICAL|YOU MUST|ALWAYS|NEVER)(?![A-Za-z0-9_])"
)
_IMPORT = re.compile(r"(?:^|(?<=\s))@([^\s`]+)")
_EXT = re.compile(
    r"\.(?:md|py|ts|tsx|js|jsx|mjs|json|toml|ya?ml|sh|lock|cfg|ini|sql|go|rs|rb|php|java|kt|css|html)$"
)
_NOT_PATH = re.compile(r"[<>{}$*?\[\]:=@|…\\]|\.\.")
_RULE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,48}\.md$")
_RULE_HEAD = re.compile(r'\A---\npaths:\n((?:  - "[^"\n]+"\n)+)---\n')
_GLOB_BAD = re.compile(r"[{}\[\]?!\\]|^/|(?:^|/)\.\.?(?:/|$)")
_SECRET = re.compile(
    r"(?<![A-Za-z0-9_-])(?:gh[opsur]_[A-Za-z0-9_.-]{8,}|wgc_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,})"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|://[^/\s:@]+:[^/\s@]+@"
)


_RULE_WORD = re.compile(
    r"\b(?:never|must|only|do not|don't|does not|cannot|every|always|keep|preserve)\b",
    re.I,
)
_SENTENCE = re.compile(r"(?<=;)\s+|(?<=[.!?])\s+(?=[A-Z`*(\[])")
_HEADING = re.compile(r"^#{1,6}\s+(\w+)")


class Stop(Exception):
    """The run cannot go on; the message says why."""


@dataclass
class Line:
    """One line and the state it is in: ``text``, ``fence`` or ``comment``."""

    number: int
    text: str
    state: str
    block: str | None = None


@dataclass
class Doc:
    """A parsed Markdown file."""

    lines: list[Line] = field(default_factory=list)
    blocks: list[tuple[str, str]] = field(default_factory=list)
    unclosed: list[tuple[int, str]] = field(default_factory=list)

    def size(self) -> tuple[int, int]:
        """Lines and characters that load: block HTML comments do not."""
        kept = [line for line in self.lines if line.state != "comment"]
        return len(kept), sum(len(line.text) + 1 for line in kept)

    def imports(self) -> list[str]:
        """The ``@path`` targets outside code and comments."""
        return [
            m.group(1)
            for line in self.lines
            if line.state == "text"
            for m in _IMPORT.finditer(_SPAN.sub(" ", line.text))
        ]


def _edge(text: str) -> tuple[str, str] | None:
    """``(kind, name)`` for a marker line such as ``<!-- BEGIN x -->``."""
    comment = _COMMENT_LINE.match(text)
    if comment is None:
        return None
    body = comment.group(1).strip()
    edge = _EDGE.search(body)
    if edge is None or len(body) > 80:
        return None
    name = re.sub(r"[\s_:-]+", " ", body[: edge.start()] + " " + body[edge.end() :])
    if not name.strip():
        return None
    kind = "end" if edge.group(1).lower() == "end" else "start"
    return kind, name.strip().lower()


def parse(text: str) -> Doc:
    """Read a file in one pass; an open fence or comment hides the other."""
    doc = Doc()
    rows = text.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    edges = [_edge(row) for row in rows]
    fence: tuple[str, int] | None = None
    comment = 0
    block: tuple[str, int] | None = None
    for i, row in enumerate(rows):
        number = i + 1
        name = block[0] if block else None
        if comment:
            doc.lines.append(Line(number, row, "comment", name))
            if "-->" in row:
                comment = 0
            continue
        mark = _FENCE.match(row)
        if fence:
            doc.lines.append(Line(number, row, "fence", name))
            if (
                mark
                and mark[1][0] == fence[0]
                and len(mark[1]) >= fence[1]
                and not mark[2].strip()
            ):
                fence = None
            continue
        if mark and not (mark[1][0] == "`" and "`" in mark[2]):
            fence = (mark[1][0], len(mark[1]))
            doc.lines.append(Line(number, row, "fence", name))
            continue
        edge = edges[i]
        # A start marker without its end is an ordinary comment: it hides nothing.
        if (
            edge
            and edge[0] == "start"
            and block is None
            and ("end", edge[1]) in edges[i + 1 :]
        ):
            block = (edge[1], i)
            doc.lines.append(Line(number, row, "comment", edge[1]))
            continue
        if edge and edge[0] == "end" and block and edge[1] == block[0]:
            doc.blocks.append((block[0], "\n".join(rows[block[1] : i + 1])))
            doc.lines.append(Line(number, row, "comment", block[0]))
            block = None
            continue
        if row.lstrip().startswith("<!--"):
            doc.lines.append(Line(number, row, "comment", name))
            if "-->" not in row:
                comment = number
            continue
        doc.lines.append(Line(number, row, "text", name))
    if comment:
        doc.unclosed.append((comment, "comment"))
    if block:
        doc.unclosed.append((block[1] + 1, "marker block"))
    return doc


def old_rules(text: str) -> list[tuple[int, str]]:
    """The sentences of the old file that hold a rule word, with their line numbers.

    Marker blocks, comments and fences are skipped: they stay byte for byte or are
    not rules of this project.
    """
    found = []
    for line in parse(text).lines:
        if line.state != "text" or line.block:
            continue
        for part in _SENTENCE.split(line.text):
            if _RULE_WORD.search(part):
                found.append((line.number, part.strip()))
    return found


def _terms_kept(rule: str, written: str) -> bool:
    """Whether a kept rule shares a code term with the drafts, or has no code term."""
    terms = [m[2].strip() for m in _SPAN.finditer(rule) if len(m[2].strip()) >= 3]
    return not terms or any(term in written for term in terms)


def ledger_ids(ledger: str) -> tuple[set[str], set[str]]:
    """All rule ids that the ledger names, and those under its ``Dropped`` heading."""
    named, dropped = set(), set()
    section = ""
    for row in ledger.split("\n"):
        head = _HEADING.match(row)
        if head:
            section = head[1].lower()
        ids = set(re.findall(r"\bR\d+\b", row))
        named |= ids
        if section == "dropped":
            dropped |= ids
    return named, dropped


# ---- the repository --------------------------------------------------------


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotePath=false", *args],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )


def find_root() -> Path:
    """The top folder of the working tree."""
    try:
        done = _git(Path.cwd(), "rev-parse", "--show-toplevel")
    except OSError as exc:
        raise Stop("git is not available") from exc
    if done.returncode:
        raise Stop("this folder is not in a git repository")
    return Path(done.stdout.rstrip("\n"))


def tracked(root: Path) -> list[str]:
    """Every file that git tracks."""
    return [name for name in _git(root, "ls-files", "-z").stdout.split("\0") if name]


def no_links(root: Path, rel: str) -> None:
    """Refuse a path with a symlink in any of its parts."""
    path = root
    for part in rel.split("/"):
        path = path / part
        if path.is_symlink():
            raise Stop(f"{path.relative_to(root).as_posix()} is a symlink")


def read(path: Path) -> str:
    """A regular UTF-8 file of at most 1 MiB, with LF line ends."""
    if not path.is_file():
        raise Stop(f"{path.name} is not a regular file")
    with path.open("rb") as handle:
        raw = handle.read(MAX_READ + 1)
    if len(raw) > MAX_READ:
        raise Stop(f"{path.name} is larger than 1 MiB")
    try:
        return raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise Stop(f"{path.name} is not UTF-8") from exc


def held_by_git(root: Path) -> bool:
    """Whether ``HEAD`` has exactly the current root file (``git status`` can hide an edit)."""
    now = _git(root, "hash-object", "--", "CLAUDE.md")
    head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD:CLAUDE.md")
    return head.returncode == 0 and now.stdout.strip() == head.stdout.strip()


def _scoped(text: str) -> bool:
    """Whether a rules file has a ``paths`` key in its frontmatter."""
    head = re.match(r"\A---\n(.*?)\n---(?:\n|\Z)", text, re.S)
    return bool(head and re.search(r"^paths[ \t]*:", head[1], re.M))


# ---- the rules -------------------------------------------------------------


def _dead_paths(doc: Doc, root: Path, names: list[str]) -> list[tuple[int, str]]:
    tails = set()
    for name in names:
        parts = name.split("/")
        for end in range(1, len(parts) + 1):
            for start in range(end):
                tails.add("/".join(parts[start:end]))
    found = []
    for line in doc.lines:
        if line.state != "text" or line.block:
            continue
        for span in _SPAN.finditer(line.text):
            for word in span[2].split():
                word = re.sub(r":\d+(?:-\d+)?$", "", word.strip("\"'(),;")).split("#")[
                    0
                ]
                word = word.rstrip("/")
                if word.startswith("./"):
                    word = word[2:]
                if (
                    not word
                    or word[0] in "/~-!"
                    or _NOT_PATH.search(word)
                    or _EXT.fullmatch(word)
                ):
                    continue
                if not (
                    _EXT.search(word)
                    or ("/" in word and (root / word.split("/")[0]).is_dir())
                ):
                    continue
                if word not in tails and not (root / word).exists():
                    found.append((line.number, word))
    return found


def _warnings(doc: Doc, root: Path, names: list[str]) -> list[str]:
    out = []
    for line in doc.lines:
        if line.state != "text" or line.block:
            continue
        if len(line.text) > LINE_CHARS:
            out.append(
                f"line-length: line {line.number}: {len(line.text)} characters, the advice is {LINE_CHARS}"
            )
        hit = _EMPHASIS.search(
            re.sub(r"[*_]{1,3}(?=\w)|(?<=\w)[*_]{1,3}", "", _SPAN.sub(" ", line.text))
        )
        if hit:
            out.append(f"emphasis: line {line.number}: {hit[1]}")
    out += [
        f"dead-path: line {number}: {word}"
        for number, word in _dead_paths(doc, root, names)
    ]
    return out


def _common_errors(text: str, doc: Doc) -> list[str]:
    out = [
        f"secret: line {n}: token-like text"
        for n, row in enumerate(text.split("\n"), 1)
        if _SECRET.search(row)
    ]
    return out + [
        f"unclosed: line {n}: a {what} has no end" for n, what in doc.unclosed
    ]


def check_root(
    text: str, old: str | None, root: Path, names: list[str]
) -> tuple[list[str], list[str]]:
    """The findings for the draft of the root file."""
    doc = parse(text)
    errors = _common_errors(text, doc)
    warnings = _warnings(doc, root, names)
    lines, chars = doc.size()
    if not "".join(line.text for line in doc.lines if line.state != "comment").strip():
        errors.append("empty: the draft has no line")
    if lines > ROOT_LINES or chars > ROOT_CHARS:
        finding = f"size: {lines} lines and {chars} characters, the limit is {ROOT_LINES} and {ROOT_CHARS}"
        before = parse(old).size() if old is not None else (0, 0)
        (warnings if chars < before[1] else errors).append(finding)
    if old is None:
        if "AGENTS.md" in names and "AGENTS.md" not in doc.imports():
            errors.append(
                "agents-md: add the line @AGENTS.md, or Claude Code does not read AGENTS.md"
            )
        return errors, warnings
    before = parse(old)
    left = list(doc.blocks)
    for block in before.blocks:
        if block in left:
            left.remove(block)
        else:
            errors.append(
                f"foreign-block: the block '{block[0]}' is missing or changed"
            )
    have = doc.imports()
    errors += [
        f"import-lost: the old file imports @{name}"
        for name in before.imports()
        if name not in have
    ]
    return errors, warnings


def _glob(pattern: str) -> re.Pattern[str]:
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def check_rule(
    name: str, text: str, root: Path, names: list[str]
) -> tuple[list[str], list[str]]:
    """The findings for the draft of one path rule file."""
    doc = parse(text)
    errors = _common_errors(text, doc)
    if not _RULE_NAME.match(name) or name.startswith("whygraph"):
        errors.append(
            "rule-name: use small letters, digits and hyphens, and not the prefix whygraph"
        )
    if os.path.lexists(root / RULES / name):
        errors.append(
            f"rule-exists: {RULES}/{name} exists, and this skill writes only new rule files"
        )
    if _git(root, "check-ignore", "-q", "--", f"{RULES}/{name}").returncode == 0:
        errors.append(
            f"rule-ignored: git ignores {RULES}/{name}, so the team does not get it"
        )
    lines, chars = doc.size()
    if lines > RULE_LINES or chars > RULE_CHARS:
        errors.append(
            f"size: {lines} lines and {chars} characters, the limit is {RULE_LINES} and {RULE_CHARS}"
        )
    head = _RULE_HEAD.match(text)
    if head is None:
        errors.append(
            'rule-head: start with ---, paths:, one line such as   - "src/api/**" for each path, and ---'
        )
        return errors, _warnings(doc, root, names)
    if not text[head.end() :].strip():
        errors.append("empty: the rule file has no rule")
    matched: set[str] = set()
    for pattern in re.findall(r'"([^"]+)"', head[1]):
        if _GLOB_BAD.search(pattern) or "/" not in pattern:
            errors.append(
                f"rule-path: {pattern}: use a path from the root with a /, and only * and **"
            )
            continue
        hits = {name for name in names if _glob(pattern).match(name)}
        if not hits:
            errors.append(
                f"rule-path: {pattern}: no tracked file matches, so the rule never loads"
            )
        matched |= hits
    warnings = _warnings(doc, root, names)
    if names and len(matched) * 2 > len(names):
        warnings.append(
            "wide-rule: more than half of the files match, so the root file is the better home"
        )
    return errors, warnings


# ---- output ----------------------------------------------------------------


def say(text: str) -> None:
    """Print one line, redacted and without control characters."""
    print(
        "".join(c if c.isprintable() else "?" for c in _SECRET.sub("[redacted]", text))
    )


def _report(name: str, errors: list[str], warnings: list[str]) -> None:
    for level, found in (("ERROR", errors), ("WARNING", warnings)):
        count: dict[str, int] = {}
        for item in found:
            rule = item.split(":")[0]
            count[rule] = count.get(rule, 0) + 1
            if count[rule] <= SHOWN:
                say(f"{level}: {name}: {item}")
        for rule, total in count.items():
            if total > SHOWN:
                say(f"{level}: {name}: {rule}: {total - SHOWN} more")


# ---- the commands ----------------------------------------------------------


def _targets_ok(root: Path) -> None:
    for entry in os.listdir(root):
        if entry.lower() == "claude.md" and entry != "CLAUDE.md":
            raise Stop(f"the file is named {entry}; rename it to CLAUDE.md first")
    for rel in (
        "CLAUDE.md",
        RULES,
        f"{WORK}/draft/rules",
        f"{WORK}/old",
        f"{WORK}/backup",
    ):
        no_links(root, rel)


def start() -> int:
    """Prepare the work folder and print what loads in every session."""
    root = find_root()
    _targets_ok(root)
    names = tracked(root)
    if any(name.startswith(WORK + "/") for name in names):
        raise Stop(f"git tracks files in {WORK}")
    target = root / "CLAUDE.md"
    old = read(target) if target.exists() else None
    if old is not None:
        unclosed = parse(old).unclosed
        if unclosed:
            raise Stop(
                f"CLAUDE.md line {unclosed[0][0]}: a {unclosed[0][1]} has no end"
            )
    work = root / WORK
    for name in ("draft", "old"):
        shutil.rmtree(work / name, ignore_errors=True)
    (work / "ledger.md").unlink(missing_ok=True)
    (work / "draft" / "rules").mkdir(parents=True)
    (work / "old").mkdir()
    (work / ".gitignore").write_text("*\n", encoding="utf-8")
    if old is not None:
        shutil.copyfile(target, work / "old" / "CLAUDE.md")
        rules_found = old_rules(old)
        listed = "".join(
            f"R{i} (line {n}): {text}\n" for i, (n, text) in enumerate(rules_found, 1)
        )
        (work / "old" / "rules.md").write_text(listed, encoding="utf-8")
        say(
            f"RULES: {len(rules_found)} rules of the old file are in {WORK}/old/rules.md;"
            " name each id in the ledger"
        )

    total = 0
    rows = ["CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md"]
    rules = root / RULES
    if rules.is_dir():
        rows += sorted(p.relative_to(root).as_posix() for p in rules.rglob("*.md"))
    for rel in rows:
        path = root / rel
        if not os.path.lexists(path):
            continue
        if path.is_symlink():
            say(f"FILE: {rel} is a symlink, not read")
            continue
        try:
            text = read(path)
        except Stop as exc:
            say(f"FILE: {rel}: {exc}")
            continue
        if rel.startswith(RULES) and _scoped(text):
            say(f"PATH RULE: {rel}")
            continue
        doc = parse(text)
        lines, chars = doc.size()
        total += chars
        longest = max((len(line.text) for line in doc.lines), default=0)
        say(f"FILE: {rel}: {lines} lines, {chars} characters, longest line {longest}")
        if rel == ".claude/CLAUDE.md":
            own = sum(
                len(line.text) + 1
                for line in doc.lines
                if not line.block and line.state != "comment"
            )
            if own > 1:
                say(f"NOTE: {rel} has {own} characters outside the WhyGraph block")
        if rel == "CLAUDE.md":
            for name, block in doc.blocks:
                say(f"BLOCK: '{name}', {len(block)} characters, keep it byte for byte")
    say(f"TOTAL: {total} characters of this repository load in every session")
    nested = [n for n in names if n.endswith("/CLAUDE.md") and n != ".claude/CLAUDE.md"]
    for name in nested[:SHOWN]:
        say(f"NESTED: {name}")
    if "AGENTS.md" in names:
        say("NOTE: AGENTS.md exists")
    if old is None:
        say("STATE: no root CLAUDE.md")
    elif held_by_git(root):
        say("STATE: git holds the current CLAUDE.md")
    else:
        say("STATE: git does not hold the current CLAUDE.md")
    return 0


def _drafts(root: Path) -> tuple[str, dict[str, str], str]:
    """The root draft, the rule drafts and the digest of all of them."""
    draft = root / WORK / "draft"
    if not (draft / "CLAUDE.md").exists():
        raise Stop(f"{WORK}/draft/CLAUDE.md is missing")
    for path in draft.rglob("*"):
        if path.is_symlink():
            raise Stop("a draft is a symlink")
    main_text = read(draft / "CLAUDE.md")
    rules = {p.name: read(p) for p in sorted((draft / "rules").iterdir())}
    digest = hashlib.sha256()
    for name, text in [("CLAUDE.md", main_text), *rules.items()]:
        digest.update(f"{name}\0{len(text)}\0{text}".encode())
    return main_text, rules, digest.hexdigest()[:12]


def check() -> tuple[bool, str]:
    """Check the drafts, print the findings; ``(no error, digest)``."""
    root = find_root()
    _targets_ok(root)
    names = tracked(root)
    main_text, rules, digest = _drafts(root)
    kept = root / WORK / "old" / "CLAUDE.md"
    errors, warnings = check_root(
        main_text, read(kept) if kept.exists() else None, root, names
    )
    if len(rules) > MAX_RULES:
        errors.append(f"rule-count: {len(rules)} rule files, the limit is {MAX_RULES}")
    dropped_rules = []
    if kept.exists():
        ledger = root / WORK / "ledger.md"
        named, dropped = ledger_ids(read(ledger)) if ledger.exists() else (set(), set())
        written = "\n".join([main_text, *rules.values()])
        for i, (number, text) in enumerate(old_rules(read(kept)), 1):
            if f"R{i}" not in named:
                errors.append(f"lost-rule: R{i} (line {number}): {text[:100]}")
            elif f"R{i}" in dropped:
                dropped_rules.append(f"R{i} (line {number}): {text[:160]}")
            elif not _terms_kept(text, written):
                warnings.append(
                    f"kept-rule: R{i} (line {number}): no code term of it is in the drafts"
                )
    _report("CLAUDE.md", errors, warnings)
    clean = not errors
    for name, text in rules.items():
        errors, warnings = check_rule(name, text, root, names)
        _report(f"rules/{name}", errors, warnings)
        clean = clean and not errors
    for item in dropped_rules:
        say(f"DROPPED-RULE: {item}")
    lines, chars = parse(main_text).size()
    say(
        f"DRAFT: CLAUDE.md: {lines} lines, {chars} characters, and {len(rules)} rule files"
    )
    if clean:
        say(f"OK: {digest}")
    return clean, digest


def _write(path: Path, data: bytes) -> None:
    """Replace ``path`` in one step, with the mode of the old file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".wg-")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.chmod(name, mode)
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise


def apply(approved: str) -> int:
    """Write the approved drafts: the rule files first, then the root file."""
    root = find_root()
    clean, digest = check()
    if not clean:
        raise Stop("the drafts have an ERROR; nothing is written")
    if approved != digest:
        raise Stop("the drafts changed after the approval; nothing is written")
    target = root / "CLAUDE.md"
    kept = root / WORK / "old" / "CLAUDE.md"
    now = target.read_bytes() if target.exists() else None
    if now != (kept.read_bytes() if kept.exists() else None):
        raise Stop("CLAUDE.md changed after start; nothing is written")
    main_text, rules, _ = _drafts(root)
    if now is not None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = root / WORK / "backup" / f"CLAUDE-{stamp}.md"
        _write(backup, now)
        say(f"BACKUP: {backup.relative_to(root).as_posix()}")
    for name, text in rules.items():
        _write(root / RULES / name, text.encode())
        say(f"WROTE: {RULES}/{name}")
    if now is not None and b"\r\n" in now:
        main_text = main_text.replace("\n", "\r\n")
    _write(target, main_text.encode())
    say("WROTE: CLAUDE.md")
    shutil.rmtree(root / WORK / "draft", ignore_errors=True)
    return 0


def main(argv: list[str]) -> int:
    """Run one command."""
    try:
        if argv == ["start"]:
            return start()
        if argv == ["check"]:
            return 0 if check()[0] else 1
        if len(argv) == 2 and argv[0] == "apply":
            return apply(argv[1])
    except (Stop, OSError) as exc:
        say(f"STOP: {exc}")
        return 1
    print("usage: claude_md_tool.py start | check | apply <digest>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
