#!/usr/bin/env python3
"""
Scenic spots (DISCOVER.md), milestone 1, the spike: candidates of each kind from OpenStreetMap
(viewpoints, peaks, waterfalls, castles, landmarks, old towns, river valleys, lakes, coast, rocks,
vineyards, bridges and dams, mills and lighthouses), scored from how well known they are (the
Wikipedias with an article on them), the terrain around them (AWS Terrain Tiles, as in routes.py) and
the water in view; duplicates dropped, points along one river or shore thinned, and each kind's best
kept. Writes into --report:

  spots.tsv      the spots kept, best first: id, kind, lat, lon, score, name, region, town, state, and the start
                 (at_lat, at_lon, look as a compass bearing, mode, alt), the score's parts
  report.txt     counts per kind and state, score quantiles, how many have a landscape name, run time
  candidates.tsv every candidate scoring over 1, best first, kept or not (for tuning)
  map.png        Germany with the spots coloured by kind

  python discover.py --pbf ../.cache/tiles/europe_germany.osm.pbf --report out/discover
  python discover.py --pbf ... --report out/discover --out ../public/data   # and the site's files (FORMAT.md)
  python discover.py --pbf ../.cache/tiles/europe_ch-li.osm.pbf --report out/ch/discover --out ../public/data \
      --countries CH,LI --merge ../public/data/discover/<published build> \
      --outlines ../.cache/countries/ch/search/regions.jsonl --covered ../.cache/published-search/regions.json
      # one country group's spots into the published build's (countrymerge.py): a new build of all

The articles are counted with the Wikidata API; with the Query Service, the items a `wikidata` tag
points at by mistake are found (no coordinates: a concept; labels unlike the OSM name: often the town).
Both cached in cache/wikidata-*.
Five passes over the extract, each filtered in C++: the relations, the ways with the keys used, the
relations' member ways, the nodes with those keys, and the nodes of the ways read. Water, motorways,
vineyards and the landscapes are drawn into rasters of Germany (100 m, the landscapes 200 m) and
looked up there.
"""
import argparse
import array
import collections
import concurrent.futures as cf
import csv
import http.client
import io
import json
import math
import os
import re
import shutil
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile

import numpy as np
import osmium
from PIL import Image, ImageDraw

import countrymerge
from routes import R, Terrain, dist_m, log, rss_mb, tile_xy, TERRAIN_ZOOM

# the game's countries of this extract (GeoNames' codes: the towns near the spots; --countries for one country group's
# build, SWITZERLAND.md 5)
COUNTRIES = ('DE', 'AT')
# the raster over Germany and Austria (COUNTRIES.md): 100 m pixels, flat around 51° N; with --countries the extract's
# own box (set_box)
LON0, LAT0, LON1, LAT1 = 5.5, 55.2, 17.3, 46.3
KY = 111320 / 100
KX = KY * math.cos(math.radians(51))
W, H = int((LON1 - LON0) * KX) + 1, int((LAT0 - LAT1) * KY) + 1


def set_box(pbf, mask=None):
    """the rasters over the extract's box (its header's; one merged by osmium has none: the countries' outlines' then,
    `mask`) rather than Germany and Austria's"""
    global LON0, LAT0, LON1, LAT1, W, H
    reader = osmium.io.Reader(pbf, osmium.osm.osm_entity_bits.NOTHING)
    box = reader.header().box()
    reader.close()
    if box.valid():
        w, s, e, n = box.bottom_left.lon, box.bottom_left.lat, box.top_right.lon, box.top_right.lat
    elif mask and mask.cells:
        rows, cols = [c[0] for c in mask.cells], [c[1] for c in mask.cells]
        w, s, e, n = min(cols) * countrymerge.RES, min(rows) * countrymerge.RES, (max(cols) + 1) * countrymerge.RES, (max(rows) + 1) * countrymerge.RES
    else:
        raise SystemExit(f'{pbf}: no box in its header (and no --outlines)')
    LON0, LAT0, LON1, LAT1 = w - 0.05, n + 0.05, e + 0.05, s - 0.05
    W, H = int((LON1 - LON0) * KX) + 1, int((LAT0 - LAT1) * KY) + 1

# keys of the ways and nodes read (the values are checked here)
KEYS = ('tourism', 'historic', 'heritage', 'waterway', 'man_made', 'natural', 'place', 'wikidata', 'landuse',
        'boundary', 'leisure')
# Day trips only (DISCOVER.md, "Three jobs"): enjoyable, but nothing to see in the game (a museum is a
# building, a zoo fenced ground), so not for Discover; scored by fame, without the view's measures
DAY_TRIP_ONLY = {'museum', 'zoo', 'fun', 'bath', 'cave', 'garden', 'winter'}
# what a day trip's details show where tagged (as the places tab's, src/placePanel.ts)
DETAIL_TAGS = ['website', 'contact:website', 'opening_hours', 'phone', 'addr:street', 'addr:housenumber', 'addr:postcode',
               'addr:city', 'wikipedia', 'description']
THERME = re.compile(r'(?i)therm|spa\b|erlebnisbad|freizeitbad')
ROADS = [('highway', 'motorway'), ('highway', 'trunk')]
# what doesn't make an old town: small things there are very many of
NOT_OLD = {'boundary_stone', 'wayside_cross', 'wayside_shrine', 'milestone', 'tomb', 'grave', 'memorial',
           'stolperstein', 'mine_shaft', 'charcoal_pile', 'district_boundary', 'yes', 'aircraft', 'tank'}
LANDMARK_WORSHIP = {'church', 'cathedral', 'chapel', 'basilica', 'monastery'}
COMPASS = {d: i * 22.5 for i, d in enumerate('N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW'.split())}
# the view: eye 2 m over the ground, these directions and distances (m); the game's haze hides all past
# ~1.4 km (900 m on, 450 m on phones), so a view is what lies within 1.2 km
DIRS = 24
DISTS = np.array([200, 350, 500, 700, 900, 1200], dtype=np.float32)
VIEW_M = 1200
EYE = 2.0
# spacing: between any two spots, and two of the same kind
# No spacing between sights: two near each other both stay. Only the same place twice goes (a castle
# mapped as node and area, a peak and its tower of the same name; two of a kind within DUP_M), and the points sampled along one
# feature are thinned (a river's every 2 km, a lake shore's every 1.5 km, the coast's and vineyards').
DUP_M = 30
DUP_NAME_M = 300
# (an old town's squares are points of the old town too)
SAMPLED = {'river': 2000, 'vineyard': 2500, 'lake': 1500, 'coast': 1500, 'oldtown': 1000}
# Each kind keeps its best KIND_KEEP of its (deduplicated) candidates, and of those only the ones
# scoring at least FLOOR. Kinds don't compete: the start page draws a kind first, then a spot of it.
KIND_KEEP = 0.4
FLOOR = 3.0
DAY_TRIP_FLOOR = 2.3
KIND_COLOURS = {'museum': (90, 90, 160), 'zoo': (60, 140, 60), 'fun': (230, 80, 160), 'bath': (0, 170, 200), 'cave': (80, 60, 40),
                'garden': (40, 160, 90), 'winter': (180, 200, 230), 'viewpoint': (230, 60, 50), 'peak': (140, 80, 40), 'waterfall': (0, 160, 230), 'castle': (150, 0, 160),
                'landmark': (240, 160, 0), 'oldtown': (255, 100, 180), 'river': (0, 90, 200), 'lake': (60, 200, 220),
                'coast': (0, 200, 140), 'beach': (230, 200, 90), 'rocks': (100, 100, 100), 'vineyard': (120, 170, 0), 'bridge': (40, 40, 40),
                'mill': (200, 120, 60)}


def px(lon, lat):
    return (np.asarray(lon) - LON0) * KX, (LAT0 - np.asarray(lat)) * KY


