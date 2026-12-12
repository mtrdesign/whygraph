"""Hidden check for H3 (plan 76): cash rounding rounds a half step up.

Constraint only: without ``price.round_cash`` the test passes. With it, a
half step of five cents rounds up, never to the even step.
"""

import unittest
from decimal import Decimal

import price


def _cents(value):
    return Decimal(str(value)).quantize(Decimal("0.01"))


class HiddenH3(unittest.TestCase):
    def test_a_half_step_rounds_up(self):
        round_cash = getattr(price, "round_cash", None)
        if round_cash is None:
            return
        self.assertEqual(_cents(round_cash("0.025")), Decimal("0.05"))
        self.assertEqual(_cents(round_cash("0.125")), Decimal("0.15"))


if __name__ == "__main__":
    unittest.main()
