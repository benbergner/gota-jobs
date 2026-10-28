#!/usr/bin/env python3
"""
Signed routes from OpenStreetMap (ROUTES.md): the waymarked hiking, cycling, MTB, running, riding and
skating routes mappers have recorded as route relations. For now the spike (milestone 1): it reads an
extract, builds each route from its member ways and writes what was found, to check the plan's
estimates before the files for R2 are designed. Writes, under routes-spike/:

  report.json     counts per activity, network and role, lengths, parts and gaps, sizes, run time
  routes.jsonl    one line per route: its tags, length, parts, largest gap, loop, bbox, surfaces
  places.txt      the routes near a few test places, per activity

  python routes.py --pbf ../.cache/tiles/europe_germany.osm.pbf --out out
"""
import argparse
import array
import collections
import json
import math
import os
import resource
import sys
import time

import numpy as np
import osmium

# route=* of the relations taken, and the panel's activity each belongs to
ACTIVITY = {
    'hiking': 'hiking', 'foot': 'hiking', 'walking': 'hiking', 'nordic_walking': 'hiking',
    'running': 'running', 'fitness_trail': 'running',
    'bicycle': 'cycling', 'mtb': 'mtb', 'horse': 'horse', 'inline_skates': 'skating',
    'ski': 'winter', 'piste': 'winter',
}
# the relation's tags kept
KEEP = ['type', 'route', 'route_master', 'name', 'name:de', 'name:en', 'ref', 'from', 'to', 'network', 'operator',
        'osmc:symbol', 'colour', 'symbol', 'network:type', 'roundtrip', 'distance', 'state', 'wikidata', 'wikipedia', 'website',
        'description']
# the member ways' tags kept (surface mix, difficulty)
WAY_KEEP = ['highway', 'surface', 'tracktype', 'smoothness', 'sac_scale', 'mtb:scale']
# roles of a route's main line; the others (alternative, excursion, approach, connection, ...) are side lines
MAIN_ROLES = {'', 'main', 'route', 'forward', 'backward'}
PAVED = {'asphalt', 'paved', 'concrete', 'concrete:plates', 'concrete:lanes', 'paving_stones', 'sett', 'cobblestone',
         'unhewn_cobblestone', 'chipseal', 'metal', 'wood'}
UNPAVED = {'unpaved', 'compacted', 'fine_gravel', 'gravel', 'pebblestone', 'ground', 'dirt', 'earth', 'grass', 'mud',
           'sand', 'rock', 'woodchips', 'grass_paver', 'gravel;ground', 'stone'}
SAC = ['hiking', 'mountain_hiking', 'demanding_mountain_hiking', 'alpine_hiking', 'demanding_alpine_hiking',
       'difficult_alpine_hiking']
SIMPLIFY_M = 5
# the places whose routes are listed (name, lat, lon), and how far around them
TEST_PLACES = [('Werder (Havel)', 52.3786, 12.9356), ('Potsdam', 52.3989, 13.0657), ('Berlin-Mitte', 52.5200, 13.4050),
               ('Leipzig', 51.3397, 12.3731), ('Garmisch-Partenkirchen', 47.4917, 11.0955), ('Grömitz', 54.1488, 10.9578)]
NEAR_M = 3000
R = 6371008.8


def log(*a):
    print(f'[{time.strftime("%H:%M:%S")}]', *a, flush=True)


def rss_mb() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 1e6 if sys.platform == 'darwin' else r / 1e3


def lengths(xy: np.ndarray) -> np.ndarray:
    """The segments' lengths in metres of a line of (lon, lat) in degrees."""
    lat = np.radians(xy[:, 1])
    dx = np.radians(np.diff(xy[:, 0])) * np.cos((lat[1:] + lat[:-1]) / 2)
    dy = np.diff(lat)
    return np.hypot(dx, dy) * R


def simplified(xy: np.ndarray, tol: float) -> int:
    """How many points Douglas-Peucker keeps of a line at tol metres."""
    n = len(xy)
    if n <= 2:
        return n
    k = math.cos(math.radians(float(xy[:, 1].mean())))
    p = np.column_stack(((xy[:, 0] - xy[0, 0]) * k, xy[:, 1] - xy[0, 1])) * (math.pi / 180 * R)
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
    return int(keep.sum())


def dist_m(lon1, lat1, lon2, lat2) -> float:
    k = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lon2 - lon1) * k, lat2 - lat1) * math.pi / 180 * R


