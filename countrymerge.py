"""
One country group's build merged into a layer built before (SWITZERLAND.md 5): the jobs whose files hold every
country at once (pois.py, explore.py, discover.py) read the published build back, leave out what lies inside the
new countries' outlines (the new extract has it, re-built or removed), and add the new extract's items but those
the published build already covers (an extract reaches a few km into its neighbours: Germany's strip in the Swiss
one is Germany's build's).

  outlines   the new countries' own outlines: the level-2 rows (with their ISO code) of the raw search rows
             tiles/GotaProfile.java wrote for the new extract (.cache/countries/<cc>/search/regions.jsonl)
  covered    the published build's states (search/regions.json before the merge: .cache/published-search/regions.json)

Both as a raster of RES degrees (~1 km): near a border both extracts have the items, so a cell's centre decides.
"""
import json
import math

import numpy as np

RES = 0.01


class Mask:
    """the cells of RES° whose centre lies in one of the polygons ([[lon, lat, lon, lat…] per ring] per polygon)"""

    def __init__(self, polygons):
        self.cells = set()
        edges = []
        for rings in polygons:
            for r in rings:
                a = np.asarray(r, dtype=np.float64).reshape(-1, 2)
                if len(a) < 3:
                    continue
                b = np.roll(a, -1, axis=0)
                edges.append(np.hstack([a, b]))
        if not edges:
            return
        e = np.vstack(edges)
        x0, y0, x1, y1 = e[:, 0], e[:, 1], e[:, 2], e[:, 3]
        lo, hi = math.floor(min(y0.min(), y1.min()) / RES), math.ceil(max(y0.max(), y1.max()) / RES)
        for row in range(lo, hi + 1):
            y = (row + 0.5) * RES
            hit = (y0 > y) != (y1 > y)
            if not hit.any():
                continue
            xs = np.sort(x0[hit] + (y - y0[hit]) * (x1[hit] - x0[hit]) / (y1[hit] - y0[hit]))
            # even-odd: between the 1st and 2nd crossing, the 3rd and 4th, …
            for a, b in zip(xs[0::2], xs[1::2]):
                for col in range(math.ceil(a / RES - 0.5), math.floor(b / RES - 0.5) + 1):
                    self.cells.add((row, col))

    def __contains__(self, latlon):
        lat, lon = latlon
        return (math.floor(lat / RES), math.floor(lon / RES)) in self.cells


def outlines(regions_jsonl, countries):
    """the countries' outlines (level 2 rows) of the new extract's raw rows; an error where one is missing"""
    polys, found = [], set()
    for line in open(regions_jsonl, encoding='utf-8'):
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get('level') == 2 and r.get('iso') in countries:
            polys += r['polygons']
            found.add(r['iso'])
    missing = set(countries) - found
    if missing:
        raise SystemExit(f'no outline for {", ".join(sorted(missing))} in {regions_jsonl}')
    return Mask(polys)


def covered(regions_json):
    """the states of the published build (search/regions.json: [[name, box, polygons, iso?]])"""
    return Mask([p for r in json.load(open(regions_json, encoding='utf-8')) for p in r[2]])


class Merge:
    """keep_old(lat, lon): a published item stays; keep_new(lat, lon): a new extract's item goes in"""

    def __init__(self, regions_jsonl, countries, regions_json):
        self.mine = outlines(regions_jsonl, countries)
        self.old = covered(regions_json)

    def keep_old(self, lat, lon):
        return (lat, lon) not in self.mine

    def keep_new(self, lat, lon):
        return (lat, lon) in self.mine or (lat, lon) not in self.old


def add_args(ap):
    """--merge <published build dir> --countries CH,LI --outlines … --covered …"""
    ap.add_argument('--merge', help='the published build\'s folder: merged with this extract\'s items (one country group\'s build)')
    ap.add_argument('--countries', help='CH,LI: the countries this extract is the build of (with --merge)')
    ap.add_argument('--outlines', help='their raw search rows\' regions.jsonl (.cache/countries/<cc>/search/regions.jsonl)')
    ap.add_argument('--covered', help='the published build\'s states: search/regions.json before the merge (.cache/published-search/regions.json)')


def from_args(args):
    if not args.merge:
        return None
    if not (args.countries and args.outlines and args.covered):
        raise SystemExit('--merge needs --countries, --outlines and --covered')
    return Merge(args.outlines, [c.strip().upper() for c in args.countries.split(',') if c.strip()], args.covered)
