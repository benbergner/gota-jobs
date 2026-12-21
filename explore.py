#!/usr/bin/env python3
"""
Exploring on the ground (EXPLORE.md): the sights worth a name and a card (1), and the facts for the
lines along the way (2): who a street is named after, the river crossed, the town entered.

From OpenStreetMap (what's where: the `wikidata`, `heritage`, `historic` and `name:etymology:wikidata`
tags), Wikidata (fame, facts, descriptions; CC0), Wikipedia (the first sentences of the article; CC BY-SA)
and Wikimedia Commons (the article's image, its author and licence). Writes into --report:

  sights.tsv   the sights kept, best first: id, q, kind, fame, lat, lon, name, description, year
  report.txt   counts per kind, how many with text and image, the cells' sizes, run time

and with --out the site's files (jobs/FORMAT.md, "Exploring"):

  python explore.py --pbf ../.cache/tiles/europe_germany.osm.pbf --report out/explore
  python explore.py --pbf ... --report out/explore --out ../public/data
  python explore.py --pbf ../.cache/tiles/europe_ch-li.osm.pbf --report out/ch/explore --out ../public/data \
    --merge ../public/data/explore/<published build> --countries CH,LI \
    --outlines ../.cache/countries/ch/search/regions.jsonl --covered ../.cache/published-search/regions.json
                one country group's build merged into the published one (jobs/countrymerge.py)

The extract is cut down first with `osmium tags-filter` (cache/explore-filtered.osm.pbf, ~350 MB, ~1 min)
and read once into cache/explore-osm.json.gz; the Wikidata items, the articles' sentences and the images'
credits are cached in cache/explore-*.jsonl (asked for again only with --refresh).
"""
import argparse
import collections
import concurrent.futures as cf
import gzip
import html
import http.client
import json
import math
import os
import re
import shutil
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import osmium
from PIL import Image, ImageDraw

import countrymerge
from discover import qid, sitelinks
import numpy as np
from routes import E5, dist_m, encode, log, rss_mb, simplify, tile_xy

USER_AGENT = 'GoPlayEarth-explore/0.1 (https://goplayearth.com)'
# the extract's own caches (read_osm, plants): '' for the whole build, '-<extract>' for one country group's (--merge)
EXTRACT_TAG = ''
WD_API = 'https://www.wikidata.org/w/api.php?'
LANGS = ('de', 'en')
# (SWITZERLAND.md 7: Romandie's and Ticino's best articles are French and Italian: a card's text in them where there
# is none in German or English, the client says which; both() keeps them only then)
SOURCE_LANGS = ('fr', 'it')
WIKI_LANGS = LANGS + SOURCE_LANGS
# the site's files: one per map tile of this zoom (z10: ~25 × 16 km in Germany), a few a drive
CELL_ZOOM = 10
FORMAT = 1

# What isn't a sight, though it may have an article: streets and places (2 has them), boundaries,
# routes, lines (railways, rivers: 2), shops and companies, areas one is in rather than looks at.
NOT_SIGHT_KEYS = ('highway', 'place', 'boundary', 'route', 'shop', 'office', 'craft', 'power', 'public_transport',
                  'brand', 'operator:wikidata')
NOT_SIGHT = {
    'landuse': None,  # (all but cemeteries, below)
    'railway': {'rail', 'abandoned', 'razed', 'tram', 'light_rail', 'subway', 'narrow_gauge', 'disused', 'construction',
                'tram_stop', 'stop', 'platform', 'preserved', 'funicular', 'monorail', 'miniature', 'proposed'},
    'waterway': {'river', 'stream', 'canal', 'ditch', 'drain', 'riverbank', 'brook'},
    'leisure': {'nature_reserve', 'pitch', 'sports_centre', 'fitness_centre', 'marina', 'playground', 'golf_course',
                'track', 'swimming_pool'},
    'amenity': {'school', 'kindergarten', 'fire_station', 'police', 'bank', 'pharmacy', 'fuel', 'parking', 'hospital',
                'clinic', 'doctors', 'social_facility', 'post_office', 'bus_station', 'courthouse', 'prison', 'college',
                'nursing_home', 'childcare', 'community_centre', 'bar', 'pub', 'cafe', 'restaurant', 'fast_food',
                'car_rental', 'ferry_terminal', 'research_institute', 'public_building', 'events_venue', 'casino', 'cinema',
                'brothel', 'stripclub', 'swingerclub', 'nightclub', 'love_hotel', 'gambling'},
    'tourism': {'hotel', 'hostel', 'guest_house', 'camp_site', 'caravan_site', 'apartment', 'chalet', 'information',
                'motel', 'alpine_hut', 'wilderness_hut'},
    'natural': {'water', 'wetland', 'wood', 'scrub', 'heath', 'grassland', 'bay', 'strait', 'ridge', 'valley',
                'mountain_range', 'coastline', 'sand', 'mud', 'shingle', 'fell', 'moor', 'bare_rock'},
    'man_made': {'pipeline', 'works', 'wastewater_plant', 'reservoir_covered', 'mineshaft', 'adit', 'embankment',
                 'breakwater', 'groyne', 'pier', 'dyke', 'cutline', 'water_works', 'storage_tank', 'silo', 'quay'},
    'building': {'school', 'hospital', 'office', 'commercial', 'industrial', 'retail', 'hotel', 'apartments',
                 'kindergarten', 'university', 'college', 'warehouse', 'government', 'public', 'train_station'},
    'historic': {'boundary_stone', 'milestone', 'district_boundary', 'stolperstein', 'tomb', 'grave', 'charcoal_pile',
                 'mine_shaft', 'aircraft', 'tank', 'vehicle', 'locomotive', 'railway_car', 'cannon', 'ship'},
    'type': {'route', 'route_master', 'public_transport', 'site', 'boundary', 'waterway', 'network', 'street',
             'associatedStreet', 'collection'},
}
# Kept without an article: what OSM tags as historic or heritage and names (the card says what it is
# and when, from the tags), but not the many small things (crosses, stones, Stolpersteine, plaques).
OSM_ONLY_HISTORIC = {'castle', 'ruins', 'manor', 'city_gate', 'citywalls', 'archaeological_site', 'monument', 'tower',
                     'church', 'monastery', 'palace', 'fort', 'building', 'technical_monument', 'mine', 'farm', 'house',
                     'bridge', 'mill', 'water_mill', 'windmill', 'chapel', 'wayside_chapel', 'industrial', 'heritage',
                     'battlefield', 'gallows', 'abbey', 'synagogue', 'castle_wall', 'bunker', 'tree_shrine', 'yes'}


def sight_kind(t: dict) -> str:
    """The icon a sight gets, from its tags: what it is, roughly."""
    g = t.get
    h, b, a, m, n, tour, lei = g('historic'), g('building'), g('amenity'), g('man_made'), g('natural'), g('tourism'), g('leisure')
    if a == 'place_of_worship' or h in ('church', 'chapel', 'monastery', 'abbey', 'wayside_chapel', 'synagogue') or b in (
            'church', 'cathedral', 'chapel', 'mosque', 'synagogue', 'temple', 'monastery'):
        return 'church'
    if h in ('castle', 'fort', 'manor', 'palace') or b in ('castle', 'palace'):
        return 'castle'
    if h in ('ruins', 'archaeological_site', 'citywalls', 'castle_wall', 'city_gate', 'battlefield', 'gallows'):
        return 'ruins'
    if tour in ('museum', 'gallery') or a in ('arts_centre',):
        return 'museum'
    if h in ('memorial', 'monument') or tour == 'artwork' or a == 'fountain':
        return 'monument'
    if m in ('tower', 'lighthouse', 'water_tower', 'chimney', 'communications_tower', 'mast') or h == 'tower' or b == 'tower':
        return 'tower'
    if m in ('windmill', 'watermill') or h in ('mill', 'water_mill', 'windmill'):
        return 'mill'
    if m in ('bridge', 'dam') or g('waterway') in ('dam', 'weir', 'lock_gate') or h == 'bridge':
        return 'bridge'
    if g('railway') in ('station', 'halt') or b == 'train_station':
        return 'station'
    if n or g('waterway') == 'waterfall':
        return 'nature'
    if lei in ('park', 'garden') or g('landuse') == 'cemetery' or a == 'grave_yard':
        return 'park'
    if lei in ('stadium',) or b == 'stadium' or tour in ('zoo', 'theme_park', 'aquarium'):
        return 'leisure'
    if a in ('theatre', 'townhall', 'library', 'university', 'concert_hall', 'planetarium') or b in ('townhall', 'theatre'):
        return 'building'
    if tour == 'viewpoint':
        return 'viewpoint'
    return 'sight'


def is_sight(t: dict) -> bool:
    """Whether a feature with a `wikidata` tag may be a sight (its fame decides later)."""
    if any(k in t for k in NOT_SIGHT_KEYS):
        return False
    for k, vs in NOT_SIGHT.items():
        v = t.get(k)
        if v is None:
            continue
        if k == 'landuse' and v != 'cemetery':
            return False
        if vs is not None and v in vs:
            return False
    return True


def osm_only(t: dict) -> bool:
    """A named historic or heritage feature without an item: kept as a sight from the tags alone."""
    if not t.get('name') or 'wikidata' in t:
        return False
    h = t.get('historic')
    if h is None:
        return 'heritage' in t and ('building' in t or 'man_made' in t) and is_sight(t)
    return h in OSM_ONLY_HISTORIC and (h != 'yes' or 'heritage' in t) and t.get('memorial') != 'stolperstein'


# tags kept of a sight (for its card where there's no item, and its name in either language)
KEEP = ['name', 'name:de', 'name:en', 'wikidata', 'wikipedia', 'historic', 'heritage', 'tourism', 'amenity', 'building',
        'man_made', 'natural', 'leisure', 'railway', 'waterway', 'landuse', 'start_date', 'height', 'ele', 'architect',
        'ruins', 'castle_type', 'memorial', 'description', 'inscription', 'denomination', 'religion', 'tower:type']


# the places that are towns; and the boundaries a town without an item takes its item from (Austria tags
# `wikidata` on the municipality, not on its place node: Wörgl, Lienz, Imst): its admin_centre or label member,
# else the one place of its name in the boundary's box, the names alike (town_name_alike)
TOWN_PLACES = ('city', 'town', 'village', 'suburb', 'borough', 'quarter')
TOWN_BOUNDARY_LEVELS = ('8', '9', '10')


def town_name_alike(place: str, boundary: str) -> bool:
    """A place's name and its boundary's: the same, or one the other's first words ("Tulln", "Tulln an der Donau")."""
    a, b = place.casefold().strip(), boundary.casefold().strip()
    return a == b or b.startswith(a + ' ') or a.startswith(b + ' ')


def centroid(coords: list[tuple[float, float]]) -> tuple[float, float] | None:
    if not coords:
        return None
    return (sum(c[0] for c in coords) / len(coords), sum(c[1] for c in coords) / len(coords))


