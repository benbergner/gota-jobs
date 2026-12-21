"""The place index and the forecast go to world-public only (SCALE.md 2: the site reads them from data.goplayearth.com);
without its token the jobs stop rather than write elsewhere."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import forecast  # noqa: E402
import places  # noqa: E402

ENV = {'R2_ACCOUNT_ID': 'a', 'R2_ACCESS_KEY_ID': 'k', 'R2_SECRET_ACCESS_KEY': 's'}


class FakeS3:
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, latest=None):
        self.latest = latest

    def get_object(self, Bucket, Key):
        if self.latest is None:
            raise FakeS3.exceptions.NoSuchKey()
        return {'Body': mock.Mock(read=lambda: json.dumps({'run': self.latest}).encode())}


class Targets(unittest.TestCase):
    @mock.patch.dict(sys.modules, {'boto3': mock.Mock()})
    def test_public_bucket_only(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.assertRaises(SystemExit, places.r2_public)
            self.assertRaises(SystemExit, forecast.r2)
        with mock.patch.dict(os.environ, {**ENV, 'R2_PUBLIC_ACCESS_KEY_ID': 'pk', 'R2_PUBLIC_SECRET_ACCESS_KEY': 'ps'}, clear=True):
            self.assertEqual(places.r2_public()[1], 'world-public')
            self.assertEqual(forecast.r2()[1], 'world-public')

    def test_published_run(self):
        run = '2026-12-20T12:00:00Z'
        for latest, want in [(run, run), (None, None)]:
            with mock.patch.object(forecast, 'r2', lambda x=latest: (FakeS3(x), 'world-public')):
                self.assertEqual(forecast.published_run(), want)


if __name__ == '__main__':
    unittest.main()
