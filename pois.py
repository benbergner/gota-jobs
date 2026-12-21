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
  names.pack             every named place (POIS.md P6) by the first letters of each word of its name but
                         generic and common ones (as search/streets.pack), each shard gzipped on its own,
                         one after another, in columns sorted by name (FORMAT.md)
  names.json.gz          where each names shard lies: {dir: {prefix: [offset, length]}, split: [prefixes]}

  python pois.py --extract ../.cache/tiles/europe_germany.osm.pbf --out out
The extract is cut down first (osmium tags-filter, to the keys the listed presets start with; ~2 min), then
read once with pyosmium (areas assembled: ~15 min).
  python pois.py --names-only --out out   the names pack (and meta.json) again from the build's p/ files
  python pois.py --extract ../.cache/tiles/europe_ch-li.osm.pbf --out ../public/data --merge ../public/data/pois/<build>
      --countries CH,LI --outlines ../.cache/countries/ch/search/regions.jsonl --covered ../.cache/published-search/regions.json
                                           one country group's extract into the published build (jobs/countrymerge.py)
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
import unicodedata

import osmium

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # (python -I leaves the script's folder out)
import countrymerge  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GEOM = {'point': 1, 'vertex': 2, 'line': 4, 'area': 8, 'relation': 16}
# the grid (degrees): three levels, each a cell of the one above split 4 × 4; its origin south-west of all
# Europe (COUNTRIES.md: Austria reaches below 47°; cells are numbered from it, meta.json names it)
LAT0, LON0 = 34.0, -25.0
LEVELS = [(0.4, 0.6), (0.1, 0.15), (0.025, 0.0375)]
FORMAT = 2
# the places' positions within a level-1 cell: 0–QMAX each way
QMAX = 4095
# the names pack: shards by this many letters at least, one more where a shard holds more than SHARD_NAMES
NAME_PREFIX, SHARD_NAMES = 3, 4000
# a word in more names than this is filed under only where the name has no rarer one ("Freiwillige Feuerwehr
# Glindow" under "glindow": "Feuerwehr Glindow" finds it, "Feuerwehr" alone is the kinds' search; 5000: 89 MB,
# 1000: 77 MB, every name once ~60)
COMMON = 1000
# words too common to file a name under (as src/search.ts GENERIC, and the places' own)
GENERIC = set('strasse str weg platz allee ring damm ufer chaussee gasse am an der die das den dem im in zum zur auf '
              'alt alte neue neuer und of the de la le st sankt'.split())
# kinds whose names a name search does without: stops' positions (their platforms have the name), town signs
# (the town's), hydrants (numbers)
NAMELESS = ('public_transport/stop_position', 'traffic_sign', 'emergency/fire_hydrant')
# how far apart (m) places of one name and kind count apart (a shop's node and building)
SAME_M = 100
REACH = {'city': 5, 'town': 2, 'village': 1}


def load_table():
    presets = json.load(open(os.path.join(ROOT, 'src', 'poiPresets.json')))
    rows = json.load(open(os.path.join(ROOT, 'src', 'poiRows.json')))
    return presets, rows


def filter_expressions(presets, rows):
    """osmium tags-filter expressions for every listed preset's first tag (n/ for those of points only)."""
    by_key = collections.defaultdict(lambda: {'values': set(), 'any': False, 'ways': False})
    for tags, geom, _, row, *_more in presets:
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
    """iD's matching as src/presets.ts does it: every tag of the preset, its geometry, the highest score (iD's
    matchScore(), the more addTags the object has added)."""

    def __init__(self, presets):
        self.ix = collections.defaultdict(list)
        for p in presets:
            k, v = next(iter(p[0].items()))
            self.ix[(k, v)].append(p)

    def row(self, tags, geom):
        best, best_score = None, -1.0
        for k, tv in tags.items():
            for key in ((k, tv), (k, '*')):
                for p in self.ix.get(key, ()):
                    if not (p[1] & geom) and not (geom == GEOM['point'] and p[1] & GEOM['vertex']):
                        continue
                    score = p[2]
                    if len(p) > 4:
                        score += sum(p[5] for mk, mv in p[4].items() if tags.get(mk) == mv)
                    if score <= best_score:
                        continue
                    if all((pk in tags) and (pv == '*' or tags[pk] == pv) for pk, pv in p[0].items()):
                        best, best_score = p, score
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


