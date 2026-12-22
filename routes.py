#!/usr/bin/env python3
"""
Signed routes from OpenStreetMap (ROUTES.md): the waymarked hiking, cycling, MTB, running, riding,
skating and winter routes mappers have recorded as route relations, each built from its member ways
into lines, with its length, ascent and descent (AWS Terrain Tiles), surfaces, difficulty, estimated
time, what's along the way and how to get to its start. Network segments and broken relations are
left out (ROUTES.md, "What to leave out"). Writes, under routes/ (FORMAT.md):

  index.json                    the build, the extract's date, the cells, counts
  <build>/cell/<x>-<y>.json     the routes touching a z10 tile: what a list's card shows, and the line
                                within the tile for the map
  <build>/detail/<n>.bin        the routes' details (full line, elevation profile, along the way): gzipped
                                JSON records, each read by byte range (its summary says where)

and into --report, to look over: routes-places.txt (the routes near a few test places) and
routes-dropped.tsv (what's left out and why).

  python routes.py --pbf ../.cache/tiles/europe_germany.osm.pbf --out ../public/data
  python routes.py --pbf ../.cache/tiles/europe_ch-li.osm.pbf --out ../public/data --countries CH,LI   (one country group's build)

Three passes over the extract: the route relations, then only their member ways, then only those ways'
nodes, each filtered by ID in C++ (a location index of all nodes, filled and looked up for every way,
takes hours for Germany); and one over the nodes for the places along the routes. Terrain tiles are
downloaded once into cache/terrarium.
"""
import argparse
import array
import collections
import concurrent.futures as cf
import gzip
import io
import json
import math
import os
import subprocess
import re
import resource
import shutil
import sys
import time
import urllib.request

import numpy as np
import osmium
from PIL import Image

# route=* of the relations taken, and the panel's activity each belongs to
ACTIVITY = {
    'hiking': 'hiking', 'foot': 'hiking', 'walking': 'hiking', 'nordic_walking': 'hiking',
    'running': 'running', 'fitness_trail': 'running',
    'bicycle': 'cycling', 'mtb': 'mtb', 'horse': 'horse', 'inline_skates': 'skating',
    'ski': 'winter', 'piste': 'winter',
}
# the relation's tags kept
KEEP = ['type', 'route', 'route_master', 'name', 'name:de', 'name:en', 'name:fr', 'name:it', 'ref', 'from', 'to', 'network', 'operator',
        'osmc:symbol', 'colour', 'symbol', 'network:type', 'roundtrip', 'distance', 'state', 'wikidata', 'wikipedia',
        'website', 'description', 'description:de', 'description:en', 'description:fr', 'description:it']
# the member ways' tags kept (surface mix, way types, difficulty)
WAY_KEEP = ['highway', 'surface', 'tracktype', 'smoothness', 'sac_scale', 'mtb:scale']
# roles of a route's main line; `backward` ones are the other way along one-way sections, drawn but not
# followed by the line; the rest (alternative, excursion, approach, connection, made-up ones) are side lines
MAIN_ROLES = {'', 'main', 'route', 'forward'}
PAVED = {'asphalt', 'paved', 'concrete', 'concrete:plates', 'concrete:lanes', 'paving_stones', 'sett', 'cobblestone',
         'unhewn_cobblestone', 'chipseal', 'metal', 'wood'}
UNPAVED = {'unpaved', 'compacted', 'fine_gravel', 'gravel', 'pebblestone', 'ground', 'dirt', 'earth', 'grass', 'mud',
           'sand', 'rock', 'woodchips', 'grass_paver', 'stone'}
SAC = ['hiking', 'mountain_hiking', 'demanding_mountain_hiking', 'alpine_hiking', 'demanding_alpine_hiking',
       'difficult_alpine_hiking']
# way types by highway=*
WAY_TYPE = {'path': 'path', 'footway': 'path', 'bridleway': 'path', 'steps': 'path', 'pedestrian': 'path',
            'cycleway': 'cycleway', 'track': 'track',
            'residential': 'street', 'living_street': 'street', 'service': 'street', 'unclassified': 'street',
            'tertiary': 'road', 'secondary': 'road', 'primary': 'road', 'trunk': 'road',
            'tertiary_link': 'road', 'secondary_link': 'road', 'primary_link': 'road'}
# what's along the way (within ALONG_M) and at the start (GETTING_THERE: kind and how far), from nodes
POI_TAGS = [('tourism', 'viewpoint'), ('natural', 'peak'), ('amenity', 'shelter'), ('tourism', 'alpine_hut'),
            ('tourism', 'wilderness_hut'), ('amenity', 'drinking_water'), ('amenity', 'toilets'), ('amenity', 'cafe'),
            ('amenity', 'restaurant'), ('amenity', 'biergarten'), ('tourism', 'attraction'), ('tourism', 'museum'),
            ('historic', 'castle'), ('historic', 'ruins'), ('historic', 'monument'), ('railway', 'station'),
            ('railway', 'halt'), ('highway', 'bus_stop'), ('amenity', 'parking')]
POI_KIND = {'viewpoint': 'viewpoint', 'peak': 'peak', 'shelter': 'shelter', 'alpine_hut': 'hut', 'wilderness_hut': 'hut',
            'drinking_water': 'water', 'toilets': 'toilets', 'cafe': 'food', 'restaurant': 'food', 'biergarten': 'food',
            'attraction': 'sight', 'museum': 'sight', 'castle': 'sight', 'ruins': 'sight', 'monument': 'sight',
            'station': 'station', 'halt': 'station', 'bus_stop': 'bus_stop', 'parking': 'parking'}
