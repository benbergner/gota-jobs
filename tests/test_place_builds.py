"""The place index and the overviews as builds (places.py upload_build, FORMAT.md): places/<build>/ never changes
(the edge keeps it for good), places/index.json names it and goes last; the build before stays for the pages still
reading it, older ones and the layout before (files at places/) go, the overviews' layer is left to its own job.
Run by npm test (tests/run.mjs, `jobs`)."""
import hashlib
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import places  # noqa: E402


class Bucket:
    """S3's calls upload_build makes, on a dict; the order of the puts kept."""

    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, files):
        self.files, self.puts, self.headers = dict(files), [], {}

    def get_object(self, Bucket, Key):
        if Key not in self.files:
            raise self.exceptions.NoSuchKey()
        body = self.files[Key]
        return {'Body': type('B', (), {'read': lambda self: body})()}

    def get_paginator(self, _):
        files = self.files

        class P:
            def paginate(self, Bucket, Prefix):
                return [{'Contents': [{'Key': k, 'ETag': '"%s"' % hashlib.md5(v).hexdigest()} for k, v in files.items() if k.startswith(Prefix)]}]

        return P()

    def put_object(self, Bucket, Key, Body, ContentType, CacheControl):
        self.files[Key] = Body
        self.puts.append(Key)
        self.headers[Key] = CacheControl

    def delete_objects(self, Bucket, Delete):
        for o in Delete['Objects']:
            del self.files[o['Key']]


def local_build(root, build, files):
    layer = os.path.join(root, 'places')
    for rel, body in files.items():
        path = os.path.join(layer, build, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as fh:
            fh.write(body)
    places.write_index(layer, {'build': build, 'split': []}, keep=('overview',))


class Builds(unittest.TestCase):
    def test_upload(self):
        before = {
            # the layout before (files at places/), a build two back, the one before, the overviews'
            'places/meta.json': b'{}', 'places/by-slug/ber.json': b'{}', 'places/slugs.tsv': b'1\tberlin',
            'places/202612010300/by-slug/ber.json': b'{}',
            'places/202612220900/by-slug/ber.json': b'{"berlin":{}}',
            'places/index.json': json.dumps({'build': '202612220900'}).encode(),
            'places/overview/index.json': b'{}', 'places/overview/202612220930/ber.json': b'{}',
        }
        s3 = Bucket(before)
        with tempfile.TemporaryDirectory() as root:
            local_build(root, '202612231000', {'by-slug/ber.json': '{"berlin":{"n":"Berlin"}}', 'slugs.tsv': '1\tberlin'})
            places.upload_to(root, s3, 'world-public')
        self.assertEqual(s3.puts[-1], 'places/index.json', 'the index last')
        self.assertEqual(json.loads(s3.files['places/index.json'])['build'], '202612231000')
        self.assertEqual(s3.headers['places/202612231000/by-slug/ber.json'], places.IMMUTABLE)
        self.assertEqual(s3.headers['places/index.json'], places.INDEX_CACHE)
        self.assertIn('places/202612220900/by-slug/ber.json', s3.files, 'the build before kept')
        for gone in ('places/202612010300/by-slug/ber.json', 'places/meta.json', 'places/by-slug/ber.json', 'places/slugs.tsv'):
            self.assertNotIn(gone, s3.files)
        self.assertIn('places/overview/202612220930/ber.json', s3.files, "the overviews' layer is theirs")
        self.assertEqual(places.remote_build_prefix(s3, 'world-public', 'places'), 'places/202612231000')

    def test_local_layers(self):
        with tempfile.TemporaryDirectory() as root:
            layer = os.path.join(root, 'places')
            os.makedirs(os.path.join(layer, 'by-slug'))
            self.assertEqual(places.build_dir(layer), layer, 'the layout before: the layer itself')
            local_build(root, '202612231000', {'by-slug/ber.json': '{}'})
            os.makedirs(os.path.join(layer, 'overview'))
            local_build(root, '202612231100', {'by-slug/ber.json': '{}'})
            self.assertEqual(places.build_dir(layer), os.path.join(layer, '202612231100'))
            self.assertEqual(sorted(os.listdir(layer)), ['202612231100', 'index.json', 'overview'])
        s3 = Bucket({'places/slugs.tsv': b''})
        self.assertEqual(places.remote_build_prefix(s3, 'world-public', 'places'), 'places', 'none published as builds yet')


if __name__ == '__main__':
    unittest.main()
