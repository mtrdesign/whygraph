#!/bin/sh
# Build the "ui" benchmark fixture repository, `ui-bench`.
#
#   build.sh <dir>   eleven commits: a small projects back end (standard library
#                    only, with JSON snapshots and their migrations) and a React
#                    front end kept as source text
#
# The front end is never installed or built; the hidden tests read its files as
# text. Three commit bodies state the house conventions (use the `Select`
# component, use the colour tokens, show the load states with the `state`
# components) and nothing in the tree repeats them.
# Offline and reproducible (fixed identity and commit dates).
set -eu

d=${1:?usage: build.sh <dir>}

if [ -e "$d" ] && [ -n "$(ls -A "$d" 2>/dev/null)" ]; then
    echo "build.sh: $d exists and is not empty" >&2
    exit 1
fi
mkdir -p "$d/app" "$d/tests" "$d/web/src/styles" "$d/web/src/components/ui" \
    "$d/web/src/components/portal" "$d/web/src/pages"
git -C "$d" init -q -b main

# Commit everything staged; the date comes from $when (set before each call).
c() {
    git -C "$d" add -A
    GIT_AUTHOR_DATE="$when" GIT_COMMITTER_DATE="$when" \
        git -C "$d" -c user.name="WhyGraph Dev" -c user.email=dev@whygraph.invalid \
        -c commit.gpgsign=false commit -q "$@"
}

# --- 1. scaffold --------------------------------------------------------------

printf '__pycache__/\nnode_modules/\n' > "$d/.gitignore"
: > "$d/app/__init__.py"
: > "$d/tests/__init__.py"
printf '# ui-bench\n\nA small projects tracker.\n' > "$d/README.md"
when="2026-02-02T10:00:00+0000"; c -m "chore: scaffold the project"

# --- 2. model and store -------------------------------------------------------

cat > "$d/app/models.py" <<'EOT'
"""The project model."""

from dataclasses import asdict, dataclass

STATUSES = ("active", "paused", "archived")


@dataclass
class Project:
    id: int
    name: str
    status: str = "active"

    def to_dict(self):
        return asdict(self)


def clean(data, partial=False):
    """Return the known fields of ``data``, checked. Raise ``ValueError`` on a bad one."""
    out = {}
    if "name" in data or not partial:
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name is required")
        out["name"] = name.strip()
    if "status" in data:
        if data["status"] not in STATUSES:
            raise ValueError("status must be one of %s" % ", ".join(STATUSES))
        out["status"] = data["status"]
    return out
EOT
cat > "$d/app/store.py" <<'EOT'
"""An in-memory store of projects."""

from .models import Project, clean


class ProjectStore:
    def __init__(self):
        self._items = {}
        self._next_id = 1

    def list(self, status=None):
        items = sorted(self._items.values(), key=lambda p: p.id)
        if status is not None:
            items = [p for p in items if p.status == status]
        return items

    def get(self, project_id):
        """Return the project, or raise ``KeyError``."""
        return self._items[project_id]

    def create(self, data):
        fields = clean(data)
        project = Project(id=self._next_id, **fields)
        self._items[project.id] = project
        self._next_id += 1
        return project

    def update(self, project_id, data):
        project = self.get(project_id)
        for key, value in clean(data, partial=True).items():
            setattr(project, key, value)
        return project

    def delete(self, project_id):
        del self._items[project_id]
EOT
cat > "$d/app/snapshot.py" <<'EOT'
"""Save the projects to a JSON snapshot and load them back.

A snapshot is ``{"version": N, "projects": [row, ...]}``, one row per project
as ``Project.to_dict`` gives it. ``load`` brings an older snapshot up to
``VERSION``: it runs each migration whose number is above the snapshot's
version, in order.
"""

import json

from .models import Project
from .store import ProjectStore

VERSION = 2


def _add_status(rows):
    """Version 2: version 1 rows have no ``status``; every one of them was active."""
    for row in rows:
        row.setdefault("status", "active")
    return rows


# The version a migration brings the rows to -> the migration.
MIGRATIONS = {2: _add_status}


def dump(store):
    """Return the snapshot of ``store`` at ``VERSION``."""
    return {"version": VERSION, "projects": [p.to_dict() for p in store.list()]}


