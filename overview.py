#!/usr/bin/env python3
"""
The place pages' overviews (SEO.md 1): what lies round each place of the place index, for its overview at
/<slug>, precomputed so that the Worker reads one small record instead of the route, spot and kind files
(its ~10 ms of CPU). Writes, under places/overview/ (FORMAT.md):

  meta.json           { build, split }: the shards' prefixes split a letter further (as by-slug/)
  <prefix>.json       { slug: record } for the slugs starting with <prefix>; a record:
                        near    towns nearby (every place)
                        kinds   the places tab's kinds round it, km the radius (Germany: pois/)
                        trips   the best day trips nearby (discover/)
                        routes  named routes nearby (routes/)

Reads the place index (places.py's out/places) and the map data's builds as deploy-data has them
(public/data: discover/, routes/, pois/). By hand for now, after places.py or a new build of those:

  .venv/bin/python overview.py --places ../public/data/places --data ../public/data --out ../public/data
  .venv/bin/python overview.py ... --upload     # and to R2 (places/overview/ only; R2_* as places.py)
"""
import argparse
import collections
import glob
import gzip
import json
import math
import os
import time

import numpy as np

# towns nearby: this many, within this far; and the bigger towns one goes to, from further
NEAR_MAX = 10
NEAR_KM = 40
BIG_KM = 100
# the kinds an overview counts (the places tab's presets: src/poiRows.json), the most first, this many
KINDS = [
    'leisure/playground', 'amenity/restaurant', 'amenity/cafe', 'amenity/ice_cream', 'amenity/biergarten', 'amenity/pub',
    'tourism/museum', 'tourism/attraction', 'tourism/viewpoint', 'leisure/park', 'leisure/swimming_area', 'natural/beach',
    'amenity/public_bath', 'leisure/water_park', 'historic/castle', 'amenity/theatre', 'amenity/cinema', 'amenity/library',
    'leisure/miniature_golf', 'leisure/bowling_alley', 'tourism/zoo', 'tourism/theme_park', 'leisure/sports_centre/climbing',
    'leisure/golf_course', 'leisure/sauna', 'leisure/trampoline_park', 'amenity/public_bookcase', 'leisure/dog_park',
]
KINDS_MAX = 8
# day trips within this far, this many, at most this many of a kind
TRIPS_KM = 40
TRIPS_MAX = 6
TRIPS_PER_KIND = 2
# named routes passing within this far, this many, at most this many of an activity
ROUTES_KM = 8
ROUTES_MAX = 6
ROUTES_PER_ACTIVITY = 2
# places per shard at most: a shard is parsed per cold request (~1 kB a place)
SHARD_MAX = 200


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def radius_for(pop: int) -> int:
    """How far round a town its kind's places count (m), as src/server/kinds.ts radiusFor."""
    return round(min(6000, max(1500, 1000 * (max(1, pop) / 1000) ** 0.35)))


def gz_json(path: str):
    with open(path, 'rb') as fh:
        data = fh.read()
    return json.loads(gzip.decompress(data) if data[:2] == b'\x1f\x8b' else data)