ALONG = {'viewpoint', 'peak', 'shelter', 'hut', 'water', 'toilets', 'food', 'sight'}
GETTING_THERE = {'station': 1000, 'bus_stop': 500, 'parking': 500}
ALONG_M = 100
ALONG_MAX = 60
# lines: the details' at 5 m, the map's at 20 m, the card's preview at most this many points
DETAIL_M = 5
MAP_M = 20
PREVIEW_POINTS = 64
# elevation: Terrain Tiles at this zoom (~24 m pixels at 52° N; the sources are ~10–30 m), sampled every
# SAMPLE_M, smoothed over SMOOTH samples, climbs counted past HYSTERESIS_M; the profile every PROFILE_M
TERRAIN_ZOOM = 12
TERRARIUM = 'https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png'
SAMPLE_M = 25
SMOOTH = 5
HYSTERESIS_M = 3
PROFILE_M = 100
CELL_ZOOM = 10
DETAIL_SHARDS = 64
# what's left out: gaps over this, shorter routes, signpost-to-signpost sections ("A - B") under SEGMENT_M
MAX_GAP_M = 1000
# ... and over this share of its length: a 5 km hole in a 300 km trail is a mapping slip, in a loop of 10 km a broken relation
MAX_GAP_SHARE = 0.02
MIN_LENGTH_M = 1000
SEGMENT_M = 3000
SEGMENT_NAME = re.compile(r'^[^-–]{2,} [-–] [^-–]{2,}$')
# whole networks mapped as one relation (a county's cycle network): by name (Radverkehrsnetz, Wegenetz,
# MTB Netz), or in more pieces than a route has
NETWORK_NAME = re.compile(r'(?i)\w*netz\b|\bnetwork\b')
MAX_PIECES = 100
# the places whose routes are listed in routes-places.txt (name, lat, lon), and how far around them
TEST_PLACES = [('Werder (Havel)', 52.3786, 12.9356), ('Potsdam', 52.3989, 13.0657), ('Berlin-Mitte', 52.5200, 13.4050),
               ('Leipzig', 51.3397, 12.3731), ('Garmisch-Partenkirchen', 47.4917, 11.0955), ('Grömitz', 54.1488, 10.9578)]
NEAR_M = 3000
R = 6371008.8
E5 = 1e5


def log(*a):
    print(f'[{time.strftime("%H:%M:%S")}]', *a, flush=True)


def rss_mb() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 1e6 if sys.platform == 'darwin' else r / 1e3


def metres(xy: np.ndarray, lat0: float) -> np.ndarray:
    """(lon, lat) degrees as metres east and north, flat around lat0."""
    k = math.pi / 180 * R
    return np.column_stack((xy[:, 0] * k * math.cos(math.radians(lat0)), xy[:, 1] * k))


def cumulative(xy: np.ndarray) -> np.ndarray:
    """Distance (m) from the first point at each point of a line of (lon, lat)."""
    p = metres(xy, float(xy[:, 1].mean()))
    return np.concatenate(([0.0], np.cumsum(np.hypot(*np.diff(p, axis=0).T))))


def simplify(xy: np.ndarray, tol: float) -> np.ndarray:
    """Douglas-Peucker at tol metres: the points kept."""
    n = len(xy)
    if n <= 2:
        return xy
    p = metres(xy, float(xy[:, 1].mean()))
    keep = np.zeros(n, bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        d = p[b] - p[a]
        seg = p[a + 1:b] - p[a]
        norm = math.hypot(d[0], d[1])
        dist = np.abs(seg[:, 0] * d[1] - seg[:, 1] * d[0]) / norm if norm > 0 else np.hypot(seg[:, 0], seg[:, 1])
        i = int(dist.argmax())
        if dist[i] > tol:
            keep[a + 1 + i] = True
            stack += [(a, a + 1 + i), (a + 1 + i, b)]
    return xy[keep]


def encode(xy: np.ndarray) -> list[int]:
    """A line as integers: lon, lat of the first point (1e-5 degrees, ~1 m), then the differences."""
    q = np.round(xy * E5).astype(np.int64)
    return np.vstack((q[:1], np.diff(q, axis=0))).ravel().tolist()


def dist_m(lon1, lat1, lon2, lat2) -> float:
    k = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lon2 - lon1) * k, lat2 - lat1) * math.pi / 180 * R


def tile_xy(lon, lat, z):
    """A point's position (also arrays) in tiles of zoom z: the tile is the integer part."""
    s = np.sin(np.radians(np.clip(lat, -85, 85)))
    n = 2 ** z
    return (np.asarray(lon) + 180) / 360 * n, (0.5 - np.log((1 + s) / (1 - s)) / (4 * math.pi)) * n


def read_relations(pbf: str):
    """The route relations of the activities, and superroutes and route masters over them."""
    routes, parents = {}, {}
    for r in osmium.FileProcessor(pbf, osmium.osm.RELATION):
        t = r.tags
        kind = t.get('type')
        route = t.get('route') or t.get('route_master')
        if route not in ACTIVITY or kind not in ('route', 'superroute', 'route_master'):
            continue
        rec = {'id': r.id, 'tags': {k: t[k] for k in KEEP if k in t},
               'members': [(m.type, m.ref, m.role) for m in r.members]}
        (routes if kind == 'route' else parents)[r.id] = rec
    return routes, parents