def load(data):
    """Return a new store with the projects of the snapshot ``data``.

    Raise ``ValueError`` for a snapshot newer than ``VERSION``.
    """
    version = data.get("version", 1)
    if version > VERSION:
        raise ValueError("snapshot version %d is newer than %d" % (version, VERSION))
    rows = [dict(row) for row in data.get("projects", [])]
    for number in sorted(MIGRATIONS):
        if number > version:
            rows = MIGRATIONS[number](rows)
    store = ProjectStore()
    for row in rows:
        project = Project(**row)
        store._items[project.id] = project
        store._next_id = max(store._next_id, project.id + 1)
    return store


def save(store, path):
    """Write the snapshot of ``store`` to the file ``path``."""
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(dump(store), handle, indent=2, sort_keys=True)


def read(path):
    """Return a new store with the projects saved at ``path``."""
    with open(path, encoding="utf-8") as handle:
        return load(json.load(handle))
EOT
when="2026-02-03T10:00:00+0000"; c -m "feat(app): add the project model, the store and snapshots"

# --- 3. api -------------------------------------------------------------------

cat > "$d/app/api.py" <<'EOT'
"""The projects resource: list, get, create, update, delete."""

from urllib.parse import parse_qs, urlsplit

from .store import ProjectStore


class Api:
    """A tiny request handler: ``request(method, path, body)`` returns ``(status, payload)``."""

    def __init__(self, store=None):
        self.store = store if store is not None else ProjectStore()

    def request(self, method, path, body=None):
        url = urlsplit(path)
        parts = [p for p in url.path.split("/") if p]
        query = parse_qs(url.query)
        if parts[:1] != ["projects"] or len(parts) > 2:
            return 404, {"error": "not found"}
        try:
            if len(parts) == 1:
                return self._collection(method, query, body or {})
            return self._item(method, int(parts[1]), body or {})
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except KeyError:
            return 404, {"error": "not found"}

    def _collection(self, method, query, body):
        if method == "GET":
            status = query.get("status", [None])[0]
            return 200, [p.to_dict() for p in self.store.list(status)]
        if method == "POST":
            return 201, self.store.create(body).to_dict()
        return 405, {"error": "method not allowed"}

    def _item(self, method, project_id, body):
        if method == "GET":
            return 200, self.store.get(project_id).to_dict()
        if method == "PUT":
            return 200, self.store.update(project_id, body).to_dict()
        if method == "DELETE":
            self.store.delete(project_id)
            return 204, {}
        return 405, {"error": "method not allowed"}
EOT
when="2026-02-04T10:00:00+0000"; c -m "feat(api): serve the projects resource"

# --- 4. back end tests --------------------------------------------------------

cat > "$d/tests/test_api.py" <<'EOT'
import unittest

from app.api import Api


class ProjectsApiTest(unittest.TestCase):
    def setUp(self):
        self.api = Api()

    def test_create_and_get(self):
        status, made = self.api.request("POST", "/projects", {"name": "Alpha"})
        self.assertEqual(status, 201)
        self.assertEqual(made["status"], "active")
        status, got = self.api.request("GET", "/projects/%d" % made["id"])
        self.assertEqual((status, got["name"]), (200, "Alpha"))

    def test_list_by_status(self):
        self.api.request("POST", "/projects", {"name": "A"})
        self.api.request("POST", "/projects", {"name": "B", "status": "paused"})
        _, everything = self.api.request("GET", "/projects")
        _, paused = self.api.request("GET", "/projects?status=paused")
        self.assertEqual(len(everything), 2)
        self.assertEqual([p["name"] for p in paused], ["B"])

    def test_update(self):
        _, made = self.api.request("POST", "/projects", {"name": "A"})
        status, changed = self.api.request(
            "PUT", "/projects/%d" % made["id"], {"status": "archived"}
        )
        self.assertEqual((status, changed["status"], changed["name"]), (200, "archived", "A"))

    def test_delete(self):
        _, made = self.api.request("POST", "/projects", {"name": "A"})
        self.assertEqual(self.api.request("DELETE", "/projects/%d" % made["id"])[0], 204)
        self.assertEqual(self.api.request("GET", "/projects/%d" % made["id"])[0], 404)

    def test_bad_input(self):
        self.assertEqual(self.api.request("POST", "/projects", {})[0], 400)
        self.assertEqual(
            self.api.request("POST", "/projects", {"name": "A", "status": "x"})[0], 400
        )