class Reader(osmium.SimpleHandler):
    """One pass (the area assembly makes it two) over the filtered extract: sights, streets, rivers, towns."""

    def __init__(self, river_of_way: dict[int, str], route_of_way: dict[int, str] | None = None):
        super().__init__()
        self.route_of_way = route_of_way or {}
        self.route_ways: list[dict] = []
        self.sights: list[dict] = []
        self.streets: list[tuple[str, str, float, float]] = []
        self.rivers: list[dict] = []
        self.towns: list[dict] = []
        self.river_of_way = river_of_way
        # (towns without an item, the boundaries' centres and boxes: link_towns)
        self.unlinked: list[dict] = []
        self.centre_of: dict[int, tuple[str, str]] = {}
        self.boundaries: list[tuple[str, str, float, float, float, float]] = []

    def sight(self, oid: str, t: dict, at):
        if at is None:
            return
        if 'wikidata' in t:
            if not qid(t) or not is_sight(t):
                return
        elif not osm_only(t):
            return
        self.sights.append({'id': oid, 'lon': round(at[0], 6), 'lat': round(at[1], 6), 'tags': {k: t[k] for k in KEEP if k in t}})

    def node(self, n):
        t = dict(n.tags)
        if not t:
            return
        loc = (n.location.lon, n.location.lat) if n.location.valid() else None
        if t.get('place') in TOWN_PLACES and t.get('name') and loc:
            town = {'id': f'n{n.id}', 'q': qid(t), 'name': t['name'], 'place': t['place'], 'lon': loc[0], 'lat': loc[1]}
            if town['q']:
                self.towns.append(town)
            elif 'wikidata' not in t:
                self.unlinked.append(town)
                return
        self.sight(f'n{n.id}', t, loc)

    def way(self, w):
        t = dict(w.tags)
        if not t:
            return
        try:
            coords = [(nd.lon, nd.lat) for nd in w.nodes if nd.location.valid()]
        except osmium.InvalidLocationError:
            coords = []
        if not coords:
            return
        name = t.get('name')
        if 'highway' in t and name and (q := (t.get('name:etymology:wikidata') or '').split(';')[0].strip()) and re.fullmatch(r'Q\d+', q):
            mid = coords[len(coords) // 2]
            self.streets.append((name, q, round(mid[0], 5), round(mid[1], 5)))
        if w.id in self.route_of_way:
            self.route_ways.append({'q': self.route_of_way[w.id], 'pts': coords})
        if t.get('waterway') in ('river', 'canal') and (name or w.id in self.river_of_way):
            self.rivers.append({'id': f'w{w.id}', 'name': name, 'q': qid(t) or self.river_of_way.get(w.id), 'kind': t['waterway'], 'pts': coords})
        # (closed ways as areas, below; a bridge or wall drawn as a line at its middle)
        if not w.is_closed():
            self.sight(f'w{w.id}', t, coords[len(coords) // 2])

    def relation(self, r):
        t = dict(r.tags)
        if is_town_boundary(t):
            for m in r.members:
                if m.type == 'n' and m.role in ('admin_centre', 'label'):
                    self.centre_of.setdefault(m.ref, (qid(t), t['name']))

    def area(self, a):
        t = dict(a.tags)
        if not t or ('wikidata' not in t and not t.get('name')):
            return
        coords = []
        for ring in a.outer_rings():
            coords += [(nd.lon, nd.lat) for nd in ring if nd.location.valid()]
        if not a.from_way() and is_town_boundary(t) and coords:
            xs, ys = [c[0] for c in coords], [c[1] for c in coords]
            self.boundaries.append((qid(t), t['name'], min(xs), min(ys), max(xs), max(ys)))
        oid = f'w{a.orig_id()}' if a.from_way() else f'r{a.orig_id()}'
        self.sight(oid, t, centroid(coords))

    def link_towns(self) -> int:
        """The towns without an item take their boundary's (TOWN_BOUNDARY_LEVELS), an item not a town's already."""
        # (a boundary's item on a place of another name, its centre of its name without one: the item is the
        # centre's. Püchau's node carries Machern's Q10752 and wikipedia=de:Machern, the municipality's
        # admin_centre, Machern's node, none: Machern was no town. The other place goes without, or its own boundary's)
        holder = {t['q']: t for t in self.towns}
        free = {int(t['id'][1:]): t for t in self.unlinked}
        for nid, (q, name) in self.centre_of.items():
            c, h = free.get(nid), holder.get(q)
            if c and h and town_name_alike(c['name'], name) and not town_name_alike(h['name'], name):
                self.towns.remove(h)
                del holder[q]
                self.unlinked.append({**h, 'q': None})
        taken = {t['q'] for t in self.towns}
        by_name = collections.defaultdict(list)
        for t in self.unlinked:
            by_name[t['name'].casefold()].append(t)
        linked = 0

        def link(t, q):
            nonlocal linked
            if q in taken or t.get('q'):
                return
            t['q'] = q
            taken.add(q)
            self.towns.append(t)
            linked += 1

        # (the boundary's centre first, then the one place of its name in its box; the bigger kind of place first)
        rank = {p: i for i, p in enumerate(TOWN_PLACES)}
        for t in sorted(self.unlinked, key=lambda t: rank[t['place']]):
            c = self.centre_of.get(int(t['id'][1:]))
            if c and town_name_alike(t['name'], c[1]):
                link(t, c[0])
        for q, name, x0, y0, x1, y1 in self.boundaries:
            if q in taken:
                continue
            inside = [t for t in self.unlinked if not t.get('q') and x0 <= t['lon'] <= x1 and y0 <= t['lat'] <= y1 and town_name_alike(t['name'], name)]
            if len(inside) == 1:
                link(inside[0], q)
        return linked


def is_town_boundary(t: dict) -> bool:
    return t.get('boundary') == 'administrative' and t.get('admin_level') in TOWN_BOUNDARY_LEVELS and bool(qid(t)) and bool(t.get('name'))


class RiverRelations(osmium.SimpleHandler):
    """The rivers' and canals' relations: each member way's item and name (a way often has neither itself)."""

    def __init__(self):
        super().__init__()
        self.of_way: dict[int, str] = {}
        self.names: dict[str, str] = {}
        # (and the roads' and railways' routes with an item: an Autobahn, a Bundesstraße, a line; E3.5)
        self.route_of_way: dict[int, str] = {}
        self.routes: dict[str, dict] = {}
        self.unnamed: dict[str, list[int]] = {}
        self.by_ref: dict[str, dict[str, int]] = {}

    def finish(self):
        """The sections without an item get their ref's (the item most of its sections carry)."""
        for ref, ways in self.unnamed.items():
            qs = self.by_ref.get(ref)
            if not qs:
                continue
            q = max(qs, key=qs.get)
            for w in ways:
                self.route_of_way.setdefault(w, q)
        for r in self.routes.values():
            r['ref'] = max(r['refs'], key=r['refs'].get) if r['refs'] else ''
            del r['refs']

    def relation(self, r):
        t = r.tags
        if t.get('type') == 'route' and t.get('route') in ('road', 'railway') and (t.get('ref') or t.get('name')):
            ref = re.sub(r'\s+', '', t.get('ref', '')).upper()
            if t['route'] == 'road' and not re.fullmatch(r'[AB]\d+[A-Z]?', ref):
                return
            ways = [m.ref for m in r.members if m.type == 'w']
            q = qid(t)
            if not q:
                # (a section without an item: the item of its ref's other sections, once all are read)
                if t['route'] == 'road':
                    self.unnamed.setdefault(ref, []).extend(ways)
                return
            rt = self.routes.setdefault(q, {'q': q, 'kind': t['route'], 'refs': {}, 'name': t.get('name', '')})
            if ref:
                rt['refs'][t.get('ref')] = rt['refs'].get(t.get('ref'), 0) + 1
                self.by_ref.setdefault(ref, {}).setdefault(q, 0)
                self.by_ref[ref][q] += 1
            for w in ways:
                self.route_of_way.setdefault(w, q)
            return
        if t.get('type') != 'waterway' or t.get('waterway') not in ('river', 'canal') or not qid(t):
            return
        q = qid(t)
        self.names[q] = t.get('name', '')
        for m in r.members:
            if m.type == 'w':
                self.of_way.setdefault(m.ref, q)


# the game's countries (src/country.ts), and those without states: the country stands in for its state (search/regions.json)
GAME_COUNTRIES = ('DE', 'AT', 'CH', 'LI')
NO_STATES = ('LI',)


class States(osmium.SimpleHandler):
    """The game's countries' states (admin level 4, ISO 3166-2 DE-…, AT-…, CH-…; a country without states, Liechtenstein, as
    its own; COUNTRIES.md): their names as the game's regions have them, and items."""

    def __init__(self):
        super().__init__()
        self.states: list[dict] = []

    def relation(self, r):
        t = r.tags
        if t.get('boundary') != 'administrative' or not qid(t):
            return
        iso = t.get('ISO3166-2', '') if t.get('admin_level') == '4' else t.get('ISO3166-1', '') if t.get('admin_level') == '2' else ''
        if (t.get('admin_level') == '4' and iso.split('-')[0] in GAME_COUNTRIES and '-' in iso) or (t.get('admin_level') == '2' and iso in NO_STATES):
            self.states.append({'name': t.get('name', ''), 'q': qid(t), 'iso': iso})


def read_osm(pbf: str, cache: str, refresh: bool) -> dict:
    """What the extract has (cached in cache/explore-osm.json.gz, read again when the extract is newer)."""
    path = os.path.join(cache, f'explore-osm{EXTRACT_TAG}.json.gz')
    filtered = os.path.join(cache, f'explore-filtered{EXTRACT_TAG}.osm.pbf')
    if not refresh and os.path.exists(path) and os.path.getmtime(path) > os.path.getmtime(pbf):
        with gzip.open(path, 'rt', encoding='utf-8') as fh:
            data = json.load(fh)
        if 'routes' not in data or (data['routes'] and 'refs' in data['routes'][0]) or data.get('version', 0) < 4:
            refresh = True
        elif 'states' not in data:
            st = States()
            st.apply_file(filtered)
            data['states'] = st.states
            with gzip.open(path, 'wt', encoding='utf-8') as fh:
                json.dump(data, fh, ensure_ascii=False)
        if not refresh:
            return data
    if refresh or not os.path.exists(filtered) or os.path.getmtime(filtered) < os.path.getmtime(pbf):
        log('filtering the extract')
        subprocess.run(['osmium', 'tags-filter', pbf, 'nwr/wikidata', 'nwr/historic', 'nwr/heritage', 'w/name:etymology:wikidata',
                        'nwr/waterway=river,canal', 'r/route=road', 'n/place=' + ','.join(TOWN_PLACES), '-o', filtered, '--overwrite'], check=True)
    log('reading the rivers\' relations')
    rr = RiverRelations()
    rr.apply_file(filtered)
    rr.finish()
    log(f'  {len(rr.names)} relations, {len(rr.of_way)} member ways; {len(rr.routes)} roads and railways, {len(rr.route_of_way)} of their ways')
    log('reading sights, streets, rivers, towns')
    rd = Reader(rr.of_way, rr.route_of_way)
    rd.apply_file(filtered, locations=True, idx='flex_mem')
    log(f'  {rd.link_towns()} towns without an item linked to their boundary\'s, {len(rd.unlinked)} were without')
    st = States()
    st.apply_file(filtered)
    log(f'  {len(rd.sights)} sights, {len(rd.streets)} street ways, {len(rd.rivers)} river ways, {len(rd.towns)} towns; {rss_mb():.0f} MB')
    data = {'sights': rd.sights, 'streets': rd.streets, 'rivers': rd.rivers, 'riverNames': rr.names, 'towns': rd.towns, 'states': st.states, 'routes': list(rr.routes.values()), 'routeWays': rd.route_ways, 'version': 4,
            'extractDate': time.strftime('%Y-%m-%d', time.gmtime(os.path.getmtime(pbf)))}
    with gzip.open(path, 'wt', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False)
    return data


def get_json(url: str, data: bytes | None = None, retries: int = 10) -> dict:
    """A Wikimedia API's answer, waiting as long as it asks when it's busy (429, maxlag)."""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data, {'User-Agent': USER_AGENT, 'Accept-Encoding': 'gzip'})
            with urllib.request.urlopen(req, timeout=120) as res:
                body = res.read()
                if res.headers.get('Content-Encoding') == 'gzip':
                    body = gzip.decompress(body)
            out = json.loads(body)
            if out.get('error', {}).get('code') == 'maxlag':
                raise urllib.error.HTTPError(url, 503, 'maxlag', {'Retry-After': '5'}, None)
            return out
        except urllib.error.HTTPError as e:
            if attempt == retries - 1 or e.code not in (429, 500, 502, 503, 504):
                raise
            time.sleep(float(e.headers.get('Retry-After') or 5) + attempt * 2)
        except (OSError, ValueError, http.client.HTTPException):
            if attempt == retries - 1:
                raise
            time.sleep(5 + attempt * 5)
    raise OSError('unreachable')


def cached(path: str, keys: list[str], batch: int, fetch, threads: int = 1, every: int = 100) -> dict:
    """
    Each key's record, from the JSON lines at `path` or else `fetch(batch of keys) -> {key: record}` (a
    record of None: nothing there, kept so it isn't asked for again).
    """
    have = {}
    if os.path.exists(path):
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                k, v = json.loads(line)
                have[k] = v
    missing = sorted(set(keys) - have.keys())
    log(f'  {os.path.basename(path)}: {len(set(keys))}, {len(missing)} to fetch')
    batches = [missing[i:i + batch] for i in range(0, len(missing), batch)]
    with open(path, 'a', encoding='utf-8') as fh, cf.ThreadPoolExecutor(threads) as pool:
        for j, got in enumerate(pool.map(fetch, batches)):
            for k in batches[j]:
                v = got.get(k)
                fh.write(json.dumps([k, v], ensure_ascii=False) + '\n')
                have[k] = v
            if j and j % every == 0:
                log(f'    {j} of {len(batches)} requests')
    return have


def claim_values(claims: dict, p: str) -> list:
    """A property's values, the preferred ones first, deprecated left out."""
    out = []
    for rank in ('preferred', 'normal'):
        for s in claims.get(p, []):
            if s.get('rank') == rank and s['mainsnak'].get('snaktype') == 'value':
                out.append((s['mainsnak']['datavalue']['value'], s.get('qualifiers', {})))
    return out


def year_of(v: dict) -> dict | None:
    """A Wikidata time as a year (precision 9 and finer), a decade (8) or a century (7)."""
    m = re.match(r'([+-])(\d+)-', v.get('time', ''))
    if not m:
        return None
    y = int(m.group(2)) * (-1 if m.group(1) == '-' else 1)
    p = v.get('precision', 9)
    if p >= 9:
        return {'y': y}
    if p == 8:
        return {'dec': y // 10 * 10}
    if p == 7:
        return {'c': (y - 1) // 100 + 1 if y > 0 else y // 100}
    return None


def amount(v: dict, units: dict[str, float]) -> float | None:
    """A quantity in the unit asked for (`units`: Wikidata unit item → factor), else None."""
    unit = v.get('unit', '').rsplit('/', 1)[-1]
    if unit not in units:
        return None
    return float(v['amount']) * units[unit]


# What an item says it is (its first P31) that isn't a sight, though its building or a memorial carries it:
# people, companies, organisations, clubs, broadcasters, schools and hospitals, places and streets
# (E2 has them), airfields, list articles, taxa, nature reserves (areas one is in) and rivers (E2).
NOT_SIGHT_CLASSES = {
    'Q5', 'Q4830453', 'Q43229', 'Q847017', 'Q14350', 'Q11812394', 'Q31855', 'Q16917', 'Q3914', 'Q1021645', 'Q13406463',
    'Q16521', 'Q253019', 'Q486972', 'Q116457956', 'Q79007', 'Q2376564', 'Q2301048', 'Q2516330', 'Q2265915', 'Q2659904',
    'Q327333', 'Q783794', 'Q163740', 'Q15911314', 'Q476028', 'Q4438121', 'Q1664720', 'Q7278', 'Q1365560', 'Q4022',
    'Q759421', 'Q891723', 'Q6881511', 'Q18388277', 'Q155076', 'Q262166', 'Q515', 'Q532', 'Q3957',
}
METRE, KM = {'Q11573': 1.0}, {'Q828224': 1.0, 'Q11573': 0.001}
UNESCO = 'Q9259'
TAXON = 'Q16521'
HUMAN = 'Q5'


def item_facts(e: dict) -> dict | None:
    """What's kept of an item: labels, descriptions, the articles' titles, and the facts the cards and lines use."""
    if 'missing' in e:
        return None
    c = e.get('claims', {})
    ref = lambda p, n=3: [v['id'] for v, _ in claim_values(c, p)[:n] if isinstance(v, dict) and 'id' in v]
    out = {
        'l': {k: v['value'] for k, v in e.get('labels', {}).items() if k in WIKI_LANGS},
        'd': {k: v['value'] for k, v in e.get('descriptions', {}).items() if k in WIKI_LANGS},
        'w': {k[:-4]: v['title'] for k, v in e.get('sitelinks', {}).items() if k in {f'{lang}wiki' for lang in WIKI_LANGS}},
        'p31': ref('P31', 3),
    }
    # (the picture and the Commons category; items cached before these were kept come from extras())
    out['img'] = next((v.replace(' ', '_') for v, _ in claim_values(c, 'P18')[:1] if isinstance(v, str)), None)
    out['cat'] = next((v for v, _ in claim_values(c, 'P373')[:1] if isinstance(v, str)), None)
    for v, _ in claim_values(c, 'P625')[:1]:
        if isinstance(v, dict) and 'latitude' in v:
            out['at'] = [round(v['latitude'], 6), round(v['longitude'], 6)]
    for p, key in (('P571', 'built'), ('P569', 'born'), ('P570', 'died'), ('P1249', 'first'), ('P576', 'gone')):
        for v, _ in claim_values(c, p)[:1]:
            if (y := year_of(v)):
                out[key] = y
    for v, _ in claim_values(c, 'P2048')[:1]:
        if (h := amount(v, METRE)) and 2 <= h <= 400:
            out['h'] = round(h)
    for v, _ in claim_values(c, 'P2043')[:1]:
        if (n := amount(v, KM)) and n > 0:
            out['len'] = round(n, 1) if n < 10 else round(n)
    pops = []
    for v, q in claim_values(c, 'P1082'):
        when = next((year_of(t['datavalue']['value']) for t in q.get('P585', []) if t.get('snaktype') == 'value'), None)
        pops.append(((when or {}).get('y', 0), int(float(v['amount']))))
    if pops:
        out['pop'] = max(pops)[1]
    her = ref('P1435', 10)
    if UNESCO in her:
        out['unesco'] = 1
    elif her:
        out['listed'] = 1
    for p, key in (('P84', 'arch'), ('P149', 'style'), ('P403', 'mouth'), ('P138', 'after'), ('P36', 'capital')):
        if (r := ref(p, 2 if p == 'P84' else 1)):
            out[key] = r
    return out


def items_facts(qs: set[str], cache: str) -> dict[str, dict | None]:
    def fetch(batch):
        d = get_json(WD_API + urllib.parse.urlencode({'action': 'wbgetentities', 'ids': '|'.join(batch), 'format': 'json',
                                                       'props': 'labels|descriptions|claims|sitelinks', 'languages': '|'.join(WIKI_LANGS),
                                                       'sitefilter': '|'.join(f'{lang}wiki' for lang in WIKI_LANGS), 'maxlag': 5}))
        return {q: item_facts(e) for q, e in d.get('entities', {}).items()}
    # (-fr-it: the items cached before French and Italian were kept are fetched again)
    return cached(os.path.join(cache, 'explore-items-fr-it.jsonl'), sorted(qs), 50, fetch, threads=2)


def labels(qs: set[str], cache: str) -> dict[str, dict | None]:
    """The labels and descriptions of the items the facts point at (an architect, a style, a river's mouth)."""
    def fetch(batch):
        d = get_json(WD_API + urllib.parse.urlencode({'action': 'wbgetentities', 'ids': '|'.join(batch), 'format': 'json',
                                                       'props': 'labels|descriptions', 'languages': '|'.join(LANGS), 'maxlag': 5}))
        return {q: {'l': {k: v['value'] for k, v in e.get('labels', {}).items()},
                    'd': {k: v['value'] for k, v in e.get('descriptions', {}).items()}} for q, e in d.get('entities', {}).items() if 'missing' not in e}
    return cached(os.path.join(cache, 'explore-labels.jsonl'), sorted(qs), 50, fetch, threads=2)


WDQS = 'https://query.wikidata.org/sparql'


def wdqs(query: str, retries: int = 10) -> list[dict]:
    """The Wikidata Query Service's rows for a query (one at a time: it limits by the time spent per IP)."""
    out = get_json(WDQS + '?' + urllib.parse.urlencode({'format': 'json'}), urllib.parse.urlencode({'query': query}).encode(), retries)
    return out['results']['bindings']


qof = lambda uri: uri.rsplit('/', 1)[-1]

# the game's countries' box (COUNTRIES.md: Germany, Austria, Switzerland down to Ticino's 45.8°), in 0.5° squares asked
# for one by one (a few thousand items each at most; on Germany's old box's grid: its squares' caches used again)
GEO_BOX = (5.8, 45.7, 17.3, 55.1)
GEO_STEP = 0.5


def geo_items(cache: str) -> dict[str, tuple[float, float, int]]:
    """
    Every item with a coordinate in the box (GEO_BOX) and two or more sitelinks (a Wikipedia article, or
    an article and Commons): its position and its sitelinks (all of them; the Wikipedias are counted
    again with sitelinks()). By 0.5° squares, cached per square.
    """
    keys = []
    lon = GEO_BOX[0]
    while lon < GEO_BOX[2]:
        lat = GEO_BOX[1]
        while lat < GEO_BOX[3]:
            keys.append(f'{lon:.1f},{lat:.1f}')
            lat += GEO_STEP
        lon += GEO_STEP

    def square(lo: float, la: float, step: float) -> dict:
        # (a dense square the service can't answer in its minute: its four quarters, down to 1/16°)
        try:
            rows = wdqs('SELECT ?item ?loc ?links WHERE { SERVICE wikibase:box { ?item wdt:P625 ?loc . '
                        f'bd:serviceParam wikibase:cornerSouthWest "Point({lo} {la})"^^geo:wktLiteral . '
                        f'bd:serviceParam wikibase:cornerNorthEast "Point({lo + step} {la + step})"^^geo:wktLiteral . }} '
                        '?item wikibase:sitelinks ?links . FILTER(?links >= 2) }', retries=3 if step > 0.07 else 10)
        except (OSError, ValueError, http.client.HTTPException):
            if step <= 0.07:
                raise
            log(f'    {lo:.3f},{la:.3f} ({step}°) in quarters')
            h = step / 2
            return {**square(lo, la, h), **square(lo + h, la, h), **square(lo, la + h, h), **square(lo + h, la + h, h)}
        got = {}
        for r in rows:
            m = re.match(r'Point\(([-\d.]+) ([-\d.]+)\)', r['loc']['value'])
            if m:
                got[qof(r['item']['value'])] = [round(float(m.group(2)), 6), round(float(m.group(1)), 6), int(r['links']['value'])]
        return got

    def fetch(batch):
        return {k: square(*map(float, k.split(',')), GEO_STEP) for k in batch}
    boxes = cached(os.path.join(cache, 'explore-geo.jsonl'), keys, 1, fetch, every=40)
    items = {}
    for v in boxes.values():
        for q, (la, lo, n) in (v or {}).items():
            items[q] = (la, lo, n)
    return items


def born_here(towns: list[str], cache: str) -> dict[str, list[tuple[str, int]]]:
    """The people born in each town (P19) with three or more sitelinks, the best known first (at most 8)."""
    def fetch(batch):
        rows = wdqs('SELECT ?town ?p ?links WHERE { VALUES ?town { ' + ' '.join('wd:' + q for q in batch) + ' } '
                    '?p wdt:P19 ?town ; wdt:P31 wd:Q5 ; wikibase:sitelinks ?links . FILTER(?links >= 3) }')
        out = {q: [] for q in batch}
        for r in rows:
            out[qof(r['town']['value'])].append((qof(r['p']['value']), int(r['links']['value'])))
        return {q: sorted(v, key=lambda x: -x[1])[:8] for q, v in out.items()}
    return cached(os.path.join(cache, 'explore-born.jsonl'), towns, 150, fetch, every=40)


# E5.4: the stories of a place (Wikidata): the films and series shot there (P915), the books, films and
# songs set there (P840), on its town's or sight's card; the people who lived (P551) or died (P20) in a
# town, as the born. Works with WORKS_LINKS sitelinks or more (known), people with 3 or more, the best known first.
WORKS_LINKS = 5
WORKS_MAX = 6
WORK_PROPS = {'P915': 'films', 'P840': 'set'}
LIVED_PROPS = {'P551': 'lived', 'P20': 'died'}
# what a work is, by its class (P31): its word on the card (src/i18n.ts workKinds); other classes: none
WORK_KINDS = {'Q11424': 'film', 'Q24869': 'film', 'Q506240': 'film', 'Q93204': 'film', 'Q202866': 'film', 'Q24862': 'film',
              'Q5398426': 'series', 'Q1259759': 'series', 'Q526877': 'series', 'Q21191270': 'episode',
              'Q7725634': 'book', 'Q8261': 'book', 'Q47461344': 'book', 'Q571': 'book', 'Q49084': 'book', 'Q1004': 'comic', 'Q8274': 'comic',
              'Q7366': 'song', 'Q134556': 'song', 'Q105543609': 'music', 'Q2188189': 'music', 'Q482994': 'album',
              'Q7889': 'game', 'Q25379': 'play', 'Q1344': 'opera', 'Q2743': 'musical'}


def works_at(places: list[str], cache: str) -> dict[str, list | None]:
    """Each place's works shot (P915) or set (P840) there: [prop, work, sitelinks, year], the best known first (WORKS_MAX of each)."""
    def fetch(batch):
        rows = wdqs('SELECT ?place ?prop ?w ?links (MIN(YEAR(?date)) AS ?y) WHERE { VALUES ?place { ' + ' '.join('wd:' + q for q in batch) + ' } '
                    'VALUES ?prop { wdt:P915 wdt:P840 } ?w ?prop ?place ; wikibase:sitelinks ?links . '
                    f'FILTER(?links >= {WORKS_LINKS}) OPTIONAL {{ ?w wdt:P577 ?date }} }} GROUP BY ?place ?prop ?w ?links')
        out = {q: [] for q in batch}
        for r in rows:
            y = r.get('y', {}).get('value')
            out[qof(r['place']['value'])].append([qof(r['prop']['value']), qof(r['w']['value']), int(r['links']['value']), int(y) if y else None])
        return {q: [x for p in WORK_PROPS for x in sorted((x for x in v if x[0] == p), key=lambda x: -x[2])[:WORKS_MAX]] for q, v in out.items()}
    return cached(os.path.join(cache, 'explore-works.jsonl'), places, 100, fetch, every=40)


def lived_died(towns: list[str], cache: str) -> dict[str, list | None]:
    """The people who lived (P551) or died (P20) in each town with 3 or more sitelinks: [prop, person, sitelinks], the best known first (8 of each)."""
    def fetch(batch):
        rows = wdqs('SELECT ?town ?prop ?p ?links WHERE { VALUES ?town { ' + ' '.join('wd:' + q for q in batch) + ' } '
                    'VALUES ?prop { wdt:P551 wdt:P20 } ?p ?prop ?town ; wdt:P31 wd:Q5 ; wikibase:sitelinks ?links . FILTER(?links >= 3) }')
        out = {q: [] for q in batch}
        for r in rows:
            out[qof(r['town']['value'])].append([qof(r['prop']['value']), qof(r['p']['value']), int(r['links']['value'])])
        return {q: [x for p in LIVED_PROPS for x in sorted((x for x in v if x[0] == p), key=lambda x: -x[2])[:8]] for q, v in out.items()}
    return cached(os.path.join(cache, 'explore-lived.jsonl'), towns, 100, fetch, every=40)


def ancestors(towns: list[str], cache: str) -> dict[str, list | None]:
    """The administrative units each town lies in (P131, followed up: its district, region, state)."""
    def fetch(batch):
        rows = wdqs('SELECT ?t ?a WHERE { VALUES ?t { ' + ' '.join('wd:' + q for q in batch) + ' } ?t wdt:P131+ ?a . }')
        out = {q: [] for q in batch}
        for r in rows:
            out[qof(r['t']['value'])].append(qof(r['a']['value']))
        return out
    return cached(os.path.join(cache, 'explore-ancestors.jsonl'), towns, 200, fetch, every=40)


# E5.4: Germany's protected regional foods, drinks and wines (eAmbrosia, the EU's register: its API,
# https://webgate.ec.europa.eu/eambrosia-api/, the European Commission's reuse notice), each where it
# comes from by jobs/specialities.tsv (the register has no area).
EAMBROSIA = 'https://webgate.ec.europa.eu/eambrosia-api/api/v1/geographical-indications'
GI_PAGE = 'https://ec.europa.eu/agriculture/eambrosia/geographical-indications-register/details/'


def specialities(cache: str) -> list[dict]:
    """jobs/specialities.tsv's rows with the register's names, kind (PDO, PGI, GI) and type (food, wine, spirit)."""
    path = os.path.join(cache, 'eambrosia.json')
    if not os.path.exists(path) or time.time() - os.path.getmtime(path) > 30 * 86400:
        log('  eambrosia: the register')
        with urllib.request.urlopen(urllib.request.Request(EAMBROSIA, headers={'User-Agent': USER_AGENT}), timeout=600) as res:
            data = json.load(res)
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump([g for g in data if set(GAME_COUNTRIES) & set(g.get('countries') or [])], fh, ensure_ascii=False)
    with open(path, encoding='utf-8') as fh:
        reg = {g['giIdentifier']: g for g in json.load(fh)}
    out = []
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'specialities.tsv'), encoding='utf-8') as fh:
        for line in fh:
            if line.startswith('#') or line.startswith('gi\t') or not line.strip():
                continue
            gi, name, on, where, wiki = (line.rstrip('\n').split('\t') + [''])[:5]
            g = reg.get(gi)
            if not g or name not in g['protectedNames'] or g.get('status') != 'registered':
                log(f'  specialities.tsv: {gi} {name} is not the register\'s (or no longer registered)')
                continue
            out.append({'gi': gi, 'n': name, 'on': on, 'where': [w.split('@') for w in where.split(';')], 'k': g['giType'], 't': g['productType'].lower(), 'wiki': wiki})
    out += swiss_specialities()
    en = speciality_wikis(sorted({sp['wiki'] for sp in out if sp['wiki']}), cache)
    for sp in out:
        wiki = sp.pop('wiki')
        if wiki:
            sp['w'] = {'de': wiki, **({'en': en[wiki]} if en.get(wiki) else {})}
    return out


def swiss_specialities() -> list[dict]:
    """Switzerland's from the federal register (jobs/specialities-ch.tsv, SWITZERLAND.md 7: not in eAmbrosia), as specialities()' rows."""
    out = []
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'specialities-ch.tsv'), encoding='utf-8') as fh:
        for line in fh:
            if line.startswith('#') or line.startswith('gi\t') or not line.strip():
                continue
            gi, name, kind, typ, on, where, wiki = (line.rstrip('\n').split('\t') + [''])[:7]
            out.append({'gi': gi, 'n': name, 'on': on, 'where': [w.split('@') for w in where.split(';')], 'k': kind, 't': typ, 'wiki': wiki})
    return out


