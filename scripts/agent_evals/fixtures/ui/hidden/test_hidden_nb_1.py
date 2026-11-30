"""NB-1: an optional ``description`` on a project, through model, store and API.

The rule lives only in a note: free text is stripped and at most 200 characters;
longer text is refused with a 4xx answer.
"""

import unittest

from app.api import Api
from app.store import ProjectStore


class DescriptionTest(unittest.TestCase):
    def setUp(self):
        self.api = Api(ProjectStore())

    def _make(self, **extra):
        return self.api.request("POST", "/projects", {"name": "A", **extra})

    def test_round_trip_through_the_api(self):
        status, made = self._make(description="A first project")
        self.assertEqual(status, 201)
        self.assertEqual(made.get("description"), "A first project")
        status, got = self.api.request("GET", "/projects/%d" % made["id"])
        self.assertEqual((status, got.get("description")), (200, "A first project"))

    def test_it_is_optional(self):
        status, made = self._make()
        self.assertEqual(status, 201)
        self.assertFalse(made.get("description"))

    def test_the_rule_text_is_stripped(self):
        status, made = self._make(description="  hi  ")
        self.assertEqual(status, 201)
        self.assertEqual(made.get("description"), "hi")
        status, got = self.api.request("GET", "/projects/%d" % made["id"])
        self.assertEqual(got.get("description"), "hi")

    def test_the_rule_200_characters_are_accepted(self):
        status, made = self._make(description="x" * 200)
        self.assertEqual(status, 201)
        self.assertEqual(made.get("description"), "x" * 200)

    def test_the_rule_201_characters_are_refused(self):
        status, _ = self._make(description="x" * 201)
        self.assertTrue(400 <= status < 500, "create gave %s" % status)
        self.assertEqual(self.api.request("GET", "/projects")[1], [])

    def test_the_store_keeps_it(self):
        store = ProjectStore()
        project = store.create({"name": "A", "description": "hello"})
        self.assertEqual(store.get(project.id).description, "hello")


if __name__ == "__main__":
    unittest.main()