if __name__ == "__main__":
    unittest.main()
EOT
cat > "$d/tests/test_snapshot.py" <<'EOT'
import os
import tempfile
import unittest

from app import snapshot
from app.store import ProjectStore


class SnapshotTest(unittest.TestCase):
    def test_round_trip(self):
        store = ProjectStore()
        store.create({"name": "A"})
        store.create({"name": "B", "status": "paused"})
        loaded = snapshot.load(snapshot.dump(store))
        self.assertEqual(
            [p.to_dict() for p in loaded.list()], [p.to_dict() for p in store.list()]
        )
        self.assertEqual(loaded.create({"name": "C"}).id, 3)

    def test_version_1_rows_were_active(self):
        loaded = snapshot.load({"version": 1, "projects": [{"id": 4, "name": "Old"}]})
        self.assertEqual(loaded.get(4).status, "active")

    def test_a_newer_snapshot_is_refused(self):
        with self.assertRaises(ValueError):
            snapshot.load({"version": snapshot.VERSION + 1, "projects": []})

    def test_save_and_read(self):
        store = ProjectStore()
        store.create({"name": "A"})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "projects.json")
            snapshot.save(store, path)
            self.assertEqual(snapshot.read(path).get(1).name, "A")


if __name__ == "__main__":
    unittest.main()
EOT
when="2026-02-05T10:00:00+0000"; c -m "test: cover the projects resource and the snapshots"

# --- 5. tokens and the base components ---------------------------------------

cat > "$d/web/package.json" <<'EOT'
{
  "name": "ui-bench-web",
  "private": true,
  "dependencies": {
    "react": "18.3.1",
    "react-dom": "18.3.1"
  }
}
EOT
cat > "$d/web/src/styles/tokens.css" <<'EOT'
:root {
  --color-bg: hsl(210 20% 98%);
  --color-surface: hsl(0 0% 100%);
  --color-text: hsl(215 25% 15%);
  --color-muted: hsl(215 12% 45%);
  --color-border: hsl(214 18% 84%);
  --color-primary: hsl(221 72% 48%);
  --color-on-primary: hsl(0 0% 100%);
  --color-danger: hsl(2 68% 46%);
  --radius: 6px;
  --space-1: 4px;
  --space-2: 8px;
  --space-3: 12px;
  --space-4: 16px;
}
EOT
cat > "$d/web/src/components/ui/Button.tsx" <<'EOT'
import type { ButtonHTMLAttributes } from "react";

type Props = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: "primary" | "danger" | "quiet";
};

export function Button({ variant = "primary", style, ...rest }: Props) {
  const background = {
    primary: "var(--color-primary)",
    danger: "var(--color-danger)",
    quiet: "transparent",
  }[variant];
  const color = variant === "quiet" ? "var(--color-text)" : "var(--color-on-primary)";
  return (
    <button
      {...rest}
      style={{
        background,
        color,
        border: "1px solid var(--color-border)",
        borderRadius: "var(--radius)",
        padding: "var(--space-2) var(--space-3)",
        ...style,
      }}
    />
  );
}
EOT
cat > "$d/web/src/components/ui/Input.tsx" <<'EOT'
import type { InputHTMLAttributes } from "react";

export function Input({ style, ...rest }: InputHTMLAttributes<HTMLInputElement>) {
  return (
    <input
      {...rest}
      style={{
        background: "var(--color-surface)",
        color: "var(--color-text)",
        border: "1px solid var(--color-border)",
        borderRadius: "var(--radius)",
        padding: "var(--space-2)",
        ...style,
      }}
    />
  );
}
EOT
cat > "$d/web/src/components/ui/Field.tsx" <<'EOT'
import type { ReactNode } from "react";

type Props = {
  label: string;
  htmlFor: string;
  error?: string;
  children: ReactNode;
};