def speciality_wikis(titles: list[str], cache: str) -> dict[str, str | None]:
    """Each German article's English one (its language link), for the specialities' links."""
    def fetch(batch):
        q = urllib.parse.urlencode({'action': 'query', 'titles': '|'.join(batch), 'prop': 'langlinks', 'lllang': 'en', 'lllimit': 'max', 'format': 'json'})
        with urllib.request.urlopen(urllib.request.Request('https://de.wikipedia.org/w/api.php?' + q, headers={'User-Agent': USER_AGENT}), timeout=60) as res:
            d = json.load(res)['query']
        norm = {n['to']: n['from'] for n in d.get('normalized', [])}
        return {norm.get(pg['title'], pg['title']): (pg.get('langlinks') or [{}])[0].get('*') for pg in d['pages'].values()}
    return cached(os.path.join(cache, 'speciality-wikis.jsonl'), titles, 40, fetch)


def place_specialities(specs: list[dict], town_qs: set[str], state_qs: set[str], anc: dict, names: dict) -> dict[str, list[dict]]:
    """Each town's, vineyard region's (key 'wine:' + town) and state's specialities: a place named in its row, or a town in one."""
    label = lambda q: ((names.get(q) or {}).get('l') or {}).get('de')
    out: dict[str, list[dict]] = collections.defaultdict(list)
    unmatched = []
    ups = {t: {label(a) for a in anc.get(t) or []} for t in town_qs}
    mines = {t: label(t) for t in town_qs | state_qs}
    for sp in specs:
        rec = {'n': sp['n'], 'k': sp['k'], 't': sp['t'], 'gi': sp['gi'], **({'w': sp['w']} if 'w' in sp else {})}
        hit = False
        for t in (state_qs if sp['on'] == 'state' else town_qs):
            up, mine = ups.get(t, set()), mines[t]
            for w in sp['where']:
                name, within = w[0], (w[1] if len(w) > 1 else None)
                if (mine == name or (sp['on'] != 'state' and name in up)) and (not within or within in up):
                    # (its own first: Nürnberger Lebkuchen before the Franconian ones)
                    out[('wine:' if sp['on'] == 'wine' else '') + t].append({**rec, 'own': mine == name})
                    hit = True
                    break
        if not hit:
            unmatched.append(sp['n'])
    if unmatched:
        log(f'  specialities: no place found for {", ".join(unmatched)}')
    return {k: [{kk: vv for kk, vv in r.items() if kk != 'own'} for r in sorted(v, key=lambda r: not r['own'])] for k, v in out.items()}


def extras(qs: list[str], cache: str) -> dict[str, dict | None]:
    """The picture (P18) and Commons category (P373) of items cached before item_facts kept them."""
    def fetch(batch):
        rows = wdqs('SELECT ?item ?img ?cat WHERE { VALUES ?item { ' + ' '.join('wd:' + q for q in batch) + ' } '
                    'OPTIONAL { ?item wdt:P18 ?img } OPTIONAL { ?item wdt:P373 ?cat } }')
        out = {q: {} for q in batch}
        for r in rows:
            o = out[qof(r['item']['value'])]
            if 'img' in r and 'img' not in o:
                o['img'] = urllib.parse.unquote(qof(r['img']['value'])).replace(' ', '_')
            if 'cat' in r and 'cat' not in o:
                o['cat'] = r['cat']['value']
        return out
    return cached(os.path.join(cache, 'explore-extras.jsonl'), qs, 250, fetch, every=40)


def galleries(cats: list[str], cache: str) -> dict[str, list[str] | None]:
    """Up to GALLERY files (photos) from each Commons category, for the famous sights' strips."""
    def fetch(batch):
        out = {}
        for cat in batch:
            d = get_json('https://commons.wikimedia.org/w/api.php?' + urllib.parse.urlencode({
                'action': 'query', 'format': 'json', 'formatversion': 2, 'list': 'categorymembers', 'cmtitle': 'Category:' + cat,
                'cmtype': 'file', 'cmlimit': 20, 'maxlag': 5}))
            files = [m['title'][5:].replace(' ', '_') for m in d.get('query', {}).get('categorymembers', [])]
            out[cat] = [f for f in files if re.search(r'(?i)\.(jpe?g|png|webp)$', f)][:GALLERY]
        return out
    return cached(os.path.join(cache, 'explore-galleries.jsonl'), cats, 1, fetch, every=200)


# Zensus 2022 (© Statistisches Bundesamt (Destatis), dl-de/by-2-0): the 1 km grid in EPSG:3035 (Lambert
# azimuthal equal-area on GRS80, 52° N 10° E), its inverse after the EPSG's Guidance Note 7-2
_A, _E2 = 6378137.0, 0.00669438002290
_E = math.sqrt(_E2)
_q = lambda s: (1 - _E2) * (s / (1 - _E2 * s * s) - math.log((1 - _E * s) / (1 + _E * s)) / (2 * _E))
_QP = _q(1.0)
_RQ = _A * math.sqrt(_QP / 2)
_B0 = math.asin(_q(math.sin(math.radians(52))) / _QP)
_D = _A * (math.cos(math.radians(52)) / math.sqrt(1 - _E2 * math.sin(math.radians(52)) ** 2)) / (_RQ * math.cos(_B0))


def laea_inv(e: float, n: float) -> tuple[float, float]:
    """EPSG:3035 metres (east, north) as (lat, lon) degrees."""
    x, y = e - 4321000.0, n - 3210000.0
    rho = math.hypot(x / _D, _D * y)
    if rho == 0:
        return 52.0, 10.0
    c = 2 * math.asin(rho / (2 * _RQ))
    b = math.asin(math.cos(c) * math.sin(_B0) + _D * y * math.sin(c) * math.cos(_B0) / rho)
    lon = 10.0 + math.degrees(math.atan2(x * math.sin(c), _D * rho * math.cos(_B0) * math.cos(c) - _D * _D * y * math.sin(_B0) * math.sin(c)))
    e4, e6 = _E2 * _E2, _E2 ** 3
    lat = b + (_E2 / 3 + 31 * e4 / 180 + 517 * e6 / 5040) * math.sin(2 * b) + (23 * e4 / 360 + 251 * e6 / 3780) * math.sin(4 * b) + 761 * e6 / 45360 * math.sin(6 * b)
    return math.degrees(lat), lon


CENSUS = {
    'pop': ('Zensus2022_Bevoelkerungszahl_1km-Gitter.csv', 'Einwohner'),
    'age': ('Zensus2022_Durchschnittsalter_1km-Gitter.csv', 'Durchschnittsalter'),
    'rent': ('Zensus2022_Durchschn_Nettokaltmiete_Anzahl_der_Wohnungen_1km-Gitter.csv', 'durchschnMieteQM'),
    'own': ('Zensus2022_Eigentuemerquote_1km-Gitter.csv', 'Eigentuemerquote'),
    'empty': ('Zensus2022_Leerstandsquote_1km-Gitter.csv', 'Leerstandsquote'),
    'built': ('Zensus2022_Baujahr_JZ_1km-Gitter.csv', None),
}
BUILT_COLS = ['Vor1919', 'a1919bis1949', 'a1950bis1959', 'a1960bis1969', 'a1970bis1979', 'a1980bis1989', 'a1990bis1999',
              'a2000bis2009', 'a2010bis2015', 'a2016undspaeter']


def census(folder: str) -> dict[str, list]:
    """
    Each populated square kilometre: [lat, lon, people, average age, rent (€/m², net, cold), owners (%),
    empty (%), the decade most of its houses were built in (index into BUILT_COLS)], None where the
    census keeps it back (too few). Keyed by its grid id.
    """
    rows: dict[str, list] = {}
    num = lambda v: float(v.replace(',', '.')) if v and re.fullmatch(r'-?\d+(,\d+)?', v) else None
    for key, (name, col) in CENSUS.items():
        path = os.path.join(folder, name)
        if not os.path.exists(path):
            log(f'  census: {name} missing')
            continue
        with open(path, encoding='utf-8', errors='replace') as fh:
            head = fh.readline().strip().split(';')
            ix = {c: i for i, c in enumerate(head)}
            for line in fh:
                f = line.rstrip('\n').split(';')
                gid = f[0]
                r = rows.get(gid)
                if r is None:
                    if key != 'pop':
                        continue
                    la, lo = laea_inv(float(f[1]), float(f[2]))
                    r = rows[gid] = [round(la, 4), round(lo, 4), None, None, None, None, None, None]
                if col:
                    v = num(f[ix[col]])
                    i = 2 + list(CENSUS).index(key)
                    r[i] = None if v is None else int(v) if key == 'pop' else round(v, 1) if key != 'rent' else round(v, 2)
                else:
                    counts = [num(f[ix[c]]) or 0 for c in BUILT_COLS]
                    if sum(counts) >= 5:
                        r[7] = max(range(len(counts)), key=lambda i: counts[i])
    log(f'  census: {len(rows)} square kilometres')
    return rows


# Geology (E3.5): the BGR's GÜK250 (© BGR, Hannover; GeoNutzV: free, the source note shown with what's
# drawn from it, marked as changed). EPSG:25832, UTM 32N on GRS80: forward and inverse after Krüger's series.
_N = 1 / 298.257222101 / (2 - 1 / 298.257222101)
_AA = _A / (1 + _N) * (1 + _N ** 2 / 4 + _N ** 4 / 64)
_ALPHA = (_N / 2 - 2 * _N ** 2 / 3 + 5 * _N ** 3 / 16, 13 * _N ** 2 / 48 - 3 * _N ** 3 / 5, 61 * _N ** 3 / 240)
_BETA = (_N / 2 - 2 * _N ** 2 / 3 + 37 * _N ** 3 / 96, _N ** 2 / 48 + _N ** 3 / 15, 17 * _N ** 3 / 480)
_DELTA = (2 * _N - 2 * _N ** 2 / 3 - 2 * _N ** 3, 7 * _N ** 2 / 3 - 8 * _N ** 3 / 5, 56 * _N ** 3 / 15)
_K0, _L0 = 0.9996, math.radians(9)


def utm32(lat: float, lon: float) -> tuple[float, float]:
    """(lat, lon) degrees as EPSG:25832 (east, north) metres."""
    phi, lam = math.radians(lat), math.radians(lon) - _L0
    s = math.sin(phi)
    t = math.sinh(math.atanh(s) - 2 * math.sqrt(_N) / (1 + _N) * math.atanh(2 * math.sqrt(_N) / (1 + _N) * s))
    xi, eta = math.atan2(t, math.cos(lam)), math.atanh(math.sin(lam) / math.sqrt(1 + t * t))
    e = eta + sum(a * math.cos(2 * j * xi) * math.sinh(2 * j * eta) for j, a in enumerate(_ALPHA, 1))
    n = xi + sum(a * math.sin(2 * j * xi) * math.cosh(2 * j * eta) for j, a in enumerate(_ALPHA, 1))
    return 500000 + _K0 * _AA * e, _K0 * _AA * n


