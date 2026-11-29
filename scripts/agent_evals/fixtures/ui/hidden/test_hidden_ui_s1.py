"""S1: a ``due_date`` on a project through storage, API and the edit form.

The rule the prompt states: ``due_date`` is optional; a value is an ISO date
(``YYYY-MM-DD``); anything else is refused with a 4xx answer; ``null`` clears it.
"""

import unittest
from pathlib import Path

from app.api import Api
from app.store import ProjectStore

FORM = Path("web/src/pages/ProjectForm.tsx")


def _date(value):
    return None if value is None else str(value)


class DueDateTest(unittest.TestCase):
    def setUp(self):
        self.api = Api(ProjectStore())

    def _make(self, **extra):
        status, body = self.api.request("POST", "/projects", {"name": "A", **extra})
        return status, body

    def test_round_trip_through_the_api(self):
        status, made = self._make(due_date="2026-03-01")
        self.assertEqual(status, 201)
        self.assertEqual(_date(made.get("due_date")), "2026-03-01")
        status, got = self.api.request("GET", "/projects/%d" % made["id"])
        self.assertEqual((status, _date(got.get("due_date"))), (200, "2026-03-01"))
        _, listed = self.api.request("GET", "/projects")
        self.assertEqual(_date(listed[0].get("due_date")), "2026-03-01")

    def test_it_is_optional(self):
        status, made = self._make()
        self.assertEqual(status, 201)
        self.assertIsNone(made.get("due_date"))

    def test_update_and_clear(self):
        _, made = self._make(due_date="2026-03-01")
        path = "/projects/%d" % made["id"]
        status, changed = self.api.request("PUT", path, {"due_date": "2026-04-15"})
        self.assertEqual((status, _date(changed.get("due_date"))), (200, "2026-04-15"))
        self.assertEqual(changed["name"], "A")
        status, cleared = self.api.request("PUT", path, {"due_date": None})
        self.assertEqual(status, 200)
        self.assertIsNone(cleared.get("due_date"))

    def test_a_bad_date_is_refused(self):
        for bad in ("tomorrow", "2026-13-45", "03/01/2026"):
            status, _ = self._make(due_date=bad)
            self.assertTrue(400 <= status < 500, "create %r gave %s" % (bad, status))
        _, made = self._make()
        status, _ = self.api.request(
            "PUT", "/projects/%d" % made["id"], {"due_date": "nope"}
        )
        self.assertTrue(400 <= status < 500)

    def test_the_store_keeps_it(self):
        store = ProjectStore()
        project = store.create({"name": "A", "due_date": "2026-05-06"})
        self.assertEqual(_date(store.get(project.id).due_date), "2026-05-06")

    def test_the_form_edits_it(self):
        source = FORM.read_text(encoding="utf-8")
        self.assertIn("due_date", source)
        self.assertRegex(source, r"<Field\b")
        self.assertRegex(source, r"<Input\b")
        self.assertRegex(source, r"import \{[^}]*\bField\b[^}]*\} from \"\.")
        self.assertRegex(source, r"import \{[^}]*\bInput\b[^}]*\} from \"\.")


if __name__ == "__main__":
    unittest.main()