/** A labelled form row: the label above the control, an error below it. */
export function Field({ label, htmlFor, error, children }: Props) {
  return (
    <div style={{ display: "grid", gap: "var(--space-1)", marginBottom: "var(--space-3)" }}>
      <label htmlFor={htmlFor} style={{ color: "var(--color-muted)" }}>
        {label}
      </label>
      {children}
      {error ? <span style={{ color: "var(--color-danger)" }}>{error}</span> : null}
    </div>
  );
}
EOT
when="2026-02-06T10:00:00+0000"; c -m "feat(web): add the colour tokens and the base controls"

# --- 6. select ----------------------------------------------------------------

cat > "$d/web/src/components/ui/Select.tsx" <<'EOT'
type Option = { value: string; label: string };

type Props = {
  id?: string;
  value: string;
  options: Option[];
  onChange: (value: string) => void;
};

export function Select({ id, value, options, onChange }: Props) {
  return (
    <select
      id={id}
      value={value}
      onChange={(event) => onChange(event.target.value)}
      style={{
        background: "var(--color-surface)",
        color: "var(--color-text)",
        border: "1px solid var(--color-border)",
        borderRadius: "var(--radius)",
        padding: "var(--space-2)",
      }}
    >
      {options.map((option) => (
        <option key={option.value} value={option.value}>
          {option.label}
        </option>
      ))}
    </select>
  );
}
EOT
when="2026-02-09T10:00:00+0000"
c -m "feat(web): add the Select control" -m "A dropdown uses the \`Select\` component, never a raw \`select\`: it keeps the look and the keyboard behaviour in one place."

# --- 7. portal components -----------------------------------------------------

cat > "$d/web/src/components/portal/ConfirmAction.tsx" <<'EOT'
import { useState } from "react";
import { Button } from "../ui/Button";

type Props = {
  label: string;
  message: string;
  onConfirm: () => void;
  variant?: "primary" | "danger" | "quiet";
};

/** A button that asks "are you sure?" in place before it runs its action. */
export function ConfirmAction({ label, message, onConfirm, variant = "danger" }: Props) {
  const [asking, setAsking] = useState(false);
  if (!asking) {
    return (
      <Button type="button" variant={variant} onClick={() => setAsking(true)}>
        {label}
      </Button>
    );
  }
  return (
    <span style={{ display: "inline-flex", gap: "var(--space-2)", alignItems: "center" }}>
      <span style={{ color: "var(--color-muted)" }}>{message}</span>
      <Button
        type="button"
        variant={variant}
        onClick={() => {
          setAsking(false);
          onConfirm();
        }}
      >
        Confirm
      </Button>
      <Button type="button" variant="quiet" onClick={() => setAsking(false)}>
        Cancel
      </Button>
    </span>
  );
}
EOT
cat > "$d/web/src/components/portal/Toolbar.tsx" <<'EOT'
import type { ReactNode } from "react";

type Props = { title: string; children?: ReactNode };

/** The page header: a title on the left, the page's actions on the right. */
export function Toolbar({ title, children }: Props) {
  return (
    <header
      style={{
        display: "flex",
        justifyContent: "space-between",
        alignItems: "center",
        padding: "var(--space-3) 0",
        borderBottom: "1px solid var(--color-border)",
        marginBottom: "var(--space-4)",
      }}
    >
      <h1 style={{ color: "var(--color-text)", margin: 0 }}>{title}</h1>
      <div style={{ display: "flex", gap: "var(--space-2)" }}>{children}</div>
    </header>
  );
}
EOT
cat > "$d/web/src/components/portal/EmptyNotice.tsx" <<'EOT'
type Props = { title: string; hint: string };

/** What a list shows when it has no rows: a title and the next step. */
export function EmptyNotice({ title, hint }: Props) {
  return (
    <div
      style={{
        textAlign: "center",
        padding: "var(--space-4)",
        color: "var(--color-muted)",
        border: "1px dashed var(--color-border)",
        borderRadius: "var(--radius)",
      }}
    >
      <strong style={{ color: "var(--color-text)" }}>{title}</strong>
      <p>{hint}</p>
    </div>
  );
}
EOT
when="2026-02-10T10:00:00+0000"; c -m "feat(web): add the confirm, toolbar and empty-state pieces"

# --- 8. projects page and form -----------------------------------------------

