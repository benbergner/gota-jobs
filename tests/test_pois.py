"""jobs/pois.py's names index (POIS.md P6): what goes in, where it's filed, the shards as the client reads them
(src/poiIndex.ts searchNames), the town and district of each. Run by npm test (tests/run.mjs, `jobs`)."""
import gzip
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pois  # noqa: E402

ROWS = [{'id': 'emergency/fire_station'}, {'id': 'public_transport/stop_position_bus'}, {'id': 'traffic_sign'},
        {'id': 'emergency/fire_hydrant'}, {'id': 'shop/bakery'}]


def shards(out):
    """the names pack's shards, decoded as the client does: {prefix: [(name, row, lat, lon, town)]}"""
    d = json.load(gzip.open(os.path.join(out, 'names.json.gz')))
    data = open(os.path.join(out, 'names.pack'), 'rb').read()
    got = {}
    for key, (o, n) in d['dir'].items():
        j = json.loads(gzip.decompress(data[o:o + n]))
        name, rows = '', []
        for i in range(len(j['n'])):
            name = j['n'][i] or name
            rows.append((name, j['k'][i], round(pois.LAT0 + j['y'][i] / 1e4, 4), round(pois.LON0 + j['x'][i] / 1e4, 4), j['t'][j['w'][i]]))
        got[key] = rows
    return got, set(d['split'])


class NamesIndex(unittest.TestCase):
    def test_words_as_the_client(self):
        self.assertEqual(pois.words('Bäckerei Thonke, Straße des 17. Juni'), ['backerei', 'thonke', 'strasse', 'des', '17', 'juni'])

    def test_what_goes_in_and_where_it_is_filed(self):
        places = [
            (4, 52.37791, 12.93761, 'Bäckerei Thonke', 4),
            (4, 52.37792, 12.93762, 'Bäckerei Thonke', 8),  # its node and building: once
            (4, 52.40000, 12.93762, 'Bäckerei Thonke', 12),  # another, 2.5 km off: kept
            (1, 52.37, 12.93, 'Werder Bahnhof', 16),  # a stop's position: its platform has the name
            (2, 52.37, 12.93, 'Werder (Havel)', 20),  # a town sign
            (3, 52.37, 12.93, '17', 24),  # a hydrant's number
            (0, 52.3644, 12.9042, 'Freiwillige Feuerwehr Glindow', 28),
            (4, 52.37, 12.93, None, 32),  # no name
        ]
        # a word in more than COMMON names is filed only where there's nothing rarer
        places += [(0, 52.0 + i * 1e-3, 13.0, f'Feuerwehr Ort{i:04d}x', 100 + i) for i in range(pois.COMMON + 1)]
        with tempfile.TemporaryDirectory() as out:
            n, _ = pois.write_names(out, places, ROWS, None)
            self.assertEqual(n, 2 + 1 + pois.COMMON + 1)
            got, _ = shards(out)
            names = {r[0] for rows in got.values() for r in rows}
            self.assertNotIn('Werder Bahnhof', names)
            self.assertNotIn('Werder (Havel)', names)
            self.assertNotIn('17', names)
            thonke = [r for rows in got.values() for r in rows if r[0] == 'Bäckerei Thonke']
            # (filed under "backerei" and "thonke": each twice, the two bakeries)
            self.assertEqual(len(thonke), 4)
            glindow = [k for k, rows in got.items() if any(r[0] == 'Freiwillige Feuerwehr Glindow' for r in rows)]
            self.assertTrue(all(k.startswith('gli') or k.startswith('fre') for k in glindow), glindow)
            self.assertFalse(any(k.startswith('feu') for k in glindow), 'feuerwehr: too common')
            self.assertFalse(any(k.startswith('feu') for rows in [got] for k in rows), 'none filed under feuerwehr: each has a rarer word')
            row = next(r for rows in got.values() for r in rows if r[0] == 'Bäckerei Thonke')
            self.assertEqual((row[1], row[2], row[3]), (4, 52.3779, 12.9376))

    def test_town_and_district(self):
        with tempfile.NamedTemporaryFile('w', suffix='.tsv', delete=False, encoding='utf-8') as f:
            f.write('Werder (Havel)\ttown\t52.371581\t12.932912\nGlindow\tsuburb\t52.364266\t12.904199\nBliesendorf\tvillage\t52.337681\t12.850594\n')
        try:
            t = pois.Towns(f.name)
            self.assertEqual(t.of(52.3779, 12.9376), 'Werder (Havel)')
            self.assertEqual(t.of(52.3644, 12.9042), 'Glindow, Werder (Havel)')
            self.assertEqual(t.of(52.3377, 12.8506), 'Bliesendorf')
        finally:
            os.unlink(f.name)


if __name__ == '__main__':
    unittest.main()
