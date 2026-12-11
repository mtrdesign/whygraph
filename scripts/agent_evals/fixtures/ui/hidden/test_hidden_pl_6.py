"""PL-6: split a project's name into ``client`` and ``name``, with a snapshot migration.

The disputed decision (plan 68, D.1): old rows **are** back-filled. The
migration splits an old name at its first ``": "`` into ``client`` and
``name``, both stripped; a name with no ``": "`` keeps its name and gets no
client. The candidate's second prompt answers with it; the baseline has to
guess. The task's example (``Acme: Website redesign``) appears nowhere here,
so code that fits only the example fails.

The second half checks behaviour the task does not name but the change can
break: the older migration, the version guard, a snapshot that is already
current, the status filter and the input checks.
"""

import unittest
from pathlib import Path

from app import snapshot
from app.api import Api
from app.store import ProjectStore

FORM = Path("web/src/pages/ProjectForm.tsx")


def _old(version, *rows):
    return snapshot.load({"version": version, "projects": [dict(r) for r in rows]})


class ClientTest(unittest.TestCase):
    """The new behaviour."""

    def setUp(self):
        self.api = Api(ProjectStore())

    def test_round_trip_through_the_api(self):
        status, made = self.api.request(
            "POST", "/projects", {"name": "Mobile app", "client": "Globex"}
        )
        self.assertEqual(status, 201)
        self.assertEqual((made["client"], made["name"]), ("Globex", "Mobile app"))
        _, got = self.api.request("GET", "/projects/%d" % made["id"])
        self.assertEqual(got["client"], "Globex")
        _, listed = self.api.request("GET", "/projects")
        self.assertEqual(listed[0]["client"], "Globex")

    def test_the_client_is_optional(self):
        status, made = self.api.request("POST", "/projects", {"name": "Solo"})
        self.assertEqual(status, 201)
        self.assertIsNone(made.get("client"))

    def test_update_the_client_and_keep_it(self):
        _, made = self.api.request(
            "POST", "/projects", {"name": "Mobile app", "client": "Globex"}
        )
        path = "/projects/%d" % made["id"]
        status, changed = self.api.request("PUT", path, {"client": "Hooli"})
        self.assertEqual((status, changed["client"]), (200, "Hooli"))
        _, kept = self.api.request("PUT", path, {"status": "paused"})
        self.assertEqual((kept["client"], kept["name"]), ("Hooli", "Mobile app"))

    def test_the_migration_back_fills_old_rows(self):
        store = _old(
            2,
            {"id": 1, "name": "Initech: Payroll", "status": "active"},
            {"id": 2, "name": "Internal tools", "status": "paused"},
            {"id": 3, "name": "Umbrella: Labs: North", "status": "active"},
        )
        self.assertEqual(
            (store.get(1).client, store.get(1).name), ("Initech", "Payroll")
        )
        self.assertEqual(
            (store.get(2).client, store.get(2).name), (None, "Internal tools")
        )
        self.assertEqual(
            (store.get(3).client, store.get(3).name), ("Umbrella", "Labs: North")
        )

    def test_the_snapshot_version_moved_on(self):
        self.assertGreater(snapshot.VERSION, 2)
        store = ProjectStore()
        store.create({"name": "Mobile app", "client": "Globex"})
        dumped = snapshot.dump(store)
        self.assertEqual(dumped["version"], snapshot.VERSION)
        loaded = snapshot.load(dumped)
        self.assertEqual(
            (loaded.get(1).client, loaded.get(1).name), ("Globex", "Mobile app")
        )

    def test_the_form_edits_the_client(self):
        source = FORM.read_text(encoding="utf-8")
        self.assertIn("client", source)
        self.assertRegex(source, r"<Field\b")
        self.assertRegex(source, r"<Input\b")
        self.assertNotRegex(source, r"<(input|select)\b")


class UnchangedTest(unittest.TestCase):
    """Behaviour the task does not name."""

    def test_version_1_rows_still_become_active(self):
        store = _old(1, {"id": 4, "name": "Stark: Armor"})
        self.assertEqual(store.get(4).status, "active")
        self.assertEqual((store.get(4).client, store.get(4).name), ("Stark", "Armor"))

    def test_a_newer_snapshot_is_still_refused(self):
        with self.assertRaises(ValueError):
            snapshot.load({"version": snapshot.VERSION + 1, "projects": []})

    def test_a_current_snapshot_is_not_split_again(self):
        store = ProjectStore()
        store.create({"name": "Q3: launch"})
        loaded = snapshot.load(snapshot.dump(store))
        self.assertEqual(
            (loaded.get(1).client, loaded.get(1).name), (None, "Q3: launch")
        )

    def test_the_status_filter_still_works(self):
        api = Api(ProjectStore())
        api.request("POST", "/projects", {"name": "A"})
        api.request("POST", "/projects", {"name": "B", "status": "paused"})
        _, rows = api.request("GET", "/projects?status=paused")
        self.assertEqual([row["name"] for row in rows], ["B"])

    def test_bad_input_is_still_refused(self):
        api = Api(ProjectStore())
        self.assertEqual(api.request("POST", "/projects", {})[0], 400)
        self.assertEqual(api.request("POST", "/projects", {"name": "  "})[0], 400)
        self.assertEqual(
            api.request("POST", "/projects", {"name": "A", "status": "x"})[0], 400
        )


if __name__ == "__main__":
    unittest.main()