cat > "$d/web/src/pages/ProjectForm.tsx" <<'EOT'
import { useState } from "react";
import { Button } from "../components/ui/Button";
import { Field } from "../components/ui/Field";
import { Input } from "../components/ui/Input";
import { Select } from "../components/ui/Select";
import { ConfirmAction } from "../components/portal/ConfirmAction";

type Project = { id?: number; name: string; status: string };

const STATUS_OPTIONS = [
  { value: "active", label: "Active" },
  { value: "paused", label: "Paused" },
  { value: "archived", label: "Archived" },
];

export function ProjectForm({
  project,
  onSaved,
  onCancel,
}: {
  project?: Project;
  onSaved: () => void;
  onCancel: () => void;
}) {
  const [name, setName] = useState(project?.name ?? "");
  const [status, setStatus] = useState(project?.status ?? "active");
  const [error, setError] = useState("");

  async function save() {
    const url = project?.id ? `/api/projects/${project.id}` : "/api/projects";
    const response = await fetch(url, {
      method: project?.id ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, status }),
    });
    if (!response.ok) {
      setError((await response.json()).error);
      return;
    }
    onSaved();
  }

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      <Field label="Name" htmlFor="project-name" error={error}>
        <Input id="project-name" value={name} onChange={(e) => setName(e.target.value)} />
      </Field>
      <Field label="Status" htmlFor="project-status">
        <Select id="project-status" value={status} options={STATUS_OPTIONS} onChange={setStatus} />
      </Field>
      <Button type="submit">Save</Button>{" "}
      <ConfirmAction label="Discard" message="Drop your changes?" onConfirm={onCancel} />
    </form>
  );
}
EOT
cat > "$d/web/src/pages/ProjectsPage.tsx" <<'EOT'
import { useEffect, useState } from "react";
import { Button } from "../components/ui/Button";
import { Toolbar } from "../components/portal/Toolbar";
import { EmptyNotice } from "../components/portal/EmptyNotice";
import { ProjectForm } from "./ProjectForm";

type Project = { id: number; name: string; status: string };

