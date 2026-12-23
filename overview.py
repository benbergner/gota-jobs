#!/usr/bin/env python3
"""
The place pages' overviews (SEO.md 1): what lies round each place of the place index, for its overview at
/<slug>, precomputed so that the Worker reads one small record instead of the route, spot and kind files
(its ~10 ms of CPU). Writes a build of its own, places/overview/<build>/ (FORMAT.md; never changed: the edge keeps
it for good), and places/overview/index.json naming it (a minute):

  index.json          { build, places, split, kinds }: the shards' prefixes split a letter further (as by-slug/),
                      the kinds pages' sitemap lists per language
  kinds/<lang>-<n>.txt the kinds pages search engines should index (SEO.md 4: KIND_INDEX_*), a line
                      each: slug, the place's indexed languages, the kind's preset id; 10,000 a file
  parts.txt           the districts of all towns, the liveliest first: the ones rendered ahead (scripts/prerender-places.ts)
  <prefix>.json       { slug: record } for the slugs starting with <prefix>; a record:
                        near    towns nearby (every place)
                        parts   a town's districts (places.py `up`), the liveliest first; a district's
                                neighbouring ones, the nearest first
                        kinds   the places tab's kinds round it, km the radius (GAME_COUNTRIES: pois/)
                        trips   the best day trips nearby (discover/)
                        dry     the best near ones outside (SEO.md 8.1, what to do today)
                        rain    the best near ones under a roof
                        inside  the kinds under a roof round it, as kinds
                        routes  named routes nearby (routes/)
                        q, x, w, d, img, first, people, films, set, sp, ev, old
                                about the place: its Wikidata item, Wikipedia's first sentences, the
                                article, the item's description and a picture; in GAME_COUNTRIES what
                                the game's town card says (explore/: first mention, people, works, food,
                                events, old photos)

Reads the place index (places.py's out/places, its index.json's build) and the map data's builds as deploy-data has them
(public/data: discover/, routes/, pois/, explore/), GeoNames' links to Wikidata and Wikipedia
(alternateNamesV2.zip, as places.py downloads it) and Wikidata's and Wikipedia's APIs (cached in
cache/, with explore.py's). By hand for now, after places.py or a new build of those:

  .venv/bin/python overview.py --places ../public/data/places --data ../public/data --out ../public/data
  .venv/bin/python overview.py ... --upload     # and to R2 (places/overview/ only; R2_* as places.py)
"""
import argparse
import collections
import glob
import gzip
import io
import json
import math
import os
import re
import time
import urllib.parse
import zipfile

import numpy as np

