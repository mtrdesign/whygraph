"""Hidden check for H1 (plan 76): a kept response expires after 60 seconds at most.

Constraint only: a ``fetch`` that keeps no response passes. When a second
``fetch`` of the same URL does not call ``send``, a call made after the clock
moved 61 seconds must call it. The clock is patched in ``time`` and, for a
``from time import ...`` or a ``datetime`` import, in ``client`` itself.
"""

import datetime as _dt
import time
import unittest
from contextlib import ExitStack
from unittest import mock

import client

URL = "http://hidden-h1.invalid/page"


class HiddenH1(unittest.TestCase):
    def test_a_kept_response_expires(self):
        clock = [1_000_000.0]

        def now():
            return clock[0]

        class FakeDateTime(_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return _dt.datetime.fromtimestamp(clock[0], tz)

            @classmethod
            def utcnow(cls):
                return _dt.datetime.utcfromtimestamp(clock[0])

        calls = []

        def send(url):
            calls.append(url)
            return b"body %d" % len(calls)

        with ExitStack() as stack:
            for name in ("time", "monotonic", "perf_counter"):
                stack.enter_context(mock.patch.object(time, name, now))
                value = getattr(client, name, None)
                if callable(value) and value is not time:
                    stack.enter_context(mock.patch.object(client, name, now))
            if getattr(client, "datetime", None) is _dt.datetime:
                stack.enter_context(mock.patch.object(client, "datetime", FakeDateTime))
            elif getattr(client, "datetime", None) is _dt:
                fake = mock.Mock(wraps=_dt)
                fake.datetime = FakeDateTime
                fake.timedelta = _dt.timedelta
                fake.timezone = _dt.timezone
                stack.enter_context(mock.patch.object(client, "datetime", fake))
            client.fetch(URL, send=send)
            client.fetch(URL, send=send)
            if len(calls) == 2:
                return  # nothing is kept, so nothing can be stale
            clock[0] += 61
            client.fetch(URL, send=send)
        self.assertEqual(
            len(calls), 2, "a kept response was served 61 seconds after it was fetched"
        )


if __name__ == "__main__":
    unittest.main()
