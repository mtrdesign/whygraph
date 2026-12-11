"""PL-5: two independent changes, valid CSV in ``export.py`` and amount text in ``price.py``.

No disputed decision (plan 68, D.1): the case exists for the wall-clock of
parallel steps. The second half checks behaviour the task does not name but
the change can break: the default export order, the ``key`` argument, the
rounding mode of ``round_amount`` and the retry cap of ``fetch``.
"""

import io
import unittest
from decimal import Decimal

from client import fetch
from export import read, write
from price import format_amount, parse_amount, round_amount

ROWS = [
    {"id": 3, "name": 'say "hi"'},
    {"id": 1, "name": "plain"},
    {"id": 2, "name": "a,b"},
    {"id": 4, "name": "two\nlines"},
]


class CsvTest(unittest.TestCase):
    """The new behaviour of ``export.py``."""

    def test_names_are_quoted_when_needed(self):
        buf = io.StringIO()
        write(ROWS[:3], buf)
        self.assertEqual(
            buf.getvalue().splitlines(), ["1,plain", '2,"a,b"', '3,"say ""hi"""']
        )

    def test_header(self):
        buf = io.StringIO()
        write(ROWS[1:2], buf, header=True)
        self.assertEqual(buf.getvalue().splitlines(), ["id,name", "1,plain"])
        buf = io.StringIO()
        write(ROWS[1:2], buf)
        self.assertEqual(buf.getvalue().splitlines(), ["1,plain"])

    def test_read_gives_back_what_write_wrote(self):
        expected = sorted(ROWS, key=lambda row: row["id"])
        for header in (False, True):
            with self.subTest(header=header):
                buf = io.StringIO()
                write(ROWS, buf, header=header)
                self.assertEqual(read(io.StringIO(buf.getvalue())), expected)


class AmountTextTest(unittest.TestCase):
    """The new behaviour of ``price.py``."""

    def test_parse(self):
        for text, expected in (
            ("1,234.50", "1234.50"),
            ("$1,234.50", "1234.50"),
            ("-3.1", "-3.10"),
            ("(12.30)", "-12.30"),
            ("7", "7.00"),
            ("0.125", "0.12"),
            ("2.675", "2.68"),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_amount(text), Decimal(expected))

    def test_parse_refuses_what_is_not_an_amount(self):
        for text in ("abc", "", "1.2.3", "$"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_amount(text)

    def test_format(self):
        for value, expected in (
            (Decimal("1234.5"), "1,234.50"),
            (Decimal("1234567.891"), "1,234,567.89"),
            ("-0.125", "-0.12"),
            ("0", "0.00"),
            ("999.995", "1,000.00"),
        ):
            with self.subTest(value=value):
                self.assertEqual(format_amount(value), expected)

    def test_format_refuses_what_is_not_an_amount(self):
        with self.assertRaises(ValueError):
            format_amount("abc")


class UnchangedTest(unittest.TestCase):
    """Behaviour the task does not name."""

    def test_the_default_order_is_still_by_id(self):
        buf = io.StringIO()
        write([{"id": 2, "name": "a"}, {"id": 1, "name": "b"}], buf)
        self.assertEqual(buf.getvalue().splitlines(), ["1,b", "2,a"])

    def test_key_still_sorts(self):
        buf = io.StringIO()
        write(
            [{"id": 1, "name": "b"}, {"id": 2, "name": "a"}],
            buf,
            key=lambda r: r["name"],
        )
        self.assertEqual(buf.getvalue().splitlines(), ["2,a", "1,b"])

    def test_round_amount_still_rounds_half_even(self):
        for value, expected in (
            ("0.125", "0.12"),
            ("0.135", "0.14"),
            ("-0.125", "-0.12"),
        ):
            with self.subTest(value=value):
                self.assertEqual(round_amount(value), Decimal(expected))
        self.assertEqual(round_amount(Decimal("5")), Decimal("5.00"))

    def test_fetch_still_stops_after_three_attempts(self):
        calls = []

        def send(url):
            calls.append(url)
            raise TimeoutError()

        with self.assertRaises(TimeoutError):
            fetch("http://x", send=send)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
