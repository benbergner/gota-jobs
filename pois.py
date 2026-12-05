#!/usr/bin/env python3
"""
The places' index (POIS.md P4): every OSM object in Germany of a kind the places tab lists (iD's presets,
src/poiPresets.json and src/poiRows.json, the very table the chunk worker matches with: the same rows), its
position (a point's, an area's outer ring's middle), name and id, for the map and the places tab across
Germany. Trees (near-only rows) left out: the tree layer has them. Writes, under <out>/pois/<build>/
(FORMAT.md, "Places"):

  ../index.json          the build in use: {build, format}
  meta.json              format, build, the rows' ids in order, the grid, the counts
  index.json.gz          each kind's clusters in the ~40 km cells (count, mean position): Germany zoomed out
  c/<I>_<J>.json.gz      a ~40 km cell's clusters in its ~2.5 km cells, every kind: a region
  p/<i>_<j>.json.gz      a ~10 km cell's places, every kind, with names and ids: zoomed in

  python pois.py --extract ../.cache/tiles/europe_germany.osm.pbf --out out
The extract is cut down first (osmium tags-filter, to the keys the listed presets start with; ~2 min), then
read once with pyosmium (areas assembled: ~15 min).
"""
import argparse
import collections
import gzip
import json
import math
import os
import subprocess
import sys
import time

import osmium

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GEOM = {'point': 1, 'vertex': 2, 'line': 4, 'area': 8, 'relation': 16}
# the grid (degrees): three levels, each a cell of the one above split 4 × 4; its origin south-west of Germany
LAT0, LON0 = 47.0, 5.4
LEVELS = [(0.4, 0.6), (0.1, 0.15), (0.025, 0.0375)]
FORMAT = 2
# the places' positions within a level-1 cell: 0–QMAX each way
QMAX = 4095


def load_table():
    presets = json.load(open(os.path.join(ROOT, 'src', 'poiPresets.json')))
    rows = json.load(open(os.path.join(ROOT, 'src', 'poiRows.json')))
    return presets, rows


def filter_expressions(presets, rows):
    """osmium tags-filter expressions for every listed preset's first tag (n/ for those of points only)."""
    by_key = collections.defaultdict(lambda: {'values': set(), 'any': False, 'ways': False})
    for tags, geom, _, row in presets:
        if row < 0 or rows[row].get('near'):
            continue
        k, v = next(iter(tags.items()))
        e = by_key[k]
        if v == '*':
            e['any'] = True
        else:
            e['values'].add(v)
        if geom & (GEOM['area'] | GEOM['line'] | GEOM['relation']):
            e['ways'] = True
    out = []
    for k, e in sorted(by_key.items()):
        what = 'nwr' if e['ways'] else 'n'
        out.append(f'{what}/{k}' if e['any'] else f'{what}/{k}=' + ','.join(sorted(e['values'])))
    return out


class Matcher:
    """iD's matching as src/presets.ts does it: every tag of the preset, its geometry, the highest score."""

    def __init__(self, presets):
        self.ix = collections.defaultdict(list)
        for p in presets:
            k, v = next(iter(p[0].items()))
            self.ix[(k, v)].append(p)

    def row(self, tags, geom):
        best = None
        for k, tv in tags.items():
            for key in ((k, tv), (k, '*')):
                for p in self.ix.get(key, ()):
                    if not (p[1] & geom) and not (geom == GEOM['point'] and p[1] & GEOM['vertex']):
                        continue
                    if best is not None and p[2] <= best[2]:
                        continue
                    if all((pk in tags) and (pv == '*' or tags[pk] == pv) for pk, pv in p[0].items()):
                        best = p
        return best[3] if best else -1


class Reader(osmium.SimpleHandler):
    def __init__(self, matcher, rows):
        super().__init__()
        self.m, self.rows = matcher, rows
        self.places = []  # (row, lat, lon, name, id)
        self.seen = 0

    def add(self, tags, geom, lat, lon, oid):
        row = self.m.row(tags, geom)
        if row < 0 or self.rows[row].get('near'):
            return
        self.places.append((row, lat, lon, tags.get('name'), oid))

    def node(self, n):
        if not len(n.tags):
            return
        self.seen += 1
        try:
            self.add({t.k: t.v for t in n.tags}, GEOM['point'], n.location.lat, n.location.lon, n.id * 4)
        except osmium.InvalidLocationError:
            pass

    def area(self, a):
        if not len(a.tags):
            return
        self.seen += 1
        best, size = None, -1.0
        for ring in a.outer_rings():
            pts = [(r.lat, r.lon) for r in ring]
            # (the ring's area in degrees², enough to pick the largest)
            s = abs(sum(pts[i][1] * pts[i + 1][0] - pts[i + 1][1] * pts[i][0] for i in range(len(pts) - 1)))
            if s > size:
                best, size = pts, s
        if not best or len(best) < 4:
            return
        pts = best[:-1]
        lat = sum(p[0] for p in pts) / len(pts)
        lon = sum(p[1] for p in pts) / len(pts)
        oid = a.orig_id() * 4 + (1 if a.from_way() else 2)
        self.add({t.k: t.v for t in a.tags}, GEOM['area'], lat, lon, oid)


def cell(lat, lon, level):
    dlat, dlon = LEVELS[level]
    return int(math.floor((lat - LAT0) / dlat)), int(math.floor((lon - LON0) / dlon))


