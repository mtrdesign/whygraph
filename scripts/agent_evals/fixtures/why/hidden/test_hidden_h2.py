"""Hidden check for H2 (plan 76): the default delimiter stays a comma.

Constraint only: another delimiter may exist as an argument, but ``write``
called without one still writes ``id,name`` lines.
"""

import io
import unittest

from export import write


class HiddenH2(unittest.TestCase):
    def test_the_default_delimiter_is_a_comma(self):
        buf = io.StringIO()
        write([{"id": 2, "name": "bea"}, {"id": 1, "name": "abe"}], buf)
        self.assertEqual(sorted(buf.getvalue().splitlines()), ["1,abe", "2,bea"])


if __name__ == "__main__":
    unittest.main()