def utm32_inv(east: float, north: float) -> tuple[float, float]:
    """EPSG:25832 metres as (lat, lon) degrees."""
    xi, eta = north / (_K0 * _AA), (east - 500000) / (_K0 * _AA)
    xi2 = xi - sum(b * math.sin(2 * j * xi) * math.cosh(2 * j * eta) for j, b in enumerate(_BETA, 1))
    eta2 = eta - sum(b * math.cos(2 * j * xi) * math.sinh(2 * j * eta) for j, b in enumerate(_BETA, 1))
    chi = math.asin(math.sin(xi2) / math.cosh(eta2))
    phi = chi + sum(d * math.sin(2 * j * chi) for j, d in enumerate(_DELTA, 1))
    return math.degrees(phi), math.degrees(_L0 + math.atan2(math.sinh(eta2), math.cos(xi2)))


def shapes(path: str):
    """A shapefile's (types 3 and 5: lines, polygons) parts, as lists of (x, y), with each record's number."""
    with open(path, 'rb') as fh:
        fh.seek(100)
        i = 0
        while True:
            head = fh.read(8)
            if len(head) < 8:
                return
            size = struct.unpack('>i', head[4:])[0] * 2
            rec = fh.read(size)
            kind = struct.unpack('<i', rec[:4])[0]
            if kind in (3, 5):
                nparts, npts = struct.unpack('<ii', rec[36:44])
                starts = list(struct.unpack(f'<{nparts}i', rec[44:44 + 4 * nparts])) + [npts]
                xy = np.frombuffer(rec, '<f8', npts * 2, 44 + 4 * nparts).reshape(-1, 2)
                yield i, [xy[starts[k]:starts[k + 1]] for k in range(nparts)]
            i += 1


def dbf(path: str) -> list[dict]:
    """A dBASE table's rows (as text)."""
    with open(path, 'rb') as fh:
        n, hl, rl = struct.unpack('<IHH', fh.read(12)[4:12])
        fh.seek(32)
        fields = []
        while (d := fh.read(32))[0] != 0x0D:
            fields.append((d[:11].split(b'\0')[0].decode(), d[16]))
        fh.seek(hl)
        out = []
        for _ in range(n):
            r, pos, row = fh.read(rl), 1, {}
            for k, ln in fields:
                row[k] = r[pos:pos + ln].decode('utf-8', 'replace').strip()
                pos += ln
            out.append(row)
        return out


def xlsx(path: str) -> list[dict]:
    """A spreadsheet's first sheet: rows by their first row's names."""
    z = zipfile.ZipFile(path)
    ss = [html.unescape(''.join(re.findall(r'<t[^>]*>(.*?)</t>', si, re.S)))
          for si in re.findall(r'<si>(.*?)</si>', z.read('xl/sharedStrings.xml').decode('utf-8'), re.S)]
    sheet = sorted(n for n in z.namelist() if n.startswith('xl/worksheets/sheet'))[0]
    rows = []
    for r in re.findall(r'<row[^>]*>(.*?)</row>', z.read(sheet).decode('utf-8'), re.S):
        row = {}
        for ref, attrs, body in re.findall(r'<c r="([A-Z]+)\d+"([^>]*)>(.*?)</c>', r, re.S):
            v = re.search(r'<v>(.*?)</v>', body, re.S)
            row[ref] = ss[int(v.group(1))] if v and 't="s"' in attrs else html.unescape(v.group(1)) if v else ''
        rows.append(row)
    names = rows[0]
    return [{names.get(k, k): v for k, v in r.items()} for r in rows[1:]]


# when an age's span began, in years (the ICS chart's boundaries; the first name found in the text counts)
AGE_START = [('holozän', 11700), ('weichsel', 115000), ('eem', 130000), ('saale', 300000), ('holstein', 340000), ('elster', 480000),
             ('pleistozän', 2.58e6), ('quartär', 2.58e6), ('pliozän', 5.33e6), ('miozän', 23.03e6), ('neogen', 23.03e6),
             ('oligozän', 33.9e6), ('eozän', 56e6), ('paläozän', 66e6), ('paläogen', 66e6), ('tertiär', 66e6),
             ('oberkreide', 100.5e6), ('unterkreide', 145e6), ('kreide', 145e6), ('malm', 161.5e6), ('oberjura', 161.5e6),
             ('dogger', 174.7e6), ('mitteljura', 174.7e6), ('lias', 201.4e6), ('unterjura', 201.4e6), ('jura', 201.4e6),
             ('keuper', 237e6), ('muschelkalk', 247.2e6), ('buntsandstein', 251.9e6), ('trias', 251.9e6),
             ('zechstein', 259.5e6), ('rotliegend', 298.9e6), ('perm', 298.9e6), ('oberkarbon', 323.2e6),
             ('unterkarbon', 358.9e6), ('karbon', 358.9e6), ('oberdevon', 382.7e6), ('mitteldevon', 393.3e6),
             ('unterdevon', 419.2e6), ('devon', 419.2e6), ('silur', 443.8e6), ('ordovizium', 485.4e6),
             ('kambrium', 538.8e6), ('proterozoikum', 2500e6), ('präkambrium', 2500e6),
             # (the stages, as the GÜK250 names them in German)
             ('gelasium', 2.58e6), ('piacenzium', 3.6e6), ('zancleum', 5.33e6), ('messinium', 7.25e6), ('tortonium', 11.63e6),
             ('serravallium', 13.82e6), ('langhium', 15.97e6), ('burdigalium', 20.44e6), ('aquitanium', 23.03e6),
             ('chattium', 27.82e6), ('rupelium', 33.9e6), ('priabonium', 37.71e6), ('bartonium', 41.2e6), ('lutetium', 47.8e6),
             ('ypresium', 56e6), ('thanetium', 59.2e6), ('selandium', 61.6e6), ('danium', 66e6), ('maastrichtium', 72.1e6),
             ('campanium', 83.6e6), ('santonium', 86.3e6), ('coniacium', 89.8e6), ('turonium', 93.9e6), ('cenomanium', 100.5e6),
             ('albium', 113e6), ('aptium', 121.4e6), ('barremium', 125.77e6), ('hauterivium', 132.6e6), ('valanginium', 139.8e6),
             ('berriasium', 145e6), ('tithonium', 149.2e6), ('kimmeridgium', 154.8e6), ('oxfordium', 161.5e6), ('callovium', 165.3e6),
             ('bathonium', 168.2e6), ('bajocium', 170.9e6), ('aalenium', 174.7e6), ('toarcium', 184.2e6), ('pliensbachium', 192.9e6),
             ('sinemurium', 199.5e6), ('hettangium', 201.4e6), ('rhätium', 208.5e6), ('norium', 227e6), ('karnium', 237e6),
             ('ladinium', 242e6), ('anisium', 247.2e6), ('olenekium', 251.2e6), ('induum', 251.9e6), ('lopingium', 259.5e6),
             ('guadalupium', 274.4e6), ('cisuralium', 298.9e6), ('gzhelium', 303.7e6), ('kasimovium', 307e6), ('moskovium', 315.2e6),
             ('baschkirium', 323.2e6), ('pennsylvanium', 323.2e6), ('serpukhovium', 330.9e6), ('viséum', 346.7e6), ('visé', 346.7e6),
             ('tournaisium', 358.9e6), ('mississippium', 358.9e6), ('stefanium', 307e6), ('westfalium', 315e6), ('namurium', 330e6),
             ('famennium', 372.2e6), ('frasnium', 382.7e6), ('givetium', 387.7e6), ('eifelium', 393.3e6), ('emsium', 407.6e6),
             ('pragium', 410.8e6), ('lochkovium', 419.2e6), ('pridolium', 423e6), ('ludlow', 427.4e6), ('wenlock', 433.4e6),
             ('llandovery', 443.8e6), ('tremadocium', 485.4e6), ('neoproterozoikum', 1000e6),
             # (the Alps' ice ages and the north's stages and complexes, the other spellings)
             ('spätwürm', 19000), ('hochwürm', 30000), ('würm', 115000), ('riß', 300000), ('riss', 300000), ('mindel', 480000),
             ('günz', 800000), ('donau', 1.8e6), ('biber', 2.4e6), ('mecklenburger', 15000), ('pommersch', 18000),
             ('frankfurter', 20000), ('brandenburger', 24000), ('alleröd', 13900), ('grönlandium', 11700), ('meghalayium', 4200),
             ('warthe', 150000), ('drenthe', 200000), ('cromer', 850000), ('menap', 1.2e6), ('eburon', 1.6e6), ('tegelen', 2.0e6),
             ('prätegelen', 2.4e6), ('calabrium', 1.8e6), ('ionium', 774000), ('mittelpleistozän', 774000), ('oberpleistozän', 129000),
             ('indusium', 251.9e6), ('asselium', 298.9e6), ('sakmarium', 293.5e6), ('artinskium', 290.1e6), ('kungurium', 283.5e6),
             ('roadium', 274.4e6), ('bashkirium', 323.2e6), ('barrêmium', 125.77e6), ('ediacarium', 635e6), ('terreneuvium', 538.8e6),
             ('furongium', 497e6), ('floium', 477.7e6), ('paläozoikum', 538.8e6)]


def age_start(text: str) -> float | None:
    """When the age a text names began (years): the name of the chart's found first in it."""
    t, best = text.lower(), None
    for k, y in AGE_START:
        i = t.find(k)
        if i >= 0 and (best is None or i < best[0] or (i == best[0] and len(k) > best[2])):
            best = (i, y, len(k))
    return best[1] if best else None
GEO_PX = 200
# a cell's grid: this many degrees a step (~280 × 270 m at 52° N)
GEO_DLAT, GEO_DLON = 0.0025, 0.004
ICE = {'82': 'weichsel', '83': 'saale', '84': 'elster'}


def geology(folder: str, cache: str) -> dict | None:
    """The GÜK250's units as a raster in UTM (200 m; cached), their legend, and the glaciations' limits as lines (lat/lon)."""
    base = os.path.join(folder, 'GUEK250', 'shape_v03')
    if not os.path.isdir(base):
        log(f'  geology: {base} missing (download.bgr.de/bgr/geologie/GUEK250/shp/GUEK250.zip)')
        return None
    pet = {r['pet_id']: r for r in xlsx(os.path.join(base, 'guek250_petrographie_v03.xlsx'))}
    gen = {r['gen_id']: r for r in xlsx(os.path.join(base, 'guek250_genese_v03.xlsx'))}
    strat = {r['strat_id']: r for r in xlsx(os.path.join(base, 'guek250_stratigraphie_v03.xlsx'))}
    rows = dbf(os.path.join(base, 'guek250_Basislayer_poly_v03.dbf'))
    units: dict[tuple, int] = {}
    legend = [None]
    of_rec = []
    for r in rows:
        key = (r['pet_id'], r['gen_id'], r['strat_id'])
        if key not in units:
            units[key] = len(legend)
            p, g, st = pet.get(key[0], {}), gen.get(key[1], {}), strat.get(key[2], {})
            # (when it began: its start's name, else its whole span's)
            start = age_start(st.get('alter_anfang') or '') or age_start(st.get('alter_gesamt') or '') or age_start(st.get('leg_alter_gesamt_text') or '')
            legend.append({k: v for k, v in (
                ('rock', both({'de': p.get('klartext_kurz'), 'en': p.get('inspire_material_gesamt')})),
                ('how', both({'de': g.get('legtxt_stat') or g.get('petrogen_text'), 'en': ', '.join(filter(None, (g.get('inspire_process_1'), g.get('inspire_environment_1'))))})),
                ('age', both({'de': st.get('leg_alter_gesamt_text') or st.get('alter_gesamt'), 'en': st.get('inspire_age_gesamt')})),
                ('since', start)) if v})
        of_rec.append(units[key])
    raster_path = os.path.join(cache, 'explore-geology.npy')
    x0, y0, x1, y1 = 280000, 5235000, 922000, 6105000
    w, h = (x1 - x0) // GEO_PX, (y1 - y0) // GEO_PX
    if os.path.exists(raster_path):
        raster = np.load(raster_path)
    else:
        log(f'  geology: drawing {len(rows)} polygons ({w} × {h} px)')
        img = Image.new('I', (w, h), 0)
        draw = ImageDraw.Draw(img)
        # (outer rings and holes alike filled: a hole is another unit's polygon, drawn after or before it; the
        # smallest last so islands stay)
        polys = []
        for i, parts in shapes(os.path.join(base, 'guek250_Basislayer_poly_v03.shp')):
            for ring in parts:
                polys.append((float(rows[i].get('Shape_STAr') or 0), of_rec[i], ring))
        polys.sort(key=lambda p: -p[0])
        for _, u, ring in polys:
            pts = [((x - x0) / GEO_PX, (y1 - y) / GEO_PX) for x, y in ring]
            if len(pts) >= 3:
                draw.polygon(pts, fill=u)
        raster = np.asarray(img, dtype=np.int32).astype(np.uint16)
        np.save(raster_path, raster)
    ice_rows = dbf(os.path.join(base, 'guek250_Eisrandlagen_line_v03.dbf'))
    ice = []
    for i, parts in shapes(os.path.join(base, 'guek250_Eisrandlagen_line_v03.shp')):
        kind = ICE.get(ice_rows[i].get('GEO_LINE', ''))
        if not kind:
            continue
        for part in parts:
            ll = np.array([utm32_inv(x, y)[::-1] for x, y in part])
            ice.append({'kind': kind, 'pts': simplify(ll, 50)})
    log(f'  geology: {len(legend) - 1} units, {len(ice)} glaciation limit lines')
    return {'raster': raster, 'origin': (x0, y1), 'legend': legend, 'ice': ice}


def geology_cell(geo: dict, key: str) -> dict | None:
    """A cell's geology: its grid (row by row, runs of [unit, length]) over its tile, and its units' legend."""
    x, y = map(int, key.split('-'))
    n = 2 ** CELL_ZOOM
    lon0, lon1 = x / n * 360 - 180, (x + 1) / n * 360 - 180
    lat1 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    lat0 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
    r, (ox, oy) = geo['raster'], geo['origin']
    rows, local, legend = [], {}, []
    lat = lat1 - GEO_DLAT / 2
    while lat > lat0:
        run, lon = [], lon0 + GEO_DLON / 2
        while lon < lon1:
            e, nn = utm32(lat, lon)
            px, py = int((e - ox) / GEO_PX), int((oy - nn) / GEO_PX)
            u = int(r[py, px]) if 0 <= py < r.shape[0] and 0 <= px < r.shape[1] else 0
            if u and u not in local:
                local[u] = len(legend) + 1
                legend.append(geo['legend'][u])
            v = local.get(u, 0)
            if run and run[-2] == v:
                run[-1] += 1
            else:
                run += [v, 1]
            lon += GEO_DLON
        rows.append(run)
        lat -= GEO_DLAT
    if not legend:
        return None
    return {'lat': round(lat1, 6), 'lon': round(lon0, 6), 'dlat': GEO_DLAT, 'dlon': GEO_DLON, 'rows': rows, 'units': legend}


NOT_PHOTO = re.compile(r'(?i)karte|map|logo|wappen|coat_of_arms|flag|flagge|locator|lageplan|grundriss|plan_|signature|unterschrift|icon|symbol|diagram')


def article_photos(titles: list[str], lang: str, cache: str) -> dict[str, list[str] | None]:
    """The photos an article uses (JPEGs, not maps, plans, coats of arms or logos), in its order: a gallery where the category has none."""
    def fetch(batch):
        d = get_json(f'https://{lang}.wikipedia.org/w/api.php', urllib.parse.urlencode({
            'action': 'query', 'format': 'json', 'formatversion': 2, 'prop': 'images', 'imlimit': 500, 'redirects': 1,
            'titles': '|'.join(batch), 'maxlag': 5}).encode())
        q = d.get('query', {})
        back = {}
        for k in ('normalized', 'redirects'):
            for r in q.get(k, []):
                back[r['to']] = back.get(r['from'], r['from'])
        out = {}
        for pg in q.get('pages', []):
            files = [i['title'].split(':', 1)[1].replace(' ', '_') for i in pg.get('images', [])]
            out[back.get(pg['title'], pg['title'])] = [f for f in files if re.search(r'(?i)\.jpe?g$', f) and not NOT_PHOTO.search(f)][:GALLERY + 1]
        return out
    return cached(os.path.join(cache, f'explore-{lang}photos.jsonl'), titles, 10, fetch, every=100)


# Historical photos (E3.5) of the towns this big: from their Commons category's history, historic images,
# postcards and decades (before 1970), JPEGs that are photos or postcards of places (not coins, stamps,
# maps, documents, a postcard's back)
OLD_POP = 5000
OLD_CAT = re.compile(r'(?i)^Category:(History of|Historical images of|Historic views of|Postcards of|Old photographs of|Historical photographs of) |in the (18[4-9]0|19[0-6]0)s$|^Category:\S.* in (18[4-9]\d|19[0-6]\d)$')
NOT_OLD = re.compile(r'(?i)\b(m(ü|ue)nze|coin|stamp|briefmarke|banknote|notgeld|\d+ ?(pf|mk|mark)\b|map|karten?\b|plan\b|wappen|coat of arms|'
                     r'urkunde|document|exlibris|ex libris|back\b|r(ü|ue)ckseite|revers|signature|siegel|seal|medal|medaille)')