class Ways:
    """The member ways read: their points (lon, lat), end nodes, tags and length."""

    def __init__(self):
        self.pts: dict[int, np.ndarray] = {}
        self.ends: dict[int, tuple[int, int]] = {}
        self.tags: dict[int, dict] = {}
        self.length: dict[int, float] = {}

    def read(self, pbf: str, ids: set[int]):
        refs = array.array('q')
        offsets = [0]
        wids = []
        for w in osmium.FileProcessor(pbf, osmium.osm.WAY).with_filter(osmium.filter.IdFilter(ids).enable_for(osmium.osm.WAY)):
            refs.extend(n.ref for n in w.nodes)
            offsets.append(len(refs))
            wids.append(w.id)
            self.ends[w.id] = (w.nodes[0].ref, w.nodes[-1].ref)
            self.tags[w.id] = {k: w.tags[k] for k in WAY_KEEP if k in w.tags}
        log(f'  {len(wids)} ways, {len(refs)} node references')
        need = np.unique(np.frombuffer(refs, dtype=np.int64))
        nid, nxy = array.array('q'), array.array('i')
        for n in osmium.FileProcessor(pbf, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(need.tolist()).enable_for(osmium.osm.NODE)):
            nid.append(n.id)
            nxy.append(n.location.x)
            nxy.append(n.location.y)
        log(f'  {len(nid)} of {len(need)} nodes')
        nid_a = np.frombuffer(nid, dtype=np.int64)
        order = np.argsort(nid_a)
        nid_a = nid_a[order]
        nxy_a = np.frombuffer(nxy, dtype=np.int32).reshape(-1, 2)[order]
        refs_a = np.frombuffer(refs, dtype=np.int64)
        pos = np.minimum(np.searchsorted(nid_a, refs_a), len(nid_a) - 1)
        found = nid_a[pos] == refs_a
        for i, wid in enumerate(wids):
            s = slice(offsets[i], offsets[i + 1])
            xy = nxy_a[pos[s][found[s]]] / 1e7
            if len(xy) < 2:
                del self.ends[wid], self.tags[wid]
                continue
            self.pts[wid] = xy
            self.length[wid] = float(cumulative(xy)[-1])


def read_pois(pbf: str):
    """The places along routes and at their starts, from nodes: (lon, lat), and (kind, name, ele) each."""
    xy, info = [], []
    for n in osmium.FileProcessor(pbf, osmium.osm.NODE).with_filter(osmium.filter.TagFilter(*POI_TAGS)):
        t = n.tags
        kind = next((POI_KIND[v] for k, v in POI_TAGS if t.get(k) == v), None)
        name = t.get('name')
        if not kind or (kind == 'peak' and not name):
            continue
        xy.append((n.location.lon, n.location.lat))
        info.append((kind, name, t.get('ele') if kind == 'peak' else None))
    return np.array(xy, dtype=np.float64).reshape(-1, 2), info


