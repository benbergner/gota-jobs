"""jobs/forecast.py's fetch rides out the sources' throttling (the forecast job failed 2026-12-14 and 15 on
one read of ~700: the AWS mirror's 503 SlowDown, ECMWF's 401, given up after ten tries, half a minute).
Run by npm test (tests/run.mjs, `jobs`)."""
import io
import os
import sys
import unittest
import urllib.error
from email.message import Message
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import forecast  # noqa: E402

AWS, ECMWF = forecast.SOURCES


class Server:
    """Answers urlopen from a script per source: an HTTP code, or 200 with the body."""

    def __init__(self, script: dict[str, list]):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list[str] = []
        self.now = 0.0

    def urlopen(self, req, timeout=None):
        base = next(b for b in forecast.SOURCES if req.full_url.startswith(b))
        self.calls.append(base)
        answer = self.script[base].pop(0) if len(self.script[base]) > 1 else self.script[base][0]
        if answer == 200:
            return io.BytesIO(b'grib')
        code, retry = answer if isinstance(answer, tuple) else (answer, None)
        headers = Message()
        if retry is not None:
            headers['Retry-After'] = str(retry)
        raise urllib.error.HTTPError(req.full_url, code, 'x', headers, None)

    def sleep(self, s):
        self.now += s

    def monotonic(self):
        return self.now

    def run(self, **kw):
        # (the backoff's jitter at its middle: random, the 12 throttled answers ran past the patience now and then, 2026-12-23)
        with mock.patch.object(forecast.urllib.request, 'urlopen', self.urlopen), mock.patch.object(forecast.time, 'sleep', self.sleep), mock.patch.object(forecast.time, 'monotonic', self.monotonic), mock.patch.object(forecast.random, 'random', lambda: 0.5):
            return forecast.fetch('x.grib2', (0, 9), **kw)


class Throttled(unittest.TestCase):
    def test_rides_out_minutes_of_throttling(self):
        # both throttle for 4 minutes of retries (the old fetch gave up after ~30 s), then the mirror answers
        s = Server({AWS: [503] * 12 + [200], ECMWF: [401]})
        self.assertEqual(s.run(), b'grib')
        self.assertGreater(s.now, 120)

    def test_gives_up_after_its_patience_naming_each_source(self):
        s = Server({AWS: [503], ECMWF: [401]})
        with self.assertRaises(RuntimeError) as e:
            s.run(patience=300)
        self.assertLessEqual(s.now, 300)
        self.assertIn('HTTP 503', str(e.exception))
        self.assertIn('HTTP 401', str(e.exception))

    def test_honours_retry_after(self):
        s = Server({AWS: [(429, 45), 200], ECMWF: [404]})
        self.assertEqual(s.run(), b'grib')
        self.assertGreaterEqual(s.now, 45)

    def test_missing_everywhere_fails_at_once(self):
        s = Server({AWS: [404], ECMWF: [404]})
        with self.assertRaises(RuntimeError):
            s.run()
        self.assertEqual(s.now, 0)
        self.assertEqual(len(s.calls), 2)


if __name__ == '__main__':
    unittest.main()