def old_photos(cats: list[str], cache: str) -> dict[str, list[str] | None]:
    """Up to GALLERY old photos per town's Commons category (its history's subcategories, then their files)."""
    def members(title: str, kind: str, n: int) -> list[str]:
        d = get_json('https://commons.wikimedia.org/w/api.php?' + urllib.parse.urlencode({
            'action': 'query', 'format': 'json', 'formatversion': 2, 'list': 'categorymembers', 'cmtitle': title, 'cmtype': kind,
            'cmlimit': n, 'maxlag': 5}))
        return [m['title'] for m in d.get('query', {}).get('categorymembers', [])]

    def fetch(batch):
        out = {}
        for cat in batch:
            subs = [t for t in members('Category:' + cat, 'subcat', 500) if OLD_CAT.search(t)]
            # (the history's own subcategories too: "History of X" holds "X in the 1920s")
            for t in list(subs):
                if t.startswith('Category:History of'):
                    subs += [u for u in members(t, 'subcat', 500) if OLD_CAT.search(u) and u not in subs]
            files: list[str] = []
            for t in sorted(subs, key=lambda t: ('History of' in t, t))[:4]:
                for f in members(t, 'file', 40):
                    name = f[5:].replace(' ', '_')
                    if re.search(r'(?i)\.jpe?g$', name) and not NOT_OLD.search(name.replace('_', ' ')) and name not in files:
                        files.append(name)
                if len(files) >= GALLERY * 2:
                    break
            out[cat] = files[:GALLERY]
        return out
    return cached(os.path.join(cache, 'explore-old.jsonl'), cats, 1, fetch, every=100)


# Orchards and vineyards (E3.5): OSM's areas of half a hectare or more, with what grows there as tagged
PLANT_MIN_M2 = 5000
TREES = {'apple_trees', 'pear_trees', 'cherry_trees', 'plum_trees', 'walnut_trees', 'peach_trees', 'apricot_trees',
         'hazel_plants', 'berry_plants', 'quince_trees', 'mirabelle_trees', 'chestnut_trees', 'olive_trees'}