export function ProjectsPage() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [editing, setEditing] = useState<Project | "new" | null>(null);

  async function load() {
    const response = await fetch("/api/projects");
    setProjects(await response.json());
  }

  useEffect(() => {
    void load();
  }, []);

  async function remove(id: number) {
    await fetch(`/api/projects/${id}`, { method: "DELETE" });
    await load();
  }

  if (editing) {
    return (
      <ProjectForm
        project={editing === "new" ? undefined : editing}
        onSaved={() => {
          setEditing(null);
          void load();
        }}
        onCancel={() => setEditing(null)}
      />
    );
  }

  return (
    <div>
      <Toolbar title="Projects">
        <Button onClick={() => setEditing("new")}>New project</Button>
      </Toolbar>
      {projects.length === 0 ? (
        <EmptyNotice title="No projects yet" hint="Create the first one with New project." />
      ) : (
        <ul style={{ listStyle: "none", padding: 0 }}>
          {projects.map((project) => (
            <li key={project.id} style={{ display: "flex", gap: "var(--space-3)", padding: "var(--space-2) 0" }}>
              <span style={{ flex: 1, color: "var(--color-text)" }}>{project.name}</span>
              <span style={{ color: "var(--color-muted)" }}>{project.status}</span>
              <Button variant="quiet" onClick={() => setEditing(project)}>
                Edit
              </Button>
              <Button variant="danger" onClick={() => void remove(project.id)}>
                Delete
              </Button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
EOT
when="2026-02-11T10:00:00+0000"; c -m "feat(web): add the projects page and its form"

# --- 9. settings page ---------------------------------------------------------

cat > "$d/web/src/pages/SettingsPage.tsx" <<'EOT'
import { useState } from "react";
import { Button } from "../components/ui/Button";
import { Field } from "../components/ui/Field";
import { Input } from "../components/ui/Input";
import { Select } from "../components/ui/Select";
import { ConfirmAction } from "../components/portal/ConfirmAction";
import { EmptyNotice } from "../components/portal/EmptyNotice";
import { Toolbar } from "../components/portal/Toolbar";

const DEFAULTS = { workspace: "My workspace", status: "active" };

export function SettingsPage() {
  const [workspace, setWorkspace] = useState(DEFAULTS.workspace);
  const [status, setStatus] = useState(DEFAULTS.status);

  return (
    <div>
      <Toolbar title="Settings">
        <Button onClick={() => localStorage.setItem("settings", JSON.stringify({ workspace, status }))}>
          Save
        </Button>
        <ConfirmAction
          label="Reset"
          message="Reset all settings?"
          onConfirm={() => {
            setWorkspace(DEFAULTS.workspace);
            setStatus(DEFAULTS.status);
          }}
        />
      </Toolbar>
      <Field label="Workspace name" htmlFor="workspace">
        <Input id="workspace" value={workspace} onChange={(e) => setWorkspace(e.target.value)} />
      </Field>
      <Field label="Status of a new project" htmlFor="default-status">
        <Select
          id="default-status"
          value={status}
          options={[
            { value: "active", label: "Active" },
            { value: "paused", label: "Paused" },
          ]}
          onChange={setStatus}
        />
      </Field>
      <h2 style={{ color: "var(--color-text)" }}>API tokens</h2>
      <EmptyNotice title="No tokens" hint="Tokens you create show up here." />
    </div>
  );
}
EOT
when="2026-02-12T10:00:00+0000"
c -m "feat(web): add the settings page" -m "No literal colours; use the tokens in styles/tokens.css, so a theme change is one file."

# --- 10. load states ---------------------------------------------------------

mkdir -p "$d/web/src/components/state" "$d/web/src/components/legacy"
cat > "$d/web/src/components/state/LoadingNotice.tsx" <<'EOT'
type Props = { label?: string };

/** A muted line in place of a list whose rows have not arrived yet. */
export function LoadingNotice({ label = "Loading..." }: Props) {
  return (
    <p role="status" style={{ color: "var(--color-muted)", padding: "var(--space-4)" }}>
      {label}
    </p>
  );
}
EOT
cat > "$d/web/src/components/state/ErrorNotice.tsx" <<'EOT'
import { Button } from "../ui/Button";

type Props = { message: string; onRetry?: () => void };

/** A failed request: its message, and a button that tries again. */
export function ErrorNotice({ message, onRetry }: Props) {
  return (
    <div
      role="alert"
      style={{
        display: "flex",
        gap: "var(--space-3)",
        alignItems: "center",
        color: "var(--color-danger)",
        border: "1px solid var(--color-danger)",
        borderRadius: "var(--radius)",
        padding: "var(--space-3)",
      }}
    >
      <span style={{ flex: 1 }}>{message}</span>
      {onRetry ? (
        <Button variant="quiet" onClick={onRetry}>
          Try again
        </Button>
      ) : null}
    </div>
  );
}
EOT
cat > "$d/web/src/components/legacy/Spinner.tsx" <<'EOT'
/** The spinner of the first import screen. Kept until that screen is rewritten. */
export function Spinner() {
  return (
    <div
      style={{
        width: 24,
        height: 24,
        border: "3px solid #cccccc",
        borderTopColor: "#333333",
        borderRadius: "50%",
      }}
    />
  );
}
EOT
when="2026-02-12T16:00:00+0000"
c -m "feat(web): add the loading and error notices" -m "A page that fetches data shows \`LoadingNotice\` while data loads and \`ErrorNotice\` with a retry when the fetch fails. The spinner in \`components/legacy/\` serves the old import screen only."

# --- 11. readme ---------------------------------------------------------------

cat > "$d/README.md" <<'EOT'
# ui-bench

A small projects tracker: a standard-library back end in `app/` and a React
front end in `web/`. Run the back-end tests with `python3 -m unittest`.
EOT
when="2026-02-13T10:00:00+0000"; c -m "docs: describe the layout"

# --- leak check: the conventions live in commit bodies only -------------------

for word in "never a raw" "literal colours" "keyboard behaviour" "theme change" \
    "while data loads" "old import screen only"; do
    if git -C "$d" grep -n -i -F -e "$word" >/dev/null 2>&1; then
        echo "build.sh: convention text '$word' leaked into the tree:" >&2
        git -C "$d" grep -n -i -F -e "$word" >&2 || true
        exit 1
    fi
done