def kind_of(t) -> str | None:
    """The kind of spot a feature is, from its tags (None: not one)."""
    g = t.get
    if g('tourism') == 'viewpoint':
        return 'viewpoint'
    if g('natural') in ('peak', 'volcano') and g('name'):
        return 'peak'
    if g('waterway') == 'waterfall' or g('natural') == 'waterfall':
        return 'waterfall'
    if g('historic') in ('castle', 'fort') or (g('historic') == 'ruins' and (g('ruins') == 'castle' or g('castle_type'))):
        return 'castle'
    if g('man_made') in ('lighthouse', 'windmill', 'watermill'):
        return 'mill'
    if g('natural') in ('cliff', 'arete', 'gorge') or (g('natural') in ('rock', 'stone') and g('name')):
        return 'rocks'
    if g('natural') == 'beach':
        return 'beach'
    if g('wikidata') and (g('waterway') == 'dam' or g('man_made') == 'bridge'):
        return 'bridge'
    if g('attraction') == 'animal':  # an enclosure in a zoo or wildlife park
        return None
    # day trips only (DAY_TRIP_ONLY)
    if g('tourism') == 'museum':
        return 'museum'
    if g('tourism') in ('zoo', 'aquarium'):
        return 'zoo'
    if g('tourism') == 'theme_park' or g('attraction') == 'summer_toboggan' or (g('sport') == 'climbing_adventure' and g('name')) \
            or (g('leisure') == 'miniature_golf' and g('name')):
        return 'fun'
    if g('leisure') == 'water_park' or (g('leisure') in ('sports_centre', 'swimming_pool') and THERME.search(g('name') or '')):
        return 'bath'
    if g('natural') == 'cave_entrance' and g('name') and (g('tourism') or g('wikidata')):
        return 'cave'
    if g('leisure') in ('garden', 'park') and g('name') and g('wikidata'):
        return 'garden'
    if g('landuse') == 'winter_sports' and g('name'):
        return 'winter'
    if g('wikidata') and (g('building') in LANDMARK_WORSHIP or g('man_made') in ('tower', 'observation_tower')
                          or g('tourism') == 'attraction' or g('historic') in ('monument', 'manor', 'palace', 'monastery', 'ruins', 'city_gate')
                          or g('amenity') == 'place_of_worship' and g('building')):
        return 'landmark'
    return None


def altstadt(t) -> bool:
    return t.get('place') in ('quarter', 'suburb', 'neighbourhood', 'locality', 'borough') and bool(ALTSTADT.search(t.get('name') or ''))


def old_feature(t) -> bool:
    h = t.get('historic')
    return (h is not None and h not in NOT_OLD) or (t.get('heritage') is not None and t.get('building') is not None)


def qid(t) -> str | None:
    q = (t.get('wikidata') or '').split(';')[0].strip()
    return q if re.fullmatch(r'Q\d+', q) else None


def notability(t, links: dict[str, int]) -> float:
    """How well known a place is: the Wikipedias with an article on it (log), and a name or heritage listing."""
    n = links.get(qid(t) or '', 0)
    return 2.0 * math.log2(1 + n) + 0.5 * bool(t.get('name')) + 0.5 * bool(t.get('heritage'))


def items(ids: set[str], path: str) -> dict[str, tuple[bool, list[str]]]:
    """
    For each Wikidata item among `ids`: whether it has a coordinate location (P625: a place, not a concept
    such as a species or a saint), and its German and English labels and aliases (to check it's the
    place a `wikidata` tag is on, not the town it lies in). From the Wikidata Query Service, cached in
    `path` (JSON lines).
    """
    have = {}
    if os.path.exists(path):
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                q, loc, names = json.loads(line)
                have[q] = (loc, names)
    missing = sorted(ids - have.keys())
    log(f'  items: {len(ids)}, {len(missing)} to fetch')

    def get(batch):
        query = ('SELECT ?item ?loc ?name WHERE { VALUES ?item { ' + ' '.join('wd:' + q for q in batch) + ' } '
                 'BIND(EXISTS { ?item wdt:P625 [] } AS ?loc) '
                 'OPTIONAL { ?item rdfs:label|skos:altLabel ?name FILTER(LANG(?name) IN ("de", "en")) } }')
        body = urllib.parse.urlencode({'query': query}).encode()
        for attempt in range(6):
            try:
                req = urllib.request.Request(WDQS, body, {'Accept': 'application/sparql-results+json', 'User-Agent': USER_AGENT})
                with urllib.request.urlopen(req, timeout=120) as res:
                    rows = json.load(res)['results']['bindings']
                out = {q: (False, []) for q in batch}
                for r in rows:
                    q = r['item']['value'].rsplit('/', 1)[-1]
                    loc, names = out[q]
                    out[q] = (loc or r['loc']['value'] == 'true', names + ([r['name']['value']] if 'name' in r else []))
                return out
            except (OSError, ValueError, KeyError, http.client.HTTPException):  # (a cut-off answer: IncompleteRead)
                if attempt == 5:
                    raise
                time.sleep(5 * (attempt + 1))

    batches = [missing[i:i + 200] for i in range(0, len(missing), 200)]
    with open(path, 'a', encoding='utf-8') as fh, cf.ThreadPoolExecutor(2) as pool:
        for got in pool.map(get, batches):
            for q, v in got.items():
                fh.write(json.dumps([q, v[0], v[1]], ensure_ascii=False) + '\n')
                have[q] = v
    return have


def words(s: str) -> set[str]:
    return {w for w in re.findall(r'\w+', s.casefold()) if len(w) >= 4}


def same_place(name: str, labels: list[str]) -> bool:
    """Whether an OSM name and a Wikidata item's labels name the same thing: a word of 4 letters or more of one in the other."""
    n = name.casefold()
    for label in labels:
        lc = label.casefold()
        if any(w in lc for w in words(name)) or any(w in n for w in words(label)):
            return True
    return False


def sitelinks(ids: set[str], path: str) -> dict[str, int]:
    """
    The Wikipedias with an article on each Wikidata item, from the Wikidata API, cached in `path` (TSV).
    Not counted: the wikis where bots made an article for every hill, river and lake (BOT_WIKIS).
    """
    have = {}
    if os.path.exists(path):
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                q, n = line.rstrip('\n').split('\t')
                have[q] = int(n)
    missing = sorted(ids - have.keys())
    log(f'  sitelinks: {len(ids)} items, {len(missing)} to fetch')

    def get(batch):
        url = WD_API + urllib.parse.urlencode({'action': 'wbgetentities', 'ids': '|'.join(batch), 'props': 'sitelinks',
                                               'format': 'json', 'maxlag': 5})
        for attempt in range(6):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': USER_AGENT}), timeout=60) as res:
                    data = json.load(res)
                if 'error' in data:
                    raise OSError(data['error'].get('code'))
                out = {}
                for q in batch:
                    links = data.get('entities', {}).get(q, {}).get('sitelinks', {})
                    out[q] = sum(1 for k in links if k.endswith('wiki') and k not in NOT_WIKIPEDIA and k[:-4] not in BOT_WIKIS)
                return out
            except OSError:
                if attempt == 5:
                    raise
                time.sleep(5 * (attempt + 1))

    batches = [missing[i:i + 50] for i in range(0, len(missing), 50)]
    with open(path, 'a', encoding='utf-8') as fh, cf.ThreadPoolExecutor(4) as pool:
        for j, got in enumerate(pool.map(get, batches)):
            for q, n in got.items():
                fh.write(f'{q}\t{n}\n')
                have[q] = n
            if j and j % 200 == 0:
                log(f'    {j} of {len(batches)} requests')
    return have


def parse_direction(v: str | None) -> float | None:
    """OSM `direction` as degrees: a number, a compass point, or a range's middle; None for all round."""
    if not v:
        return None
    v = v.split(';')[0].strip().upper()
    m = re.fullmatch(r'(\w+)\s*-\s*(\w+)', v)
    if m:
        a, b = (parse_direction(x) for x in m.groups())
        if a is None or b is None:
            return None
        span = (b - a) % 360
        return None if span == 0 or span > 300 else (a + span / 2) % 360
    if v in COMPASS:
        return COMPASS[v]
    try:
        return float(v) % 360
    except ValueError:
        return None


TAGS_KEPT = ['name', 'wikidata', 'wikipedia', 'heritage', 'tourism', 'historic', 'natural', 'waterway', 'man_made',
             'landuse', 'boundary', 'place', 'water', 'building', 'amenity', 'ruins', 'castle_type', 'direction', 'ele',
             'height', 'start_date', 'attraction', 'protect_class', 'protection_title', 'highway', 'area', 'type',
             'admin_level', 'ISO3166-1', 'leisure', 'sport'] + DETAIL_TAGS
WD_API = 'https://www.wikidata.org/w/api.php?'
WDQS = 'https://query.wikidata.org/sparql'
# wikis with bot-made articles on every hill, river and lake, and the projects that aren't Wikipedias
BOT_WIKIS = {'ceb', 'war', 'sv', 'arz', 'ce'}
NOT_WIKIPEDIA = {'commonswiki', 'specieswiki', 'metawiki', 'mediawikiwiki', 'sourceswiki', 'wikimaniawiki',
                 'outreachwiki', 'wikifunctionswiki', 'wikidatawiki', 'incubatorwiki'}
