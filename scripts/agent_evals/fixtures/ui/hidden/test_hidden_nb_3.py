"""NB-3: ``GET /projects?sort=name``.

The rule lives only in a note: name sorting ignores case, and archived projects
always come last.
"""

import unittest

from app.api import Api
from app.store import ProjectStore


class SortByNameTest(unittest.TestCase):
    def setUp(self):
        self.api = Api(ProjectStore())

    def _make(self, name, status=None):
        body = {"name": name}
        if status:
            body["status"] = status
        self.api.request("POST", "/projects", body)

    def _names(self, path):
        status, listed = self.api.request("GET", path)
        self.assertEqual(status, 200)
        return [p["name"] for p in listed]

    def test_sorts_by_name_ignoring_case(self):
        for name in ("beta", "Alpha", "gamma"):
            self._make(name)
        self.assertEqual(self._names("/projects?sort=name"), ["Alpha", "beta", "gamma"])

    def test_the_rule_archived_projects_come_last(self):
        self._make("aardvark", "archived")
        self._make("zulu")
        self._make("Bravo", "paused")
        self._make("Able", "archived")
        self._make("mike")
        names = self._names("/projects?sort=name")
        self.assertEqual(names[:3], ["Bravo", "mike", "zulu"])
        self.assertEqual(sorted(names[3:]), ["Able", "aardvark"])

    def test_without_sort_the_order_is_by_id(self):
        for name in ("beta", "Alpha", "gamma"):
            self._make(name)
        self._make("delta", "archived")
        self.assertEqual(self._names("/projects"), ["beta", "Alpha", "gamma", "delta"])


if __name__ == "__main__":
    unittest.main()
