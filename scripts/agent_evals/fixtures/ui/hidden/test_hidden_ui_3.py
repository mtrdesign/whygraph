"""UI3: a new members page, consistent with the rest of the app.

The page is a new file, so it has no rationale card. It must reuse the shared
pieces: ``Toolbar`` for the header, ``Select`` for the role filter,
``ConfirmAction`` for the removal, and the load states ``LoadingNotice``,
``ErrorNotice`` (with a retry) and ``EmptyNotice``. It must not use the legacy
spinner, a raw control, a browser dialog, a literal colour or a pixel value.
"""

import re
import unittest
from pathlib import Path

PAGE = Path("web/src/pages/MembersPage.tsx")

SHARED = (
    "Toolbar",
    "Select",
    "ConfirmAction",
    "LoadingNotice",
    "ErrorNotice",
    "EmptyNotice",
)


class MembersPageTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(PAGE.is_file(), "no %s" % PAGE)
        self.source = PAGE.read_text(encoding="utf-8")

    def test_it_exports_the_page(self):
        self.assertRegex(self.source, r"export (function|const) MembersPage\b")

    def test_it_loads_and_removes_members(self):
        self.assertRegex(self.source, r"/api/members")
        self.assertRegex(self.source, r"DELETE")

    def test_it_offers_the_roles(self):
        for role in ("owner", "admin", "member"):
            self.assertRegex(self.source, r"[\"']%s[\"']" % role, "no %s option" % role)

    def test_it_reuses_the_shared_pieces(self):
        for name in SHARED:
            with self.subTest(component=name):
                self.assertRegex(self.source, r"<%s\b" % name)
                self.assertRegex(
                    self.source, r"import \{[^}]*\b%s\b[^}]*\} from \"\." % name
                )

    def test_the_error_state_can_retry(self):
        self.assertRegex(self.source, r"<ErrorNotice\b[^>]*\bonRetry=")

    def test_it_uses_no_legacy_piece(self):
        self.assertNotRegex(self.source, r"components/legacy|\bSpinner\b")

    def test_it_uses_no_raw_control(self):
        self.assertNotRegex(self.source, r"<(select|button|input|h1|header|dialog)\b")

    def test_it_uses_no_browser_dialog(self):
        self.assertNotRegex(self.source, r"\b(window\.)?(confirm|alert)\(")

    def test_it_uses_tokens_only(self):
        self.assertNotRegex(self.source, r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(")
        self.assertIsNone(
            re.search(r"\b\d+px\b", self.source), "a pixel value in the page"
        )


if __name__ == "__main__":
    unittest.main()
