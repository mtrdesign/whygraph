"""UI2: ask for confirmation before a project is deleted, with ``ConfirmAction``."""

import unittest
from pathlib import Path

PAGE = Path("web/src/pages/ProjectsPage.tsx")


class ConfirmDeleteTest(unittest.TestCase):
    def setUp(self):
        self.source = PAGE.read_text(encoding="utf-8")

    def test_it_uses_confirm_action(self):
        self.assertRegex(self.source, r"<ConfirmAction\b")
        self.assertRegex(
            self.source, r"import \{[^}]*\bConfirmAction\b[^}]*\} from \"\."
        )

    def test_it_still_deletes(self):
        self.assertRegex(self.source, r"DELETE")

    def test_the_delete_is_not_a_bare_button(self):
        # The "Delete" label must not sit on a plain Button any more.
        self.assertNotRegex(self.source, r"<Button[^>]*>\s*Delete\s*</Button>")

    def test_it_uses_no_browser_dialog(self):
        self.assertNotRegex(self.source, r"\bconfirm\(")


if __name__ == "__main__":
    unittest.main()