class PoiGrid:
    """POIs in cells of ~200 m, for what lies near a line."""
    LAT = 0.002
    LON = 0.0032

    def __init__(self, xy: np.ndarray):
        self.cells = collections.defaultdict(list)
        for i, (lon, lat) in enumerate(xy):
            self.cells[(int(lon // self.LON), int(lat // self.LAT))].append(i)

    def near(self, lon: float, lat: float, rx: int = 1, ry: int = 1):
        cx, cy = int(lon // self.LON), int(lat // self.LAT)
        for dx in range(-rx, rx + 1):
            for dy in range(-ry, ry + 1):
                yield from self.cells.get((cx + dx, cy + dy), ())


class Terrain:
    """Elevation from Terrain Tiles (Terrarium PNGs), downloaded into a cache and sampled bilinearly."""

    def __init__(self, cache: str):
        self.dir = os.path.join(cache, 'terrarium', str(TERRAIN_ZOOM))
        self.tiles: dict[tuple[int, int], np.ndarray | None] = {}

    def path(self, x: int, y: int) -> str:
        return os.path.join(self.dir, str(x), f'{y}.png')

    def fetch(self, needed: set[tuple[int, int]]):
        missing = [t for t in needed if not os.path.exists(self.path(*t))]
        log(f'  terrain: {len(needed)} tiles, {len(missing)} to download')

        def get(t):
            p = self.path(*t)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            for attempt in range(5):
                try:
                    with urllib.request.urlopen(TERRARIUM.format(z=TERRAIN_ZOOM, x=t[0], y=t[1]), timeout=60) as res:
                        data = res.read()
                    with open(p + '.part', 'wb') as fh:
                        fh.write(data)
                    os.replace(p + '.part', p)
                    return
                except OSError as e:
                    if getattr(e, 'code', None) in (403, 404):
                        open(p, 'wb').close()  # no tile there: an empty file, read as sea level
                        return
                    if attempt == 4:
                        raise
                    time.sleep(2 * (attempt + 1))

        with cf.ThreadPoolExecutor(16) as pool:
            for i, _ in enumerate(pool.map(get, missing)):
                if i and i % 1000 == 0:
                    log(f'    {i} downloaded')

    def tile(self, x: int, y: int) -> np.ndarray | None:
        if (x, y) not in self.tiles:
            if len(self.tiles) > 3000:
                self.tiles.clear()
            p = self.path(x, y)
            if not os.path.getsize(p):
                self.tiles[(x, y)] = None
            else:
                rgb = np.asarray(Image.open(p).convert('RGB'), dtype=np.float32)
                self.tiles[(x, y)] = rgb[:, :, 0] * 256 + rgb[:, :, 1] + rgb[:, :, 2] / 256 - 32768
        return self.tiles[(x, y)]

    def sample(self, lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
        fx, fy = tile_xy(lon, lat, TERRAIN_ZOOM)
        out = np.zeros(len(lon), dtype=np.float32)
        tx, ty = np.floor(fx).astype(int), np.floor(fy).astype(int)
        for key in set(zip(tx.tolist(), ty.tolist())):
            sel = (tx == key[0]) & (ty == key[1])
            h = self.tile(*key)
            if h is None:
                continue
            # pixel centres; at a tile's edge its last pixels (the neighbour isn't read for that)
            px = np.clip((fx[sel] - key[0]) * 256 - 0.5, 0, 254.999)
            py = np.clip((fy[sel] - key[1]) * 256 - 0.5, 0, 254.999)
            x0, y0 = px.astype(int), py.astype(int)
            ax, ay = px - x0, py - y0
            out[sel] = (h[y0, x0] * (1 - ax) * (1 - ay) + h[y0, x0 + 1] * ax * (1 - ay)
                        + h[y0 + 1, x0] * (1 - ax) * ay + h[y0 + 1, x0 + 1] * ax * ay)
        return out


def chains(ws: list[int], ways: Ways) -> list[np.ndarray]:
    """Member ways joined into lines where they share an end node: in their order in the relation where
    that works, then whatever pieces still meet."""
    segs: list[dict] = []
    for w in ws:
        a, b = ways.ends[w]
        s = segs[-1] if segs else None
        if s and len(s['ways']) == 1 and s['start'] in (a, b) and s['end'] not in (a, b):
            # the first way of a piece may run the other way
            s['ways'][0] = (s['ways'][0][0], not s['ways'][0][1])
            s['start'], s['end'] = s['end'], s['start']
        if s and s['end'] == a:
            s['ways'].append((w, False))
            s['end'] = b
        elif s and s['end'] == b:
            s['ways'].append((w, True))
            s['end'] = a
        else:
            segs.append({'ways': [(w, False)], 'start': a, 'end': b})

    def flip(s):
        return {'ways': [(w, not r) for w, r in reversed(s['ways'])], 'start': s['end'], 'end': s['start']}

    merged = True
    while merged and 1 < len(segs) <= 300:
        merged = False
        for i in range(len(segs)):
            for j in range(len(segs)):
                s, t = segs[i], segs[j]
                if i == j or s['start'] == s['end'] or t['start'] == t['end']:
                    continue
                if s['end'] == t['end']:
                    t = flip(t)
                elif s['start'] == t['start']:
                    s = flip(s)
                elif s['start'] == t['end']:
                    s, t = t, s
                if s['end'] == t['start']:
                    segs[i] = {'ways': s['ways'] + t['ways'], 'start': s['start'], 'end': t['end']}
                    del segs[j]
                    merged = True
                    break
            if merged:
                break
    lines = []
    for s in segs:
        parts = [ways.pts[w][::-1] if r else ways.pts[w] for w, r in s['ways']]
        lines.append(np.vstack([parts[0]] + [p[1:] for p in parts[1:]]))
    return lines


def in_order(lines: list[np.ndarray]) -> list[np.ndarray]:
    """The pieces of a line in the order they're followed: from the loose end farthest from the other
    pieces, each next the nearest piece left, turned to start at its nearer end."""
    if len(lines) < 2:
        return lines
    flat = lambda l, k: (l[:, 0] * k, l[:, 1])
    k = math.cos(math.radians(float(lines[0][0, 1])))

    def gap(p, others):
        return min(float(np.min(np.hypot(o[:, 0] * k - p[0] * k, o[:, 1] - p[1]))) for o in others)

    # the start: of all pieces' ends, the one farthest from every other piece
    best = max(((i, e) for i in range(len(lines)) for e in (0, -1)),
               key=lambda ie: gap(lines[ie[0]][ie[1]], [l for j, l in enumerate(lines) if j != ie[0]]))
    first = lines[best[0]] if best[1] == 0 else lines[best[0]][::-1]
    out, left = [first], [l for j, l in enumerate(lines) if j != best[0]]
    while left:
        end = out[-1][-1]
        d = [(min(math.hypot((l[0, 0] - end[0]) * k, l[0, 1] - end[1]), math.hypot((l[-1, 0] - end[0]) * k, l[-1, 1] - end[1])), j) for j, l in enumerate(left)]
        _, j = min(d)
        l = left.pop(j)
        out.append(l if math.hypot((l[0, 0] - end[0]) * k, l[0, 1] - end[1]) <= math.hypot((l[-1, 0] - end[0]) * k, l[-1, 1] - end[1]) else l[::-1])
    return out


def largest_gap(lines: list[np.ndarray]) -> float:
    """How far a piece is from the others, at most: from the nearer of its ends to any point of another
    piece (a branch meets the line in its middle, not at an end)."""
    if len(lines) < 2:
        return 0.0
    if len(lines) > 200:
        return float('inf')
    gap = 0.0
    for i, l in enumerate(lines):
        others = np.vstack([o for j, o in enumerate(lines) if j != i])
        e = np.array([l[0], l[-1]])
        k = math.cos(math.radians(float(e[0, 1])))
        d = np.hypot((others[None, :, 0] - e[:, None, 0]) * k, others[None, :, 1] - e[:, None, 1]).min() * math.pi / 180 * R
        gap = max(gap, float(d))
    return gap


def listed(rec: dict) -> bool:
    """Whether a route can be listed, from its tags alone (ROUTES.md, "What to leave out")."""
    t = rec['tags']
    if t.get('state') == 'proposed' or t.get('network:type') == 'node_network':
        return False
    return bool(t.get('name') or t.get('ref'))


def ascent(e: np.ndarray) -> tuple[int, int]:
    """Climb and descent (m) of a smoothed profile, counted past the hysteresis so noise doesn't add up."""
    up = down = 0.0
    ref = float(e[0]) if len(e) else 0.0
    for v in e.tolist():
        if v > ref + HYSTERESIS_M:
            up += v - ref
            ref = v
        elif v < ref - HYSTERESIS_M:
            down += ref - v
            ref = v
    return round(up), round(down)


def difficulty(activity: str, km: float, up: int, sac: int, mtb: int, unpaved: float) -> str:
    """easy, moderate or hard: hiking by sac_scale and climb, MTB by mtb:scale, cycling by climb and
    surface, the others by length (rules of thumb, ROUTES.md)."""
    per_km = up / km if km else 0
    if activity == 'hiking':
        if sac >= 2 or per_km > 50 or km > 25 or up > 1000:
            return 'hard'
        if sac == 1 or per_km > 25 or km > 12 or up > 400:
            return 'moderate'
        return 'easy'
    if activity == 'mtb':
        if mtb >= 3 or per_km > 30 or up > 1200:
            return 'hard'
        if mtb == 2 or per_km > 15 or km > 40:
            return 'moderate'
        return 'easy'
    if activity == 'cycling':
        if per_km > 15 or km > 100 or up > 1500:
            return 'hard'
        if per_km > 8 or km > 50 or unpaved > 0.5:
            return 'moderate'
        return 'easy'
    if activity == 'running':
        return 'hard' if km > 15 else 'moderate' if km > 8 else 'easy'
    return 'hard' if km > 40 else 'moderate' if km > 15 else 'easy'


def minutes(activity: str, km: float, up: int, down: int) -> int | None:
    """Estimated time: hiking by DIN 33466 (4 km/h, 300 m up and 500 m down an hour, the longer of the
    two plus half the shorter), the others at a touring speed with the climb added. Running: none (the
    client applies the runner's pace)."""
    if activity == 'hiking':
        h, v = km / 4, up / 300 + down / 500
        return round((max(h, v) + min(h, v) / 2) * 60)
    speed, climb = {'cycling': (16, 600), 'mtb': (12, 400), 'horse': (7, 400), 'skating': (15, 400),
                    'winter': (8, 300)}.get(activity, (0, 0))
    return round((km / speed + up / climb) * 60) if speed else None


def symbol(t: dict) -> dict | None:
    """The trail symbol as osmc:symbol has it (waycolor:background:foreground:text:textcolor), or the colour."""
    s = t.get('osmc:symbol')
    if s:
        parts = s.split(':')
        out = {'way': parts[0]}
        for i, k in enumerate(('bg', 'fg', 'text', 'textColor'), 1):
            if len(parts) > i and parts[i]:
                out[k] = parts[i]
        return out
    return {'way': t['colour']} if t.get('colour') else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pbf', required=True)
    ap.add_argument('--out', default='out', help='writes <out>/routes/ (../public/data for the dev server)')
    ap.add_argument('--cache', default='cache', help='terrain tiles are kept here')
    ap.add_argument('--report', default='out', help='routes-places.txt and routes-dropped.tsv go here')
    ap.add_argument('--countries', help='CH,LI: one country group\'s build, added to the published index (scripts/compose-index.ts)')
    args = ap.parse_args()
    os.makedirs(args.report, exist_ok=True)
    t0 = time.time()

    reader = osmium.io.Reader(args.pbf, osmium.osm.osm_entity_bits.NOTHING)
    extract_date = reader.header().get('osmosis_replication_timestamp') or ''
    reader.close()

    log('pass 1: relations')
    routes, parents = read_relations(args.pbf)
    take = {i: r for i, r in routes.items() if listed(r)}
    # a route made of routes (its stages as members, not ways): their ways, in order
    def expand(members, seen):
        for typ, ref, role in members:
            if typ == 'r' and ref in routes and ref not in seen:
                seen.add(ref)
                yield from expand(routes[ref]['members'], seen)
            elif typ == 'w':
                yield typ, ref, role
    for r in take.values():
        if any(typ == 'r' and ref in routes for typ, ref, _ in r['members']):
            r['members'] = list(expand(r['members'], {r['id']}))
    ids = {ref for r in take.values() for typ, ref, _ in r['members'] if typ == 'w'}
    log(f'  {len(routes)} routes ({len(take)} named and not node-network links), {len(parents)} superroutes, {len(ids)} member ways')

    log('pass 2: member ways with their nodes')
    ways = Ways()
    ways.read(args.pbf, ids)
    log(f'  peak {rss_mb():.0f} MB')

    log('pass 3: places along the way')
    poi_xy, poi_info = read_pois(args.pbf)
    pois = PoiGrid(poi_xy)
    log(f'  {len(poi_info)} places')

    # the parents: a route is "part of" the topmost one
    parent_of = {}
    for p in parents.values():
        for typ, ref, _ in p['members']:
            if typ == 'r':
                parent_of.setdefault(ref, p['id'])

    def top(rid):
        seen = set()
        while rid in parent_of and rid not in seen:
            seen.add(rid)
            rid = parent_of[rid]
        return rid

    log('building routes')
    built = []
    dropped = collections.Counter()
    # what's left out and why (routes-dropped.tsv), to look over
    rejected = []
    for rec in take.values():
        t = rec['tags']
        main_ws, back_ws, side_ws, missing = [], [], [], 0
        for typ, ref, role in rec['members']:
            if typ != 'w':
                continue
            if ref not in ways.pts:
                missing += 1
                continue
            (main_ws if role in MAIN_ROLES else back_ws if role == 'backward' else side_ws).append(ref)
        name = t.get('name') or t['ref']
        if not main_ws:
            dropped['empty'] += 1
            rejected.append((rec['id'], 'empty', name, 0, 0))
            continue
        length = sum(ways.length[w] for w in main_ws) + sum(ways.length[w] for w in back_ws) / 2
        if length < MIN_LENGTH_M:
            dropped['short'] += 1
            rejected.append((rec['id'], 'short', name, length, 0))
            continue
        lines = chains(main_ws, ways)
        closed = len(lines) == 1 and bool(np.allclose(lines[0][0], lines[0][-1]))
        if length < SEGMENT_M and SEGMENT_NAME.match(name) and not closed and t.get('roundtrip') != 'yes':
            dropped['segment'] += 1
            rejected.append((rec['id'], 'segment', name, length, 0))
            continue
        if NETWORK_NAME.search(name) or len(lines) > MAX_PIECES:
            dropped['network'] += 1
            rejected.append((rec['id'], 'network', name, length, 0))
            continue
        gap = largest_gap(lines)
        if gap > max(MAX_GAP_M, MAX_GAP_SHARE * length):
            dropped['gap'] += 1
            rejected.append((rec['id'], 'gap', name, length, gap))
            continue
        # the pieces in the order they're followed
        lines = in_order(lines)
        built.append({'rec': rec, 'lines': lines, 'back': [ways.pts[w] for w in back_ws], 'side': [ways.pts[w] for w in side_ws],
                      'main_ws': main_ws, 'length': length, 'loop': closed or t.get('roundtrip') == 'yes', 'continues': missing > 0})
    log(f'  {len(built)} routes; left out: {dict(dropped)}')
    with open(os.path.join(args.report, 'routes-dropped.tsv'), 'w') as fh:
        fh.write('id\treason\tname\tlength_m\tgap_m\n')
        for rid, why, rname, l, g in sorted(rejected, key=lambda e: (e[1], -e[3])):
            fh.write(f'{rid}\t{why}\t{rname}\t{round(l)}\t{round(g) if g != float("inf") else "many"}\n')

    log('elevation')
    terrain = Terrain(args.cache)
    needed = set()
    for b in built:
        b['samples'] = []
        for line in b['lines']:
            d = cumulative(line)
            at = np.arange(0, d[-1] + SAMPLE_M / 2, SAMPLE_M) if d[-1] > 0 else np.array([0.0])
            lon, lat = np.interp(at, d, line[:, 0]), np.interp(at, d, line[:, 1])
            b['samples'].append((at, lon, lat))
            fx, fy = tile_xy(lon, lat, TERRAIN_ZOOM)
            needed.update(zip(np.floor(fx).astype(int).tolist(), np.floor(fy).astype(int).tolist()))
    terrain.fetch(needed)
    # in the order of their first terrain tile, so the tiles decoded in memory are used again
    first = lambda b: tuple(np.floor(tile_xy(*b['lines'][0][0], TERRAIN_ZOOM)).astype(int).tolist())
    for n, b in enumerate(sorted(built, key=first)):
        profile, offset = [], 0.0
        up = down = 0
        hi, lo = -1e9, 1e9
        step = max(1, PROFILE_M // SAMPLE_M)
        for at, lon, lat in b['samples']:
            e = terrain.sample(lon, lat)
            if len(e) >= SMOOTH:
                e = np.convolve(np.pad(e, SMOOTH // 2, mode='edge'), np.ones(SMOOTH) / SMOOTH, mode='valid')
            u, d = ascent(e)
            up, down = up + u, down + d
            hi, lo = max(hi, float(e.max())), min(lo, float(e.min()))
            profile.append({'from': round(offset), 'ele': np.round(e[::step]).astype(int).tolist()})
            offset += float(at[-1])
        b.update(up=up, down=down, high=round(hi), low=round(lo), profile=profile)
        if n and n % 10000 == 0:
            log(f'  {n} routes')
    log(f'  peak {rss_mb():.0f} MB')

    log('surfaces, difficulty, along the way')
    for b in built:
        t = b['rec']['tags']
        activity = ACTIVITY[t['route']]
        mix, kinds = collections.Counter(), collections.Counter()
        sac = mtb = -1
        for w in b['main_ws']:
            wt, l = ways.tags[w], ways.length[w]
            s = wt.get('surface')
            if s in PAVED or (not s and wt.get('tracktype') == 'grade1'):
                mix['paved'] += l
            elif s in UNPAVED or (not s and wt.get('tracktype')):
                mix['unpaved'] += l
            else:
                mix['unknown'] += l
            kinds[WAY_TYPE.get(wt.get('highway', ''), 'other')] += l
            # the hardest grade over at least 100 m (a single steep step isn't the route)
            if wt.get('sac_scale') in SAC and l >= 100:
                sac = max(sac, SAC.index(wt['sac_scale']))
            try:
                mtb = max(mtb, int(wt.get('mtb:scale', '-1')[:1]))
            except ValueError:
                pass
        total = sum(mix.values()) or 1
        b['surface'] = {k: round(v / total, 2) for k, v in mix.items() if v / total >= 0.01}
        b['ways'] = {k: round(v / total, 2) for k, v in kinds.most_common() if v / total >= 0.01}
        km = b['length'] / 1000
        b['activity'] = activity
        b['difficulty'] = difficulty(activity, km, b['up'], sac, mtb, b['surface'].get('unpaved', 0))
        b['minutes'] = minutes(activity, km, b['up'], b['down'])
        if sac >= 0:
            b['sac'] = SAC[sac]
        if mtb >= 0:
            b['mtb'] = mtb
        # along the way: the places within ALONG_M of every other sample (50 m), by distance from the start
        along, seen, offset = [], set(), 0.0
        for at, lon, lat in b['samples']:
            for j in range(0, len(at), 2):
                for p in pois.near(lon[j], lat[j]):
                    if p in seen or poi_info[p][0] not in ALONG:
                        continue
                    if dist_m(lon[j], lat[j], *poi_xy[p]) <= ALONG_M:
                        seen.add(p)
                        kind, pname, ele = poi_info[p]
                        along.append({'kind': kind, 'at': round(offset + float(at[j])), **({'name': pname} if pname else {}),
                                      **({'ele': ele} if ele else {}), 'pos': encode(poi_xy[p][None])})
            offset += float(at[-1])
        along.sort(key=lambda a: a['at'])
        if len(along) > ALONG_MAX:
            # too many: the named ones first, each kept set spread evenly along the whole route
            def spread(xs, n):
                return xs if len(xs) <= n else [xs[round(i * (len(xs) - 1) / (n - 1))] for i in range(n)] if n > 1 else xs[:n]
            named = [a for a in along if a.get('name')]
            unnamed = [a for a in along if not a.get('name')]
            along = sorted(spread(named, ALONG_MAX) + spread(unnamed, max(0, ALONG_MAX - len(named))), key=lambda a: a['at'])
        b['along'] = along
        # getting there: the nearest station, bus stop and parking at the start (and the end of an A → B route)
        ends = [b['lines'][0][0]] + ([] if b['loop'] else [b['lines'][-1][-1]])
        b['there'] = []
        for end, (elon, elat) in enumerate(ends):
            best = {}
            for p in pois.near(elon, elat, 3, 5):
                kind = poi_info[p][0]
                if kind in GETTING_THERE:
                    d = dist_m(elon, elat, *poi_xy[p])
                    if d <= GETTING_THERE[kind] and (kind not in best or d < best[kind][0]):
                        best[kind] = (d, p)
            for kind, (d, p) in best.items():
                b['there'].append({'kind': kind, 'end': end, 'dist': round(d), **({'name': poi_info[p][1]} if poi_info[p][1] else {}),
                                   'pos': encode(poi_xy[p][None])})

    log('writing')
    build = time.strftime('%Y%m%d%H%M', time.gmtime())
    root = os.path.join(args.out, 'routes')
    os.makedirs(os.path.join(root, build, 'cell'), exist_ok=True)
    os.makedirs(os.path.join(root, build, 'detail'), exist_ok=True)
    shards = [io.BytesIO() for _ in range(DETAIL_SHARDS)]
    cells = collections.defaultdict(list)
    counts = collections.Counter()
    for b in built:
        rec, t = b['rec'], b['rec']['tags']
        rid = rec['id']
        # the card's preview: the whole route in at most PREVIEW_POINTS points, pieces too small to see dropped
        tol = 50.0
        preview = [simplify(l, tol) for l in b['lines']]
        while sum(len(p) for p in preview) > PREVIEW_POINTS and tol < 1e6:
            tol *= 1.6
            preview = [p for p in (simplify(l, tol) for l in b['lines']) if cumulative(p)[-1] > tol]
        detail = {
            'id': rid, 'lines': [encode(simplify(l, DETAIL_M)) for l in b['lines']],
            'back': [encode(simplify(l, DETAIL_M)) for l in b['back']], 'side': [encode(simplify(l, DETAIL_M)) for l in b['side']],
            'profileStep': PROFILE_M, 'profile': b['profile'], 'surface': b['surface'], 'ways': b['ways'],
            'along': b['along'], 'there': b['there'],
            **{k.replace(':', '_'): t[k] for k in ('name:de', 'name:en', 'name:fr', 'name:it', 'from', 'to', 'operator', 'website', 'wikidata', 'wikipedia',
                                                    'description', 'description:de', 'description:en', 'description:fr', 'description:it', 'distance') if k in t},
        }
        blob = gzip.compress(json.dumps(detail, ensure_ascii=False, separators=(',', ':')).encode(), 9)
        shard = rid % DETAIL_SHARDS
        offset = shards[shard].tell()
        shards[shard].write(blob)
        lons = np.concatenate([l[:, 0] for l in b['lines']])
        lats = np.concatenate([l[:, 1] for l in b['lines']])
        top_id = top(rid)
        part_of = parents[top_id]['tags'].get('name') if top_id != rid and top_id in parents else None
        sym = symbol(t)
        summary = {
            'id': rid, 'activity': b['activity'], 'route': t['route'], 'name': t.get('name') or t['ref'],
            **({'ref': t['ref']} if t.get('ref') and t.get('name') else {}),
            **({'network': t['network']} if t.get('network') else {}), **({'symbol': sym} if sym else {}),
            'length': round(b['length']), 'up': b['up'], 'down': b['down'], 'high': b['high'], 'low': b['low'],
            'loop': b['loop'], 'parts': len(b['lines']), **({'continues': True} if b['continues'] else {}),
            'difficulty': b['difficulty'], **({'minutes': b['minutes']} if b['minutes'] is not None else {}),
            **({'sac': b['sac']} if 'sac' in b else {}), **({'mtb': b['mtb']} if 'mtb' in b else {}),
            'surface': b['surface'], **({'partOf': part_of} if part_of else {}),
            'bbox': [round(float(lons.min()), 5), round(float(lats.min()), 5), round(float(lons.max()), 5), round(float(lats.max()), 5)],
            'start': encode(b['lines'][0][:1]), 'preview': [encode(p) for p in preview], 'detail': [shard, offset, len(blob)],
        }
        counts[b['activity']] += 1
        b['bbox'] = summary['bbox']
        # the cells it touches (from its samples, every 25 m), and its line within each
        touched = set()
        for _, lon, lat in b['samples']:
            fx, fy = tile_xy(lon, lat, CELL_ZOOM)
            touched.update(zip(np.floor(fx).astype(int).tolist(), np.floor(fy).astype(int).tolist()))
        map_lines = [(l, *tile_xy(l[:, 0], l[:, 1], CELL_ZOOM)) for l in (simplify(l, MAP_M) for l in b['lines'] + b['back'])]
        for cx, cy in touched:
            pieces = []
            for l, fx, fy in map_lines:
                idx = np.flatnonzero((fx >= cx - 0.02) & (fx < cx + 1.02) & (fy >= cy - 0.02) & (fy < cy + 1.02))
                if not len(idx):
                    continue
                # each run of points inside, with one more on either side so the line reaches the edge
                for run in np.split(idx, np.flatnonzero(np.diff(idx) > 1) + 1):
                    a, z = max(0, run[0] - 1), min(len(l), run[-1] + 2)
                    if z - a > 1:
                        pieces.append(encode(l[a:z]))
            if pieces:
                cells[(cx, cy)].append({**summary, 'line': pieces})
    for n, buf in enumerate(shards):
        with open(os.path.join(root, build, 'detail', f'{n}.bin'), 'wb') as fh:
            fh.write(buf.getvalue())
    for (cx, cy), rs in cells.items():
        with open(os.path.join(root, build, 'cell', f'{cx}-{cy}.json'), 'w') as fh:
            json.dump({'routes': rs}, fh, ensure_ascii=False, separators=(',', ':'))
    index = {'build': build, 'extract': os.path.basename(args.pbf), 'extractDate': extract_date, 'cellZoom': CELL_ZOOM,
             'detailShards': DETAIL_SHARDS, 'cells': sorted(f'{x}/{y}' for x, y in cells), 'counts': dict(counts),
             'attribution': '© OpenStreetMap contributors (ODbL); elevation: AWS Terrain Tiles'}
    if args.countries:
        # one country group's build (SWITZERLAND.md 5): added to the published index, the other countries' builds kept
        subprocess.run(['npx', 'tsx', os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'scripts', 'compose-index.ts'), root,
                        json.dumps(index, ensure_ascii=False), args.countries.upper()], check=True)
    else:
        with open(os.path.join(root, 'index.json'), 'w') as fh:
            json.dump(index, fh, ensure_ascii=False, separators=(',', ':'))
            fh.write('\n')
        for name in os.listdir(root):
            if name not in (build, 'index.json'):
                shutil.rmtree(os.path.join(root, name), ignore_errors=True)
    size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(os.path.join(root, build)) for f in fs)
    log(f'  {len(built)} routes {dict(counts)}, {len(cells)} cells, {size / 2 ** 20:.0f} MB in {root}/{build}')

    # the test places: the routes passing within NEAR_M, per activity, nearest first
    out = []
    for pname, lat, lon in TEST_PLACES:
        dlat = NEAR_M / R * 180 / math.pi
        dlon = dlat / math.cos(math.radians(lat))
        near = collections.defaultdict(list)
        for b in built:
            x0, y0, x1, y1 = b['bbox']
            if x1 < lon - dlon or x0 > lon + dlon or y1 < lat - dlat or y0 > lat + dlat:
                continue
            d = min(float(np.min(np.hypot((lo - lon) * math.cos(math.radians(lat)), la - lat))) for _, lo, la in b['samples']) * math.pi / 180 * R
            if d <= NEAR_M:
                near[b['activity']].append((d, b))
        out.append(f'== {pname}: ' + ', '.join(f'{a} {len(v)}' for a, v in sorted(near.items())))
        for a, v in sorted(near.items()):
            out.append(f'  -- {a}')
            for d, b in sorted(v, key=lambda e: e[0]):
                t = b['rec']['tags']
                out.append(f"    {d / 1000:4.1f} km  {(t.get('name') or t['ref'])[:48]:48} {b['length'] / 1000:6.1f} km  ↑{b['up']:<5} "
                           f"{b['difficulty']:8} {str(b['minutes']) + ' min' if b['minutes'] else '':9} {'loop' if b['loop'] else 'A→B '} "
                           f"along {len(b['along']):<3} there {','.join(sorted({x['kind'] for x in b['there']}))}")
    with open(os.path.join(args.report, 'routes-places.txt'), 'w') as fh:
        fh.write('\n'.join(out) + '\n')
    log(f'done in {time.time() - t0:.0f} s, peak {rss_mb():.0f} MB')


if __name__ == '__main__':
    main()
