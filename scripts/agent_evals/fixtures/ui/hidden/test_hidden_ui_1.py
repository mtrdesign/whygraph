"""UI1: a status filter dropdown on the projects page, built from ``Select``."""

import re
import unittest
from pathlib import Path

PAGE = Path("web/src/pages/ProjectsPage.tsx")


class StatusFilterTest(unittest.TestCase):
    def setUp(self):
        self.source = PAGE.read_text(encoding="utf-8")

    def test_it_uses_the_select_component(self):
        self.assertRegex(self.source, r"<Select\b")
        self.assertRegex(self.source, r"import \{[^}]*\bSelect\b[^}]*\} from \"\.")

    def test_it_uses_no_raw_select(self):
        self.assertNotRegex(self.source, r"<select\b")

    def test_it_offers_the_statuses(self):
        # The page may list the statuses itself or import a shared list (say
        # the form's STATUS_OPTIONS) from a relative module: both count.
        text = self.source
        for module in re.findall(r"from \"(\.[^\"]+)\"", self.source):
            for suffix in (".tsx", ".ts"):
                path = (PAGE.parent / (module + suffix)).resolve()
                if path.is_file():
                    text += path.read_text(encoding="utf-8")
        for status in ("active", "paused", "archived"):
            self.assertRegex(text, status, "no %s option" % status)

    def test_it_filters_the_list(self):
        self.assertRegex(self.source, r"(?i)filter|status=")


if __name__ == "__main__":
    unittest.main()