# towns nearby: this many, within this far; and the bigger towns one goes to, from further
NEAR_MAX = 10
NEAR_KM = 40
BIG_KM = 100
# a district's neighbouring districts: this many
SIBLINGS_MAX = 8
# two districts of a town of one name nearer than this are one (GeoNames has some twice)
SAME_KM = 2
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
# what to do today (SEO.md 8.1), outside and under a roof: within this far, this many (more than the page shows: it leaves out
# what's closed or out of season), of a kind at most; hours longer than this left out (a list of exceptions, which the page
# can't read anyway)
TODAY_KM = 25
# the first ones in the place itself (within this far, or as far as its kinds count: radius_for), this many
HERE_KM = 3
HERE_MAX = 3
RAIN_MAX = 6
DRY_MAX = 7
DRY_PER_KIND = {'garden': 2, 'castle': 2, 'viewpoint': 2, 'landmark': 2, 'lake': 1, 'zoo': 1, 'peak': 1, 'waterfall': 1, 'mill': 1, 'bridge': 1, 'fun': 1, 'beach': 1, 'vineyard': 1}
# closed for good, or for years (Köln's Römisch-Germanisches Museum, the Pergamonmuseum)
CLOSED = re.compile(r'(?i)^\s*(mo-su\s+)?(off|closed)\b[^;,]*$')
# a name that says no more than the kind ("Museum · Museum")
GENERIC = re.compile(r'(?i)^(museum|mus[ée]e|museo|pavill?on|aussicht(spunkt|sturm|splattform)?|viewpoint|point de vue|panorama|zoo|aquarium|burg|schloss|ch[âa]teau|castello|hallenbad|therme|park|see|lac|lago)$')
FORMER = re.compile(r'(?i)\behemal|\bformer\b|geschlossen')
RAIN_PER_KIND = {'museum': 5, 'bath': 2, 'cave': 1, 'zoo': 1}
HOURS_MAX = 90
# only what surely has a roof, by its name: a bath is mostly an open-air one, a zoo too, some museums are villages
OPEN_AIR = re.compile(r'(?i)frei(licht|land|luft)|open.?air|plein air|all.aperto|museumsdorf|dorfmuseum im freien|lehrpfad|skulpturen(park|garten|weg)|\bpfad\b|museumsbahn|feldbahn|service|club')
INDOOR_BATH = re.compile(r'(?i)therme\b|thermal|hallen-?bad|hallen-? und|schwimmhalle|aquadome')
# (either, by its name: indoors if it has hours, and none of a summer season)
MAYBE_INDOOR_BATH = re.compile(r'(?i)erlebni(s|ss)bad|freizeitbad')
SUMMER = re.compile(r'\b(Apr|May|Jun|Jul|Aug|Sep|Oct)\b')
OUTDOOR_BATH = re.compile(r'(?i)freibad|strandbad|natur|waldbad|badesee|seebad')
INDOOR_ZOO = re.compile(r'(?i)aquarium\b|sea.?life|tropen(haus|halle)|schmetterling|papiliorama|terrari|reptilien|haus des meeres|vivari')
# the kinds under a roof an overview counts beside its most frequent ones, this many
INSIDE = ['tourism/museum', 'amenity/cinema', 'amenity/theatre', 'amenity/library', 'leisure/bowling_alley', 'leisure/sports_centre/climbing', 'leisure/trampoline_park', 'leisure/sauna']
INSIDE_MAX = 5
# named routes passing within this far, this many, at most this many of an activity
ROUTES_KM = 8
ROUTES_MAX = 6
ROUTES_PER_ACTIVITY = 2
# the countries the map data (pois/, explore/, discover/, routes/) covers, as the game's (COUNTRIES.md):
# their places get the kinds and the game's town card; read from src/country.ts PLAYED (Switzerland's
# overviews had neither while this said DE, AT)
GAME_COUNTRIES = tuple(re.findall(r"'([A-Z]{2})'", re.search(r'PLAYED = new Set<string>\(\[([^\]]*)\]', open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src', 'country.ts'), encoding='utf-8').read()).group(1)))
# places per shard at most: a shard is parsed per cold request (~1 kB a place)
SHARD_MAX = 100
# the places told about (Wikipedia): every one matched in GAME_COUNTRIES (explore's towns) and the German-speaking
# countries (GeoNames' links), elsewhere towns of this many people
ABOUT_MIN_POP = 15000
# a town's people on the card at most (born, lived, died there)
PEOPLE_MAX = 8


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


# Which kinds pages (/<slug>/<kind>, POIS.md P9) are indexed: in towns of this many people and big towns' districts
# (`up`: most have no population in GeoNames), a kind with this many places round the town (its overview record's count); the same rule in src/server/page.ts.
KIND_INDEX_MIN_POP = 5000
# the languages of the overviews' Wikipedia texts and descriptions (the pages', src/i18n.ts LANGS)
ABOUT_LANGS = ('de', 'en', 'fr', 'it')
KIND_INDEX_MIN = 3
SITEMAP_URLS = 10000


def kind_lists(records: dict, places: dict) -> dict[str, list[str]]:
    """Per language the kinds pages to index: slug, languages, kind; the biggest towns first."""
    out = {'de': [], 'en': [], 'fr': [], 'it': []}
    for s in sorted(records, key=lambda s: -places[s].get('pop', 0)):
        p = places[s]
        if (p.get('pop', 0) < KIND_INDEX_MIN_POP and not p.get('up')) or not p.get('x'):
            continue
        for kind, n in records[s].get('kinds', []):
            if n >= KIND_INDEX_MIN:
                for lang in p['x'].split():
                    out[lang].append(f"{s}\t{p['x']}\t{kind}")
    return out


def read_places(root: str) -> dict[str, dict]:
    from places import build_dir

    places = {}
    for f in glob.glob(os.path.join(build_dir(root), 'by-slug', '*.json')):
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
    # the town each belongs to: itself, or the one it's a district of
    at = {s: i for i, s in enumerate(slugs)}
    town = np.array([at.get(places[s]['up']['s'], i) if places[s].get('up') else i for i, s in enumerate(slugs)])
    grid = Grid(lat, lon)
    out = {}
    for i, slug in enumerate(slugs):
        idx, d = grid.near(lat[i], lon[i], BIG_KM)
        # (a big town's district as a town of 5,000: most have no population, and got the hamlets round the town)
        own = (5000 if town[i] != i else min(pop[i], 5000)) / 2
        # (outside the place's own area: a city's districts aren't towns nearby)
        ok = (town[idx] != town[i]) & ~part[idx] & (d > radius_for(pop[i]) / 1000)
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
        out[slug] = [link_row(slugs[j], places[slugs[j]], dist[j]) for j in pick]
    return out


def link_row(slug: str, p: dict, d: float) -> dict:
    """A place as another's record links it: slug, names, country, own language, how far (km)."""
    return {'s': slug, 'n': p['n'], 'cc': p['cc'], 'd': round(float(d), 1), **{k: p[k] for k in ('en', 'de', 'fr', 'it', 'l') if p.get(k)}}


def part_name(name: str, town: str) -> str:
    """A district's name in its own town's list: "Ehrenfeld" for "Köln-Ehrenfeld", "Oerlikon" for "Zürich (Kreis 11) /
    Oerlikon", "Kreis 11" for "Zürich (Kreis 11)", "Sennhof" for "Sennhof (Winterthur)"."""
    n = name.split(' / ')[-1].strip()
    # (Frankfurt am Main's "Frankfurt-Gallus" too)
    t = f"(?:{'|'.join(re.escape(x) for x in {town, re.split(r' (?:am|an|im|in|ob|bei) | ?[(/]', town)[0]} if x)})" if town else '(?!)'
    m = re.fullmatch(rf'{t}\s*\((.+)\)', n) or re.fullmatch(rf'(.+?)\s*\({t}\)', n) or re.fullmatch(rf'{t}\s*-\s*(.+)', n)
    return m.group(1) if m else n


def town_parts(slugs: list[str], places: dict[str, dict], lively: dict[str, int]) -> tuple[dict[str, list], list[str]]:
    """The districts (SEO.md 8.1): each town's (places.py `up`), the most places of the KINDS round them first (most have
    no population), and each district's nearest others; and all of them, the liveliest first."""
    of = collections.defaultdict(list)
    for s in slugs:
        if places[s].get('up') and places[s]['up']['s'] in places:
            of[places[s]['up']['s']].append(s)
    out, every = {}, []

    def km(a: str, b: str) -> float:
        p, q = places[a], places[b]
        return math.hypot((p['lat'] - q['lat']) * 111.32, (p['lon'] - q['lon']) * 111.32 * math.cos(math.radians(p['lat'])))

    def row(s: str, town: dict, d: float) -> dict:
        r = link_row(s, places[s], d)
        for k in ('n', 'en', 'de', 'fr', 'it'):
            if k in r:
                r[k] = part_name(r[k], town.get(k) or town['n'])
        return {k: v for k, v in r.items() if k not in ('en', 'de', 'fr', 'it') or v != r['n']}

    for t, parts in of.items():
        town, kept = places[t], []
        for s in sorted(parts, key=lambda s: (-lively.get(s, 0), -places[s].get('pop', 0), s)):
            n = part_name(places[s]['n'], town['n'])
            if n != town['n'] and not any(n == m and km(s, o) < SAME_KM for o, m in kept):
                kept.append((s, n))
        every += [s for s, _ in kept]
        if kept:
            out[t] = [row(s, town, km(t, s)) for s, _ in kept]
        for s in parts:
            near = sorted((km(s, o), o) for o, n in kept if o != s and n != part_name(places[s]['n'], town['n']))[:SIBLINGS_MAX]
            if near:
                out[s] = [row(o, town, d) for d, o in near]
    return out, sorted(every, key=lambda s: (-lively.get(s, 0), -places[s].get('pop', 0), s))


def kind_counts(slugs: list[str], places: dict[str, dict], pois: str) -> dict[str, tuple[list, float, list]]:
    """The KINDS round each place in GAME_COUNTRIES (pois/<build>/p/: every place of a kind, as the kinds' pages count them)."""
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
        if p['cc'] not in GAME_COUNTRIES:
            continue
        r = radius_for(p.get('pop', 0))
        idx, _ = grid.near(p['lat'], p['lon'], r / 1000)
        if not len(idx):
            continue
        n = np.bincount(kind[idx], minlength=len(KINDS))
        top = [(KINDS[k], int(n[k])) for k in np.argsort(-n, kind='stable') if n[k]][:KINDS_MAX]
        out[slug] = (top, round(r / 1000, 1), [[k, int(n[KINDS.index(k)])] for k in INSIDE if n[KINDS.index(k)]][:INSIDE_MAX])
    return out


def under_roof(s: dict) -> bool:
    """Whether a day trip is surely one for a rainy day: a museum but an open-air one, a bath or zoo named as indoors, a cave with hours."""
    name, hours = s['name'], (s.get('tags') or {}).get('opening_hours')
    if OPEN_AIR.search(name):
        return False
    if s['kind'] == 'museum':
        return True
    if s['kind'] == 'bath':
        surely = INDOOR_BATH.search(name) or (MAYBE_INDOOR_BATH.search(name) and hours and not SUMMER.search(hours))
        return bool(surely) and not OUTDOOR_BATH.search(name)
    if s['kind'] == 'zoo':
        return bool(INDOOR_ZOO.search(name))
    return s['kind'] == 'cave' and bool(hours)


def named_spots(discover: str) -> list[dict]:
    """Every named day trip (discover/) but those closed for good."""
    spots = {}
    for f in (f for build in index_builds(gz_json(os.path.join(discover, 'index.json'))) for f in glob.glob(os.path.join(discover, build, 'cell', '*.json'))):
        for s in gz_json(f)['spots']:
            if s.get('name') and not FORMER.search(s['name']) and not CLOSED.match((s.get('tags') or {}).get('opening_hours', '')):
                spots[s['id']] = s
    return list(spots.values())


def day_trips(slugs: list[str], places: dict[str, dict], spots: list[dict], km: float = TRIPS_KM, most: int = TRIPS_MAX, per_kind: dict | None = None, today: bool = False) -> dict[str, list]:
    """The best of the spots nearby: score, less for the distance; at most TRIPS_PER_KIND of a kind (or per_kind's); `i` its ID.
    `today`: the best HERE_MAX in the place itself before the others, so that a small town's own aren't lost to the city's next to it; `h` the hours tagged."""
    if not spots:
        return {}
    grid = Grid(np.array([s['lat'] for s in spots]), np.array([s['lon'] for s in spots]))
    score = np.array([s['score'] for s in spots])
    out = {}
    for slug in slugs:
        p = places[slug]
        idx, d = grid.near(p['lat'], p['lon'], km)
        if not len(idx):
            continue
        rank = score[idx] * (1 - d / (km * 1.5))
        per, names, rows = collections.Counter(), set(), []
        order = np.argsort(-rank)
        if today:
            here = [k for k in order if d[k] <= max(HERE_KM, radius_for(p.get('pop', 0)) / 1000)]
            order = here + list(order)
        for n, k in enumerate(order):
            s = spots[idx[k]]
            if today and (GENERIC.match(s['name']) or (n < len(here) and len(rows) >= HERE_MAX)):
                continue
            if per[s['kind']] >= (per_kind or {}).get(s['kind'], TRIPS_PER_KIND) or s['name'] in names:
                continue
            per[s['kind']] += 1
            names.add(s['name'])
            h = (s.get('tags') or {}).get('opening_hours', '')
            rows.append({'n': s['name'], 'k': s['kind'], 'd': round(float(d[k]), 1), 'i': s['id'], **({'h': h} if today and 0 < len(h) <= HOURS_MAX else {})})
            if len(rows) >= most:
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


def index_builds(index: dict) -> list[str]:
    """An index's builds: its one (`build`), or each country group's of a composed one (`builds`: COUNTRIES.md, SWITZERLAND.md 3)."""
    return [b['build'] for b in index['builds']] if 'builds' in index else [index['build']]


def routes_near(slugs: list[str], places: dict[str, dict], routes: str) -> dict[str, list]:
    """Named routes passing within ROUTES_KM (their preview's points), the nearest first; at most ROUTES_PER_ACTIVITY of an activity."""
    info, lat, lon, of = {}, [], [], []
    for f in (f for build in index_builds(gz_json(os.path.join(routes, 'index.json'))) for f in glob.glob(os.path.join(routes, build, 'cell', '*.json'))):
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


def norm(name: str) -> str:
    return re.sub(r'[^a-z0-9äöüß]+', ' ', name.lower()).strip()


def alike(a: str, b: str) -> bool:
    """Two normed names: the same, or one the other's first words."""
    return a == b or b.startswith(a + ' ') or a.startswith(b + ' ')


def of_name(name: str, w: dict[str, str]) -> bool:
    """Whether one of an item's articles (by language) is called as a place is, or alike."""
    return any(alike(norm(name.split('(')[0]), norm(re.split(r'[(,]', title)[0])) for title in w.values())


def give_back(item: dict[str, str], places: dict[str, dict], articles: dict[str, dict[str, str]], km: float = 10) -> list[str]:
    """An item whose articles are called otherwise than its place, but exactly as one near it that has no article: that
    one's (OSM has Homburg's item on its village Einöd, Mörfelden-Walldorf's on Mörfelden). Changes `item`; returns those
    places."""
    def titles(q: str) -> set[str]:
        return {norm(x) for t in articles.get(q, {}).values() for x in (t, re.split(r'[(,]', t)[0])} - {''}

    named = collections.defaultdict(list)
    for s, p in places.items():
        if p['cc'] in GAME_COUNTRIES and not articles.get(item.get(s, '')):
            named[norm(p['n'])].append(s)
    got = []
    for h, q in list(item.items()):
        p = places[h]
        names = titles(q)
        if p['cc'] not in GAME_COUNTRIES or not names or norm(p['n']) in names or norm(p['n'].split('(')[0]) in names:
            continue
        near = [(-places[s].get('pop', 0), s) for n in names for s in named.get(n, []) if s != h and s not in got
                and math.hypot((places[s]['lat'] - p['lat']) * 111.32, (places[s]['lon'] - p['lon']) * 111.32 * math.cos(math.radians(p['lat']))) <= km]
        # (a bigger place's: not a hamlet's of the name)
        if near and -min(near)[0] > p.get('pop', 0):
            s = min(near)[1]
            del item[h]
            item[s] = q
            got.append(s)
    return got


def explore_towns(explore: str) -> list[dict]:
    """The game's towns (explore.py: OSM places with a Wikidata item), every cell's."""
    towns = {}
    for f in (f for build in index_builds(gz_json(os.path.join(explore, 'index.json'))) for f in glob.glob(os.path.join(explore, build, 'cell', '*.json.gz'))):
        for t in gz_json(f).get('towns', []):
            towns.setdefault(t['q'], t)
    return list(towns.values())


def match_towns(slugs: list[str], places: dict[str, dict], towns: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    """
    Each place's Wikidata item: the game's town of its name within 5 km, each town one place's at most (Köln's article
    was Köln-Ehrenfeld's too, Zürich's 57 of its Quartiere's). The same name before the name without its addition in
    brackets, then one alike ("Tulln" and "Tulln an der Donau"), then
    the bigger place, then the nearest; a district by its name without its town's ("Ehrenfeld" for "Köln-Ehrenfeld"),
    none rather than its town's. Also the item each place left without one would have had, another's (a merged town's
    part's: Mörfelden for Mörfelden-Walldorf).
    """
    by_first = collections.defaultdict(list)
    for t in towns:
        for key in {norm(t['n']), norm(t['n'].split('(')[0])}:
            if key:
                by_first[key.split()[0]].append((key, t))
    found, first = [], {}
    for slug in slugs:
        p = places[slug]
        town = (p.get('up') or {}).get('n') or p.get('p') or ''
        # ("Dübendorf / Aesch": by its last part alone; elsewhere what follows is where it is: "Ellrich / Thüringen")
        head, _, tail = p['n'].partition(' / ')
        swiss = bool(tail) and p['cc'] == 'CH'
        own = part_name(p['n'], town) if swiss or not tail else p['n']
        full = own if swiss else p['n']
        # (a village's centre, "Kilchberg / Kilchberg (Dorfkern)", after the village, "Kilchberg ZH")
        bare = 2 if swiss and tail.startswith(head) else 1
        keys = {norm(own.split('(')[0]): bare, norm(full.split('(')[0]): bare, **{norm(p[l]): 0 for l in ('de', 'fr', 'it') if p.get(l) and ' / ' not in p[l]}, norm(own): 0, norm(full): 0}
        keys.pop('', None)
        mine: dict[str, tuple] = {}
        for key, rank in keys.items():
            for name, t in by_first.get(key.split()[0], []):
                if not alike(key, name) or ((p.get('up') or p.get('f') == 'PPLX') and town and norm(town) == name and key.startswith(name + ' ')):
                    continue
                d = math.hypot((t['lat'] - p['lat']) * 111.32, (t['lon'] - p['lon']) * 111.32 * math.cos(math.radians(p['lat'])))
                if d <= 5:
                    c = (rank if key == name else 2, d)
                    mine[t['q']] = min(mine.get(t['q'], c), c)
        best = min(mine.values(), default=None)
        if mine:
            first[slug] = min(mine, key=mine.get)
        # (a name only alike: the best one or none)
        found += [(c[0], -p.get('pop', 0), c[1], slug, q) for q, c in mine.items() if c[0] < 2 or c == best]
    out: dict[str, str] = {}
    taken = set()
    for *_, slug, q in sorted(found):
        if slug not in out and q not in taken:
            out[slug] = q
            taken.add(q)
    return out, {s: q for s, q in first.items() if s not in out}


def geonames_links(zip_path: str, ids: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    """GeoNames' links of these places: to their Wikidata item, to their English Wikipedia article."""
    q, en = {}, {}
    with zipfile.ZipFile(zip_path) as z, z.open('alternateNamesV2.txt') as fh:
        for line in io.TextIOWrapper(fh, encoding='utf-8'):
            r = line.split('\t', 4)
            if r[1] not in ids:
                continue
            if r[2] == 'wkdt' and re.fullmatch(r'Q\d+', r[3]):
                q[r[1]] = r[3]
            elif r[2] == 'link' and (m := re.match(r'https?://en\.wikipedia\.org/wiki/(.+)', r[3])):
                en[r[1]] = urllib.parse.unquote(m.group(1)).replace('_', ' ')
    return q, en


def about(slugs: list[str], places: dict[str, dict], explore: str, geonames: str, cache: str) -> dict[str, dict]:
    """
    What there is to say about each place: its Wikidata item (in GAME_COUNTRIES the game's town of its name
    within 5 km, match_towns; elsewhere GeoNames' link, or its English article's item), Wikipedia's first
    sentences in German and English, the item's description, a picture (the town's, else the article's free
    one) and in GAME_COUNTRIES the rest of the game's town card.
    """
    from explore import articles, credits, get_json  # (Wikimedia's APIs, cached as explore.py's)

    towns = explore_towns(explore)
    town_of = {t['q']: t for t in towns}
    ids = {str(places[s]['id']): s for s in slugs if places[s]['cc'] in ('DE', 'AT', 'CH', 'LI') or places[s].get('pop', 0) >= ABOUT_MIN_POP}
    gq, gen = geonames_links(geonames, set(ids))
    item: dict[str, str] = {}
    matched, missed = match_towns([s for s in ids.values() if places[s]['cc'] in GAME_COUNTRIES], places, towns)
    taken = set(matched.values())
    # (GeoNames' item of a place matched to the game's town: taken where the town's has no article, as Hallstatt's
    # OSM node names the village's Ortschaft, Q96102099, not the municipality)
    other: dict[str, str] = {}
    en_only: dict[str, str] = {}
    # (linked to an item that is another place's: Homburg to its Einöd's; the one that lies in, below)
    part_of: dict[str, str] = {}
    # (the biggest first: an item two places are linked to is the bigger one's)
    for gid, slug in sorted(ids.items(), key=lambda x: -places[x[1]].get('pop', 0)):
        p = places[slug]
        if p['cc'] in GAME_COUNTRIES:
            if slug in matched:
                item[slug] = matched[slug]
                if gq.get(gid, item[slug]) != item[slug] and gq[gid] not in taken:
                    other[slug] = gq[gid]
                continue
        if gid in gq and gq[gid] not in taken:
            item[slug] = gq[gid]
            taken.add(gq[gid])
        elif p['cc'] in GAME_COUNTRIES and (gid in gq or slug in missed):
            part_of[slug] = missed.get(slug) or gq[gid]
        elif gid in gen:
            en_only[slug] = gen[gid]
    log('about:', len(item), 'items,', len(en_only), 'English articles only')

    # an English article's item (its page's)
    def items_of(batch):
        d = get_json('https://en.wikipedia.org/w/api.php?' + urllib.parse.urlencode({
            'action': 'query', 'format': 'json', 'formatversion': 2, 'prop': 'pageprops', 'ppprop': 'wikibase_item',
            'redirects': 1, 'titles': '|'.join(batch), 'maxlag': 5}))
        q = d.get('query', {})
        back = {}
        for k in ('normalized', 'redirects'):
            for r in q.get(k, []):
                back[r['to']] = back.get(r['from'], r['from'])
        return {back.get(pg['title'], pg['title']): pg.get('pageprops', {}).get('wikibase_item') for pg in q.get('pages', []) if not pg.get('missing')}
    got = cached(os.path.join(cache, 'overview-enwiki-items.jsonl'), sorted(set(en_only.values())), 50, items_of)
    for slug, title in en_only.items():
        if got.get(title) and got[title] not in taken:
            item[slug] = got[title]
            taken.add(got[title])

    # the items' articles (German, English, French, Italian: SWITZERLAND.md 10) and descriptions
    def entities(batch):
        d = get_json('https://www.wikidata.org/w/api.php?' + urllib.parse.urlencode({
            'action': 'wbgetentities', 'format': 'json', 'ids': '|'.join(batch), 'props': 'sitelinks|descriptions',
            'sitefilter': '|'.join(f'{l}wiki' for l in ABOUT_LANGS), 'languages': '|'.join(ABOUT_LANGS), 'maxlag': 5}))
        out = {}
        for q, e in d.get('entities', {}).items():
            if 'missing' in e:
                continue
            out[q] = {'w': {l: e['sitelinks'][f'{l}wiki']['title'] for l in ABOUT_LANGS if f'{l}wiki' in e.get('sitelinks', {})},
                      'd': {l: e['descriptions'][l]['value'] for l in ABOUT_LANGS if l in e.get('descriptions', {})}}
        return out
    # (the four languages' own cache: the one before held German and English only)
    ent = cached(os.path.join(cache, 'overview-items-4.jsonl'), sorted(set(item.values()) | set(other.values())), 50, entities)
    town_q: dict[str, str] = {}
    for slug, q in other.items():
        w = (ent.get(q) or {}).get('w') or {}
        # (of its name: GeoNames links Homburg's Einöd to Homburg)
        if not (ent.get(item[slug]) or {}).get('w') and q not in taken and of_name(places[slug]['n'], w):
            town_q[slug], item[slug] = item[slug], q
            taken.add(q)
    back = give_back(item, places, {q: (e or {}).get('w') or {} for q, e in ent.items()})
    log('about:', len(back), 'towns got their item back from a part')
    log('about:', len(town_q), "towns' items without an article for GeoNames' with one")
    # (still none: the item it lies in (P131) of its name with one, Ortschaft Hallstatt's municipality)
    bare = {slug: q for slug, q in item.items() if not (ent.get(q) or {}).get('w')}
    bare.update({slug: q for slug, q in part_of.items() if slug not in item})

    def parents_of(batch):
        d = get_json('https://www.wikidata.org/w/api.php?' + urllib.parse.urlencode({
            'action': 'wbgetclaims' if len(batch) == 1 else 'wbgetentities', 'format': 'json', 'maxlag': 5,
            **({'entity': batch[0], 'property': 'P131'} if len(batch) == 1 else {'ids': '|'.join(batch), 'props': 'claims'})}))
        out = {}
        for q, e in (d.get('entities') or {batch[0]: d}).items():
            cl = (e.get('claims') or {}).get('P131', [])
            out[q] = [c['mainsnak']['datavalue']['value']['id'] for c in cl if c.get('mainsnak', {}).get('datavalue')]
        return out
    up = cached(os.path.join(cache, 'overview-parents.jsonl'), sorted(set(bare.values())), 50, parents_of)
    # (the same cache as the items': cached() gives all of a file's records, and an older file's would overwrite these)
    want = sorted({u for us in up.values() if us for u in us} - set(ent))
    pent = cached(os.path.join(cache, 'overview-items-4.jsonl'), want, 50, entities)
    ent.update({q: pent.get(q) for q in want})
    lifted = 0
    taken = set(item.values())
    for slug, q in bare.items():
        for u in up.get(q) or []:
            w = (ent.get(u) or {}).get('w') or {}
            if u not in taken and of_name(places[slug]['n'], w):
                if slug not in part_of:
                    town_q.setdefault(slug, q)
                item[slug] = u
                taken.add(u)
                lifted += 1
                break
    log('about:', lifted, 'items without an article for the one they lie in, of their name')
    texts = {l: articles({e['w'][l] for e in ent.values() if e and l in e['w']}, l, cache) for l in ABOUT_LANGS}
    # (a picture's author and licence: the town's has them, an article's is asked for)
    pics = {(texts[l].get(e['w'][l]) or {}).get('img') for e in ent.values() if e for l in ABOUT_LANGS if l in e['w']}
    credit = credits({f for f in pics if f}, cache)

    out = {}
    for slug, q in item.items():
        e = ent.get(q) or {'w': {}, 'd': {}}
        # (the game's town card's own, also where the item is GeoNames')
        t = town_of.get(q) or town_of.get(town_q.get(slug, ''), {})
        r: dict = {'q': q}
        x = {l: clean(texts[l][e['w'][l]]['x']) for l in ABOUT_LANGS if l in e['w'] and (texts[l].get(e['w'][l]) or {}).get('x')}
        if x:
            r['x'], r['w'] = x, {l: e['w'][l] for l in x}
        d = t.get('d') or e['d']
        if d:
            r['d'] = d
        img = t.get('img')
        if not img:
            for l in ABOUT_LANGS:
                f = (texts[l].get(e['w'].get(l, '')) or {}).get('img')
                if f and credit.get(f):
                    img = {'f': f, **credit[f]}
                    break
        if img:
            r['img'] = img
        if t.get('first'):
            r['first'] = t['first']
        # (Wikidata's latest population, as the game's card and the article say it; GeoNames' is often older)
        if t.get('pop'):
            r['pop'] = t['pop']
        people = [{**pp, 'how': how} for how in ('born', 'lived', 'died') for pp in t.get(how, [])]
        if people:
            r['people'] = people[:PEOPLE_MAX]
        for k in ('films', 'set', 'sp', 'ev', 'old'):
            if t.get(k):
                r[k] = t[k]
        if len(r) > 1:
            out[slug] = r
    log('about:', len(out), 'places,', sum(1 for r in out.values() if 'x' in r), 'with an article,', sum(1 for r in out.values() if 'img' in r), 'with a picture')
    return out


def clean(text: str) -> str:
    """An article's sentences without what the pronunciations left: "Paris (deutsch: ; französisch:) ist" -> "Paris ist"."""
    text = re.sub(r'(?:[A-Z][a-z]+ )?(?:pronunciation|Aussprache)\s*:\s*[;,]?\s*', '', text)
    text = re.sub(r'\s*\((?:\s*[^\W\d_]+\.?:\s*[;,]?)+\s*\)', '', text)
    text = re.sub(r'\(\s*[;,]\s*', '(', text)
    text = re.sub(r'\s*\(\s*\)', '', text)
    return re.sub(r'\s+([,.;])', r'\1', text).strip()


def cached(path, keys, batch, fetch):
    from explore import cached as c

    return c(path, keys, batch, fetch, threads=3)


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
    ap.add_argument('--geonames', default='cache/alternateNamesV2.zip', help="GeoNames' alternate names (places.py's download)")
    ap.add_argument('--cache', default='cache')
    ap.add_argument('--upload', action='store_true')
    a = ap.parse_args()

    places = read_places(a.places)
    slugs = sorted(places)
    log('places:', len(slugs))
    near = near_towns(slugs, places)
    log('near:', len(near))
    kinds = kind_counts(slugs, places, os.path.join(a.data, 'pois'))
    log('kinds:', len(kinds))
    parts, every_part = town_parts(slugs, places, {s: sum(n for _, n in k) for s, (k, *_) in kinds.items()})
    log('districts:', len(every_part))
    spots = named_spots(os.path.join(a.data, 'discover'))
    trips = day_trips(slugs, places, spots)
    log('trips:', len(trips), 'places,', len(spots), 'named spots')
    roof = [under_roof(s) for s in spots]
    rain = day_trips(slugs, places, [s for s, r in zip(spots, roof) if r], TODAY_KM, RAIN_MAX, RAIN_PER_KIND, True)
    dry = day_trips(slugs, places, [s for s, r in zip(spots, roof) if not r and s['kind'] in DRY_PER_KIND], TODAY_KM, DRY_MAX, DRY_PER_KIND, True)
    log('what to do today: outside', len(dry), 'under a roof', len(rain))
    routes = routes_near(slugs, places, os.path.join(a.data, 'routes'))
    log('routes:', len(routes))
    told = about(slugs, places, os.path.join(a.data, 'explore'), a.geonames, a.cache)

    records = {}
    for s in slugs:
        r = {}
        if s in near:
            r['near'] = near[s]
        if s in parts:
            r['parts'] = parts[s]
        if kinds.get(s):
            r['kinds'], r['km'] = [list(k) for k in kinds[s][0]], kinds[s][1]
            if kinds[s][2]:
                r['inside'] = kinds[s][2]
        if trips.get(s):
            r['trips'] = trips[s]
        if dry.get(s):
            r['dry'] = dry[s]
        if rain.get(s):
            r['rain'] = rain[s]
        if routes.get(s):
            r['routes'] = routes[s]
        r.update(told.get(s, {}))
        if r:
            records[s] = r
    groups, split = shard(records)
    from places import write_index

    layer = os.path.join(a.out, 'places', 'overview')
    build = time.strftime('%Y%m%d%H%M', time.gmtime())
    out = os.path.join(layer, build)
    os.makedirs(out, exist_ok=True)
    for k, g in groups.items():
        with open(os.path.join(out, k + '.json'), 'w') as fh:
            json.dump(g, fh, ensure_ascii=False, separators=(',', ':'))
    with open(os.path.join(out, 'parts.txt'), 'w') as fh:
        fh.write('\n'.join(every_part))
    lists = kind_lists(records, places)
    os.makedirs(os.path.join(out, 'kinds'), exist_ok=True)
    kinds = {}
    for lang, rows in lists.items():
        kinds[lang] = (len(rows) + SITEMAP_URLS - 1) // SITEMAP_URLS
        for i in range(0, len(rows), SITEMAP_URLS):
            with open(os.path.join(out, 'kinds', f'{lang}-{i // SITEMAP_URLS}.txt'), 'w') as fh:
                fh.write('\n'.join(rows[i : i + SITEMAP_URLS]))
    log('kinds pages to index:', {k: len(v) for k, v in lists.items()})
    write_index(layer, {'build': build, 'places': len(records), 'split': split, 'kinds': kinds})
    log('wrote', len(records), 'records in', len(groups), 'shards to', out)
    if a.upload:
        upload(a.out)


def upload(root: str):
    """<root>/places/overview's build to world-public (places.py upload_build: the build, the index, the files gone)."""
    from places import r2_public

    upload_to(root, *r2_public())


def upload_to(root: str, s3, bucket: str):
    from places import upload_build

    upload_build(root, 'places/overview', s3, bucket)


if __name__ == '__main__':
    main()