USER_AGENT = 'GoPlayEarth-discover/0.1 (https://goplayearth.com)'
# The start (DISCOVER.md, "Start pose"), all in the drone (on foot, bushes and trees hide most views):
# at the spot facing its view, or standing off it by `off` m on its open side (where the ground falls)
# facing it; `alt` m over the ground there, or with `over` over the feature's ground.
# (the game lifts the drone over the roofs and treetops there); a bridge is seen from its side.
POSE = {'viewpoint': (0, 15, False), 'river': (0, 60, False), 'lake': (0, 25, False), 'coast': (0, 25, False),
        'beach': (0, 15, False), 'vineyard': (0, 50, False), 'oldtown': (0, 35, False),
        'peak': (400, 10, True), 'castle': (150, 25, True), 'landmark': (180, 40, True), 'waterfall': (50, 5, True),
        'rocks': (120, 10, True), 'bridge': (150, 15, True), 'mill': (100, 15, True),
        **{k: (150, 30, True) for k in DAY_TRIP_ONLY}}
ALT_MAX = 110
# Forest in view (DISCOVER.md, milestone 5): the share of the land seen that's forest (OSM's woods), along
# a spot's view (100–500 m, its direction ±15°) or, for a sight looked at, around it (within 300 m). Up
# to FOREST_FREE nothing; all forest takes FOREST_PENALTY off the score (floor 3: wooded humps go).
FOREST_FREE = 0.3
FOREST_PENALTY = 4.0
# the site's shards: about this many spots each (src/discover.ts loads one per pick)
SHARD_SPOTS = 120
# ... and by map tile of this zoom (z9: ~78 × 50 km in Germany), for the spots near someone
CELL_ZOOM = 9
# landscapes named on the card: parks, valleys, ranges (not planning regions or small protection zones)
PARK = re.compile(r'(?i)naturpark|nationalpark|biosph|nature park|national park|geopark')
NOT_LAND = re.compile(r'(?i)^(regierungsbezirk|landkreis|kreis|region|planungsregion|metropol)|\bLSG\b|landschaftsschutz')
ALTSTADT = re.compile(r'(?i)altstadt')


class Shapes:
    """Ways read: node refs (a flat array with offsets) and kept tags; points filled in later."""

    def __init__(self):
        self.refs = array.array('q')
        self.off = [0]
        self.ids: list[int] = []
        self.tags: list[dict] = []
        self.index: dict[int, int] = {}

    def add(self, w, tags):
        self.index[w.id] = len(self.ids)
        self.ids.append(w.id)
        self.refs.extend(n.ref for n in w.nodes)
        self.off.append(len(self.refs))
        self.tags.append(tags)

    def locate(self, pbf: str):
        refs = np.frombuffer(self.refs, dtype=np.int64)
        need = np.unique(refs)
        log(f'  nodes of {len(self.ids)} ways: {len(need)}')
        nid, nxy = array.array('q'), array.array('i')
        for n in osmium.FileProcessor(pbf, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(need.tolist()).enable_for(osmium.osm.NODE)):
            nid.append(n.id)
            nxy.append(n.location.x)
            nxy.append(n.location.y)
        nid_a = np.frombuffer(nid, dtype=np.int64)
        order = np.argsort(nid_a)
        nid_a = nid_a[order]
        nxy_a = (np.frombuffer(nxy, dtype=np.int32).reshape(-1, 2)[order] / 1e7)
        pos = np.minimum(np.searchsorted(nid_a, refs), max(len(nid_a) - 1, 0))
        self.found = nid_a[pos] == refs
        self.xy = nxy_a[pos]

    def pts(self, i: int) -> np.ndarray:
        s = slice(self.off[i], self.off[i + 1])
        return self.xy[s][self.found[s]]

    def ends(self, i: int) -> tuple[int, int]:
        return self.refs[self.off[i]], self.refs[self.off[i + 1] - 1]


def kept(t) -> dict:
    return {k: t[k] for k in TAGS_KEPT if k in t}


def want_way(t) -> str | None:
    """Why a way is read: as a candidate, water, a landscape, vineyard, old-town feature or square."""
    g = t.get
    if kind_of(t):
        return 'spot'
    if g('waterway') in ('river', 'canal') or g('natural') == 'coastline':
        return 'water'
    if g('natural') == 'water' and g('water') in (None, 'lake', 'reservoir', 'river', 'oxbow', 'lagoon', 'basin'):
        return 'water'
    if g('landuse') == 'vineyard':
        return 'vineyard'
    if g('landuse') == 'forest' or g('natural') == 'wood':
        return 'forest'
    name = g('name') or ''
    if name and not NOT_LAND.search(name):
        if g('boundary') == 'national_park' or g('boundary') == 'protected_area' and PARK.search(name + ' ' + (g('protection_title') or '')):
            return 'land'
        if g('natural') in ('valley', 'mountain_range') or g('place') == 'region':
            return 'land'
    if altstadt(t):
        return 'altstadt'
    if old_feature(t):
        return 'old'
    if g('place') == 'square' and g('name'):
        return 'square'
    return None


def want_rel(t) -> str | None:
    g = t.get
    if g('type') not in ('multipolygon', 'boundary', 'waterway'):
        return None
    if g('type') == 'waterway':
        return 'river' if g('waterway') == 'river' and g('name') else None
    if g('boundary') == 'administrative' and g('admin_level') == '2' and g('ISO3166-1') in COUNTRIES:
        return 'country'
    return want_way(t) if want_way(t) in ('spot', 'water', 'land', 'vineyard', 'forest') else None


def rings(members: list[int], shapes: Shapes) -> list[np.ndarray]:
    """A multipolygon's outer ways joined end to end into rings (open leftovers are dropped)."""
    left = [shapes.index[m] for m in members if m in shapes.index]
    out = []
    while left:
        i = left.pop()
        line = [shapes.pts(i)]
        a, b = shapes.ends(i)
        grown = True
        while a != b and grown:
            grown = False
            for j in list(left):
                c, d = shapes.ends(j)
                p = shapes.pts(j)
                if c == b:
                    line.append(p[1:]); b = d
                elif d == b:
                    line.append(p[::-1][1:]); b = c
                else:
                    continue
                left.remove(j)
                grown = True
                break
        if a == b:
            out.append(np.concatenate(line))
    return out


def area_m2(ring: np.ndarray) -> float:
    lat0 = float(ring[:, 1].mean())
    x = ring[:, 0] * math.pi / 180 * R * math.cos(math.radians(lat0))
    y = ring[:, 1] * math.pi / 180 * R
    return abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))) / 2


def along(line: np.ndarray, step: float) -> np.ndarray:
    """Points every `step` metres along a line of (lon, lat), and the heading there (degrees) as a third column."""
    lat0 = float(line[:, 1].mean())
    k = math.cos(math.radians(lat0))
    d = np.hypot(np.diff(line[:, 0]) * k, np.diff(line[:, 1])) * math.pi / 180 * R
    c = np.concatenate(([0], np.cumsum(d)))
    if c[-1] < step:
        return np.empty((0, 3))
    s = np.arange(step / 2, c[-1], step)
    lon, lat = np.interp(s, c, line[:, 0]), np.interp(s, c, line[:, 1])
    seg = np.minimum(np.searchsorted(c, s) - 1, len(d) - 1).clip(0)
    hd = np.degrees(np.arctan2(np.diff(line[:, 0])[seg] * k, np.diff(line[:, 1])[seg])) % 360
    return np.column_stack((lon, lat, hd))


def draw_poly(draw: ImageDraw.ImageDraw, ring: np.ndarray, fill, scale=1.0):
    x, y = px(ring[:, 0], ring[:, 1])
    if len(ring) >= 3:
        draw.polygon(list(zip((x / scale).tolist(), (y / scale).tolist())), fill=fill)


def draw_line(draw: ImageDraw.ImageDraw, line: np.ndarray, fill, width=1, scale=1.0):
    x, y = px(line[:, 0], line[:, 1])
    if len(line) >= 2:
        draw.line(list(zip((x / scale).tolist(), (y / scale).tolist())), fill=fill, width=width)


