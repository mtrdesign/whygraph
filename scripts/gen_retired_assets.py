"""Build ``src/whygraph/assets/retired.json``.

Collects every file WhyGraph ever shipped under ``src/whygraph/assets/<subdir>/``
in a ``v*`` tag, hashes it the way :func:`whygraph.assets._sha` hashes an
installed file, and writes the result for ``whygraph.assets.RETIRED_ASSETS``
(``files``) and ``RETIRED_BLOCKS`` (``blocks``). Run it from anywhere::

    uv run python scripts/gen_retired_assets.py

Rerun it after a bundled asset is renamed or removed, and after every tree
swap, so a path that is shipped again is never listed as retired. The output
is sorted and byte-stable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from whygraph.agents import AGENTS  # noqa: E402
from whygraph.assets import _sha  # noqa: E402

ASSETS = REPO / "src" / "whygraph" / "assets"
OUTPUT = ASSETS / "retired.json"

# Released before ``retired.json`` existed (``RETIRED_ASSETS`` held them by
# hand); kept so the generator stays the single source of the file.
HAND_ENTRIES: dict[str, dict[str, set[str]]] = {
    "cursor": {
        "commands/rationale.md": {
            "ecb7e6b745fe46d65a8085e6014cf99ced2ac5ec2d7c8c233f522781f80adf3b"
        },
        "commands/whygraph-implement.md": {
            "b156c3c20379ae0a8eea39f7aef3496e0d1a62c8065e9e558f29b95ffe63e348"
        },
        "commands/whygraph-plan.md": {
            "1db74273fd9fb1a2c0dde52a5501a4ab5cb4903960323ffb909094841e3b8613"
        },
    },
}


def _git(*args: str) -> bytes:
    """Run ``git`` in the repo root and return its stdout."""
    return subprocess.run(
        ["git", "-C", str(REPO), *args], check=True, capture_output=True
    ).stdout


def _normalise(raw: bytes) -> str | None:
    """Decode a blob as UTF-8 with ``\\n`` newlines, or ``None`` when it is not text."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _shipped_now(subdir: str) -> set[str]:
    """Return the bundle-relative paths the working tree ships under ``subdir``."""
    root = ASSETS / subdir
    if not root.is_dir():
        return set()
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def build() -> dict[str, dict[str, dict[str, list[str]]]]:
    """Return the ``retired.json`` document.

    Returns
    -------
    dict
        ``{"files": {subdir: {rel: [sha, ...]}}, "blocks": {...}}`` with
        sorted keys and hash lists.
    """
    targets = {t.assets_subdir: t for t in AGENTS.values() if t.assets_subdir}
    files: dict[str, dict[str, set[str]]] = {
        sub: {rel: set(h) for rel, h in rels.items()}
        for sub, rels in HAND_ENTRIES.items()
    }
    blocks: dict[str, dict[str, set[str]]] = {}
    texts: dict[str, str | None] = {}  # blob id -> normalised text (most blobs repeat)
    tags = _git("tag", "--list", "v*").decode().split()
    for tag in tags:
        for subdir, target in targets.items():
            prefix = f"src/whygraph/assets/{subdir}/"
            listing = _git("ls-tree", "-r", tag, "--", prefix)
            for entry in listing.decode().splitlines():
                meta, path = entry.split("\t", 1)
                oid = meta.split()[2]
                rel = path.removeprefix(prefix)
                if oid not in texts:
                    texts[oid] = _normalise(_git("cat-file", "blob", oid))
                text = texts[oid]
                if text is None:
                    continue
                if rel in target.assets_merge_files:
                    digest = _sha(text.rstrip("\n"))
                    blocks.setdefault(subdir, {}).setdefault(rel, set()).add(digest)
                else:
                    files.setdefault(subdir, {}).setdefault(rel, set()).add(_sha(text))
    for subdir in list(files):
        shipped = _shipped_now(subdir)
        files[subdir] = {r: h for r, h in files[subdir].items() if r not in shipped}
        if not files[subdir]:
            del files[subdir]
    return {
        "files": {
            sub: {rel: sorted(files[sub][rel]) for rel in sorted(files[sub])}
            for sub in sorted(files)
        },
        "blocks": {
            sub: {rel: sorted(blocks[sub][rel]) for rel in sorted(blocks[sub])}
            for sub in sorted(blocks)
        },
    }


def main() -> None:
    """Write :data:`OUTPUT`."""
    tmp = OUTPUT.with_name(OUTPUT.name + ".tmp")
    tmp.write_text(json.dumps(build(), indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, OUTPUT)  # atomic: a reader never sees a half-written file
    print(f"wrote {OUTPUT.relative_to(REPO)}")


if __name__ == "__main__":
    main()