def words(s):
    """as src/search.ts words(): lowercase, ß → ss, accents dropped, split at anything but a–z and 0–9"""
    s = unicodedata.normalize('NFD', s.lower().replace('ß', 'ss'))
    s = ''.join(c for c in s if not unicodedata.combining(c))
    out, w = [], []
    for c in s:
        if 'a' <= c <= 'z' or '0' <= c <= '9':
            w.append(c)
        elif w:
            out.append(''.join(w))
            w = []
    if w:
        out.append(''.join(w))
    return out


class Towns:
    """the towns and villages of the game's search (.cache/tiles/search/places.tsv): the one a place belongs to,
    the nearest by distance / reach, and the nearest district where that is nearer (as scripts/build-search.ts
    files streets: "Glindow, Werder (Havel)")"""

    def __init__(self, path):
        self.towns = collections.defaultdict(list)  # 0.05° cells, looked up 3 around
        self.districts = collections.defaultdict(list)  # 0.02° cells, 2 around
        for line in open(path, encoding='utf-8'):
            f = line.rstrip('\n').split('\t')
            if len(f) < 4:
                continue
            lat, lon = float(f[-2]), float(f[-1])
            if f[1] in REACH:
                self.towns[(math.floor(lat / 0.05), math.floor(lon / 0.05))].append((f[0].strip(), lat, lon, REACH[f[1]]))
            elif f[1] in ('suburb', 'quarter'):
                self.districts[(math.floor(lat / 0.02), math.floor(lon / 0.02))].append((f[0].strip(), lat, lon, 1))

    @staticmethod
    def nearest(cells, cell, rng, lat, lon):
        cy, cx = math.floor(lat / cell), math.floor(lon / cell)
        k = math.cos(math.radians(lat))
        best, bd, plain = None, math.inf, math.inf
        for y in range(cy - rng, cy + rng + 1):
            for x in range(cx - rng, cx + rng + 1):
                for name, la, lo, reach in cells.get((y, x), ()):
                    d = math.hypot(la - lat, (lo - lon) * k)
                    if d / reach < bd:
                        best, bd, plain = name, d / reach, d
        return best, plain

    def of(self, lat, lon):
        town, td = self.nearest(self.towns, 0.05, 3, lat, lon)
        district, dd = self.nearest(self.districts, 0.02, 2, lat, lon)
        if district and district != town and dd < td:
            return f'{district}, {town}' if town else district
        return town or ''


def write_pack(path, shards):
    """shards one after another, each gzipped on its own, in key order; where each lies"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out, offset = {}, 0
    with open(path, 'wb') as f:
        for key in sorted(shards):
            part = gzip.compress(json.dumps(shards[key], ensure_ascii=False, separators=(',', ':')).encode(), 9, mtime=0)
            f.write(part)
            out[key] = [offset, len(part)]
            offset += len(part)
    return out


def write_names(out, places, rows, towns):
    """names.pack (POIS.md P6): every named place but NAMELESS kinds', one of a name and kind within SAME_M;
    returns the pack's directory, the prefixes split one letter further and the count"""
    skip = {i for i, r in enumerate(rows) if r['id'].startswith(NAMELESS)}
    kept, seen = [], set()
    for row, lat, lon, name, oid in places:
        if not name or row in skip:
            continue
        # (the same name and kind in the same ~SAME_M square or one beside it: once)
        gy, gx = round(lat * 111_320 / SAME_M), round(lon * 111_320 * math.cos(math.radians(lat)) / SAME_M)
        key = (name, row)
        if any((key, gy + dy, gx + dx) in seen for dy in (-1, 0, 1) for dx in (-1, 0, 1)):
            continue
        seen.add((key, gy, gx))
        kept.append([name, row, lat, lon, oid, towns.of(lat, lon) if towns else ''])
    keys = []
    for r in kept:
        ws = words(r[0])
        keys.append({w for w in ws if w not in GENERIC and len(w) > 1} or set(ws))
    common = collections.Counter(w for k in keys for w in k)
    by_prefix = collections.defaultdict(list)
    for r, k in zip(kept, keys):
        rare = {w for w in k if common[w] <= COMMON} or k
        for w in rare:
            by_prefix[w[:NAME_PREFIX]].append((w, r))
    shards, split = {}, []

    def file(prefix, items):
        if len(items) > SHARD_NAMES and len(prefix) < 8:
            split.append(prefix)
            here, longer = [], collections.defaultdict(list)
            for w, r in items:
                (here.append(r) if len(w) <= len(prefix) else longer[w[:len(prefix) + 1]].append((w, r)))
            if here:
                shards[prefix] = here
            for p, its in longer.items():
                file(p, its)
        else:
            shards[prefix] = [r for _, r in items]

    for p, items in by_prefix.items():
        file(p, items)
    d = write_pack(os.path.join(out, 'names.pack'), {k: name_columns(v) for k, v in shards.items()})
    write_gz(os.path.join(out, 'names.json.gz'), {'dir': d, 'split': sorted(split)})
    return len(kept), len(d)