class Grid:
    """Points in 0.25° buckets: those within `km` of a point, with their distances (km)."""

    def __init__(self, lat: np.ndarray, lon: np.ndarray, size: float = 0.25):
        self.lat, self.lon, self.size = lat, lon, size
        self.buckets: dict[tuple[int, int], np.ndarray] = {}
        keys = collections.defaultdict(list)
        for i, (a, b) in enumerate(zip((lat // size).astype(int), (lon // size).astype(int))):
            keys[(a, b)].append(i)
        self.buckets = {k: np.array(v) for k, v in keys.items()}

    def near(self, lat: float, lon: float, km: float) -> tuple[np.ndarray, np.ndarray]:
        dlat = km / 111.32
        dlon = km / (111.32 * max(0.05, math.cos(math.radians(lat))))
        i0, i1 = int((lat - dlat) // self.size), int((lat + dlat) // self.size)
        j0, j1 = int((lon - dlon) // self.size), int((lon + dlon) // self.size)
        parts = [self.buckets[(i, j)] for i in range(i0, i1 + 1) for j in range(j0, j1 + 1) if (i, j) in self.buckets]
        if not parts:
            return np.zeros(0, int), np.zeros(0)
        idx = np.concatenate(parts)
        d = np.hypot((self.lat[idx] - lat) * 111.32, (self.lon[idx] - lon) * 111.32 * math.cos(math.radians(lat)))
        keep = d <= km
        return idx[keep], d[keep]


def read_places(root: str) -> dict[str, dict]:
    places = {}
    for f in glob.glob(os.path.join(root, 'by-slug', '*.json')):
        with open(f) as fh:
            places.update(json.load(fh))
    return places


def near_towns(slugs: list[str], places: dict[str, dict]) -> dict[str, list]:
    """Towns nearby: the nearest of the place's size or larger (half of it, a village's from 2,500 down) beyond its own
    area, and the bigger towns one goes to."""
    lat = np.array([places[s]['lat'] for s in slugs])
    lon = np.array([places[s]['lon'] for s in slugs])
    pop = np.array([places[s].get('pop', 0) for s in slugs])
    part = np.array([places[s].get('f') == 'PPLX' for s in slugs])
    grid = Grid(lat, lon)
    out = {}
    for i, slug in enumerate(slugs):
        idx, d = grid.near(lat[i], lon[i], BIG_KM)
        own = min(pop[i], 5000) / 2
        # (outside the place's own area: a city's districts aren't towns nearby)
        ok = (idx != i) & ~part[idx] & (d > radius_for(pop[i]) / 1000)
        close = ok & (d <= NEAR_KM) & (pop[idx] >= own)
        big = ok & (pop[idx] >= max(pop[i], 20000) * 2)
        pick = list(idx[close][np.argsort(d[close])][: NEAR_MAX - 2])
        for j in idx[big][np.argsort(d[big])][:2]:
            if j not in pick:
                pick.append(j)
        for j in idx[close][np.argsort(d[close])][NEAR_MAX - 2 :]:
            if len(pick) >= NEAR_MAX:
                break
            if j not in pick:
                pick.append(j)
        if not pick:
            continue
        dist = dict(zip(idx, d))
        pick.sort(key=lambda j: dist[j])
        rows = []
        for j in pick:
            p = places[slugs[j]]
            r = {'s': slugs[j], 'n': p['n'], 'cc': p['cc'], 'd': round(float(dist[j]), 1)}
            for k in ('en', 'de'):
                if p.get(k):
                    r[k] = p[k]
            rows.append(r)
        out[slug] = rows
    return out


def kind_counts(slugs: list[str], places: dict[str, dict], pois: str) -> dict[str, tuple[list, float]]:
    """The KINDS round each place in Germany (pois/<build>/p/: every place of a kind, as the kinds' pages count them)."""
    build = gz_json(os.path.join(pois, 'index.json'))['build']
    meta = gz_json(os.path.join(pois, build, 'meta.json'))
    rows = {r: k for k, r in enumerate(meta['rows']) if r in KINDS}
    g = meta['grid']
    la, lo = g['levels'][1]
    lats, lons, kinds = [], [], []
    for f in glob.glob(os.path.join(pois, build, 'p', '*.json.gz')):
        i, j = map(int, os.path.basename(f).split('.')[0].split('_'))
        cols = gz_json(f)['k']
        for rid, row in rows.items():
            c = cols.get(str(row))
            if not c:
                continue
            ys = np.cumsum(c[0]) / g['q'] * la + g['lat0'] + i * la
            xs = np.array(c[1]) / g['q'] * lo + g['lon0'] + j * lo
            lats.append(ys)
            lons.append(xs)
            kinds.append(np.full(len(ys), KINDS.index(rid)))
    grid = Grid(np.concatenate(lats), np.concatenate(lons), 0.05)
    kind = np.concatenate(kinds)
    log('kinds:', len(kind), 'places of', len(rows), 'kinds')
    out = {}
    for slug in slugs:
        p = places[slug]
        if p['cc'] != 'DE':
            continue
        r = radius_for(p.get('pop', 0))
        idx, _ = grid.near(p['lat'], p['lon'], r / 1000)
        if not len(idx):
            continue
        n = np.bincount(kind[idx], minlength=len(KINDS))
        top = [(KINDS[k], int(n[k])) for k in np.argsort(-n, kind='stable') if n[k]][:KINDS_MAX]
        out[slug] = (top, round(r / 1000, 1))
    return out


def day_trips(slugs: list[str], places: dict[str, dict], discover: str) -> dict[str, list]:
    """The best named day trips nearby: score, less for the distance; at most TRIPS_PER_KIND of a kind."""
    build = gz_json(os.path.join(discover, 'index.json'))['build']
    spots = {}
    for f in glob.glob(os.path.join(discover, build, 'cell', '*.json')):
        for s in gz_json(f)['spots']:
            if s.get('name'):
                spots[s['id']] = s
    spots = list(spots.values())
    log('trips:', len(spots), 'named spots')
    grid = Grid(np.array([s['lat'] for s in spots]), np.array([s['lon'] for s in spots]))
    score = np.array([s['score'] for s in spots])
    out = {}
    for slug in slugs:
        p = places[slug]
        idx, d = grid.near(p['lat'], p['lon'], TRIPS_KM)
        if not len(idx):
            continue
        rank = score[idx] * (1 - d / (TRIPS_KM * 1.5))
        per, names, rows = collections.Counter(), set(), []
        for k in np.argsort(-rank):
            s = spots[idx[k]]
            if per[s['kind']] >= TRIPS_PER_KIND or s['name'] in names:
                continue
            per[s['kind']] += 1
            names.add(s['name'])
            rows.append({'n': s['name'], 'k': s['kind'], 'd': round(float(d[k]), 1)})
            if len(rows) >= TRIPS_MAX:
                break
        out[slug] = rows
    return out


def decode(line: list[int]) -> list[tuple[float, float]]:
    """A line as routes.py writes it: [lon0, lat0, dlon1, dlat1, ...] in 1e-5°; (lat, lon) points."""
    pts, x, y = [], 0, 0
    for k in range(0, len(line) - 1, 2):
        x += line[k]
        y += line[k + 1]
        pts.append((y / 1e5, x / 1e5))
    return pts


def routes_near(slugs: list[str], places: dict[str, dict], routes: str) -> dict[str, list]:
    """Named routes passing within ROUTES_KM (their preview's points), the nearest first; at most ROUTES_PER_ACTIVITY of an activity."""
    build = gz_json(os.path.join(routes, 'index.json'))['build']
    info, lat, lon, of = {}, [], [], []
    for f in glob.glob(os.path.join(routes, build, 'cell', '*.json')):
        for r in gz_json(f)['routes']:
            if r['id'] in info or not r.get('name'):
                continue
            info[r['id']] = {'id': r['id'], 'n': r['name'], 'a': r['activity'], 'len': round(r['length'] / 1000, 1)}
            for piece in r.get('preview') or [r['start']]:
                for a, b in decode(piece):
                    lat.append(a)
                    lon.append(b)
                    of.append(r['id'])
    log('routes:', len(info), 'named routes,', len(of), 'points')
    grid = Grid(np.array(lat), np.array(lon))
    of = np.array(of)
    out = {}
    for slug in slugs:
        p = places[slug]
        idx, d = grid.near(p['lat'], p['lon'], ROUTES_KM)
        if not len(idx):
            continue
        best = {}
        for rid, dd in zip(of[idx], d):
            if dd < best.get(rid, 1e9):
                best[rid] = dd
        per, rows = collections.Counter(), []
        for rid in sorted(best, key=best.get):
            r = info[rid]
            if per[r['a']] >= ROUTES_PER_ACTIVITY:
                continue
            per[r['a']] += 1
            rows.append({**r, 'id': int(rid), 'd': round(float(best[rid]), 1)})
            if len(rows) >= ROUTES_MAX:
                break
        out[slug] = rows
    return out


def shard(records: dict[str, dict]) -> tuple[dict[str, dict], list[str]]:
    """By the slugs' first three letters, a letter more where that's more than SHARD_MAX (as places.py)."""
    split: set[str] = set()

    def key(slug):
        k = slug[:3]
        while k in split and len(slug) > len(k):
            k = slug[: len(k) + 1]
        return k

    while True:
        groups = collections.defaultdict(dict)
        for s, r in records.items():
            groups[key(s)][s] = r
        big = [k for k, g in groups.items() if len(g) > SHARD_MAX and any(len(s) > len(k) for s in g)]
        if not big:
            return groups, sorted(split)
        split.update(big)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--places', required=True, help="the place index (places.py's out/places)")
    ap.add_argument('--data', required=True, help='the map data (discover/, routes/, pois/), as public/data')
    ap.add_argument('--out', required=True, help='writes <out>/places/overview/')
    ap.add_argument('--upload', action='store_true')
    a = ap.parse_args()

    places = read_places(a.places)
    slugs = sorted(places)
    log('places:', len(slugs))
    near = near_towns(slugs, places)
    log('near:', len(near))
    kinds = kind_counts(slugs, places, os.path.join(a.data, 'pois'))
    log('kinds:', len(kinds))
    trips = day_trips(slugs, places, os.path.join(a.data, 'discover'))
    log('trips:', len(trips))
    routes = routes_near(slugs, places, os.path.join(a.data, 'routes'))
    log('routes:', len(routes))

    records = {}
    for s in slugs:
        r = {}
        if s in near:
            r['near'] = near[s]
        if kinds.get(s):
            r['kinds'], r['km'] = [list(k) for k in kinds[s][0]], kinds[s][1]
        if trips.get(s):
            r['trips'] = trips[s]
        if routes.get(s):
            r['routes'] = routes[s]
        if r:
            records[s] = r
    groups, split = shard(records)
    out = os.path.join(a.out, 'places', 'overview')
    os.makedirs(out, exist_ok=True)
    for f in os.listdir(out):
        os.remove(os.path.join(out, f))
    for k, g in groups.items():
        with open(os.path.join(out, k + '.json'), 'w') as fh:
            json.dump(g, fh, ensure_ascii=False, separators=(',', ':'))
    with open(os.path.join(out, 'meta.json'), 'w') as fh:
        json.dump({'build': time.strftime('%Y%m%d%H%M'), 'places': len(records), 'split': split}, fh)
    log('wrote', len(records), 'records in', len(groups), 'shards to', out)
    if a.upload:
        upload(a.out)


def upload(root: str):
    """<root>/places/overview to R2: new and changed files, meta.json last, then the files gone."""
    import concurrent.futures as cf
    import hashlib

    from places import r2

    s3, bucket = r2()
    existing = {}
    for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix='places/overview/'):
        for o in page.get('Contents', []):
            existing[o['Key']] = o['ETag'].strip('"')
    d = os.path.join(root, 'places', 'overview')
    local = {f'places/overview/{f}': os.path.join(d, f) for f in os.listdir(d)}

    def put(key: str):
        body = open(local[key], 'rb').read()
        if existing.get(key) == hashlib.md5(body).hexdigest():
            return 0
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType='application/json', CacheControl='public, max-age=86400')
        return 1

    meta = 'places/overview/meta.json'
    with cf.ThreadPoolExecutor(16) as pool:
        n = sum(pool.map(put, sorted(k for k in local if k != meta)))
    n += put(meta)
    gone = [k for k in existing if k not in local]
    for i in range(0, len(gone), 1000):
        s3.delete_objects(Bucket=bucket, Delete={'Objects': [{'Key': k} for k in gone[i : i + 1000]]})
    log('uploaded', n, 'changed of', len(local), 'deleted', len(gone))


if __name__ == '__main__':
    main()