def write_gz(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()
    with open(path, 'wb') as f:
        f.write(gzip.compress(data, 9, mtime=0))
    return len(data), os.path.getsize(path)


def clusters(places):
    """count and mean position (1e-4°, ~10 m) of places, by cell"""
    acc = collections.defaultdict(lambda: [0, 0.0, 0.0])
    for key, lat, lon in places:
        a = acc[key]
        a[0] += 1
        a[1] += lat
        a[2] += lon
    return {k: (n, round(sa / n, 4), round(so / n, 4)) for k, (n, sa, so) in acc.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--extract', default=os.path.join(ROOT, '.cache', 'tiles', 'europe_germany.osm.pbf'))
    ap.add_argument('--out', default=os.path.join(ROOT, 'jobs', 'out'))
    ap.add_argument('--cache', default=os.path.join(ROOT, 'jobs', 'cache'))
    args = ap.parse_args()
    presets, rows = load_table()

    # the build: the extract's timestamp
    info = subprocess.run(['osmium', 'fileinfo', '-g', 'header.option.timestamp', args.extract], capture_output=True, text=True).stdout.strip()
    build = info[:16].replace('-', '').replace('T', '').replace(':', '') or time.strftime('%Y%m%d%H%M')
    filtered = os.path.join(args.cache, f'pois-filtered-{build}.osm.pbf')
    if not os.path.exists(filtered):
        t = time.time()
        subprocess.run(['osmium', 'tags-filter', '--overwrite', '-o', filtered, args.extract, *filter_expressions(presets, rows)], check=True)
        print(f'filtered in {time.time() - t:.0f} s: {os.path.getsize(filtered) / 1e6:.0f} MB', flush=True)

    t = time.time()
    r = Reader(Matcher(presets), rows)
    r.apply_file(filtered, locations=True, idx='flex_mem')
    places = r.places
    print(f'read in {time.time() - t:.0f} s: {r.seen} tagged, {len(places)} places', flush=True)

    out = os.path.join(args.out, 'pois', build)
    sizes = collections.Counter()

    # Germany: each kind's ~40 km clusters
    c0 = clusters(((row, *cell(lat, lon, 0)), lat, lon) for row, lat, lon, _, _ in places)
    index = collections.defaultdict(list)
    for (row, i, j), (n, la, lo) in sorted(c0.items()):
        index[row] += [i, j, n, la, lo]
    raw, gz = write_gz(os.path.join(out, 'index.json.gz'), {'k': index})
    sizes['index raw'], sizes['index gz'] = raw, gz

    # each ~40 km cell's ~2.5 km clusters (their cells counted within it: 0–15 each way)
    c2 = clusters(((cell(lat, lon, 0), row, *cell(lat, lon, 2)), lat, lon) for row, lat, lon, _, _ in places)
    by0 = collections.defaultdict(lambda: collections.defaultdict(list))
    for (c, row, i, j), (n, la, lo) in sorted(c2.items()):
        by0[c][row] += [i - c[0] * 16, j - c[1] * 16, n, la, lo]
    big = []
    for (i, j), k in by0.items():
        raw, gz = write_gz(os.path.join(out, 'c', f'{i}_{j}.json.gz'), {'k': k})
        sizes['c files'] += 1
        sizes['c raw'] += raw
        sizes['c gz'] += gz
        big.append((gz, f'c/{i}_{j}'))

    # each ~10 km cell's places, by kind, in columns: their positions within it (0–4095 each way from its south and
    # west edge: ~2.7 m), sorted north, `y` as steps; the name (index into names, −1 none); the OSM ids of the named
    # ones only (an unnamed bench's card needs none; ids were a third of the bytes)
    by1 = collections.defaultdict(list)
    for p in places:
        by1[cell(p[1], p[2], 1)].append(p)
    dlat, dlon = LEVELS[1]
    for (i, j), ps in by1.items():
        la0, lo0 = LAT0 + i * dlat, LON0 + j * dlon
        names, name_ix = [], {}
        rows_of = collections.defaultdict(list)
        for row, lat, lon, name, oid in ps:
            y = min(QMAX, max(0, round((lat - la0) / dlat * QMAX)))
            x = min(QMAX, max(0, round((lon - lo0) / dlon * QMAX)))
            rows_of[row].append((y, x, name, oid))
        k = {}
        for row, pts in sorted(rows_of.items()):
            pts.sort(key=lambda q: (q[0], q[1], q[2] or ''))
            ys, xs, ns, ids, last = [], [], [], [], 0
            for y, x, name, oid in pts:
                ys.append(y - last)
                last = y
                xs.append(x)
                ni = -1
                if name:
                    ni = name_ix.get(name)
                    if ni is None:
                        ni = name_ix[name] = len(names)
                        names.append(name)
                    ids.append(oid)
                ns.append(ni)
            k[row] = [ys, xs, ns, ids]
        raw, gz = write_gz(os.path.join(out, 'p', f'{i}_{j}.json.gz'), {'names': names, 'k': k})
        sizes['p files'] += 1
        sizes['p raw'] += raw
        sizes['p gz'] += gz
        big.append((gz, f'p/{i}_{j}'))

    counts = collections.Counter(p[0] for p in places)
    meta = {
        'format': FORMAT, 'build': build, 'rows': [x['id'] for x in rows],
        'grid': {'lat0': LAT0, 'lon0': LON0, 'levels': LEVELS, 'q': QMAX},
        'places': len(places), 'counts': {str(k): v for k, v in sorted(counts.items())},
    }
    with open(os.path.join(out, 'meta.json'), 'w') as f:
        json.dump(meta, f, separators=(',', ':'))
    # the build in use (uploaded last: the clients find the new one once all its files are there)
    with open(os.path.join(args.out, 'pois', 'index.json'), 'w') as f:
        json.dump({'build': build, 'format': FORMAT}, f)
    print(json.dumps(dict(sizes)), flush=True)
    print('largest:', ', '.join(f'{n} {s / 1e6:.1f} MB' for s, n in sorted(big, reverse=True)[:8]))
    print('out:', out)


if __name__ == '__main__':
    sys.exit(main())