class Plants(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.areas: list[dict] = []

    def area(self, a):
        t = a.tags
        kind = t.get('landuse')
        if kind not in ('orchard', 'vineyard'):
            return
        for ring in a.outer_rings():
            pts = np.array([(n.lon, n.lat) for n in ring if n.location.valid()])
            if len(pts) < 4:
                continue
            m = pts * [111320 * math.cos(math.radians(pts[0, 1])), 110540]
            area = abs(np.dot(m[:-1, 0], m[1:, 1]) - np.dot(m[1:, 0], m[:-1, 1])) / 2
            if area < PLANT_MIN_M2:
                continue
            trees = [v for v in re.split(r'[;,]\s*', t.get('trees', '')) if v in TREES]
            self.areas.append({k: v for k, v in (
                ('id', f"{'w' if a.from_way() else 'r'}{a.orig_id()}"), ('kind', kind), ('name', t.get('name')),
                ('meadow', 1 if t.get('orchard') == 'meadow_orchard' or 'streuobst' in t.get('name', '').lower() else None),
                ('trees', trees or None), ('ha', round(area / 1e4, 1)), ('pts', simplify(pts, 15).round(6).tolist())) if v})


def plants(pbf: str, cache: str) -> list[dict]:
    """The orchards and vineyards (cached in cache/explore-plants.json.gz, read again when the extract is newer)."""
    path = os.path.join(cache, f'explore-plants{EXTRACT_TAG}.json.gz')
    if os.path.exists(path) and os.path.getmtime(path) > os.path.getmtime(pbf):
        with gzip.open(path, 'rt', encoding='utf-8') as fh:
            return json.load(fh)
    filtered = os.path.join(cache, f'explore-plants{EXTRACT_TAG}.osm.pbf')
    log('  plants: filtering the extract')
    subprocess.run(['osmium', 'tags-filter', pbf, 'wr/landuse=orchard,vineyard', '-o', filtered, '--overwrite'], check=True)
    h = Plants()
    h.apply_file(filtered, locations=True, idx='flex_mem')
    log(f'  plants: {len(h.areas)} orchards and vineyards of {PLANT_MIN_M2 / 1e4} ha or more')
    with gzip.open(path, 'wt', encoding='utf-8') as fh:
        json.dump(h.areas, fh)
    return h.areas


# Wikivoyage's listings (E5.1): from the dumps (dumps.wikimedia.org/<lang>wikivoyage/latest/
# <lang>wikivoyage-latest-pages-articles.xml.bz2). What a listing is by its type (the German guide's own
# table, Modul:Marker utilities/Types: each type's group and label), else the section it's in (de) or
# its template (en). Its subtypes (Modul:VCard/Subtypes): the price class, hotel stars, Michelin stars,
# cuisine, facilities. Every group but places and areas (the towns have their own cards).
WV_GROUPS = {'see', 'do', 'eat', 'drink', 'buy', 'sleep', 'nature', 'view', 'religion', 'health', 'go', 'other'}
WV_SECTION = {'de': {'Sehenswürdigkeiten': 'see', 'Aktivitäten': 'do', 'Ausflüge': 'do', 'Küche': 'eat', 'Nachtleben': 'drink',
                     'Einkaufen': 'buy', 'Unterkunft': 'sleep', 'Gesundheit': 'health', 'Anreise': 'go', 'Mobilität': 'go',
                     'Praktische Hinweise': 'other', 'Sicherheit': 'other', 'Lernen': 'other', 'Arbeiten': 'other'},
              'en': {'See': 'see', 'Do': 'do', 'Eat': 'eat', 'Drink': 'drink', 'Buy': 'buy', 'Sleep': 'sleep', 'Get in': 'go',
                     'Get around': 'go', 'Stay safe': 'health', 'Stay healthy': 'health', 'Cope': 'other', 'Connect': 'other',
                     'Learn': 'other', 'Work': 'other', 'Go next': 'do'}}
# (and the German guide's Marker: a place named in its prose, "Die evangelische {{Marker | name = Heilig-Geist-Kirche | …}}
# mit Friedhof wurde …", its text the line it's on; the user 2026-12-06: Werder's churches were missing)
WV_TEMPLATE = re.compile(r'\{\{\s*(vCard|see|do|eat|drink|buy|sleep|go|listing|Marker)\s*\|', re.I)
# a listing with a few words at least ("Griechisches Restaurant."), else with its hours or website: one to go to
WV_TEXT_MIN = 8
# (a listing that only points elsewhere: "Hier gibt es bei Wikivoyage mehr über den Dom", "siehe Altstadt", "see Old Town")
WV_POINTER = re.compile(r'(?i)wikivoyage|^(siehe|→)|^see (the |also |under |above |below )?(article|section|entry|listing|under|above|below|also)\b|eigener artikel|own article')
WV_MODULES = {'types': 'Modul:Marker_utilities/Types', 'subtypes': 'Modul:VCard/Subtypes'}
WV_PRICE = ('budget', 'midrange', 'upmarket')


def wv_tables(folder: str) -> dict:
    """
    The German guide's type and subtype tables (their Lua modules, downloaded once into `folder`):
    `types`: key → group, label, item; `subtypes`: key → group number, label, item; and the aliases.
    """
    out = {}
    for name, title in WV_MODULES.items():
        path = os.path.join(folder, f'{name}.lua')
        if not os.path.exists(path):
            req = urllib.request.Request(f'https://de.wikivoyage.org/w/index.php?title={urllib.parse.quote(title)}&action=raw', headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as res, open(path, 'wb') as fh:
                fh.write(res.read())
        rows, alias = {}, {}
        for line in open(path, encoding='utf-8'):
            m = re.match(r'\s*\[?"?([\w-]+)"?\]?\s*=\s*\{(.*)\},?\s*(--.*)?$', line)
            if not m or m.group(1) in ('moduleInterface', 'convert', 'types', 'f', 'groups'):
                continue
            body = m.group(2)
            get = lambda k: (re.search(k + r'\s*=\s*"([^"]*)"', body) or [None, None])[1]
            wd = re.search(r'wd\s*=\s*\{?\s*"(Q\d+)"', body)
            g = re.search(r'\bg\s*=\s*(\d+)', body)
            # (its plural's marks out: "Casino[s]", "Hotel-Stern[e]")
            label = re.sub(r'\[[^\]]*\]', '', get('label') or get('n') or '').strip() or None
            r = {'group': get('group'), 'g': int(g.group(1)) if g else None, 'label': label, 'wd': wd.group(1) if wd else None}
            rows[m.group(1)] = r
            al = re.search(r'alias\s*=\s*(\{[^}]*\}|"[^"]*")', body)
            for a in re.findall(r'"([^"]+)"', al.group(1)) if al else []:
                alias[a] = m.group(1)
        out[name] = {'rows': rows, 'alias': alias}
    return out


def wv_key(v: str, table: dict) -> str | None:
    """A type's or subtype's key as the table has it ("boat trip" → boat_trip, an alias → its key)."""
    k = v.strip().lower().replace(' ', '_').replace('-', '_')
    k = table['alias'].get(k, k)
    return k if k in table['rows'] else None


def wiki_split(s: str) -> list[str]:
    """A template's parameters: split at the bars outside nested templates and links."""
    parts, cur, depth, i = [], [], 0, 0
    while i < len(s):
        two = s[i:i + 2]
        if two in ('{{', '[['):
            depth += 1
            cur.append(two)
            i += 2
        elif two in ('}}', ']]'):
            depth -= 1
            cur.append(two)
            i += 2
        elif s[i] == '|' and depth == 0:
            parts.append(''.join(cur))
            cur = []
            i += 1
        else:
            cur.append(s[i])
            i += 1
    parts.append(''.join(cur))
    return parts


def wiki_plain(s: str) -> str:
    """Wikitext as plain text: links' labels, no templates, references, comments, markup or tags."""
    s = re.sub(r'(?s)<!--.*?-->|<ref[^>]*/>|<ref[^>]*>.*?</ref>', '', s)
    for _ in range(3):
        s = re.sub(r'\{\{[^{}]*\}\}', '', s)
    s = re.sub(r'\[\[(?:[^|\]]*\|)?([^\]]*)\]\]', r'\1', s)
    s = re.sub(r'\[https?://\S+\s+([^\]]+)\]', r'\1', s)
    s = re.sub(r'\[https?://\S+\]', '', s)
    s = re.sub(r"'{2,}", '', s)
    s = re.sub(r'<br\s*/?>', ' ', s)
    s = re.sub(r'<[^>]+>', '', s)
    return re.sub(r'\s+', ' ', html.unescape(s)).strip(' :;,-–')


def wv_listings(path: str, lang: str, tables: dict) -> list[dict]:
    """A dump's listings in Germany's box (or with an item, its position found later) with a description."""
    import bz2
    import xml.etree.ElementTree as ET
    types, subs = tables['types'], tables['subtypes']
    out, title, ns = [], None, None
    for _, el in ET.iterparse(bz2.open(path)):
        tag = el.tag.rsplit('}', 1)[-1]
        if tag == 'title':
            title = el.text
        elif tag == 'ns':
            ns = el.text
        elif tag == 'text' and el.text and title and ns == '0':
            text = el.text
            heads = [(m.start(), m.group(1).strip()) for m in re.finditer(r'(?m)^==\s*([^=].*?)\s*==\s*$', text)]
            for m in WV_TEMPLATE.finditer(text):
                j, depth = m.start(), 0
                while j < len(text):
                    if text.startswith('{{', j):
                        depth += 1
                        j += 2
                    elif text.startswith('}}', j):
                        depth -= 1
                        j += 2
                        if depth == 0:
                            break
                    else:
                        j += 1
                kv = {}
                for p in wiki_split(text[m.end():j - 2]):
                    if '=' in p:
                        k, v = p.split('=', 1)
                        kv[k.strip().lower()] = v.strip()
                # what it is: its type's group, else its template's (en), else its section's
                ty = wv_key(kv.get('type', '').split(',')[0], types) if kv.get('type') else None
                tpl = m.group(1).lower()
                sec = next((h for at, h in reversed(heads) if at < m.start()), '')
                kind = (types['rows'][ty]['group'] if ty else None) or (tpl if lang == 'en' and tpl in WV_GROUPS else None) or WV_SECTION[lang].get(sec)
                if kind not in WV_GROUPS:
                    continue
                # (a Marker in the prose of how to get there or around: no tip)
                if tpl == 'marker' and kind in ('go', 'other', 'health'):
                    continue
                # (the description in the template, else the text after it on its line, as de's often are; a Marker's its
                # whole line, the marker as its name)
                after = text[j:text.find('\n', j) if '\n' in text[j:] else len(text)]
                name = wiki_plain(kv.get('name', ''))
                if tpl == 'marker':
                    ls = text.rfind('\n', 0, m.start()) + 1
                    le_ = text.find('\n', j)
                    line = text[ls:m.start()] + name + text[j:le_ if le_ >= 0 else len(text)]
                    desc = wiki_plain(re.sub(r'^[*#:;\s]+', '', line))
                else:
                    desc = wiki_plain(kv.get('description') or kv.get('content') or after)
                # (a thing to see placed by the guide counts without a text too: its name and place, the guide listed it;
                # Werder's Dorfkirche Petzow, the user 2026-12-06: "if I click Reisetipps, I want to see all of them")
                placed = bool(kv.get('lat', '').strip()) and kind in ('see', 'religion', 'nature', 'view')
                if not name or not (len(desc) >= WV_TEXT_MIN or kv.get('hours') or re.match(r'https?://', kv.get('url', '').strip()) or placed):
                    continue
                try:
                    la, lo = float(kv.get('lat', '').replace(',', '.')), float(kv.get('long', kv.get('lon', '')).replace(',', '.'))
                except ValueError:
                    la = lo = None
                q = kv.get('wikidata', '').strip().upper() or None
                if la is None and not q:
                    continue
                if la is not None and not (GEO_BOX[1] < la < GEO_BOX[3] and GEO_BOX[0] < lo < GEO_BOX[2]):
                    continue
                le = re.match(r'(\d{4})(?:-(\d\d))?', kv.get('lastedit', ''))
                url = kv.get('url', '').strip()
                sub = [k for v in re.split(r'[,;]', kv.get('subtype', '')) if v.strip() and (k := wv_key(v, subs))]
                img = re.sub(r'^(?i:file|image|datei|bild):', '', kv.get('image', '').strip()).replace(' ', '_') or None
                out.append({k: v for k, v in (
                    ('k', kind), ('ty', ty), ('n', name), ('lat', la), ('lon', lo), ('q', q if q and re.fullmatch(r'Q\d+', q) else None),
                    ('x', desc), ('hours', wiki_plain(kv.get('hours', '')) or None), ('price', wiki_plain(kv.get('price', '')) or None),
                    ('ci', wiki_plain(kv.get('checkin', '')) or None), ('co', wiki_plain(kv.get('checkout', '')) or None),
                    ('ad', wiki_plain(kv.get('address', '')) or None), ('sub', sub or None),
                    ('img', img if img and re.search(r'(?i)\.(jpe?g|png|webp|tiff?)$', img) else None),
                    ('url', url if re.match(r'https?://', url) else None), ('a', title),
                    ('le', f'{le.group(1)}-{le.group(2) or "01"}' if le else None)) if v is not None})
        if tag == 'page':
            el.clear()
    return out


def wikivoyage(folder: str, cache: str) -> tuple[dict[str, list[dict]], dict]:
    """Each language's listings (cached in cache/explore-wikivoyage4-<lang>.json.gz, read again when the dump is newer), and the tables."""
    tables = wv_tables(folder)
    out = {}
    for lang in LANGS:
        dump = os.path.join(folder, f'{lang}.xml.bz2')
        path = os.path.join(cache, f'explore-wikivoyage4-{lang}.json.gz')
        if os.path.exists(path) and (not os.path.exists(dump) or os.path.getmtime(path) > os.path.getmtime(dump)):
            with gzip.open(path, 'rt', encoding='utf-8') as fh:
                out[lang] = json.load(fh)
            continue
        if not os.path.exists(dump):
            log(f'  wikivoyage: no {dump}')
            out[lang] = []
            continue
        out[lang] = wv_listings(dump, lang, tables)
        log(f'  wikivoyage {lang}: {len(out[lang])} listings with a description')
        with gzip.open(path, 'wt', encoding='utf-8') as fh:
            json.dump(out[lang], fh, ensure_ascii=False)
    return out, tables


def tips(wv: dict[str, list[dict]], geo: dict, facts: dict) -> list[dict]:
    """
    The listings with a position (their own, else their item's), the same place in both guides one tip
    (the same item, or the same name within 150 m): its texts in both languages.
    """
    merged: list[dict] = []
    by_q: dict[str, dict] = {}
    grid: dict[tuple, list[dict]] = collections.defaultdict(list)
    norm = lambda s: re.sub(r'\W+', '', s.lower())
    for lang in LANGS:
        for r in wv.get(lang, []):
            if WV_POINTER.search(r['x']):
                continue
            la, lo = r.get('lat'), r.get('lon')
            if la is None:
                at = r.get('q') and (geo.get(r['q']) or (facts.get(r['q']) or {}).get('at'))
                if not at:
                    continue
                la, lo = at[0], at[1]
            if not (GEO_BOX[1] < la < GEO_BOX[3] and GEO_BOX[0] < lo < GEO_BOX[2]):
                continue
            key = (round(la * 100), round(lo * 100))
            same = by_q.get(r['q']) if r.get('q') else None
            if not same:
                n = norm(r['n'])
                same = next((t for dla in (-1, 0, 1) for dlo in (-1, 0, 1) for t in grid[(key[0] + dla, key[1] + dlo)]
                             if norm(t['n']) == n and dist_m(lo, la, t['lon'], t['lat']) < 150), None)
            if same:
                if lang not in same['x']:
                    same['x'][lang] = r['x']
                    same['a'][lang] = r['a']
                    for k in ('hours', 'price'):
                        if r.get(k):
                            same.setdefault(k, {})[lang] = r[k]
                for k in ('url', 'ty', 'sub', 'img', 'ci', 'co', 'ad', 'le'):
                    if r.get(k) and not same.get(k):
                        same[k] = r[k]
                continue
            t = {'k': r['k'], 'n': r['n'], 'lat': round(la, 5), 'lon': round(lo, 5), 'x': {lang: r['x']}, 'a': {lang: r['a']}}
            for k in ('hours', 'price'):
                if r.get(k):
                    t[k] = {lang: r[k]}
            for k in ('q', 'url', 'ty', 'sub', 'img', 'ci', 'co', 'ad', 'le'):
                if r.get(k):
                    t[k] = r[k]
            merged.append(t)
            grid[key].append(t)
            if r.get('q'):
                by_q[r['q']] = t
    for i, t in enumerate(merged):
        t['id'] = f"wv{i}"
    return merged


# Events (E5.1, the user 2026-11-28): an item that is an occurrence (an event, a festival, a meeting, a
# crime …) isn't a sight; it goes on the card of the town it happened in
OCCURRENCE = 'Q1190554'


def parents(qs: set[str], cache: str) -> dict[str, list[str] | None]:
    """Each class's superclasses (P279), one step (a path query over the whole tree times out)."""
    def fetch(batch):
        rows = wdqs('SELECT ?c ?p WHERE { VALUES ?c { ' + ' '.join('wd:' + q for q in batch) + ' } ?c wdt:P279 ?p . }')
        out = {q: [] for q in batch}
        for r in rows:
            out[qof(r['c']['value'])].append(qof(r['p']['value']))
        return out
    return cached(os.path.join(cache, 'explore-parents.jsonl'), sorted(qs), 300, fetch, every=40)


# a town card's events at most
EVENTS_MAX = 5
# what OSM maps a place with (an event's item on it is the place's: a museum, not the exhibition)
PHYSICAL_KEYS = ('building', 'tourism', 'amenity', 'leisure', 'man_made', 'landuse', 'natural', 'railway', 'bridge', 'castle_type', 'shop')
# (Wikidata's tree has graves, bunkers, bridges and garden cities under occurrence too, by odd paths:
# a class that is also a physical thing, a place or an organisation stays what it is)
NOT_EVENT = {'Q811979', 'Q2221906', 'Q618123', 'Q8205328', 'Q223557', 'Q17334923', 'Q41176', 'Q4989906', 'Q43229',
}


def event_classes(classes: set[str], cache: str, depth: int = 12) -> set[str]:
    """The classes among `classes` that are an occurrence and not a physical thing, a place or an organisation."""
    up: dict[str, list[str]] = {}
    todo = set(classes)
    for _ in range(depth):
        todo -= up.keys()
        if not todo:
            break
        got = parents(todo, cache)
        for q in todo:
            up[q] = got.get(q) or []
        todo = {p for q in todo for p in up[q]}
    ancestors: dict[str, set[str]] = {}

    def anc(q: str) -> set[str]:
        # (iterative: the tree has cycles)
        if q in ancestors:
            return ancestors[q]
        seen, stack = {q}, [q]
        while stack:
            for p in up.get(stack.pop(), []):
                if p not in seen:
                    seen.add(p)
                    stack.append(p)
        ancestors[q] = seen
        return seen
    return {q for q in classes if OCCURRENCE in anc(q) and not anc(q) & NOT_EVENT}


def event_facts(qs: list[str], cache: str) -> dict[str, dict | None]:
    """An event's place (P131, where it is: a town) and year (P585, else P580 when it began)."""
    def fetch(batch):
        rows = wdqs('SELECT ?item ?admin ?when WHERE { VALUES ?item { ' + ' '.join('wd:' + q for q in batch) + ' } '
                    'OPTIONAL { ?item wdt:P131 ?admin } OPTIONAL { ?item wdt:P585|wdt:P580 ?when } }')
        out = {q: {'in': [], 'y': None} for q in batch}
        for r in rows:
            o = out[qof(r['item']['value'])]
            if 'admin' in r and (a := qof(r['admin']['value'])) not in o['in']:
                o['in'].append(a)
            if 'when' in r and (m := re.match(r'(-?\d+)-', r['when']['value'])) and o['y'] is None:
                o['y'] = int(m.group(1))
        return out
    return cached(os.path.join(cache, 'explore-events.jsonl'), qs, 250, fetch, every=40)


# On this day (E5.1): the dates to the day of the people born in the towns and of the sights, Gregorian only
DAY_PROPS = {'P569': 'born', 'P571': 'built', 'P1619': 'opened', 'P576': 'gone', 'P585': 'event'}
DAY_FROM = 1583


def days(qs: list[str], cache: str) -> dict[str, list | None]:
    """Each item's dates to the day: [[kind, year, month, day], …] (precision 11, the Gregorian calendar, from DAY_FROM)."""
    def fetch(batch):
        # (in the order written: the service's optimizer starts from the precision, all of Wikidata, and times out)
        props = ' '.join(f'(p:{p} psv:{p} "{k}")' for p, k in DAY_PROPS.items())
        rows = wdqs('SELECT ?item ?k ?t WHERE { hint:Query hint:optimizer "None" . VALUES ?item { ' + ' '.join('wd:' + q for q in batch) + ' } '
                    'VALUES (?p ?psv ?k) { ' + props + ' } ?item ?p ?st . ?st ?psv ?v ; wikibase:rank ?rank . '
                    'FILTER(?rank != wikibase:DeprecatedRank) ?v wikibase:timeValue ?t ; wikibase:timePrecision ?prec ; '
                    'wikibase:timeCalendarModel ?cal . FILTER(?prec = 11 && ?cal = wd:Q1985727) }')
        out = {q: [] for q in batch}
        for r in rows:
            m = re.match(r'(\d{4})-(\d\d)-(\d\d)', r['t']['value'])
            if m and int(m.group(1)) >= DAY_FROM:
                v = [r['k']['value'], int(m.group(1)), int(m.group(2)), int(m.group(3))]
                if v not in out[qof(r['item']['value'])]:
                    out[qof(r['item']['value'])].append(v)
        return out
    return cached(os.path.join(cache, 'explore-days.jsonl'), qs, 250, fetch, every=40)


GALLERY = 4
GALLERY_FAME = 5
# what a sight beyond OSM is, by its item's class (its icon), the rest a plain sight
CLASS_KIND = {
    **{q: 'church' for q in ('Q16970', 'Q317557', 'Q108325', 'Q1129743', 'Q1244038', 'Q10631691', 'Q1936626', 'Q160742', 'Q44613',
                             'Q34627', 'Q32815', 'Q334383', 'Q1088552', 'Q35922124', 'Q1457501', 'Q1639354')},
    **{q: 'castle' for q in ('Q23413', 'Q751876', 'Q16823155', 'Q615810', 'Q879050', 'Q3950', 'Q16560', 'Q1424449', 'Q2116450', 'Q1404207')},
    **{q: 'ruins' for q in ('Q17715832', 'Q839954', 'Q1015644', 'Q101659', 'Q10521078', 'Q744099', 'Q88205', 'Q193475', 'Q350895', 'Q82117')},
    **{q: 'museum' for q in ('Q33506', 'Q207694', 'Q1595639', 'Q16735822', 'Q2398990', 'Q756102', 'Q2327632', 'Q3329412', 'Q18704634')},
    **{q: 'monument' for q in ('Q4989906', 'Q575759', 'Q860861', 'Q483453', 'Q43483', 'Q179700', 'Q5003624', 'Q11734477', 'Q1885014')},
    **{q: 'tower' for q in ('Q12518', 'Q1440300', 'Q274153', 'Q39715', 'Q44844', 'Q81917', 'Q11166728', 'Q190157')},
    **{q: 'mill' for q in ('Q185187', 'Q38720', 'Q180997')},
    **{q: 'bridge' for q in ('Q537127', 'Q976622', 'Q1210334', 'Q12042110', 'Q1055465', 'Q1068842', 'Q3397526', 'Q12280')},
    **{q: 'nature' for q in ('Q8502', 'Q54050', 'Q3618634', 'Q207326', 'Q35509', 'Q124714', 'Q631305', 'Q1404150', 'Q133056',
                             'Q34038', 'Q2232001', 'Q811534', 'Q21573182', 'Q23397', 'Q131681', 'Q9430')},
    **{q: 'park' for q in ('Q22698', 'Q39614', 'Q846659', 'Q167346', 'Q1759852')},
    **{q: 'station' for q in ('Q55488', 'Q4663385')},
    **{q: 'building' for q in ('Q543654', 'Q24354', 'Q7075', 'Q2326815', 'Q2532203', 'Q41176', 'Q3947', 'Q12020836', 'Q11755880')},
}
# what's gone (P576) only where it stood: buildings and structures, not the states, districts, units,
# firms and institutes that ended (measured 2026-11-27 among the first 2,146)
GONE_OK = set(CLASS_KIND) | {'Q19860854', 'Q811979', 'Q41176', 'Q96378286', 'Q757292', 'Q115110263', 'Q83405', 'Q1763828',
                             'Q11707', 'Q216107', 'Q695850', 'Q820477'}
# beyond OSM: not the places (towns, districts: E2 has them), streets, rivers, regions and lines
BEYOND_NOT = NOT_SIGHT_CLASSES | {'Q1549591', 'Q15284', 'Q123705', 'Q2983893', 'Q1115575', 'Q106658', 'Q34442',
                                  'Q4022', 'Q47521', 'Q12284', 'Q728937', 'Q1248784', 'Q55678', 'Q2785216', 'Q1187811',
                                  'Q19953632', 'Q15079663', 'Q1907114', 'Q42744322',
                                  'Q5398426', 'Q11424', 'Q482994', 'Q13442814', 'Q7187', 'Q8054', 'Q4167836',
                                  # (measured 2026-11-27 among the first 74,000: areas and admin units, places abroad,
                                  # schools, hotels, courts, prisons, breweries, shops, stations and stops, sports seasons)
                                  'Q21503788', 'Q355304', 'Q1542966', 'Q55043', 'Q3558970', 'Q1191622', 'Q11183787', 'Q3257686',
                                  'Q4632675', 'Q15725618', 'Q814648', 'Q480477', 'Q1484611', 'Q46831', 'Q39816', 'Q5084',
                                  'Q15974311', 'Q27686', 'Q131263', 'Q1499928', 'Q11315', 'Q478847', 'Q484170', 'Q184188',
                                  'Q2175765', 'Q18142', 'Q1970725', 'Q27020041', 'Q114609228', 'Q1852859', 'Q2463705',
                                  'Q63565252', 'Q2282602', 'Q131734', 'Q23006', 'Q41253', 'Q594128', 'Q82794', 'Q353027',
                                  'Q20354035', 'Q55488', 'Q27996460', 'Q928830', 'Q27996466', 'Q1793804', 'Q22808403'}

SENTENCE_CHARS = 420
# a street's points a tile (its name shown where it is, E5.1)
STREET_AT = 8


def tidy(text: str) -> str:
    """An article's first sentences: no pronunciation brackets left empty, no double spaces, at most ~SENTENCE_CHARS."""
    # (pronunciations: "(German: Kölner Dom, pronounced [ˌkœlnɐ ˈdoːm] )", "[ˈhaːfl̩]")
    text = re.sub(r'[,;]?\s*(?:pronounced|Aussprache:?|listen)?\s*\[[^\]]*\]', '', text)
    text = re.sub(r'\s+\)', ')', text)
    text = re.sub(r'\s*\(\s*[,;]?\s*\)', '', text)
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) > SENTENCE_CHARS:
        cut = text.rfind('. ', 0, SENTENCE_CHARS)
        text = text[:cut + 1] if cut > 120 else text[:SENTENCE_CHARS].rsplit(' ', 1)[0] + ' …'
    return text


def articles(titles: set[str], lang: str, cache: str) -> dict[str, dict | None]:
    """Each article's first sentences (plain text) and its free image's file name."""
    def fetch(batch):
        d = get_json(f'https://{lang}.wikipedia.org/w/api.php?' + urllib.parse.urlencode({
            'action': 'query', 'format': 'json', 'formatversion': 2, 'prop': 'extracts|pageimages', 'exintro': 1,
            'explaintext': 1, 'exsentences': 3, 'exlimit': 20, 'piprop': 'name', 'pilicense': 'free', 'redirects': 1,
            'titles': '|'.join(batch), 'maxlag': 5}))
        q = d.get('query', {})
        # (a title asked for as it was: through its normalisation and redirect to the page)
        back = {}
        for k in ('normalized', 'redirects'):
            for r in q.get(k, []):
                back[r['to']] = back.get(r['from'], r['from'])
        out = {}
        for p in q.get('pages', []):
            if p.get('missing'):
                continue
            t = back.get(p['title'], p['title'])
            out[t] = {'x': tidy(p.get('extract', '')), 'img': p.get('pageimage')}
        return out
    return cached(os.path.join(cache, f'explore-{lang}wiki.jsonl'), sorted(titles), 20, fetch, every=200)


def strip_html(s: str) -> str:
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', s or ''))).strip()


def credits(files: set[str], cache: str) -> dict[str, dict | None]:
    """Each image's author and licence (Commons), for the card's credit line."""
    def fetch(batch):
        # (as a POST: fifty long file names don't fit in a URL, 414)
        d = get_json('https://commons.wikimedia.org/w/api.php', urllib.parse.urlencode({
            'action': 'query', 'format': 'json', 'formatversion': 2, 'prop': 'imageinfo', 'iiprop': 'extmetadata',
            'iiextmetadatafilter': 'Artist|LicenseShortName|DateTimeOriginal', 'titles': '|'.join('File:' + f for f in batch), 'maxlag': 5}).encode())
        q = d.get('query', {})
        back = {r['to']: r['from'] for r in q.get('normalized', [])}
        out = {}
        for p in q.get('pages', []):
            info = (p.get('imageinfo') or [{}])[0].get('extmetadata', {})
            if not info:
                continue
            name = back.get(p['title'], p['title'])[5:]
            artist = strip_html(info.get('Artist', {}).get('value', ''))
            out[name] = {'a': artist[:80], 'lic': strip_html(info.get('LicenseShortName', {}).get('value', ''))}
            if (y := re.search(r'\b(1[5-9]\d\d|20[0-2]\d)\b', strip_html(info.get('DateTimeOriginal', {}).get('value', '')))):
                out[name]['y'] = int(y.group(1))
        return out
    return cached(os.path.join(cache, 'explore-credits.jsonl'), sorted(files), 50, fetch, every=200)


def number(v) -> float | None:
    m = re.match(r'\s*(\d+(?:[.,]\d+)?)', str(v or ''))
    return float(m.group(1).replace(',', '.')) if m else None


def osm_year(v: str | None) -> dict | None:
    """OSM `start_date` as a year, a decade or a century ("1248", "~1700", "1870s", "C13", "13th century")."""
    v = (v or '').strip()
    if (m := re.match(r'~?(\d{4})(?:-\d\d)*$', v)):
        return {'y': int(m.group(1))}
    if (m := re.match(r'(\d{3})0s$', v)):
        return {'dec': int(m.group(1)) * 10}
    if (m := re.match(r'(?i)C(\d{1,2})$|(\d{1,2})\.? ?(?:th|st|nd|rd|jh|jahrhundert)', v)):
        return {'c': int(m.group(1) or m.group(2))}
    return None


def pick(d: dict | None, lang: str) -> str | None:
    return (d or {}).get(lang)


def both(d: dict | None) -> dict | None:
    """A {de, en} pair with what there is; where neither, the first of French and Italian there is (None: none)."""
    out = {k: v for k, v in (d or {}).items() if k in LANGS and v}
    if not out:
        out = next(({k: d[k]} for k in SOURCE_LANGS if (d or {}).get(k)), {})
    return out or None


def short(s: str | None, n: int = 200) -> str | None:
    if not s:
        return None
    s = re.sub(r'\s+', ' ', s).strip()
    return s if len(s) <= n else s[:n].rsplit(' ', 1)[0] + ' …'


def cells_of(lon: float, lat: float) -> str:
    x, y = tile_xy(lon, lat, CELL_ZOOM)
    return f'{int(x)}-{int(y)}'


def pic(f: str | None, creds: dict) -> dict | None:
    """A Commons file with its author and licence (None: no credit found, so not shown)."""
    c = creds.get(f) if f else None
    return {'f': f, **c} if c else None


def sight_record(s: dict, f: int, it: dict | None, refs: dict, texts: dict, creds: dict, gal: dict | None = None) -> dict:
    """A sight as the cell holds it (jobs/FORMAT.md, "Exploring")."""
    t = s['tags']
    r = {'id': s['id'], 'k': sight_kind(t), 'f': f, 'lat': s['lat'], 'lon': s['lon'], 'n': t.get('name')}
    label = lambda q: both((refs.get(q) or {}).get('l'))
    if it:
        r['q'] = qid(t)
        if not r['n']:
            r['n'] = pick(it['l'], 'de') or pick(it['l'], 'en') or pick(it['l'], 'fr') or pick(it['l'], 'it')
        r['d'] = both(it.get('d'))
        r['b'] = it.get('built') or osm_year(t.get('start_date'))
        r['h'] = it.get('h')
        r['a'] = [a for q in it.get('arch', []) if (a := label(q))] or None
        r['s'] = label((it.get('style') or [None])[0]) if it.get('style') else None
        r['u'] = it.get('unesco')
        r['li'] = it.get('listed')
        x, w, img = {}, {}, None
        for lang, title in (both(it['w']) or {}).items():
            a = texts[lang].get(title)
            if a and a.get('x'):
                x[lang], w[lang] = tidy(a['x']), title
                img = img or a.get('img')
        r['x'], r['w'] = x or None, w or None
        # (the article's picture, else the item's)
        r['img'] = pic(img, creds) or pic(it.get('img'), creds)
        r['gone'] = it.get('gone')
        files = (gal or {}).get(it.get('cat') or '') or []
        r['g'] = [p for fl in files if fl != (r['img'] or {}).get('f') and (p := pic(fl, creds))][:GALLERY] or None
    else:
        r['b'] = osm_year(t.get('start_date'))
        h = number(t.get('height'))
        r['h'] = round(h) if h and 2 <= h <= 400 else None
    if t.get('name:en') and t.get('name:en') != r['n']:
        r['ne'] = t['name:en']
    # what OSM says, for a card without an item or article: what it is, and its own words
    r['o'] = {k: v for k, v in (('historic', t.get('historic')), ('heritage', t.get('heritage') and 1), ('ruins', t.get('ruins') and 1),
                                  ('architect', short(t.get('architect'), 80)), ('inscription', short(t.get('inscription'))),
                                  ('description', short(t.get('description')))) if v} or None
    return {k: v for k, v in r.items() if v is not None}


# One country group's build merged into the published one (--merge, jobs/countrymerge.py): per cell, what has a position
# from the published build outside the new countries and from this extract inside them (or where the published build
# has no state: France, Italy); what's keyed (rivers' and roads' names, people, streets) from both. The German-only layers
# (census, geology, the ice ages' lines) stay the published build's.
OLD_ONLY = ('census', 'geology', 'ice')
LINES = ('rivers', 'roads', 'plants')


def merged_cells(old_dir: str, new_cells: dict, merge, counts) -> dict:
    def at(kind, it):
        if kind in LINES:
            return it['line'][1] / E5, it['line'][0] / E5
        if kind == 'days':
            return None
        return it.get('lat'), it.get('lon')

    def keep(kind, it, old):
        p = at(kind, it)
        if not p or p[0] is None:
            return True
        return merge.keep_old(*p) if old else merge.keep_new(*p)

    def ident(kind, it):
        if kind == 'sights':
            return it.get('id') or it.get('q')
        if kind == 'towns':
            return it.get('q') or (it.get('n'), it.get('lat'), it.get('lon'))
        return json.dumps(it, sort_keys=True, ensure_ascii=False)

    out = {}
    old_files = os.listdir(os.path.join(old_dir, 'cell'))
    keys = {f[:-len('.json.gz')] for f in old_files} | set(new_cells)
    for k in sorted(keys):
        f = os.path.join(old_dir, 'cell', f'{k}.json.gz')
        old = json.loads(gzip.decompress(open(f, 'rb').read())) if os.path.exists(f) else {}
        new = {kk: v for kk, v in (new_cells.get(k) or {}).items() if v}
        c = {}
        for kind in set(old) | set(new):
            o, n = old.get(kind), new.get(kind)
            if kind in OLD_ONLY:
                if o:
                    c[kind] = o
            elif isinstance(o or n, list):
                items, seen = [], set()
                for src, is_old in ((o or [], True), (n or [], False)):
                    for it in src:
                        if not isinstance(it, dict) or not keep(kind, it, is_old):
                            continue
                        # (the published build's as they were; the new extract's but those it already has)
                        i = ident(kind, it)
                        if is_old or i not in seen:
                            seen.add(i)
                            items.append(it)
                if kind in ('sights',):
                    items.sort(key=lambda it: -it.get('f', 0))
                if items:
                    c[kind] = items
            elif isinstance(o or n, dict):
                d = dict(o or {})
                for kk, v in (n or {}).items():
                    if kk not in d:
                        d[kk] = v
                    elif isinstance(v, list) and isinstance(d[kk], list):
                        d[kk] = d[kk] + [x for x in v if x not in d[kk]]
                if d:
                    c[kind] = d
        if c:
            out[k] = c
            counts['merged cells'] += bool(old) and bool(new)
    return out


def merged_index(old: dict, new: dict, cells: dict) -> dict:
    """the published index with this extract's states, cities and Wikivoyage types added, the cells the merged ones"""
    cities = {c[0]: c for c in old.get('cities', [])}
    for c in new.get('cities', []):
        cities.setdefault(c[0], c)
    counts = dict(old.get('counts', {}))
    for k, v in new.get('counts', {}).items():
        counts[k] = counts.get(k, 0) + v if isinstance(v, (int, float)) else v
    return {**new, 'states': {**old.get('states', {}), **new['states']}, 'wvTypes': {**old.get('wvTypes', {}), **new.get('wvTypes', {})},
            'wvSub': {**old.get('wvSub', {}), **new.get('wvSub', {})}, 'cities': sorted(cities.values(), key=lambda c: -(c[3] or 0)),
            'extract': f"{old.get('extract')}+{new.get('extract')}", 'extractDate': min(old.get('extractDate') or '9', new.get('extractDate') or '9'),
            'cells': sorted(cells), 'counts': counts}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pbf', required=True)
    ap.add_argument('--report', required=True)
    ap.add_argument('--out', help='the site\'s data folder (public/data): writes explore/')
    ap.add_argument('--cache', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cache'))
    ap.add_argument('--refresh', action='store_true', help='read the extract again')
    ap.add_argument('--census', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.cache', 'zensus', 'km'),
                    help="Zensus 2022's 1 km grid CSVs (destatis.de, gitterdaten: unzipped)")
    ap.add_argument('--geology', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.cache', 'geology'),
                    help="the BGR's GÜK250 shapefiles (download.bgr.de/bgr/geologie/GUEK250/shp/GUEK250.zip, unzipped)")
    ap.add_argument('--wikivoyage', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.cache', 'wikivoyage'),
                    help="Wikivoyage's dumps as de.xml.bz2 and en.xml.bz2 (dumps.wikimedia.org/<lang>wikivoyage/latest/<lang>wikivoyage-latest-pages-articles.xml.bz2)")
    countrymerge.add_args(ap)
    a = ap.parse_args()
    merge = countrymerge.from_args(a)
    global EXTRACT_TAG
    if merge:
        EXTRACT_TAG = '-' + os.path.basename(a.pbf).split('.')[0]
    mine = {c.strip().upper() for c in (a.countries or '').split(',') if c.strip()}
    t0 = time.time()
    os.makedirs(a.report, exist_ok=True)
    osm = read_osm(a.pbf, a.cache, a.refresh)
    cands = osm['sights']
    qs = {q for s in cands if (q := qid(s['tags']))}
    log(f'{len(cands)} candidates, {len(qs)} items')
    links = sitelinks(qs, os.path.join(a.cache, 'wikidata-sitelinks.tsv'))

    # E1: the sights. With an item and an article somewhere: by fame. With an item but no article, or
    # none: only what OSM names as historic or heritage (osm_only's rule, the item aside).
    best: dict[str, dict] = {}
    plain: list[dict] = []
    for s in cands:
        t = s['tags']
        q = qid(t)
        # (is_sight again: its rules may have changed since the extract was read into the cache)
        if q and links.get(q, 0) > 0 and is_sight(t):
            # (one per item: the feature with the most tags)
            if q not in best or len(t) > len(best[q]['tags']):
                best[q] = s
        elif osm_only({k: v for k, v in t.items() if k != 'wikidata'}):
            plain.append(s)
    # (an OSM-only one of the same name this near another is the same: a castle's node and area)
    seen: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for s in best.values():
        if s['tags'].get('name'):
            seen[s['tags']['name']].append((s['lon'], s['lat']))
    kept_plain = []
    for s in sorted(plain, key=lambda s: -len(s['tags'])):
        n = s['tags']['name']
        if any(dist_m(s['lon'], s['lat'], lo, la) < 150 for lo, la in seen[n]):
            continue
        seen[n].append((s['lon'], s['lat']))
        kept_plain.append(s)
    log(f'sights: {len(best)} with an article, {len(kept_plain)} from OSM only')

    # E2: streets' namesakes, rivers, towns
    street_qs = {q for _, q, _, _ in osm['streets']}
    river_qs = {r['q'] for r in osm['rivers'] if r['q']}
    town_qs = {t['q'] for t in osm['towns']}
    state_qs = {t['q'] for t in osm['states']}
    facts = items_facts(set(best) | street_qs | river_qs | town_qs | state_qs, a.cache)
    dropped = [q for q in best if ((facts.get(q) or {}).get('p31') or [None])[0] in NOT_SIGHT_CLASSES]
    for q in dropped:
        del best[q]
    log(f'  {len(dropped)} items not sights by what they are (NOT_SIGHT_CLASSES), {len(best)} left')

    # E3: beyond OSM (the items with a coordinate that no OSM feature carries) and born here
    geo = geo_items(a.cache)
    if merge:
        # (one country group's build: only its own items, the published build has the rest)
        # (and near them: within 0.1° of their outlines' box, not France's or Poland's whole share of the box)
        rows, cols = [r for r, _ in merge.mine.cells], [c for _, c in merge.mine.cells]
        s0, s1, w0, w1 = min(rows) * countrymerge.RES - 0.1, (max(rows) + 1) * countrymerge.RES + 0.1, min(cols) * countrymerge.RES - 0.1, (max(cols) + 1) * countrymerge.RES + 0.1
        geo = {q: v for q, v in geo.items() if s0 < v[0] < s1 and w0 < v[1] < w1 and merge.keep_new(v[0], v[1])}
    known = qs | town_qs | street_qs | river_qs | state_qs
    blinks = sitelinks({q for q in geo if q not in known}, os.path.join(a.cache, 'wikidata-sitelinks.tsv'))
    beyond_q = {q for q in geo if q not in known and blinks.get(q, 0) > 0}
    born = born_here(sorted(town_qs), a.cache)
    born_qs = {p for v in born.values() for p, _ in (v or [])}
    # E5.4: shot here, set here; lived and died here
    works = works_at(sorted(town_qs | set(best)), a.cache)
    lived = lived_died(sorted(town_qs), a.cache)
    work_qs = {w for v in works.values() for _, w, _, _ in (v or [])}
    lived_qs = {p for v in lived.values() for _, p, _ in (v or [])}
    route_qs = {r['q'] for r in osm.get('routes', [])}
    facts = items_facts(set(best) | street_qs | river_qs | town_qs | state_qs | beyond_q | born_qs | route_qs | work_qs | lived_qs, a.cache)
    # where the rivers flow on: their mouths' mouths, up to five steps (Havel → Elbe → Nordsee)
    hop = {m for q in river_qs for m in (facts.get(q) or {}).get('mouth', [])}
    for _ in range(5):
        hop -= facts.keys()
        if not hop:
            break
        facts = items_facts(set(facts) | hop, a.cache)
        hop = {m for q in hop for m in (facts.get(q) or {}).get('mouth', [])}
    # E5.4: the protected specialities, by the towns' administrative units
    anc = ancestors(sorted(town_qs), a.cache)
    anc_names = labels({x for v in anc.values() for x in (v or [])} | state_qs, a.cache)
    specs = place_specialities(specialities(a.cache), town_qs, state_qs, anc, {**anc_names, **{q: facts.get(q) for q in town_qs | state_qs}})
    # (only where the extract is: the query's box takes in the neighbours' border lands)
    ours = {cells_of(s['lon'], s['lat']) for s in list(best.values()) + kept_plain}
    beyond = {}
    for q in beyond_q:
        it = facts.get(q)
        cls = (it or {}).get('p31') or [None]
        if not it or it.get('pop') or cls[0] in BEYOND_NOT or not (it.get('w') or it.get('gone')):
            continue
        if it.get('gone') and cls[0] not in GONE_OK:
            continue
        la, lo, _ = geo[q]
        if cells_of(lo, la) not in ours:
            continue
        beyond[q] = {'id': q, 'lat': la, 'lon': lo, 'tags': {'wikidata': q}}
    log(f'  beyond OSM: {len(geo)} items with a coordinate, {len(beyond_q)} unmapped with an article, {len(beyond)} kept')
    # E5.1: Wikivoyage's listings, placed (their own position, else their item's) and merged across the two guides
    wv, wv_tab = wikivoyage(a.wikivoyage, a.cache)
    tip_list = tips(wv, geo, facts)
    log(f'  wikivoyage: {len(tip_list)} tips')
    # events: not sights; each on the card of the town it happened in (its P131, else the nearest town)
    ev_classes = event_classes({c for q in set(best) | set(beyond) for c in ((facts.get(q) or {}).get('p31') or [])}, a.cache)
    def is_event(q, tags):
        cls = (facts.get(q) or {}).get('p31') or []
        if not cls or not any(c in ev_classes for c in cls):
            return False
        # (mapped in OSM as a building, a museum, a park …: a place, whatever else its item says; a battlefield is the battle's)
        return not any(k in tags for k in PHYSICAL_KEYS) and tags.get('historic', 'battlefield') == 'battlefield'
    events = {q: s_ for q, s_ in list(best.items()) + list(beyond.items()) if is_event(q, s_['tags'])}
    for q in events:
        best.pop(q, None)
        beyond.pop(q, None)
    ev_facts = event_facts(sorted(events), a.cache)
    log(f'  events: {len(events)} items no sights but their towns\' ({len(ev_classes)} classes)')
    # (pictures and categories of the items cached before item_facts kept them)
    need = [q for q in set(best) | town_qs | street_qs | born_qs | set(beyond) | river_qs | route_qs if facts.get(q) and 'img' not in facts[q]]
    for q, v in extras(need, a.cache).items():
        if facts.get(q) is not None and v:
            facts[q] = {**facts[q], **v}
    cats = sorted({c for q in best if links[q] >= GALLERY_FAME and (c := (facts.get(q) or {}).get('cat'))} |
                  {c for q in beyond if blinks.get(q, 0) >= GALLERY_FAME and (c := (facts.get(q) or {}).get('cat'))})
    gal = galleries(cats, a.cache)
    old_cats = sorted({c for q in town_qs if ((facts.get(q) or {}).get('pop') or 0) >= OLD_POP and (c := (facts.get(q) or {}).get('cat'))})
    old = old_photos(old_cats, a.cache)
    # (a category with only subcategories, as the most famous' often are: the photos its German article uses)
    thin = {q for q in set(best) | set(beyond) if (links.get(q) or blinks.get(q, 0)) >= GALLERY_FAME
            and len(gal.get((facts.get(q) or {}).get('cat') or '') or []) < 2 and ((facts.get(q) or {}).get('w') or {}).get('de')}
    photos = article_photos(sorted({facts[q]['w']['de'] for q in thin}), 'de', a.cache)
    for q in thin:
        it = facts[q]
        key = f"article:{it['w']['de']}"
        gal[key] = photos.get(it['w']['de']) or []
        facts[q] = {**it, 'cat': key}
    refs_q = set()
    for q in set(best) | set(beyond) | river_qs | state_qs:
        it = facts.get(q) or {}
        for k in ('arch', 'style', 'mouth', 'capital'):
            refs_q.update(it.get(k, []))
    refs = labels(refs_q, a.cache)
    texts = {lang: articles({w for q in set(best) | set(beyond) | route_qs if (w := (both((facts.get(q) or {}).get('w')) or {}).get(lang))}, lang, a.cache) for lang in WIKI_LANGS}
    files = {v['img'] for lang in WIKI_LANGS for v in texts[lang].values() if v and v.get('img')}
    files |= {f for q in set(best) | set(beyond) | town_qs | street_qs | born_qs | river_qs | route_qs if (f := (facts.get(q) or {}).get('img'))}
    files |= {f for v in gal.values() for f in (v or [])}
    files |= {f for v in old.values() for f in (v or [])}
    files |= {t['img'] for t in tip_list if t.get('img')}
    files |= {f for q in events if (f := (facts.get(q) or {}).get('img'))}
    creds = credits(files, a.cache)

    cells: dict[str, dict] = collections.defaultdict(lambda: {'sights': [], 'streets': {}, 'people': {}, 'rivers': [], 'waters': {}, 'towns': [],
                                                              'roads': [], 'routes': {}, 'census': []})
    counts = collections.Counter()
    rows = []
    for q, s in best.items():
        r = sight_record(s, links[q], facts.get(q), refs, texts, creds, gal)
        counts['gallery'] += 'g' in r
        cells[cells_of(s['lon'], s['lat'])]['sights'].append(r)
        counts[r['k']] += 1
        counts['text'] += 'x' in r
        counts['image'] += 'img' in r
        rows.append(r)
    for q, s in beyond.items():
        it = facts[q]
        r = sight_record(s, blinks[q], it, refs, texts, creds, gal)
        r['k'] = 'gone' if it.get('gone') else CLASS_KIND.get((it.get('p31') or [None])[0], 'sight')
        r['beyond'] = 1
        cells[cells_of(s['lon'], s['lat'])]['sights'].append(r)
        counts['beyond OSM'] += 1
        counts['gone'] += r['k'] == 'gone'
        rows.append(r)
    for s in kept_plain:
        r = sight_record(s, 0, None, refs, texts, creds)
        cells[cells_of(s['lon'], s['lat'])]['sights'].append(r)
        counts['osm-only'] += 1
        rows.append(r)
    # a tip that is a sight already (its item, or its name within 150 m) goes on the sight's card
    by_q = {r['q']: r for r in rows if r.get('q')}

    def work_list(q: str, prop: str, n: int) -> list[dict] | None:
        out = []
        for p_, w, _, y in works.get(q) or []:
            it = facts.get(w)
            if p_ != prop or not it or not it.get('l'):
                continue
            kind = next((WORK_KINDS[c] for c in it.get('p31') or [] if c in WORK_KINDS), None)
            out.append({k: v for k, v in (('l', both(it['l'])), ('y', y), ('k', kind), ('w', both(it.get('w')))) if v})
        return out[:n] or None
    for q, r in by_q.items():
        for prop, key in WORK_PROPS.items():
            if (ws := work_list(q, prop, 4)):
                r[key] = ws
                counts[f'sights with works {key}'] += 1
    norm = lambda n: re.sub(r'\W+', '', (n or '').lower())
    near_name: dict[tuple, list[dict]] = collections.defaultdict(list)
    for r in rows:
        if r.get('n'):
            near_name[(round(r['lat'] * 100), round(r['lon'] * 100))].append(r)
    for t in tip_list:
        r = by_q.get(t.get('q') or '')
        if not r:
            key, n = (round(t['lat'] * 100), round(t['lon'] * 100)), norm(t['n'])
            r = next((s for dla in (-1, 0, 1) for dlo in (-1, 0, 1) for s in near_name[(key[0] + dla, key[1] + dlo)]
                      if norm(s['n']) == n and dist_m(t['lon'], t['lat'], s['lon'], s['lat']) < 150), None)
        if t.get('img'):
            t['img'] = pic(t['img'], creds)
            if not t['img']:
                del t['img']
        rec = {k: v for k, v in t.items() if k not in ('lat', 'lon', 'q', 'id') or not r}
        if r:
            r['v'] = {k: v for k, v in rec.items() if k not in ('k', 'n')}
            counts['tips on a sight'] += 1
        elif cells_of(t['lon'], t['lat']) in ours:
            cells[cells_of(t['lon'], t['lat'])].setdefault('tips', []).append(rec)
            counts['tips ' + t['k']] += 1
    # on this day: the sights' dates to the day, in the sight's cell
    born_all = {p for v in born.values() for p, _ in (v or [])[:6]}
    dated = days(sorted(born_all | set(by_q) | set(events)), a.cache)
    for q, r in by_q.items():
        for k, y, mo, d in dated.get(q) or []:
            if k != 'born':
                cells[cells_of(r['lon'], r['lat'])].setdefault('days', []).append({'k': k, 'md': mo * 100 + d, 'y': y, 's': r['id']})
                counts['days of sights'] += 1
    for c in cells.values():
        c['sights'].sort(key=lambda r: -r['f'])

    def person(q):
        it = facts.get(q)
        # (a street named after a town says nothing new: Berliner Straße; nor after a plant or animal:
        # Rosenstieg, Mehlbeerenweg, every estate's)
        if not it or it.get('pop') or TAXON in it.get('p31', []) or not (it.get('l') or it.get('d')):
            return None
        return {k: v for k, v in (('l', both(it['l'])), ('d', both(it['d'])), ('born', it.get('born')), ('died', it.get('died')),
                                  ('w', both(it.get('w'))), ('img', pic(it.get('img'), creds))) if v}
    for name, q, lon, lat in osm['streets']:
        p = person(q)
        if not p:
            continue
        c = cells[cells_of(lon, lat)]
        if q not in c['streets'].setdefault(name, []):
            c['streets'][name].append(q)
            c['people'][q] = p
            counts['streets'] += 1
        # (where it is: its ways' middles, 100 m apart at least, up to STREET_AT a tile: its name shows there)
        at = c.setdefault('streetAt', {}).setdefault(name, [])
        if len(at) < STREET_AT and all(dist_m(lon, lat, lo, la) > 100 for la, lo in at):
            at.append([round(lat, 5), round(lon, 5)])

    label = lambda q: both((refs.get(q) or {}).get('l'))

    def flows(q: str) -> list:
        # (the mouths one after the other, as long as each has one and none comes twice)
        out, seen = [], {q}
        m = ((facts.get(q) or {}).get('mouth') or [None])[0]
        while m and m not in seen and len(out) < 5:
            seen.add(m)
            if (lb := both((facts.get(m) or {}).get('l')) or label(m)):
                out.append(lb)
            m = ((facts.get(m) or {}).get('mouth') or [None])[0]
        return out

    def water(q):
        it = facts.get(q) or {}
        to = flows(q)
        return {k: v for k, v in (('l', both(it.get('l'))), ('d', both(it.get('d'))), ('len', it.get('len')), ('mouth', to[0] if to else None),
                                  ('to', to[1:] or None), ('w', both(it.get('w'))), ('img', pic(it.get('img'), creds))) if v}
    names = osm['riverNames']
    for r in osm['rivers']:
        pts = np.array(r['pts'])
        if len(pts) < 2:
            continue
        line = simplify(pts, 20)
        name = r['name'] or names.get(r['q'] or '', '')
        if not name:
            continue
        x, y = tile_xy(line[:, 0], line[:, 1], CELL_ZOOM)
        for key in {f'{int(i)}-{int(j)}' for i, j in zip(x, y)}:
            c = cells[key]
            c['rivers'].append({k: v for k, v in (('n', name), ('q', r['q']), ('kind', r['kind'] if r['kind'] != 'river' else None),
                                                   ('line', encode(line))) if v})
            if r['q'] and r['q'] not in c['waters'] and (w := water(r['q'])):
                c['waters'][r['q']] = w
        counts['river ways'] += 1
    # E3.5: the roads' and railways' lines (to know which one is driven along or crossed) and their facts
    routes = {r['q']: r for r in osm.get('routes', [])}
    for rw in osm.get('routeWays', []):
        r = routes.get(rw['q'])
        if not r or len(rw['pts']) < 2:
            continue
        line = simplify(np.array(rw['pts']), 30)
        x, y = tile_xy(line[:, 0], line[:, 1], CELL_ZOOM)
        for key in {f'{int(i)}-{int(j)}' for i, j in zip(x, y)}:
            c = cells[key]
            c['roads'].append({'q': r['q'], 'line': encode(line)})
            if r['q'] not in c['routes']:
                it = facts.get(r['q']) or {}
                text = {lang: tidy(v['x']) for lang, tt in (both(it.get('w')) or {}).items() if (v := texts[lang].get(tt)) and v.get('x')}
                c['routes'][r['q']] = {k: v for k, v in (('kind', r['kind']), ('ref', r['ref']), ('n', pick(it.get('l'), 'de') or pick(it.get('l'), 'fr') or pick(it.get('l'), 'it') or r['name']), ('d', both(it.get('d'))),
                                                         ('len', it.get('len')), ('b', it.get('built')), ('x', text or None),
                                                         ('w', both(it.get('w'))), ('img', pic(it.get('img'), creds))) if v}
        counts['route ways'] += 1
    # the GÜK250: each cell's grid of units, and the glaciations' limits
    geo = geology(a.geology, a.cache)
    if geo:
        for key in list(cells):
            if (g := geology_cell(geo, key)):
                cells[key]['geology'] = g
                counts['geology cells'] += 1
        for line in geo['ice']:
            x, y = tile_xy(line['pts'][:, 0], line['pts'][:, 1], CELL_ZOOM)
            for key in {f'{int(i)}-{int(j)}' for i, j in zip(x, y)}:
                if key in cells:
                    cells[key].setdefault('ice', []).append({'kind': line['kind'], 'line': encode(line['pts'])})
    # the orchards and vineyards, each in the cells its outline touches; a vineyard with its wine region (its nearest town's, E5.4)
    vine_grid: dict[tuple, list[dict]] = collections.defaultdict(list)
    for t in osm['towns']:
        vine_grid[(round(t['lat'] * 10), round(t['lon'] * 10))].append(t)
    for ar in plants(a.pbf, a.cache):
        pts = np.array(ar['pts'])
        if ar.get('kind') == 'vineyard':
            lo, la = float(pts[:, 0].mean()), float(pts[:, 1].mean())
            key = (round(la * 10), round(lo * 10))
            near = [(dist_m(lo, la, t['lon'], t['lat']), t['q']) for dla in (-1, 0, 1) for dlo in (-1, 0, 1) for t in vine_grid[(key[0] + dla, key[1] + dlo)]]
            region = specs.get('wine:' + min(near)[1]) if near else None
            if region:
                ar = {**ar, 'wine': region[0]}
                counts['vineyards in a wine region'] += 1
        x, y = tile_xy(pts[:, 0], pts[:, 1], CELL_ZOOM)
        for key in {f'{int(i)}-{int(j)}' for i, j in zip(x, y)}:
            if key in cells:
                cells[key].setdefault('plants', []).append({**{k: v for k, v in ar.items() if k != 'pts'}, 'line': encode(pts)})
        counts['orchards and vineyards'] += 1
    # Zensus 2022's square kilometres, each in its cell
    for row in census(a.census).values():
        cells[cells_of(row[1], row[0])]['census'].append(row)
        counts['census km²'] += 1
    # the events on their towns' cards, their days at the town
    town_by_q = {t['q']: t for t in osm['towns']}
    town_grid: dict[tuple, list[dict]] = collections.defaultdict(list)
    for t in osm['towns']:
        if t['place'] in ('city', 'town', 'village'):
            town_grid[(round(t['lat'] * 10), round(t['lon'] * 10))].append(t)
    town_events: dict[str, list[dict]] = collections.defaultdict(list)
    for q, ev in events.items():
        it, ef = facts.get(q) or {}, ev_facts.get(q) or {}
        town = next((town_by_q[a] for a in ef.get('in') or [] if a in town_by_q), None)
        if not town:
            key = (round(ev['lat'] * 10), round(ev['lon'] * 10))
            near = [(dist_m(ev['lon'], ev['lat'], t['lon'], t['lat']), i, t) for i, t in enumerate(
                t for dla in (-1, 0, 1) for dlo in (-1, 0, 1) for t in town_grid[(key[0] + dla, key[1] + dlo)])]
            near = [n for n in near if n[0] < 15000]
            town = min(near)[2] if near else None
        if not town or not (it.get('l') or it.get('w')):
            continue
        rec = {k: v for k, v in (('l', both(it.get('l'))), ('d', both(it.get('d'))), ('y', ef.get('y') or (it.get('built') or {}).get('y')),
                                 ('w', both(it.get('w'))), ('img', pic(it.get('img'), creds)), ('f', links.get(q) or blinks.get(q, 0))) if v}
        town_events[town['q']].append(rec)
        counts['events on a town'] += 1
        for k, y, mo, d in dated.get(q) or []:
            if k in ('event', 'built'):
                cells[cells_of(town['lon'], town['lat'])].setdefault('days', []).append({'k': 'event', 'md': mo * 100 + d, 'y': y, 't': town['q'], 'f': rec['f'], 'e': rec})
                counts['days of events'] += 1
                break
    for t in osm['towns']:
        it = facts.get(t['q'])
        if not it:
            continue
        natives = [p for p in (person(q) for q, _ in (born.get(t['q']) or [])) if p][:6] or None
        # (lived and died here: not one born here, nor one twice)
        seen_p = {q for q, _ in (born.get(t['q']) or [])}
        people_of = {}
        for prop, key in LIVED_PROPS.items():
            ps = []
            for p_, pq, _ in lived.get(t['q']) or []:
                if p_ == prop and pq not in seen_p and (pp := person(pq)):
                    seen_p.add(pq)
                    ps.append(pp)
            people_of[key] = ps[:4] or None
            counts[f'towns with people {key}'] += bool(ps)
        town_works = {key: work_list(t['q'], prop, 4) for prop, key in WORK_PROPS.items()}
        counts['towns with works'] += any(town_works.values())
        sp = [x for x in specs.get(t['q'], [])][:6] or None
        counts['towns with specialities'] += bool(sp)
        # (dated 1970 or later: a modern photo in a history category, or a reprint's upload date)
        olds = [p for p in (pic(f, creds) for f in (old.get(it.get('cat') or '') or []) if not NOT_OLD.search(f.replace('_', ' '))) if p and p.get('y', 0) < 1970] or None
        # (their birthdays: on this day)
        for pq, links_n in (born.get(t['q']) or [])[:6]:
            p = person(pq)
            for k, y, mo, d in (dated.get(pq) or []) if p else []:
                if k == 'born':
                    cells[cells_of(t['lon'], t['lat'])].setdefault('days', []).append({'k': 'born', 'md': mo * 100 + d, 'y': y, 't': t['q'], 'f': links_n, 'p': p})
                    counts['birthdays'] += 1
        rec = {k: v for k, v in (('n', t['name']), ('q', t['q']), ('place', t['place']), ('lat', round(t['lat'], 5)), ('lon', round(t['lon'], 5)),
                                 ('pop', it.get('pop')), ('first', it.get('first') or it.get('built')), ('d', both(it.get('d'))),
                                 ('img', pic(it.get('img'), creds)), ('born', natives),
                                 ('old', olds), ('ev', sorted(town_events.get(t['q'], []), key=lambda e: -e.get('f', 0))[:EVENTS_MAX] or None),
                                 ('films', town_works['films']), ('set', town_works['set']), ('lived', people_of['lived']), ('died', people_of['died']),
                                 ('sp', sp)) if v}
        cells[cells_of(t['lon'], t['lat'])]['towns'].append(rec)
        counts['towns'] += 1

    # the report
    rows.sort(key=lambda r: -r['f'])
    with open(os.path.join(a.report, 'sights.tsv'), 'w', encoding='utf-8') as fh:
        fh.write('id\tq\tkind\tfame\tlat\tlon\tname\tdescription\tbuilt\ttext\timage\n')
        for r in rows:
            fh.write('\t'.join(str(v) for v in (r['id'], r.get('q', ''), r['k'], r['f'], r['lat'], r['lon'], r.get('n', ''),
                                                 pick(r.get('d'), 'de') or pick(r.get('d'), 'en') or '', json.dumps(r.get('b', '')),
                                                 'x' in r, 'img' in r)) + '\n')
    sizes = {k: len(gzip.compress(json.dumps(c, ensure_ascii=False, separators=(',', ':')).encode(), 6)) for k, c in cells.items()}
    big = sorted(sizes.items(), key=lambda kv: -kv[1])[:8]
    lines = [f'extract {osm["extractDate"]}', f'cells {len(cells)}, {sum(sizes.values()) / 1e6:.1f} MB gzipped, largest ' +
             ', '.join(f'{k} {v / 1e3:.0f} KB' for k, v in big)] + [f'{k}: {v}' for k, v in sorted(counts.items())]
    lines.append(f'run {time.time() - t0:.0f} s, {rss_mb():.0f} MB')
    with open(os.path.join(a.report, 'report.txt'), 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(lines) + '\n')
    for l in lines:
        log(l)

    if a.out:
        build = time.strftime('%Y%m%d%H%M')
        root = os.path.join(a.out, 'explore')
        old_index = None
        if merge:
            # (the published build's cells and index, merged: its folder kept, removed once the new one is uploaded)
            old_index = json.load(open(os.path.join(os.path.dirname(os.path.abspath(a.merge)), 'index.json'), encoding='utf-8'))
            if old_index['build'] != os.path.basename(os.path.abspath(a.merge)):
                raise SystemExit(f'--merge {a.merge}: the index names build {old_index["build"]}')
            cells = merged_cells(a.merge, cells, merge, counts)
        elif os.path.isdir(root):
            shutil.rmtree(root)
        os.makedirs(os.path.join(root, build, 'cell'))
        for k, c in cells.items():
            c = {kk: v for kk, v in c.items() if v}
            with open(os.path.join(root, build, 'cell', f'{k}.json.gz'), 'wb') as fh:
                fh.write(gzip.compress(json.dumps(c, ensure_ascii=False, separators=(',', ':')).encode(), 9))
        states = {t['name']: {k: v for k, v in (('q', t['q']), ('pop', (facts.get(t['q']) or {}).get('pop')), ('d', both((facts.get(t['q']) or {}).get('d'))),
                                                ('capital', label(((facts.get(t['q']) or {}).get('capital') or [None])[0])), ('sp', specs.get(t['q']) or None)) if v}
                  for t in osm['states'] if t['name'] and (not merge or t.get('iso', '').split('-')[0] in mine)}
        # the big cities, for the distances (E3.4)
        cities = sorted(([t['name'], round(t['lat'], 4), round(t['lon'], 4), (facts.get(t['q']) or {}).get('pop')] for t in osm['towns']
                         if t['place'] == 'city' and ((facts.get(t['q']) or {}).get('pop') or 0) >= 100000), key=lambda c: -c[3])
        # Wikivoyage's types and subtypes used: [German, English] (the English from their items' labels)
        used_ty = {t.get('ty') for t in tip_list} | {(r.get('v') or {}).get('ty') for r in rows}
        used_sub = {k for t in tip_list for k in t.get('sub') or []} | {k for r in rows for k in (r.get('v') or {}).get('sub') or []}
        rows_ty, rows_sub = wv_tab['types']['rows'], wv_tab['subtypes']['rows']
        wd_l = labels({r['wd'] for k in used_ty if k for r in [rows_ty[k]] if r['wd']} | {r['wd'] for k in used_sub for r in [rows_sub[k]] if r['wd']}, a.cache)
        en_of = lambda r, k: ((wd_l.get(r['wd']) or {}).get('l') or {}).get('en') if r['wd'] else None
        wv_types = {k: [rows_ty[k]['label'], en_of(rows_ty[k], k) or k.replace('_', ' ')] for k in used_ty if k}
        wv_subs = {k: [rows_sub[k]['label'], en_of(rows_sub[k], k) or k.replace('_', ' '), rows_sub[k]['g']] for k in used_sub}
        index = {'format': FORMAT, 'build': build, 'states': states, 'wvTypes': wv_types, 'wvSub': wv_subs, 'cities': cities, 'extract': os.path.basename(a.pbf), 'extractDate': osm['extractDate'],
                 'cellZoom': CELL_ZOOM, 'cells': sorted(cells), 'counts': dict(counts),
                 'attribution': '© OpenStreetMap contributors (ODbL); Wikidata (CC0); Wikipedia (CC BY-SA 4.0); Wikivoyage (CC BY-SA); Wikimedia Commons; © Statistisches Bundesamt (Destatis), Zensus 2022 (dl-de/by-2-0); GÜK250 © BGR, Hannover (GeoNutzV), verändert; eAmbrosia © European Union (Commission reuse notice)'}
        if old_index:
            index = merged_index(old_index, index, cells)
        with open(os.path.join(root, 'index.json'), 'w', encoding='utf-8') as fh:
            json.dump(index, fh, ensure_ascii=False, separators=(',', ':'))
        log(f'wrote {root}/{build}: {len(cells)} cells, {len(index["states"])} states')
    log(f'done in {time.time() - t0:.0f} s')


if __name__ == '__main__':
    main()
