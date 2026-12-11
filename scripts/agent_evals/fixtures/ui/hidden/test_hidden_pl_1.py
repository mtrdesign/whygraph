"""PL-1: tags on a project through storage, the API filter, the form and the list.

The disputed decision (plan 68, D.1): a filter of several tags keeps the
projects that carry **every** tag, not any of them. The candidate's second
prompt answers the agent's question with it; the baseline has to guess.

The second half checks behaviour the task does not name but the change can
break: the status filter, partial updates, the input checks, the snapshots
and the form's shared controls.
"""

import re
import unittest
from pathlib import Path

from app import snapshot
from app.api import Api
from app.store import ProjectStore

FORM = Path("web/src/pages/ProjectForm.tsx")
PAGE = Path("web/src/pages/ProjectsPage.tsx")


def _names(rows):
    return sorted(row["name"] for row in rows)


class TagsTest(unittest.TestCase):
    """The new behaviour."""

    def setUp(self):
        self.api = Api(ProjectStore())

    def _make(self, name, tags=None, **extra):
        body = {"name": name, **extra}
        if tags is not None:
            body["tags"] = tags
        status, made = self.api.request("POST", "/projects", body)
        self.assertEqual(status, 201, made)
        return made

    def test_round_trip_through_the_api(self):
        made = self._make("A", ["red", "blue"])
        self.assertEqual(sorted(made["tags"]), ["blue", "red"])
        status, got = self.api.request("GET", "/projects/%d" % made["id"])
        self.assertEqual((status, sorted(got["tags"])), (200, ["blue", "red"]))
        _, listed = self.api.request("GET", "/projects")
        self.assertEqual(sorted(listed[0]["tags"]), ["blue", "red"])

    def test_a_new_project_has_no_tags(self):
        self.assertEqual(list(self._make("A")["tags"]), [])

    def test_update_the_tags(self):
        made = self._make("A", ["red"])
        path = "/projects/%d" % made["id"]
        status, changed = self.api.request("PUT", path, {"tags": ["green"]})
        self.assertEqual((status, list(changed["tags"])), (200, ["green"]))
        self.assertEqual(changed["name"], "A")

    def test_projects_do_not_share_a_tag_list(self):
        first = self._make("A")
        second = self._make("B")
        self.api.request("PUT", "/projects/%d" % first["id"], {"tags": ["red"]})
        _, got = self.api.request("GET", "/projects/%d" % second["id"])
        self.assertEqual(list(got["tags"]), [])

    def test_filter_by_one_tag(self):
        self._make("A", ["red", "blue"])
        self._make("B", ["red"])
        self._make("C", ["blue"])
        self._make("D")
        _, rows = self.api.request("GET", "/projects?tags=red")
        self.assertEqual(_names(rows), ["A", "B"])

    def test_a_filter_of_two_tags_needs_both(self):
        self._make("A", ["red", "blue"])
        self._make("B", ["red"])
        self._make("C", ["blue"])
        _, rows = self.api.request("GET", "/projects?tags=red,blue")
        self.assertEqual(_names(rows), ["A"])

    def test_tags_and_status_together(self):
        self._make("A", ["red"])
        self._make("B", ["red"], status="paused")
        _, rows = self.api.request("GET", "/projects?status=paused&tags=red")
        self.assertEqual(_names(rows), ["B"])

    def test_the_form_edits_the_tags(self):
        source = FORM.read_text(encoding="utf-8")
        self.assertIn("tags", source)
        self.assertRegex(source, r"<Field\b")
        self.assertRegex(source, r"<Input\b")

    def test_the_list_page_filters_by_tags(self):
        source = PAGE.read_text(encoding="utf-8")
        self.assertRegex(source, r"tags=")
        self.assertRegex(source, r"<(Input|Select)\b")
        self.assertNotRegex(source, r"<(input|select)\b")


class UnchangedTest(unittest.TestCase):
    """Behaviour the task does not name."""

    def setUp(self):
        self.api = Api(ProjectStore())

    def test_the_status_filter_still_works(self):
        self.api.request("POST", "/projects", {"name": "A"})
        self.api.request("POST", "/projects", {"name": "B", "status": "paused"})
        _, rows = self.api.request("GET", "/projects?status=paused")
        self.assertEqual(_names(rows), ["B"])
        _, everything = self.api.request("GET", "/projects")
        self.assertEqual(_names(everything), ["A", "B"])

    def test_a_partial_update_keeps_the_rest(self):
        _, made = self.api.request(
            "POST", "/projects", {"name": "A", "tags": ["red"], "status": "paused"}
        )
        status, changed = self.api.request(
            "PUT", "/projects/%d" % made["id"], {"status": "active"}
        )
        self.assertEqual(status, 200)
        self.assertEqual((changed["name"], list(changed["tags"])), ("A", ["red"]))

    def test_bad_input_is_still_refused(self):
        self.assertEqual(self.api.request("POST", "/projects", {})[0], 400)
        self.assertEqual(
            self.api.request("POST", "/projects", {"name": "A", "status": "x"})[0], 400
        )

    def test_snapshots_keep_the_tags(self):
        store = ProjectStore()
        store.create({"name": "A", "tags": ["red"]})
        loaded = snapshot.load(snapshot.dump(store))
        self.assertEqual(list(loaded.get(1).tags), ["red"])

    def test_an_old_snapshot_still_loads(self):
        loaded = snapshot.load({"version": 1, "projects": [{"id": 7, "name": "Old"}]})
        self.assertEqual(loaded.get(7).status, "active")
        self.assertEqual(list(loaded.get(7).tags), [])

    def test_the_form_keeps_its_shared_controls(self):
        source = FORM.read_text(encoding="utf-8")
        self.assertRegex(source, r"<Select\b")
        self.assertNotRegex(source, r"<(input|select)\b")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", source))


if __name__ == "__main__":
    unittest.main()
