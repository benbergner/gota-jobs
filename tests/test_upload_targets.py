"""The jobs write to world-data and, where its token is set, to world-public too (SCALE.md 2); a forecast run counts as
published only when every bucket has it."""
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
    def test_public_only_with_its_token(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.assertEqual([b for _, b in places.r2_targets()], ['world-data'])
        with mock.patch.dict(os.environ, {**ENV, 'R2_PUBLIC_ACCESS_KEY_ID': 'pk', 'R2_PUBLIC_SECRET_ACCESS_KEY': 'ps'}, clear=True):
            self.assertEqual([b for _, b in places.r2_targets()], ['world-data', 'world-public'])

    def test_published_only_when_in_every_bucket(self):
        run = '2026-12-20T12:00:00Z'
        for buckets, want in [([run, run], run), ([run, None], None), ([run, '2026-12-20T00:00:00Z'], None), ([run], run)]:
            with mock.patch.object(forecast, 'r2_targets', lambda b=buckets: [(FakeS3(x), f'b{i}') for i, x in enumerate(b)]):
                self.assertEqual(forecast.published_run(), want, buckets)

    def test_public_failure_not_fatal(self):
        """world-public failing (a bad token: 403) is reported; world-data's run decides, its upload goes on."""
        class Denied(FakeS3):
            def get_object(self, Bucket, Key):
                raise RuntimeError('AccessDenied')

        run = '2026-12-20T12:00:00Z'
        with mock.patch.object(forecast, 'r2_targets', lambda: [(FakeS3(run), 'data'), (Denied(), 'public')]):
            self.assertEqual(forecast.published_run(), run)
        with mock.patch.object(forecast, 'r2_targets', lambda: [(Denied(), 'data'), (FakeS3(run), 'public')]):
            self.assertRaises(RuntimeError, forecast.published_run)
        done = []

        def do(s3, bucket):
            if bucket == 'public':
                raise RuntimeError('AccessDenied')
            done.append(bucket)

        places.each_target(do, [(None, 'data'), (None, 'public')])
        self.assertEqual(done, ['data'])
        self.assertRaises(RuntimeError, places.each_target, do, [(None, 'public'), (None, 'data')])


if __name__ == '__main__':
    unittest.main()