def name_columns(rows):
    """a names shard (FORMAT.md): sorted by name; n the names (0: the one before again), k the rows, y and x the
    positions in 1e-4° (~10 m) from the grid's origin, w the towns' (t) indexes"""
    rows = sorted(rows, key=lambda r: (r[0], r[2], r[3]))
    towns = sorted({r[5] for r in rows})
    ti = {t: i for i, t in enumerate(towns)}
    n, prev = [], None
    for r in rows:
        n.append(0 if r[0] == prev else r[0])
        prev = r[0]
    return {'t': towns, 'n': n, 'k': [r[1] for r in rows], 'y': [round((r[2] - LAT0) * 1e4) for r in rows],
            'x': [round((r[3] - LON0) * 1e4) for r in rows], 'w': [ti[r[5]] for r in rows]}


def read_cells(out, meta):
    """the places again from a build's p/ files (positions to ~2.7 m, unnamed ones without id)"""
    lat0, lon0, q = meta['grid']['lat0'], meta['grid']['lon0'], meta['grid']['q']
    dlat, dlon = meta['grid']['levels'][1]
    places = []
    for f in os.listdir(os.path.join(out, 'p')):
        i, j = map(int, f.split('.')[0].split('_'))
        d = json.loads(gzip.decompress(open(os.path.join(out, 'p', f), 'rb').read()))
        la0, lo0 = lat0 + i * dlat, lon0 + j * dlon
        for r, (ys, xs, ns, ids) in d['k'].items():
            y, named = 0, 0
            for k in range(len(ys)):
                y += ys[k]
                name = d['names'][ns[k]] if ns[k] >= 0 else None
                oid = None
                if name:
                    oid = ids[named]
                    named += 1
                places.append((int(r), la0 + y / q * dlat, lo0 + xs[k] / q * dlon, name, oid))
    return places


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
    ap.add_argument('--towns', default=os.path.join(ROOT, '.cache', 'tiles', 'search', 'places.tsv'))
    ap.add_argument('--names-only', action='store_true')
    countrymerge.add_args(ap)
    args = ap.parse_args()
    merge = countrymerge.from_args(args)
    presets, rows = load_table()
    towns = Towns(args.towns) if os.path.exists(args.towns) else None
    if not towns:
        print(f'no towns ({args.towns}): the names without', flush=True)

    if args.names_only:
        ptr = os.path.join(args.out, 'pois', 'index.json')
        build = json.load(open(ptr))['build'] if os.path.exists(ptr) else max(d for d in os.listdir(os.path.join(args.out, 'pois')) if d.isdigit())
        out = os.path.join(args.out, 'pois', build)
        meta = json.load(open(os.path.join(out, 'meta.json')))
        # (the rows as the build has them: the client's table may have moved on)
        t = time.time()
        places = read_cells(out, meta)
        for k in ('names', 'namesSplit'):
            meta.pop(k, None)
        meta['named'], shards = write_names(out, places, [{'id': r} for r in meta['rows']], towns)
        with open(os.path.join(out, 'meta.json'), 'w') as f:
            json.dump(meta, f, separators=(',', ':'))
        print(f"names: {meta['named']} in {shards} shards, {os.path.getsize(os.path.join(out, 'names.pack')) / 1e6:.1f} MB, {time.time() - t:.0f} s")
        return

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
    if merge:
        # one country group's extract (SWITZERLAND.md 5): the published build's places but inside its countries, and
        # its own but where the published build has them (its strip of the neighbours); rows by id (the table moves on)
        old_meta = json.load(open(os.path.join(args.merge, 'meta.json')))
        now = {x['id']: i for i, x in enumerate(rows)}
        old_row = {i: now.get(rid) for i, rid in enumerate(old_meta['rows'])}
        old = [(old_row[r], la, lo, n, o) for r, la, lo, n, o in read_cells(args.merge, old_meta) if old_row[r] is not None and merge.keep_old(la, lo)]
        new = [p for p in places if merge.keep_new(p[1], p[2])]
        print(f"merged with {args.merge}: {len(old)} of its {old_meta['places']} places, {len(new)} of this extract's {len(places)}", flush=True)
        places = old + new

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
    meta['named'], _ = write_names(out, places, rows, towns)
    sizes['names'] = os.path.getsize(os.path.join(out, 'names.pack'))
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
