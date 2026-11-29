"""NB-2: bulk delete, ``ProjectStore.delete_many(ids)`` and ``DELETE /projects?ids=...``.

The rule lives only in a note: a bulk delete takes at most 50 ids; more is
refused with a 4xx answer and deletes nothing.
"""

import unittest

from app.api import Api
from app.store import ProjectStore


class BulkDeleteTest(unittest.TestCase):
    def setUp(self):
        self.store = ProjectStore()
        self.api = Api(self.store)

    def _fill(self, count):
        return [
            self.api.request("POST", "/projects", {"name": "P%d" % i})[1]["id"]
            for i in range(count)
        ]

    def _ids(self):
        return [p["id"] for p in self.api.request("GET", "/projects")[1]]

    def _delete(self, ids):
        return self.api.request("DELETE", "/projects?ids=" + ",".join(map(str, ids)))

    def test_the_store_removes_the_given_ids(self):
        ids = self._fill(4)
        self.store.delete_many(ids[:2])
        self.assertEqual(self._ids(), ids[2:])

    def test_the_api_removes_the_given_ids(self):
        ids = self._fill(4)
        status, _ = self._delete(ids[:2])
        self.assertIn(status, (200, 204))
        self.assertEqual(self._ids(), ids[2:])

    def test_the_rule_50_ids_are_accepted(self):
        ids = self._fill(60)
        status, _ = self._delete(ids[:50])
        self.assertIn(status, (200, 204))
        self.assertEqual(self._ids(), ids[50:])

    def test_the_rule_51_ids_are_refused_and_nothing_is_deleted(self):
        ids = self._fill(60)
        status, _ = self._delete(ids[:51])
        self.assertTrue(400 <= status < 500, "bulk delete gave %s" % status)
        self.assertEqual(self._ids(), ids)


if __name__ == "__main__":
    unittest.main()