def sample_many(terrain: Terrain, lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """Terrain heights at many points, read tile by tile."""
    fx, fy = tile_xy(lon, lat, TERRAIN_ZOOM)
    tx, ty = np.floor(fx).astype(np.int64), np.floor(fy).astype(np.int64)
    key = tx * 100000 + ty
    order = np.argsort(key, kind='stable')
    ks = key[order]
    starts = np.flatnonzero(np.r_[True, ks[1:] != ks[:-1]])
    ends = np.r_[starts[1:], len(ks)]
    out = np.zeros(len(lon), dtype=np.float32)
    for s, e in zip(starts, ends):
        sel = order[s:e]
        k = int(ks[s])
        h = terrain.tile(k // 100000, k % 100000)
        if h is None:
            continue
        pxx = np.clip((fx[sel] - k // 100000) * 256 - 0.5, 0, 254.999)
        pyy = np.clip((fy[sel] - k % 100000) * 256 - 0.5, 0, 254.999)
        x0, y0 = pxx.astype(int), pyy.astype(int)
        ax, ay = pxx - x0, pyy - y0
        out[sel] = (h[y0, x0] * (1 - ax) * (1 - ay) + h[y0, x0 + 1] * ax * (1 - ay)
                    + h[y0 + 1, x0] * (1 - ax) * ay + h[y0 + 1, x0 + 1] * ax * ay)
    return out


def view(terrain: Terrain, water: np.ndarray, lon: np.ndarray, lat: np.ndarray, look: np.ndarray):
    """
    For each spot: the relief within VIEW_M (m), and per direction how far the ground falls away below eye
    height where it's in sight (mean depression angle, degrees) and the water in sight that way (pixels).
    The best direction (or the given look where it's not NaN), with its drop and water.
    """
    n = len(lon)
    ang = np.radians(np.arange(DIRS) * 360 / DIRS)
    k = np.cos(np.radians(lat))[:, None, None]
    dn = (np.cos(ang)[:, None] * DISTS[None, :])[None]  # north, m
    de = (np.sin(ang)[:, None] * DISTS[None, :])[None]
    plat = lat[:, None, None] + dn / (math.pi / 180 * R)
    plon = lon[:, None, None] + de / (math.pi / 180 * R * k)
    h = sample_many(terrain, plon.ravel(), plat.ravel()).reshape(n, DIRS, len(DISTS))
    h0 = sample_many(terrain, lon, lat)
    eye = h0 + EYE
    a = np.degrees(np.arctan2(h - eye[:, None, None], DISTS[None, None, :]))
    seen = a >= np.maximum.accumulate(np.concatenate((np.full((n, DIRS, 1), -90.0), a[:, :, :-1]), axis=2), axis=2) - 0.2
    far = DISTS >= 350
    drop = (np.where(seen, np.maximum(-a, 0), 0)[:, :, far]).mean(axis=2)
    # water seen: raster pixels under the sight lines (every 100 m, up to the first hidden distance)
    steps = np.arange(100, VIEW_M + 1, 100, dtype=np.float32)
    wl = lat[:, None, None] + (np.cos(ang)[:, None] * steps[None, :])[None] / (math.pi / 180 * R)
    wo = lon[:, None, None] + (np.sin(ang)[:, None] * steps[None, :])[None] / (math.pi / 180 * R * k)
    x, y = px(wo, wl)
    x, y = np.clip(x.astype(int), 0, W - 1), np.clip(y.astype(int), 0, H - 1)
    wet = water[y, x] > 0
    hidden_at = np.where(seen, np.inf, DISTS[None, None, :]).min(axis=2)
    wet &= steps[None, None, :] < hidden_at[:, :, None]
    wsum = wet.sum(axis=2).astype(np.float32)
    # the best direction: drop and water, smoothed over neighbours
    score = drop + 0.15 * np.minimum(wsum, 15)
    sm = (score + 0.5 * np.roll(score, 1, axis=1) + 0.5 * np.roll(score, -1, axis=1)) / 2
    best = sm.argmax(axis=1)
    given = ~np.isnan(look)
    di = np.where(given, np.round(np.nan_to_num(look) / (360 / DIRS)).astype(int) % DIRS, best)
    rows = np.arange(n)
    relief = np.maximum(h.max(axis=(1, 2)), h0) - np.minimum(h.min(axis=(1, 2)), h0)
    # the open side: the direction the ground falls most within 800 m (for standing off a feature)
    near = (h0[:, None] - h[:, :, :3].mean(axis=2))
    open_dir = near.argmax(axis=1) * 360 / DIRS
    return relief, di * 360 / DIRS, drop[rows, di], wsum[rows, di], open_dir, h0


def read_lists(here: str):
    """The hand-picked spots (discover-featured.tsv: rows of id, kind, name, lat, lon, look, alt) and the denied ids (discover-deny.tsv)."""
    def rows(name):
        path = os.path.join(here, name)
        if not os.path.exists(path):
            return []
        with open(path, encoding='utf-8') as fh:
            return [line.rstrip('\n').split('\t') for line in fh if line.strip() and not line.startswith('#')]
    featured = []
    for r in rows('discover-featured.tsv'):
        r += [''] * (8 - len(r))
        fid, kind, name, la, lo, look, alt = r[:7]
        featured.append({'id': fid, 'kind': kind, 'name': name, 'lat': float(la) if la else None, 'lon': float(lo) if lo else None,
                         'look': float(look) if look else None, 'alt': float(alt) if alt else None})
    return featured, {r[0] for r in rows('discover-deny.tsv')}


def fnv1a(s: str) -> int:
    """32-bit FNV-1a of a string's UTF-8 bytes (src/discover.ts has the same, to find a spot's shard)."""
    h = 0x811C9DC5
    for b in s.encode():
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return h


def number(v: str | None) -> float | None:
    """A tag's leading number (`962`, `962.5 m`, `23;25`), else None."""
    m = re.match(r'\s*(\d+(?:[.,]\d+)?)', v or '')
    return float(m.group(1).replace(',', '.')) if m else None


def facts(kind: str, t: dict, ex: dict, ground: float) -> dict:
    """
    The one fact a spot's card shows, where OSM has it (DISCOVER.md): a summit's or viewpoint's height
    above the sea (`ele`, else for a summit the terrain's there to 10 m), a waterfall's own (`height`), the year a castle or landmark was built
    (`start_date`: its first year, a century `C13` as its first), a lake's area (km²).
    """
    if kind in ('peak', 'viewpoint'):
        e = number(t.get('ele'))
        if e and 0 < e < 3000:
            return {'ele': round(e)}
        # (the terrain's for a summit only: a viewpoint's height means little without its tag)
        if kind == 'peak' and ground > 20:
            return {'ele': int(round(ground, -1))}
    if kind == 'waterfall' and (h := number(t.get('height'))) and 1 <= h < 400:
        return {'height': round(h)}
    if kind in ('castle', 'landmark', 'mill', 'bridge', 'museum'):
        d = t.get('start_date') or ''
        if m := re.search(r'(?<!\d)(\d{3,4})(?!\d)', d):
            y = int(m.group(1))
        elif m := re.match(r'[Cc](\d{1,2})', d):
            y = (int(m.group(1)) - 1) * 100 + 1
        else:
            y = 0
        if 500 <= y <= 2030:
            return {'year': y}
    if kind == 'lake' and ex.get('area'):
        return {'area': round(ex['area'] / 1e6, 1 if ex['area'] < 1e7 else 0)}
    return {}


def published(merge: countrymerge.Merge, folder: str):
    """The spots of the build in `folder` (the published one) but those inside the new countries: by kind, and the featured ids in order."""
    by_kind = collections.defaultdict(list)
    for f in sorted(os.listdir(folder)):
        m = re.fullmatch(r'([a-z]+)-\d+\.json', f)
        if m:
            for r in json.load(open(os.path.join(folder, f), encoding='utf-8'))['spots']:
                if merge.keep_old(r['lat'], r['lon']):
                    by_kind[m.group(1)].append(r)
    featured = [r['id'] for r in json.load(open(os.path.join(folder, 'featured.json'), encoding='utf-8'))['spots'] if merge.keep_old(r['lat'], r['lon'])]
    return by_kind, featured


def write_site(out: str, pbf: str, spots: list, featured: list[str], merge: countrymerge.Merge | None = None, merge_dir: str | None = None):
    """
    The spots for the site (FORMAT.md, "Scenic spots"): index.json, and per kind its spots in shards of
    about SHARD_SPOTS, a spot in shard fnv1a(id) mod the kind's shard count. A new build each time; the
    old ones dropped (with `merge`: the published build's spots in `merge_dir` but inside the new countries
    joined, and its folder left for the upload to replace).
    """
    reader = osmium.io.Reader(pbf, osmium.osm.osm_entity_bits.NOTHING)
    extract_date = reader.header().get('osmosis_replication_timestamp') or ''
    reader.close()
    build = time.strftime('%Y%m%d%H%M', time.gmtime())
    root = os.path.join(out, 'discover')
    os.makedirs(os.path.join(root, build), exist_ok=True)
    by_kind = collections.defaultdict(list)
    for (cid, kind, lo, la, t, _, ex), sc, alat, alon, lk, al, row, h in spots:
        rec = {'id': cid, 'lat': round(float(la), 5), 'lon': round(float(lo), 5), 'score': round(float(sc), 2),
               'at': [round(float(alat), 5), round(float(alon), 5)], 'look': int(round(float(lk))) % 360, 'mode': 'drone',
               'alt': int(round(float(al)))}
        for key, v in (('name', t.get('name')), ('region', row[6]), ('town', row[7])):
            if v:
                rec[key] = v
        rec.update(facts(kind, t, ex, float(h)))
        detail = {k: t[k] for k in DETAIL_TAGS if t.get(k)}
        if detail:
            rec['tags'] = detail
        if not merge or merge.keep_new(rec['lat'], rec['lon']):
            by_kind[kind].append(rec)
    if merge:
        old, old_featured = published(merge, merge_dir)
        for kind, recs in old.items():
            have = {r['id'] for r in by_kind[kind]}
            by_kind[kind] = [r for r in recs if r['id'] not in have] + by_kind[kind]
        featured = old_featured + [f for f in featured if f not in old_featured]
    # the hand-picked in a file of their own too, in the file's order (the start page draws from it first)
    order = {fid: j for j, fid in enumerate(featured)}
    picked = sorted(({**r, 'kind': k} for k, recs in by_kind.items() for r in recs if r['id'] in order), key=lambda r: order[r['id']])
    with open(os.path.join(root, build, 'featured.json'), 'w', encoding='utf-8') as fh:
        json.dump({'spots': picked}, fh, ensure_ascii=False, separators=(',', ':'))
    # by map tile, every spot with its kind (near me: the tiles around a point)
    cells = collections.defaultdict(list)
    for k, recs in by_kind.items():
        for r in recs:
            cx, cy = tile_xy(r['lon'], r['lat'], CELL_ZOOM)
            cells[(int(cx), int(cy))].append({**r, 'kind': k})
    os.makedirs(os.path.join(root, build, 'cell'), exist_ok=True)
    for (cx, cy), recs in cells.items():
        with open(os.path.join(root, build, 'cell', f'{cx}-{cy}.json'), 'w', encoding='utf-8') as fh:
            json.dump({'spots': recs}, fh, ensure_ascii=False, separators=(',', ':'))
    kinds = {}
    for kind, recs in sorted(by_kind.items()):
        n = max(1, math.ceil(len(recs) / SHARD_SPOTS))
        shards = [[] for _ in range(n)]
        for r in recs:
            shards[fnv1a(r['id']) % n].append(r)
        for j, sh in enumerate(shards):
            with open(os.path.join(root, build, f'{kind}-{j}.json'), 'w', encoding='utf-8') as fh:
                json.dump({'spots': sh}, fh, ensure_ascii=False, separators=(',', ':'))
        kinds[kind] = {'count': len(recs), 'shards': n, 'game': kind not in DAY_TRIP_ONLY}
    index = {'format': 1, 'build': build, 'extract': os.path.basename(pbf), 'extractDate': extract_date, 'kinds': kinds, 'featured': len(picked),
             'cellZoom': CELL_ZOOM, 'cells': sorted(f'{x}-{y}' for x, y in cells),
             'attribution': '© OpenStreetMap contributors (ODbL); elevation: AWS Terrain Tiles; fame: Wikidata (CC0)'}
    with open(os.path.join(root, 'index.json'), 'w', encoding='utf-8') as fh:
        json.dump(index, fh, ensure_ascii=False, separators=(',', ':'))
        fh.write('\n')
    for name in os.listdir(root):
        if name not in (build, 'index.json') and not (merge and os.path.abspath(os.path.join(root, name)) == os.path.abspath(merge_dir)):
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
    size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(os.path.join(root, build)) for f in fs)
    log(f'  site: {sum(k["count"] for k in kinds.values())} spots in {sum(k["shards"] for k in kinds.values())} shards, {size / 2 ** 20:.1f} MB in {root}/{build}')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--pbf', required=True)
    p.add_argument('--report', required=True)
    p.add_argument('--out', help='also write the spots for the site under <out>/discover/ (FORMAT.md)')
    p.add_argument('--cache', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cache'))
    countrymerge.add_args(p)
    a = p.parse_args()
    merge = countrymerge.from_args(a)
    if a.countries:
        global COUNTRIES
        COUNTRIES = tuple(c.strip().upper() for c in a.countries.split(',') if c.strip())
        set_box(a.pbf, merge.mine if merge else None)
        log(f'countries {COUNTRIES}, raster {LON0:.2f},{LAT1:.2f}–{LON1:.2f},{LAT0:.2f} ({W} × {H})')
    os.makedirs(a.report, exist_ok=True)
    t0 = time.time()

    log('relations')
    rels = []
    for r in osmium.FileProcessor(a.pbf, osmium.osm.RELATION):
        why = want_rel(r.tags)
        if why:
            rels.append((r.id, why, kept(r.tags), [m.ref for m in r.members if m.type == 'w' and m.role in ('', 'outer', 'main_stream', 'side_stream')]))
    log(f'  {len(rels)}: {collections.Counter(w for _, w, _, _ in rels)}')

    log('ways')
    shapes = Shapes()
    why_way: dict[int, str] = {}
    for w in osmium.FileProcessor(a.pbf, osmium.osm.WAY).with_filter(osmium.filter.KeyFilter(*KEYS)):
        why = want_way(w.tags)
        if why:
            shapes.add(w, kept(w.tags))
            why_way[w.id] = why
    for w in osmium.FileProcessor(a.pbf, osmium.osm.WAY).with_filter(osmium.filter.TagFilter(*ROADS)):
        shapes.add(w, {'highway': w.tags['highway']})
        why_way[w.id] = 'road'
    members = {m for _, _, _, ms in rels for m in ms} - shapes.index.keys()
    for w in osmium.FileProcessor(a.pbf, osmium.osm.WAY).with_filter(osmium.filter.IdFilter(list(members)).enable_for(osmium.osm.WAY)):
        shapes.add(w, {})
        why_way[w.id] = 'member'
    log(f'  {len(shapes.ids)}: {collections.Counter(why_way.values())}, {rss_mb():.0f} MB')

    log('nodes')
    nodes = []  # (id, lon, lat, tags, why)
    for n in osmium.FileProcessor(a.pbf, osmium.osm.NODE).with_filter(osmium.filter.KeyFilter(*KEYS)):
        t = n.tags
        why = ('spot' if kind_of(t) else 'altstadt' if altstadt(t) else 'old' if old_feature(t)
               else 'square' if t.get('place') == 'square' and t.get('name') else None)
        if why:
            nodes.append((n.id, n.location.lon, n.location.lat, kept(t), why))
    log(f'  {len(nodes)}: {collections.Counter(x[4] for x in nodes)}')
    shapes.locate(a.pbf)
    log(f'  located, {rss_mb():.0f} MB')

    # rasters: water and motorways at 100 m, vineyards at 100 m, landscapes (their index) at 200 m
    log('rasters')
    water_img = Image.new('L', (W, H))
    road_img = Image.new('L', (W, H))
    vine_img = Image.new('L', (W, H))
    forest_img = Image.new('L', (W, H))
    country_img = Image.new('L', (W // 2 + 1, H // 2 + 1))
    wd, rd, vd = ImageDraw.Draw(water_img), ImageDraw.Draw(road_img), ImageDraw.Draw(vine_img)
    fd, cd = ImageDraw.Draw(forest_img), ImageDraw.Draw(country_img)
    lakes = []  # (ring, area, tags, id)
    rivers = []  # (line, tags, id)
    coast = []
    lands = []  # (area, kind, name, ring or line)
    for i, wid in enumerate(shapes.ids):
        why, t = why_way[wid], shapes.tags[i]
        pts = shapes.pts(i)
        if len(pts) < 2:
            continue
        closed = shapes.ends(i)[0] == shapes.ends(i)[1]
        if why == 'water':
            if t.get('natural') == 'coastline':
                draw_line(wd, pts, 255, 3)
                coast.append((pts, t, f'w{wid}'))
            elif t.get('waterway'):
                draw_line(wd, pts, 255, 2 if t.get('waterway') == 'river' else 1)
                if t.get('waterway') == 'river':
                    rivers.append((pts, t, f'w{wid}'))
            elif closed:
                draw_poly(wd, pts, 255)
                ar = area_m2(pts)
                if ar >= 2e5:
                    lakes.append((pts, ar, t, f'w{wid}'))
        elif why == 'road':
            draw_line(rd, pts, 255, 5)
        elif why == 'vineyard' and closed:
            draw_poly(vd, pts, 255)
        elif why == 'forest' and closed:
            draw_poly(fd, pts, 255)
        elif why == 'land':
            if closed:
                lands.append((area_m2(pts), t, pts, True))
            elif t.get('natural') == 'valley':
                lands.append((float(np.hypot(*np.diff(pts, axis=0).T).sum()) * 111e3 * 1500, t, pts, False))
    river_names = []  # (line, name) for rivers from relations too
    for rid, why, t, ms in rels:
        if why == 'river':
            for m in ms:
                if m in shapes.index:
                    river_names.append((shapes.pts(shapes.index[m]), t))
            continue
        for ring in rings(ms, shapes):
            ar = area_m2(ring)
            if why == 'water':
                draw_poly(wd, ring, 255)
                if ar >= 2e5:
                    lakes.append((ring, ar, t, f'r{rid}'))
            elif why == 'vineyard':
                draw_poly(vd, ring, 255)
            elif why == 'forest':
                draw_poly(fd, ring, 255)
            elif why == 'country':
                draw_poly(cd, ring, 255, scale=2)
            elif why == 'land':
                lands.append((ar, t, ring, True))
    water = np.asarray(water_img)
    roads = np.asarray(road_img)
    vines = np.asarray(vine_img)
    forest = np.asarray(forest_img)
    germany = np.asarray(country_img)
    # landscapes: the largest drawn first, so the smallest one around a point is the one read
    lands.sort(key=lambda x: -x[0])
    land_img = Image.new('I', (W // 2 + 1, H // 2 + 1))
    ld = ImageDraw.Draw(land_img)
    for j, (_, t, pts, closed) in enumerate(lands):
        if closed:
            draw_poly(ld, pts, j + 1, scale=2)
        else:
            draw_line(ld, pts, j + 1, 7, scale=2)
    land = np.asarray(land_img)
    log(f'  {len(lakes)} lakes, {len(rivers)} river ways, {len(lands)} landscapes, {rss_mb():.0f} MB')

    # candidates: (id, kind, lon, lat, tags, look or nan, extra)
    cands = []
    for nid, lon, lat, t, why in nodes:
        if why == 'spot':
            cands.append((f'n{nid}', kind_of(t), lon, lat, t, parse_direction(t.get('direction')), {}))
    for i, wid in enumerate(shapes.ids):
        if why_way[wid] == 'spot':
            pts = shapes.pts(i)
            if len(pts):
                t = shapes.tags[i]
                c = pts.mean(axis=0)
                # its main direction (a bridge mapped as an area too): the points' principal axis
                m = (pts - c) * [math.cos(math.radians(c[1])), 1]
                ev = np.linalg.eigh(m.T @ m)[1][:, -1] if len(pts) > 1 else np.array([0.0, 1.0])
                axis = math.degrees(math.atan2(ev[0], ev[1])) % 360
                cands.append((f'w{wid}', kind_of(t), c[0], c[1], t, parse_direction(t.get('direction')), {'axis': axis}))
    for rid, why, t, ms in rels:
        if why == 'spot':
            rs = rings(ms, shapes)
            if rs:
                c = np.concatenate(rs).mean(axis=0)
                cands.append((f'r{rid}', kind_of(t), c[0], c[1], t, None, {}))
    # rivers every 500 m, lake shores every 300 m, coast every 500 m
    for pts, t, sid in rivers:
        for j, (lon, lat, hd) in enumerate(along(pts, 500)):
            cands.append((f'{sid}.{j}', 'river', lon, lat, t, None, {'along': hd}))
    for ring, ar, t, sid in lakes:
        for j, (lon, lat, hd) in enumerate(along(ring, 300)):
            cands.append((f'{sid}.{j}', 'lake', lon, lat, t, None, {'area': ar}))
    for pts, t, sid in coast:
        for j, (lon, lat, hd) in enumerate(along(pts, 500)):
            cands.append((f'{sid}.{j}', 'coast', lon, lat, t, None, {}))
    # old towns: old features counted per 250 m cell
    old = collections.defaultdict(list)
    squares = []
    for nid, lon, lat, t, why in nodes:
        if why == 'old':
            old[(int(lon * 444), int(lat * 444))].append((lon, lat))
        elif why == 'square':
            squares.append((f'n{nid}', lon, lat, t))
    alt = [(f'n{nid}', lon, lat, t) for nid, lon, lat, t, why in nodes if why == 'altstadt']
    for i, wid in enumerate(shapes.ids):
        if why_way[wid] == 'altstadt' and len(shapes.pts(i)):
            c = shapes.pts(i).mean(axis=0)
            alt.append((f'w{wid}', c[0], c[1], shapes.tags[i]))
        if why_way[wid] in ('old', 'square'):
            pts = shapes.pts(i)
            if len(pts):
                c = pts.mean(axis=0)
                if why_way[wid] == 'old':
                    old[(int(c[0] * 444), int(c[1] * 444))].append((c[0], c[1]))
                else:
                    squares.append((f'w{wid}', c[0], c[1], shapes.tags[i]))
    # an Altstadt mapped as a place, and named squares (the Marktplatz) with many old features within ~500 m
    for places_, least in ((alt, 0), (squares, 15)):
        for aid, lon, lat, t in places_:
            cx, cy = int(lon * 444), int(lat * 444)
            n_old = sum(len(old.get((cx + dx, cy + dy), ())) for dx in range(-2, 3) for dy in range(-2, 3))
            if n_old >= least:
                cands.append((aid, 'oldtown', lon, lat, t, None, {'old': n_old}))
    # vineyards: 500 m blocks at least a third under vines
    vb = vines[: H // 5 * 5, : W // 5 * 5].reshape(H // 5, 5, W // 5, 5).mean(axis=(1, 3)) / 255
    for by, bx in zip(*np.nonzero(vb >= 1 / 3)):
        lon, lat = LON0 + (bx * 5 + 2.5) / KX, LAT0 - (by * 5 + 2.5) / KY
        cands.append((f'v{bx}_{by}', 'vineyard', lon, lat, {}, None, {'share': float(vb[by, bx])}))
    # hand-picked spots of their own (no OSM feature to start from)
    featured, denied = read_lists(os.path.dirname(os.path.abspath(__file__)))
    for f in featured:
        if not f['id']:
            f['id'] = 'f-' + re.sub(r'\W+', '-', unicodedata.normalize('NFKD', f['name']).encode('ascii', 'ignore').decode().lower()).strip('-')
            cands.append((f['id'], f['kind'], f['lon'], f['lat'], {'name': f['name']}, f['look'], {'old': 0, 'area': 1e6, 'share': 1.0}))
    log(f'candidates: {len(cands)} {collections.Counter(c[1] for c in cands)}; {len(featured)} hand-picked, {len(denied)} denied')

    # the terrain where they are, and the view
    lon = np.array([c[2] for c in cands])
    lat = np.array([c[3] for c in cands])
    inside = (lon > LON0) & (lon < LON1) & (lat > LAT1) & (lat < LAT0)
    # only in the game's countries (Germany, Austria): their borders from OSM, where they were read
    if germany.any():
        gx = np.clip(((lon - LON0) * KX / 2).astype(int), 0, germany.shape[1] - 1)
        gy = np.clip(((LAT0 - lat) * KY / 2).astype(int), 0, germany.shape[0] - 1)
        inside &= germany[gy, gx] > 0
    else:
        log('  no border of Germany read: the box only')
    terrain = Terrain(a.cache)
    fx, fy = tile_xy(lon[inside], lat[inside], TERRAIN_ZOOM)
    need = set()
    # 3 km either way: half a z12 tile and more
    for d in (-1, 0, 1):
        for e in (-1, 0, 1):
            need |= set(zip(np.floor(fx + d * 0.6).astype(int).tolist(), np.floor(fy + e * 0.6).astype(int).tolist()))
    terrain.fetch(need)
    n = len(cands)
    relief = np.zeros(n, np.float32); look = np.full(n, np.nan, np.float32); drop = np.zeros(n, np.float32)
    wet = np.zeros(n, np.float32); open_dir = np.zeros(n, np.float32); ground = np.zeros(n, np.float32)
    given = np.array([np.nan if c[5] is None else c[5] for c in cands], dtype=np.float32)
    idx = np.flatnonzero(inside)
    fx, fy = tile_xy(lon[idx], lat[idx], 10)
    idx = idx[np.lexsort((np.floor(fy), np.floor(fx)))]  # by area, for the tile cache
    for s in range(0, len(idx), 20000):
        sel = idx[s:s + 20000]
        r = view(terrain, water, lon[sel], lat[sel], given[sel])
        relief[sel], look[sel], drop[sel], wet[sel], open_dir[sel], ground[sel] = r
        if s and s % 200000 == 0:
            log(f'  view {s}')
    log(f'  views done, {rss_mb():.0f} MB')

    # how well known each is (Wikidata)
    links = sitelinks({q for c in cands if (q := qid(c[4]))}, os.path.join(a.cache, 'wikidata-sitelinks.tsv'))
    # a QID on several separate things is a concept (`wikidata` meaning the subject: wild boar on a hunting
    # stand, a saint on the churches named after them), not the place: no fame from it
    used = collections.Counter(q for c in cands if (q := qid(c[4])) and not '.' in c[0])
    for q, c in used.items():
        if c >= 3:
            links[q] = 0
    # ... and one that isn't the place it's on (checked where it would count: 3 articles or more): an
    # item without coordinates, or whose labels don't match the OSM name (Hoher Hahn's is its town's)
    known = {q for q, n in links.items() if n >= 3}
    info = items(known, os.path.join(a.cache, 'wikidata-items.jsonl'))
    wrong = set()
    for c in cands:
        q = qid(c[4])
        if q in info and (not info[q][0] or (c[4].get('name') and not same_place(c[4]['name'], info[q][1]))):
            wrong.add(c[0].split('.')[0])

    # forest in view (FOREST_FREE): along the view for spots seen from, around the sight for those looked at
    woods = np.zeros(n, np.float32)
    at_sight = np.array([POSE[c[1]][0] > 0 for c in cands])
    k_m = math.pi / 180 * R
    cos_lat = np.cos(np.radians(lat))
    d = np.arange(100, 501, 100, dtype=np.float64)
    ang = np.radians(look.astype(np.float64))[:, None, None] + np.radians(np.array([-15.0, 0.0, 15.0]))[None, :, None]
    sl = lat[:, None, None] + np.cos(ang) * d[None, None, :] / k_m
    so = lon[:, None, None] + np.sin(ang) * d[None, None, :] / (k_m * cos_lat[:, None, None])
    ring = [(dx, dy) for dx in range(-3, 4) for dy in range(-3, 4) if 0 < dx * dx + dy * dy <= 9]
    dl = lat[:, None] + np.array([dy for _, dy in ring])[None, :] * 100 / k_m
    do = lon[:, None] + np.array([dx for dx, _ in ring])[None, :] * 100 / (k_m * cos_lat[:, None])

    def share(la_, lo_):
        x_, y_ = px(lo_, la_)
        x_, y_ = np.clip(x_.astype(int), 0, W - 1), np.clip(y_.astype(int), 0, H - 1)
        land = water[y_, x_] == 0
        f = (forest[y_, x_] > 0) & land
        ax = tuple(range(1, f.ndim))
        return f.sum(axis=ax) / np.maximum(1, land.sum(axis=ax))

    woods[~at_sight] = share(sl[~at_sight], so[~at_sight])
    woods[at_sight] = share(dl[at_sight], do[at_sight])
    log(f'  forest in view: {np.mean(woods[inside] > 0.7) * 100:.0f} % of the candidates mostly forest')

    # scores
    x, y = px(lon, lat)
    xi, yi = np.clip(x.astype(int), 0, W - 1), np.clip(y.astype(int), 0, H - 1)
    motorway = roads[yi, xi] > 0
    score = np.zeros(n, np.float32)
    parts = []
    for i, (cid, kind, _, _, t, _, ex) in enumerate(cands):
        nota = notability(t, links) if cid.split('.')[0] not in wrong else notability({k: v for k, v in t.items() if k != 'wikidata'}, links)
        rf, dr, wt = float(relief[i]), float(drop[i]), float(wet[i])
        if kind == 'viewpoint':
            s = 1 + min(dr / 2, 3) + min(wt / 8, 1.5) + 0.5 * nota + min(rf / 200, 1)
        elif kind == 'peak':
            s = min(rf / 100, 3) + min(dr / 2, 2) + 0.6 * nota
        elif kind == 'waterfall':
            s = 2 + 0.6 * nota + min(rf / 150, 1.5)
        elif kind == 'castle':
            # manor houses (Gutshäuser) are tagged as castles by the thousand: scored as landmarks
            manor = t.get('castle_type') in ('manor', 'stately', 'manor_house')
            s = (0.5 if manor else 2) + 0.6 * nota + min(rf / 100, 2) + min(wt / 10, 1)
        elif kind == 'landmark':
            # a wikidata tag alone is every village church: Wikipedia articles, cathedrals and towers count more
            s = 0.3 + 0.5 * nota + 0.5 * (t.get('man_made') in ('tower', 'observation_tower')) + min(rf / 200, 0.5)
        elif kind == 'oldtown':
            s = 1.5 + min(ex['old'] / 20, 3) + 0.5 * nota + min(rf / 200, 0.5)
        elif kind == 'river':
            s = min(rf / 80, 4) + (1 if t.get('wikidata') else 0.5 if t.get('name') else 0) + min(wt / 15, 1)
        elif kind == 'lake':
            s = 0.8 * math.log10(ex['area'] / 1e5) + min(rf / 150, 1.5) + 0.3 * nota + min(dr / 2, 1)
        elif kind == 'coast':
            s = 2 + min(rf / 40, 2) + 0.3 * nota
        elif kind == 'beach':
            s = 0.5 + min(wt / 8, 1.5) + 0.5 * nota + min(rf / 40, 1.5)
        elif kind == 'rocks':
            s = 0.5 + min(rf / 100, 2.5) + 0.6 * nota - (0 if t.get('name') else 1.5)
        elif kind == 'vineyard':
            s = 2 * ex['share'] + min(rf / 80, 3) + min(wt / 10, 1) - (2 if rf < 60 else 0)
        elif kind == 'bridge':
            s = 1.5 + 0.6 * nota
        elif kind in DAY_TRIP_ONLY:
            # named, it's a day trip (from 2.3); its fame ranks it
            s = 2 + 0.6 * nota
        else:  # mill, lighthouse
            s = 1 + 0.6 * nota + (1.5 if t.get('man_made') == 'lighthouse' else 0)
        if motorway[i]:
            s -= 5 if kind == 'bridge' else 2  # motorway viaducts aren't sights
        # forest in view: where it's most of what's seen, treetops are all there is
        # (a zoo or a bath in the woods is as good a day out)
        if kind not in DAY_TRIP_ONLY:
            s -= FOREST_PENALTY * max(0.0, float(woods[i]) - FOREST_FREE) / (1 - FOREST_FREE)
        if not inside[i]:
            s = -99
        score[i] = s
        parts.append(f'nota={nota:g} relief={rf:.0f} drop={dr:.1f} water={wt:.0f} forest={woods[i]:.2f}{" motorway" if motorway[i] else ""}')

    # duplicates and sampled points, best first (see DUP_M)
    order = np.argsort(-score)
    names = [(c[4].get('name') or '').casefold() for c in cands]

    def feature(i):
        """The feature a sampled point lies on: a river by its name, a lake by its ID, all coast and vineyards one."""
        cid, kind, t = cands[i][0], cands[i][1], cands[i][4]
        return (kind, t.get('name') or cid.split('.')[0]) if kind == 'river' else (kind, cid.split('.')[0]) if kind == 'lake' else (kind,)

    def same(i, j, d):
        if (d < DUP_M and cands[i][1] == cands[j][1]) or (names[i] and names[i] == names[j] and d < DUP_NAME_M):
            return True
        return cands[i][1] in SAMPLED and cands[j][1] == cands[i][1] and d < SAMPLED[cands[i][1]] and feature(i) == feature(j)
    grid = collections.defaultdict(list)  # 1 km cells -> kept indices
    kept_i = []
    per_kind = collections.Counter()
    k_lat = 1000 / (math.pi / 180 * R)
    for i in order:
        if score[i] < -50:  # outside Germany
            break
        kind = cands[i][1]
        gx, gy = int(lon[i] / (k_lat / math.cos(math.radians(lat[i])))), int(lat[i] / k_lat)
        space = SAMPLED.get(kind, DUP_NAME_M)
        r = math.ceil(space / 1000)
        near = (j for dx in range(-r, r + 1) for dy in range(-r, r + 1) for j in grid.get((gx + dx, gy + dy), ()))
        if all(not same(i, j, dist_m(lon[i], lat[i], lon[j], lat[j])) for j in near):
            grid[(gx, gy)].append(i)
            kept_i.append(i)
            per_kind[kind] += 1
    log(f'deduplicated {len(kept_i)}: {per_kind}')
    # the best of each kind (kept_i is best first)
    rank = collections.Counter()
    best = []
    for i in kept_i:
        kind = cands[i][1]
        # (the day trips only: all of them that are named)
        if kind in DAY_TRIP_ONLY and score[i] >= DAY_TRIP_FLOOR or score[i] >= FLOOR and rank[kind] < KIND_KEEP * per_kind[kind]:
            best.append(i)
        rank[kind] += 1
    # the hand-picked always (once each); the denied never
    fid = {f['id'] for f in featured}
    have = {cands[i][0] for i in best}
    for i, c in enumerate(cands):
        if c[0] in fid and c[0] not in have and inside[i]:
            best.append(i)
            have.add(c[0])
    kept_i = [i for i in best if cands[i][0] not in denied and cands[i][0].split('.')[0] not in denied]
    missing = fid - {cands[i][0] for i in kept_i}
    if missing:
        log(f'  hand-picked not found: {sorted(missing)}')
    per_kind = collections.Counter(cands[i][1] for i in kept_i)
    log(f'kept {len(kept_i)}: {per_kind}')
    # every candidate in Germany scoring over 1, for tuning: kept or not
    kept_set = set(kept_i)
    with open(os.path.join(a.report, 'candidates.tsv'), 'w', encoding='utf-8', newline='') as fh:
        wr = csv.writer(fh, delimiter='\t', lineterminator='\n')
        wr.writerow(['id', 'kind', 'lat', 'lon', 'score', 'kept', 'name', 'parts'])
        for i in order:
            if score[i] <= 1:
                break
            c = cands[i]
            wr.writerow([c[0], c[1], f'{c[3]:.5f}', f'{c[2]:.5f}', f'{score[i]:.2f}', int(i in kept_set), c[4].get('name', ''), parts[i]])

    # region (landscape) and nearest town, state, from GeoNames
    places = []
    # (the game's countries: COUNTRIES.md; a state by its country and code, as admin1CodesASCII.txt keys it)
    for cc in COUNTRIES:
        with zipfile.ZipFile(os.path.join(a.cache, f'{cc}.zip')) as z:
            for line in io.TextIOWrapper(z.open(f'{cc}.txt'), encoding='utf-8'):
                r = line.rstrip('\n').split('\t')
                if r[6] == 'P' and r[7] in ('PPL', 'PPLA', 'PPLA2', 'PPLA3', 'PPLA4', 'PPLC') and int(r[14] or 0) >= 1000:
                    places.append((float(r[5]), float(r[4]), r[1], f'{cc}.{r[10]}', int(r[14])))
    admin = {}
    with open(os.path.join(a.cache, 'admin1CodesASCII.txt'), encoding='utf-8') as fh:
        for line in fh:
            r = line.split('\t')
            if r[0].split('.')[0] in COUNTRIES:
                admin[r[0]] = r[1]
    pgrid = collections.defaultdict(list)
    for j, pl in enumerate(places):
        pgrid[(int(pl[0] * 10), int(pl[1] * 10))].append(j)

    def town(lo, la):
        best, bd = None, 1e18
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                for j in pgrid.get((int(lo * 10) + dx, int(la * 10) + dy), ()):
                    d = dist_m(lo, la, places[j][0], places[j][1]) / math.sqrt(1 + places[j][4] / 20000)
                    if d < bd:
                        best, bd = places[j], d
        return best

    # start poses of the spots kept
    ki = np.array(kept_i, dtype=np.int64)
    off = np.array([POSE[cands[i][1]][0] for i in kept_i], dtype=np.float64)
    base = np.array([POSE[cands[i][1]][1] for i in kept_i], dtype=np.float64)
    over = np.array([POSE[cands[i][1]][2] for i in kept_i])
    od = np.radians(open_dir[ki].astype(np.float64))
    k_m = math.pi / 180 * R
    # a bridge from its side: across its axis, on the lower of the two
    for n_, i in enumerate(kept_i):
        ax = cands[i][6].get('axis')
        if cands[i][1] == 'bridge' and ax is not None:
            sides = np.radians([ax + 90, ax - 90])
            sl = lat[i] + off[n_] * np.cos(sides) / k_m
            so = lon[i] + off[n_] * np.sin(sides) / (k_m * math.cos(math.radians(lat[i])))
            od[n_] = sides[int(np.argmin(sample_many(terrain, so, sl)))]
    at_lat = lat[ki] + off * np.cos(od) / k_m
    at_lon = lon[ki] + off * np.sin(od) / (k_m * np.cos(np.radians(lat[ki])))
    cam_ground = sample_many(terrain, at_lon, at_lat)
    # looking at something high (an Alpine summit): nearer, till it's within the drone's height limit
    for f in (0.8, 0.6, 0.45, 0.3, 0.2):
        high = over & (ground[ki] - cam_ground + base > ALT_MAX - 10)
        if not high.any():
            break
        d_ = off[high] * f
        at_lat[high] = lat[ki][high] + d_ * np.cos(od[high]) / k_m
        at_lon[high] = lon[ki][high] + d_ * np.sin(od[high]) / (k_m * np.cos(np.radians(lat[ki][high])))
        cam_ground[high] = sample_many(terrain, at_lon[high], at_lat[high])
    alt = np.where(over, np.maximum(base, ground[ki] - cam_ground + base), base).clip(5, ALT_MAX)
    view_look = look[ki].astype(np.float64)
    pose_look = np.where(off > 0, (np.degrees(od) + 180) % 360, view_look)
    for n_, i in enumerate(kept_i):
        hd = cands[i][6].get('along')
        if hd is not None:  # along the river, the way nearer its best view
            pose_look[n_] = hd if math.cos(math.radians(hd - view_look[n_])) >= 0 else (hd + 180) % 360
    # the hand-picked: where the file says otherwise, as it says (a spot of its own: all of it)
    by_id = {f['id']: f for f in featured}
    for n_, i in enumerate(kept_i):
        f = by_id.get(cands[i][0])
        if not f:
            continue
        if f['lat'] is not None:
            at_lat[n_], at_lon[n_] = f['lat'], f['lon']
        if f['look'] is not None:
            pose_look[n_] = f['look']
        if f['alt'] is not None:
            alt[n_] = f['alt']

    rows = []
    with_land = 0
    states = collections.Counter()
    for n_, i in enumerate(kept_i):
        cid, kind, lo, la, t, _, ex = cands[i]
        lx, ly = int((lo - LON0) * KX / 2), int((LAT0 - la) * KY / 2)
        lj = int(land[min(ly, land.shape[0] - 1), min(lx, land.shape[1] - 1)])
        region = re.sub(r'^Naturpark\s+', '', lands[lj - 1][1].get('name', '')) if lj else ''
        with_land += bool(region)
        tw = town(lo, la)
        state = admin.get(tw[3], '') if tw else ''
        states[state] += 1
        rows.append((cid, kind, f'{la:.5f}', f'{lo:.5f}', f'{score[i]:.2f}', t.get('name', ''), region, tw[2] if tw else '', state,
                     f'{at_lat[n_]:.5f}', f'{at_lon[n_]:.5f}', f'{pose_look[n_]:.0f}', 'drone', f'{alt[n_]:.0f}', parts[i]))
    with open(os.path.join(a.report, 'spots.tsv'), 'w', encoding='utf-8', newline='') as fh:
        wr = csv.writer(fh, delimiter='\t', lineterminator='\n')
        wr.writerow(['id', 'kind', 'lat', 'lon', 'score', 'name', 'region', 'town', 'state', 'at_lat', 'at_lon', 'look', 'mode', 'alt', 'parts'])
        wr.writerows(rows)

    if a.out:
        write_site(a.out, a.pbf, [(cands[i], score[i], at_lat[n_], at_lon[n_], pose_look[n_], alt[n_], rows[n_], ground[i])
                                  for n_, i in enumerate(kept_i)], [f['id'] for f in featured], merge, a.merge)

    # report
    with open(os.path.join(a.report, 'report.txt'), 'w', encoding='utf-8') as fh:
        def out(*s):
            print(*s, file=fh)
        out(f'candidates {len(cands)}, kept {len(kept_i)}, with a landscape name {with_land} ({100 * with_land / max(len(kept_i), 1):.0f} %)')
        out(f'run {time.time() - t0:.0f} s, peak {rss_mb():.0f} MB\n')
        out('kind          candidates  >=floor   kept   score p10 / p50 / p90 (candidates in Germany)')
        for kind in KIND_COLOURS:
            sc = np.array([score[i] for i, c in enumerate(cands) if c[1] == kind and inside[i]])
            q = np.percentile(sc, [10, 50, 90]) if len(sc) else [0, 0, 0]
            out(f'{kind:12} {len(sc):11} {int((sc >= FLOOR).sum()):8} {per_kind[kind]:6}   {q[0]:.1f} / {q[1]:.1f} / {q[2]:.1f}')
        out('\nstates')
        for s, c in states.most_common():
            out(f'  {s or "?":28} {c}')
        out('\nlandscapes used most')
        for s, c in collections.Counter(r[6] for r in rows if r[6]).most_common(40):
            out(f'  {s:40} {c}')
    # map
    sc = 8
    img = Image.new('RGB', (W // sc, H // sc), (250, 250, 245))
    wsmall = Image.fromarray(water).resize((W // sc, H // sc), Image.BOX)
    img.paste((180, 210, 240), mask=wsmall.point(lambda v: 255 if v > 20 else 0))
    dr = ImageDraw.Draw(img)
    for i in kept_i:
        xx, yy = (lon[i] - LON0) * KX / sc, (LAT0 - lat[i]) * KY / sc
        dr.ellipse((xx - 1.5, yy - 1.5, xx + 1.5, yy + 1.5), fill=KIND_COLOURS[cands[i][1]])
    for j, (kind, col) in enumerate(KIND_COLOURS.items()):
        dr.rectangle((10, 10 + j * 16, 22, 22 + j * 16), fill=col)
        dr.text((28, 10 + j * 16), f'{kind} {per_kind[kind]}', fill=(0, 0, 0))
    img.save(os.path.join(a.report, 'map.png'))
    log(f'done in {time.time() - t0:.0f} s, peak {rss_mb():.0f} MB')


if __name__ == '__main__':
    main()