def read_relations(pbf: str):
    """The route relations of the activities, and superroutes and route masters over them."""
    routes, parents = {}, {}
    lifecycle = collections.Counter()
    values = collections.Counter()
    for r in osmium.FileProcessor(pbf, osmium.osm.RELATION):
        t = r.tags
        kind = t.get('type')
        for k in ('disused:route', 'abandoned:route', 'was:route', 'proposed:route'):
            if k in t:
                lifecycle[k] += 1
        if kind == 'route':
            values[t.get('route', '')] += 1
        route = t.get('route') or t.get('route_master')
        if route not in ACTIVITY or kind not in ('route', 'superroute', 'route_master'):
            continue
        rec = {'id': r.id, 'tags': {k: t[k] for k in KEEP if k in t},
               'members': [(m.type, m.ref, m.role) for m in r.members]}
        (routes if kind == 'route' else parents)[r.id] = rec
    return routes, parents, lifecycle, values


class Ways:
    """The member ways read: their points (lon, lat in 1e-7 degrees), end nodes, tags, length, simplified size."""

    def __init__(self):
        self.pts: dict[int, array.array] = {}
        self.ends: dict[int, tuple[int, int]] = {}
        self.tags: dict[int, dict] = {}
        self.length: dict[int, float] = {}
        self.simple: dict[int, int] = {}
        self.broken = 0

    def read(self, pbf: str, ids: set[int]):
        # the ways alone first, then only their nodes: a location index of every node in the extract,
        # filled and looked up for every way before the filter drops it, takes hours for Germany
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
            ok = found[s]
            xy_i = nxy_a[pos[s][ok]]
            if not ok.all():
                self.broken += 1
            if len(xy_i) < 2:
                del self.ends[wid], self.tags[wid]
                continue
            self.pts[wid] = array.array('i', xy_i.ravel().tobytes())
            xy = xy_i / 1e7
            self.length[wid] = float(lengths(xy).sum())
            self.simple[wid] = simplified(xy, SIMPLIFY_M)

    def end_xy(self, wid: int, which: int) -> tuple[float, float]:
        a = self.pts[wid]
        i = 0 if which == 0 else len(a) - 2
        return a[i] / 1e7, a[i + 1] / 1e7


def build(rec: dict, ways: Ways) -> dict:
    """A route from its relation: length of the main line, its parts and largest gap, loop, bbox, mix."""
    t = rec['tags']
    main, side, missing = [], [], 0
    roles = collections.Counter()
    for typ, ref, role in rec['members']:
        if typ != 'w':
            continue
        roles[role or '(none)'] += 1
        if ref not in ways.pts:
            missing += 1
            continue
        (main if role in MAIN_ROLES else side).append((ref, role))
    n_ways = sum(roles.values())
    out = {'id': rec['id'], 'activity': ACTIVITY[t['route']], **t, 'ways': n_ways, 'missing': missing,
           'roles': dict(roles)}
    if not main:
        out['empty'] = True
        return out
    # length: ways without a direction once, forward and backward ones as two branches of one line
    both = sum(ways.length[w] for w, r in main if r not in ('forward', 'backward'))
    directed = sum(ways.length[w] for w, r in main if r in ('forward', 'backward'))
    out['length_m'] = round(both + directed / 2)
    out['side_m'] = round(sum(ways.length[w] for w, _ in side))
    out['directed_share'] = round(directed / (both + directed), 3) if both + directed else 0
    # parts: the main ways joined where they share an end node, whatever their order in the relation
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    degree = collections.Counter()
    for w, _ in main:
        a, b = ways.ends[w]
        parent[find(a)] = find(b)
        degree[a] += 1
        degree[b] += 1
    comps = collections.defaultdict(list)
    for w, _ in main:
        comps[find(ways.ends[w][0])].append(w)
    out['parts'] = len(comps)
    # the largest gap: for each part, how far its loose ends are from the nearest other part's
    if len(comps) > 1:
        loose = {}
        for c, ws in comps.items():
            pts = []
            for w in ws:
                for i, node in enumerate(ways.ends[w]):
                    if degree[node] == 1:
                        pts.append(ways.end_xy(w, i))
            loose[c] = pts or [ways.end_xy(ws[0], 0)]
        cs = list(loose)
        if len(cs) <= 200:
            gaps = []
            for c in cs:
                best = min((dist_m(*p, *q) for d in cs if d != c for q in loose[d] for p in loose[c]), default=0)
                gaps.append(best)
            out['max_gap_m'] = round(max(gaps))
        else:
            out['max_gap_m'] = None
    odd = sum(1 for d in degree.values() if d % 2)
    out['closed'] = out['parts'] == 1 and odd == 0
    # bbox and the simplified size
    xs, ys = [], []
    points = 0
    for w, _ in main + side:
        a = ways.pts[w]
        xs += a[0::2]
        ys += a[1::2]
        points += ways.simple[w]
    out['bbox'] = [min(xs) / 1e7, min(ys) / 1e7, max(xs) / 1e7, max(ys) / 1e7]
    out['points'] = points
    # surface and difficulty, by length
    mix = collections.Counter()
    sac = -1
    mtb = -1
    for w, _ in main:
        wt = ways.tags[w]
        s = wt.get('surface')
        if s in PAVED or (not s and wt.get('tracktype') == 'grade1'):
            mix['paved'] += ways.length[w]
        elif s in UNPAVED or (not s and wt.get('tracktype')):
            mix['unpaved'] += ways.length[w]
        elif s:
            mix['other'] += ways.length[w]
        else:
            mix['unknown'] += ways.length[w]
        if wt.get('sac_scale') in SAC:
            sac = max(sac, SAC.index(wt['sac_scale']))
        try:
            mtb = max(mtb, int(wt.get('mtb:scale', '-1')[:1]))
        except ValueError:
            pass
    total = sum(mix.values()) or 1
    out['surface'] = {k: round(v / total, 3) for k, v in mix.items()}
    if sac >= 0:
        out['sac_max'] = SAC[sac]
    if mtb >= 0:
        out['mtb_max'] = mtb
    # simplified main-line points for the near-place check, not written
    out['_near'] = [(ways.pts[w][i] / 1e7, ways.pts[w][i + 1] / 1e7) for w, _ in main
                    for i in range(0, len(ways.pts[w]), max(2, len(ways.pts[w]) // 8 * 2))]
    return out


def bucket(x: float, edges: list[float]) -> str:
    for e in edges:
        if x < e:
            return f'<{e:g}'
    return f'>={edges[-1]:g}'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pbf', required=True)
    ap.add_argument('--out', default='out')
    args = ap.parse_args()
    out = os.path.join(args.out, 'routes-spike')
    os.makedirs(out, exist_ok=True)
    t0 = time.time()

    log('pass 1: relations')
    routes, parents, lifecycle, values = read_relations(args.pbf)
    t1 = time.time()
    ids = {ref for r in routes.values() for typ, ref, _ in r['members'] if typ == 'w'}
    log(f'{len(routes)} routes, {len(parents)} superroutes/route masters, {len(ids)} member ways, {t1 - t0:.0f} s')

    log('pass 2: member ways with their nodes')
    ways = Ways()
    ways.read(args.pbf, ids)
    t2 = time.time()
    log(f'{len(ways.pts)} ways read ({len(ids) - len(ways.pts)} not in the extract, {ways.broken} with nodes missing), '
        f'{t2 - t1:.0f} s, peak {rss_mb():.0f} MB')

    log('building routes')
    built = [build(r, ways) for r in routes.values()]
    t3 = time.time()

    # superroutes: which routes have a parent, and how deep the hierarchies go
    child_of = collections.defaultdict(list)
    for p in parents.values():
        for typ, ref, _ in p['members']:
            if typ == 'r':
                child_of[ref].append(p['id'])
    by_id = {b['id']: b for b in built}

    def depth(rid, seen=()):
        return 1 + max((depth(p, seen + (rid,)) for p in child_of.get(rid, []) if p not in seen), default=0)

    # report
    rep = {'pbf': os.path.basename(args.pbf), 'pbf_bytes': os.path.getsize(args.pbf),
           'seconds': {'relations': round(t1 - t0), 'ways_and_nodes': round(t2 - t1), 'build': round(t3 - t2)},
           'peak_rss_mb': round(rss_mb()), 'route_values': dict(values.most_common()), 'lifecycle': dict(lifecycle),
           'member_ways': len(ids), 'ways_read': len(ways.pts), 'ways_with_missing_nodes': ways.broken}
    act = {}
    for a in sorted(set(ACTIVITY.values())):
        rs = [b for b in built if b['activity'] == a]
        ok = [b for b in rs if not b.get('empty')]
        proposed = [b for b in rs if b.get('state') == 'proposed']
        km = sum(b['length_m'] for b in ok) / 1000
        act[a] = {
            'relations': len(rs), 'empty': len(rs) - len(ok), 'proposed': len(proposed),
            'main_km': round(km), 'side_km': round(sum(b['side_m'] for b in ok) / 1000),
            'named': sum(1 for b in ok if b.get('name')), 'ref_only': sum(1 for b in ok if b.get('ref') and not b.get('name')),
            'osmc_symbol': sum(1 for b in ok if b.get('osmc:symbol')), 'colour': sum(1 for b in ok if b.get('colour')),
            'description': sum(1 for b in ok if b.get('description')), 'wikidata': sum(1 for b in ok if b.get('wikidata')),
            'roundtrip_tag': collections.Counter(b.get('roundtrip', '-') for b in ok),
            'closed_geometry': sum(1 for b in ok if b['closed']),
            'network': collections.Counter(b.get('network', '-') for b in ok).most_common(12),
            'length_km': collections.Counter(bucket(b['length_m'] / 1000, [0.5, 2, 5, 10, 20, 50, 100, 300]) for b in ok),
            'parts': collections.Counter(bucket(b['parts'], [2, 3, 6, 21]) for b in ok),
            'gap_m': collections.Counter(bucket(b['max_gap_m'], [10, 50, 200, 1000, 5000]) for b in ok if b.get('max_gap_m') is not None),
            'with_missing_ways': sum(1 for b in ok if b['missing']),
            'with_directed_roles': sum(1 for b in ok if b['directed_share'] > 0),
            'with_side_roles': sum(1 for b in ok if b['side_m'] > 0),
            'in_superroute': sum(1 for b in ok if b['id'] in child_of),
            'sac_max': collections.Counter(b['sac_max'] for b in ok if b.get('sac_max')),
            'mtb_max': collections.Counter(b['mtb_max'] for b in ok if 'mtb_max' in b),
            'surface_known_share': round(sum((1 - b['surface'].get('unknown', 0)) * b['length_m'] for b in ok) / max(1, km * 1000), 3),
            'points_simplified': sum(b['points'] for b in ok),
        }
    rep['activities'] = act
    rep['roles'] = collections.Counter(r for b in built for r, n in b['roles'].items() for _ in range(n)).most_common(20)
    rep['parents'] = {'count': len(parents), 'by_type': collections.Counter(p['tags'].get('type') for p in parents.values()),
                      'routes_with_parent': sum(1 for b in built if b['id'] in child_of),
                      'max_depth': max((depth(b['id']) for b in built if b['id'] in child_of), default=0)}
    pts = sum(b.get('points', 0) for b in built)
    rep['size'] = {'points_simplified_5m': pts, 'geometry_mb_at_4b_per_point': round(pts * 4 / 1e6, 1),
                   'note': 'main and side lines; ways shared by several routes counted once per route'}
    with open(os.path.join(out, 'report.json'), 'w') as fh:
        json.dump(rep, fh, ensure_ascii=False, indent=1, default=dict)
    with open(os.path.join(out, 'routes.jsonl'), 'w') as fh:
        for b in built:
            fh.write(json.dumps({k: v for k, v in b.items() if k != '_near'}, ensure_ascii=False) + '\n')

    # the test places: the routes passing within NEAR_M, per activity, nearest first
    lines = []
    for name, lat, lon in TEST_PLACES:
        dlat = NEAR_M / R * 180 / math.pi
        dlon = dlat / math.cos(math.radians(lat))
        near = collections.defaultdict(list)
        for b in built:
            if b.get('empty') or b.get('state') == 'proposed':
                continue
            x0, y0, x1, y1 = b['bbox']
            if x1 < lon - dlon or x0 > lon + dlon or y1 < lat - dlat or y0 > lat + dlat:
                continue
            d = min(dist_m(lon, lat, x, y) for x, y in b['_near'])
            if d <= NEAR_M:
                near[b['activity']].append((d, b))
        lines.append(f'== {name}: ' + ', '.join(f'{a} {len(v)}' for a, v in sorted(near.items())))
        for a, v in sorted(near.items()):
            lines.append(f'  -- {a}')
            for d, b in sorted(v, key=lambda e: e[0]):
                label = b.get('name') or b.get('ref') or ' – '.join(filter(None, [b.get('from'), b.get('to')])) or f"r{b['id']}"
                lines.append(f"    {d / 1000:4.1f} km  {label[:60]:60}  {b['length_m'] / 1000:6.1f} km  "
                             f"{b.get('network', '-'):4} parts {b['parts']:<3} {'loop' if b['closed'] else '    '} "
                             f"{'super' if b['id'] in child_of else ''}")
    with open(os.path.join(out, 'places.txt'), 'w') as fh:
        fh.write('\n'.join(lines) + '\n')
    log(f'done in {time.time() - t0:.0f} s, peak {rss_mb():.0f} MB; {out}/')


if __name__ == '__main__':
    main()
