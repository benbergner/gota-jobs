#!/usr/bin/env python3
"""
The place index (PLACES.md): GeoNames' populated places, every one worldwide of 500 people or more and
all of them in FULL_COUNTRIES, each with a URL slug that is assigned once and then kept (slugs.tsv:
the previous build's, the new places get new ones). Writes a build of its own, places/<build>/ (FORMAT.md),
and places/index.json naming it (what meta.json had, and `build`): the build's files never change, so the
edge keeps them for good, the index a minute (a new build shows within it):

  slugs.tsv              geonameid and slug of every place ever given one
  by-slug/<abc>.json     the places by the first three letters of their slug, four or more where that
                         would be too many (meta.json lists those prefixes); the place pages look them up
  search/<abc>.json      names by their words' first three letters, most populous first (the place search)
  sitemap/<lang>-<n>.txt the pages to list in the sitemaps, by language, 10,000 a file
  regions/<slug>.json    the region pages' (SEO.md 4): states and districts of REGION_LEVELS, their
                         towns and districts; each place's record names its state's and district's slugs

  python places.py --out out                    # downloads GeoNames into cache/, keeps out/places/<build>/slugs.tsv
  python places.py --out out --slugs prev.tsv   # with the slugs of the build before
  python places.py --out out --upload           # ... and to world-public (R2_ACCOUNT_ID, R2_PUBLIC_ACCESS_KEY_ID, R2_PUBLIC_SECRET_ACCESS_KEY)
"""
import argparse
import collections
import concurrent.futures as cf
import hashlib
import io
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.request
import zipfile

GEONAMES = 'https://download.geonames.org/export/dump'
# every populated place here, villages and town districts too; elsewhere those of 500 people or more
FULL_COUNTRIES = ['DE', 'AT', 'CH', 'LI']
# the language of each full country's local names (the German pages show them)
LOCAL_LANG = {'DE': 'de', 'AT': 'de', 'CH': 'de', 'LI': 'de'}
# German-speaking regions elsewhere (GeoNames admin2): their villages keep their German names too
GERMAN_REGIONS = {'IT.17.BZ'}  # South Tyrol
# populated places, but not historical, abandoned, destroyed or religious ones
KINDS = {'PPL', 'PPLA', 'PPLA2', 'PPLA3', 'PPLA4', 'PPLA5', 'PPLC', 'PPLG', 'PPLL', 'PPLS', 'PPLF', 'PPLX'}
# the more important first where names are equal in population
RANK = {'PPLC': 0, 'PPLA': 1, 'PPLG': 1, 'PPLA2': 2, 'PPLA3': 3, 'PPLA4': 4, 'PPLA5': 5, 'PPL': 6, 'PPLS': 7, 'PPLL': 7, 'PPLF': 7, 'PPLX': 8}
# paths the site uses itself
RESERVED = {'api', 'data', 'assets', 'materials', 'sitemaps', 'weather', 'wetter', 'place', 'index', 'robots', 'favicon',
            'play', 'impressum', 'datenschutz', 'about', 'ueberblick', 'de', 'en', 'fr', 'it', 'icons', 'fonts', 'signs', 'models', 'basis', 'src'}
# Which pages search engines are asked to index (the record's `x`, the sitemaps): the German pages of
# every place in these countries, elsewhere (and the English pages) of towns of this many people.
# A new site gets few pages indexed; it should ask for those people search for first.
INDEX_DE_COUNTRIES = set(FULL_COUNTRIES)
INDEX_MIN_POP = 50000
# French and Italian (SWITZERLAND.md 10): the countries whose places speak them (as src/i18n.ts COUNTRY_LANG):
# their pages indexed in it and their names in it from GeoNames for every place, elsewhere for towns of
# INDEX_MIN_POP; in Switzerland by municipality (BFS' language areas: Genève, Sion, Lugano), Swiss places'
# French and Italian names for all of them (Ginevra, Bâle)
LANG_COUNTRIES = {'fr': {'FR', 'MC'}, 'it': {'IT', 'SM', 'VA'}}
COUNTRY_LANG = {'DE': 'de', 'AT': 'de', 'CH': 'de', 'LI': 'de', **{cc: l for l, ccs in LANG_COUNTRIES.items() for cc in ccs}}
# BFS' typology of the municipalities (opendata, "Quelle: BFS"): SPRGEB2020 the language area (1 German,
# 2 French, 3 Italian, 4 Romansh: German pages, the game has no Romansh); GeoNames' CH admin3 is the BFS number
BFS_LEVELS = 'https://www.agvchapp.bfs.admin.ch/api/communes/levels?date=01-01-2025'
BFS_LANG = {'2': 'fr', '3': 'it'}
SITEMAP_URLS = 10000
# The region pages (SEO.md 4): per country the GeoNames levels of its states and districts (Germany's
# Landkreise are ADM3, its ADM2 the Regierungsbezirke), the slugs' kind word for states.
# A country without states is its own (as in the game, SWITZERLAND.md 4a): Liechtenstein's GeoNames ADM1 are its
# municipalities, so its page is the country's (PCLI), no districts.
REGION_LEVELS = {'DE': ('ADM1', 'ADM3'), 'AT': ('ADM1', 'ADM2'), 'CH': ('ADM1', 'ADM2'), 'LI': ('PCLI',)}
STATE_WORD = {'DE': 'Bundesland', 'AT': 'Bundesland', 'CH': 'Kanton', 'LI': ''}
# a region whose biggest town has this share of its people is that town (a kreisfreie Stadt, Wien, Basel):
# no page of its own, its places link to the town
CITY_SHARE = 0.6
# Towns of this many people list their districts (SEO.md 8.1): the other places of their municipality, each with
# its town (`up`)
PARTS_MIN_POP = 50000
# towns a region page lists at most (most populous first)
REGION_TOWNS = {'state': 100, 'district': 300}
# places per by-slug shard at most (where a longer prefix can split it)
SHARD_MAX = 800


def log(*a):
    print(*a, flush=True)


def download(name: str, cache: str, url: str | None = None) -> bytes:
    """GeoNames' file `name` (or the file at `url`, kept as `name`), from the cache where it's there."""
    path = os.path.join(cache, name.replace('/', '_'))
    if not os.path.exists(path):
        log('downloading', name)
        part = path + '.part'
        if os.path.exists(part):
            os.remove(part)
        # the server resets long downloads now and then: carry on where it stopped
        for attempt in range(10):
            done = os.path.getsize(part) if os.path.exists(part) else 0
            req = urllib.request.Request(url or f'{GEONAMES}/{name}', headers={'User-Agent': 'gota-places-job', **({'Range': f'bytes={done}-'} if done else {})})
            try:
                with urllib.request.urlopen(req, timeout=300) as res, open(part, 'ab' if res.status == 206 else 'wb') as fh:
                    while chunk := res.read(1 << 20):
                        fh.write(chunk)
                break
            except (OSError, urllib.error.URLError) as e:
                if attempt == 9:
                    raise
                log('download stopped, resuming:', e)
                time.sleep(5 * (attempt + 1))
        os.replace(path + '.part', path)
    with open(path, 'rb') as fh:
        return fh.read()


def zipped_lines(path: str, member: str):
    """A large zipped file's rows, read as a stream."""
    with zipfile.ZipFile(path) as z, z.open(member) as fh:
        for line in io.TextIOWrapper(fh, encoding='utf-8'):
            if line and not line.startswith('#'):
                yield line.rstrip('\n').split('\t')


def best_names(rows, lang: str, ids: set[str] | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """From alternate-name rows: per GeoNames id the best name in `lang` (preferred, not a short name,
    short) and the shortest (for regions: "Bayern", not "Freistaat Bayern"); colloquial and historic
    names left out."""
    return best_names_in(rows, (lang,), ids)[lang]


def best_names_in(rows, langs, ids: set[str] | None = None) -> dict[str, tuple[dict[str, str], dict[str, str]]]:
    """best_names for each of `langs` in one pass over the rows."""
    best, shortest = {l: {} for l in langs}, {l: {} for l in langs}
    for r in rows:
        if len(r) < 8 or r[2] not in best or r[6] == '1' or r[7] == '1' or (ids is not None and r[1] not in ids):
            continue
        b, sh = best[r[2]], shortest[r[2]]
        score = (r[4] == '1', r[5] != '1', -len(r[3]))
        if r[1] not in b or score > b[r[1]][0]:
            b[r[1]] = (score, r[3])
        if r[1] not in sh or len(r[3]) < len(sh[r[1]]):
            sh[r[1]] = r[3]
    return {l: ({k: v[1] for k, v in best[l].items()}, shortest[l]) for l in langs}


def bfs_langs(data: bytes) -> dict[str, str]:
    """BFS' municipalities (BFS_LEVELS' CSV): number → 'fr' or 'it' where that is its language area."""
    import csv

    rows = csv.DictReader(io.StringIO(data.decode('utf-8-sig')))
    return {r['BfsCode']: BFS_LANG[r['SPRGEB2020']] for r in rows if r.get('SPRGEB2020') in BFS_LANG}


def clean_exonym(name: str) -> str:
    """A name of a place elsewhere as the pages show it: no addition in brackets, none that lists two, nor a district's."""
    n = re.sub(r'\s*\(.*\)$', '', name or '')
    return '' if '/' in n or re.match(r'(Bezirk|Kreis|Landkreis|Distrikt|Provinz|Gemeinde|District|Distretto|Provincia|Comune|Commune|Arrondissement|Département|Canton|Cantone) ', n) else n


def lines(data: bytes, member: str | None = None):
    if member:
        data = zipfile.ZipFile(io.BytesIO(data)).read(member)
    for line in io.TextIOWrapper(io.BytesIO(data), encoding='utf-8'):
        if line and not line.startswith('#'):
            yield line.rstrip('\n').split('\t')


def slugify(s: str) -> str:
    s = s.lower()
    for a, b in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss'), ('æ', 'ae'), ('ø', 'oe'), ('å', 'aa'), ('ł', 'l'), ('đ', 'd'), ('ð', 'd'), ('þ', 'th'), ('ı', 'i')):
        s = s.replace(a, b)
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', '-', s).strip('-')


def words(s: str) -> list[str]:
    """As the search normalises them (src/search.ts: lower case, umlauts spelled out, no accents)."""
    return [w for w in slugify(s).split('-') if w]


def search_rows(places: list[dict]) -> dict[str, list]:
    """
    The place search's rows by the first three letters of each word of a place's names, most populous first:
    [name, slug, region, country, population, own language if not the country's, names], the last where its
    names differ by language ({n, en, de, fr, it} as in the record): the search finds a place by any of them
    and shows the reader's (Berlino typed in German: Berlin).
    """
    search = collections.defaultdict(list)
    for p in places:  # most populous first
        # a district or village by its municipality, a town by its state
        town = p['p'] or (p['up']['n'] if p.get('up') else None)
        region = (town if p['f'] == 'PPLX' or not p['a1'] else p['a1']) or ''
        other = {l: p[l] for l in ('en', 'de', 'fr', 'it') if p[l] and p[l] != p['n']}
        tail = [p['l'] or '', {'n': p['n'], **other}] if other else [p['l']] if p['l'] else []
        for name in dict.fromkeys([p['n'], *other.values()]):
            for key in sorted({w[:3] for w in words(name) if len(w) >= 2}):
                search[key].append([name, p['slug'], region, p['cc'], p['pop'], *tail])
    return search


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='out')
    ap.add_argument('--cache', default='cache')
    ap.add_argument('--slugs', help="the previous build's slugs.tsv (default: <out>/places' build's if there; with --upload, R2's)")
    ap.add_argument('--upload', action='store_true')
    a = ap.parse_args()
    os.makedirs(a.cache, exist_ok=True)
    layer = os.path.join(a.out, 'places')
    prev_local = os.path.join(build_dir(layer), 'slugs.tsv')
    build = time.strftime('%Y%m%d%H%M', time.gmtime())
    out = os.path.join(layer, build)
    os.makedirs(out, exist_ok=True)

    countries = {r[0]: r[4] for r in lines(download('countryInfo.txt', a.cache)) if len(r) > 4}
    admin1 = {r[0]: (r[1], r[3]) for r in lines(download('admin1CodesASCII.txt', a.cache))}
    admin2 = {r[0]: (r[1], r[3]) for r in lines(download('admin2Codes.txt', a.cache))}

    rows = {}
    for r in lines(download('cities500.zip', a.cache), 'cities500.txt'):
        if r[8] not in FULL_COUNTRIES and r[7] in KINDS:
            rows[r[0]] = r
    gemeinden = {}
    adm = {}
    local = {}
    shortest = {}
    # French and Italian names (of the full countries' places and regions, then of those elsewhere)
    other = {'fr': {}, 'it': {}}
    other_short = {'fr': {}, 'it': {}}
    for cc in FULL_COUNTRIES:
        for r in lines(download(f'{cc}.zip', a.cache), f'{cc}.txt'):
            if r[6] == 'P' and r[7] in KINDS:
                rows[r[0]] = r
            elif r[7] == 'ADM4':
                gemeinden[(r[8], r[10], r[11], r[12], r[13])] = r[1]
            if r[7] in REGION_LEVELS.get(cc, ()):
                adm[r[0]] = r
        # names in the country's language, and in French and Italian
        names = best_names_in(lines(download(f'alternatenames/{cc}.zip', a.cache), f'{cc}.txt'), (LOCAL_LANG[cc], 'fr', 'it'))
        local.update(names[LOCAL_LANG[cc]][0])
        shortest.update(names[LOCAL_LANG[cc]][1])
        for l in ('fr', 'it'):
            other[l].update(names[l][0])
            other_short[l].update(names[l][1])
    # the regions' English names ("Canton of Zürich", "Tyrol")
    english, english_short = {}, {}
    for cc in REGION_LEVELS:
        best, short = best_names(lines(download(f'alternatenames/{cc}.zip', a.cache), f'{cc}.txt'), 'en', set(adm))
        english.update(best)
        english_short.update(short)
    log('places', len(rows))
    # German names of the places and states elsewhere, for the German pages ("Mailand", "Lombardei")
    abroad = {gid for gid, r in rows.items() if r[8] not in FULL_COUNTRIES} | {v[1] for k, v in admin1.items() if k[:2] not in FULL_COUNTRIES}
    download('alternateNamesV2.zip', a.cache)
    abroad_names = best_names_in(zipped_lines(os.path.join(a.cache, 'alternateNamesV2.zip'), 'alternateNamesV2.txt'), ('de', 'fr', 'it'), abroad)
    german, german_short = abroad_names['de']
    for l in ('fr', 'it'):
        other[l].update(abroad_names[l][0])
        other_short[l].update(abroad_names[l][1])
    log('german names abroad', len(german), 'french', len(abroad_names['fr'][0]), 'italian', len(abroad_names['it'][0]))
    # Switzerland's French- and Italian-speaking municipalities (BFS)
    swiss_lang = bfs_langs(download('bfs-levels-2025.csv', a.cache, BFS_LEVELS))
    log('swiss municipalities speaking French or Italian', len(swiss_lang))

    def region(entry):
        """A region's name in the local language (short_name), else GeoNames'."""
        return (short_name(entry[1], local, shortest) or entry[0]) if entry else None

    places = []
    for gid, r in rows.items():
        cc = r[8]
        a1 = admin1.get(f'{cc}.{r[10]}')
        name_local = local.get(gid, r[1]) if cc in FULL_COUNTRIES else r[1]
        # the municipality, as "Schwerin" (not "Schwerin, Landeshauptstadt")
        parent = (gemeinden.get((cc, r[10], r[11], r[12], r[13])) or '').split(',')[0].strip()
        # a town named without its official addition ("Werder" for "Werder (Havel)"): the full name
        full = r[7] != 'PPLX' and parent.startswith(name_local + ' ')
        if full:
            name_local = parent
        pop = int(r[14] or 0)
        # a German name abroad where German speakers use one: for towns of some size, and everywhere in
        # German-speaking regions; not the old names of villages elsewhere ("Espenkrug" for Osowa, even
        # where GeoNames marks them preferred), nor additions in brackets or names of districts
        german_ok = pop >= INDEX_MIN_POP or f'{cc}.{r[10]}.{r[11]}' in GERMAN_REGIONS
        de = re.sub(r'\s*\(.*\)$', '', german.get(gid, '')) if cc not in FULL_COUNTRIES and german_ok else ''
        de = '' if '/' in de or re.match(r'(Bezirk|Kreis|Landkreis|Distrikt|Provinz|Gemeinde) ', de) else de
        a1_de = (german_short.get(a1[1]) if a1 else None) if cc not in FULL_COUNTRIES else None
        # its own language: a Swiss municipality's (Genève: French), else its country's
        own = swiss_lang.get(r[12]) if cc == 'CH' else None
        own = own or COUNTRY_LANG.get(cc)
        # French and Italian names: where it's spoken, in Switzerland, and for towns of some size
        def named(l: str) -> str | None:
            if not (own == l or cc == 'CH' or cc in LANG_COUNTRIES[l] or pop >= INDEX_MIN_POP):
                return None
            n = other[l].get(gid, '')
            n = n if cc in FULL_COUNTRIES else clean_exonym(n)
            return n if n and n != name_local else None
        fr, it = named('fr'), named('it')
        index = [lang for lang, yes in (('de', cc in INDEX_DE_COUNTRIES or pop >= INDEX_MIN_POP), ('en', pop >= INDEX_MIN_POP),
                                        ('fr', own == 'fr' or pop >= INDEX_MIN_POP), ('it', own == 'it' or pop >= INDEX_MIN_POP)) if yes]
        a1_other = {l: short_name(a1[1], other[l], other_short[l]) if a1 else None for l in ('fr', 'it')}
        places.append(
            {
                'id': int(gid),
                'n': name_local,
                'en': r[1] if r[1] != name_local and not full else None,
                'de': de if de and de != name_local else None,
                'fr': fr,
                'it': it,
                # its own language where it isn't its country's (src/i18n.ts placeLang)
                'l': own if own and own != COUNTRY_LANG.get(cc) else None,
                'ascii': r[2] or r[1],
                'lat': round(float(r[4]), 5),
                'lon': round(float(r[5]), 5),
                'cc': cc,
                'a1': region(a1),
                # an English name where it is one ("Bavaria"), not a description ("State of Berlin")
                'a1en': a1[0] if a1 and region(a1) not in a1[0] else None,
                'a1de': a1_de if a1_de and a1_de != region(a1) else None,
                'a1fr': a1_other['fr'] if a1_other['fr'] and a1_other['fr'] != region(a1) else None,
                'a1it': a1_other['it'] if a1_other['it'] and a1_other['it'] != region(a1) else None,
                'a2': region(admin2.get(f'{cc}.{r[10]}.{r[11]}')),
                'p': parent if parent and parent != name_local else None,
                'pop': pop,
                'f': r[7],
                'tz': r[17],
                'ele': int(r[15] or r[16] or 0) if (r[15] or r[16]) not in ('', '-9999') else None,
                # the languages whose page search engines should index
                'x': ' '.join(index) or None,
                # the keys of its state and district (make_regions), dropped from the record
                'ka1': f'{cc}.{r[10]}',
                'kd': region_key(cc, r[10], r[11], r[12]),
                # its municipality's key (link_parts), dropped too
                'km': municipality(cc, r[10], r[12], r[13]),
                # in a German-speaking region elsewhere (sitemap_langs), dropped too
                'kg': f'{cc}.{r[10]}.{r[11]}' in GERMAN_REGIONS,
            }
        )

    # slugs: the previous build's kept, then the new places most important first
    prev_path = a.slugs or prev_local
    prev_data = open(prev_path, 'rb').read() if os.path.exists(prev_path) else None
    if a.upload and not a.slugs:
        # the published slugs, so that no place's URL changes (none there: the first build)
        s3, bucket = r2_public()
        try:
            prev_data = s3.get_object(Bucket=bucket, Key=f"{remote_build_prefix(s3, bucket, 'places')}/slugs.tsv")['Body'].read()
        except s3.exceptions.NoSuchKey:
            prev_data = None
    prev = {int(r[0]): r[1] for r in lines(prev_data)} if prev_data else {}
    log('slugs before', len(prev))
    taken = set(prev.values()) | RESERVED
    places.sort(key=lambda p: (-p['pop'], RANK.get(p['f'], 9), p['id']))
    # the regions' slugs first (they're few and want their plain names), in the same list: never a place's
    regions = make_regions(adm, rows, places, local, shortest, english, english_short, admin1, other, other_short)
    for g in sorted(regions, key=lambda g: (regions[g]['k'] != 'state', -regions[g]['pop'], g)):
        rg = regions[g]
        if rg['city']:
            continue
        if int(g) in prev:
            rg['s'] = prev[int(g)]
            continue
        tries = [rg['want']] + ([f"{rg['want']}-{slugify(rg['state_n'])}"] if rg['state_n'] else [])
        rg['s'] = next((x for x in tries if x not in taken), f"{rg['want']}-{g}")
        taken.add(rg['s'])
        prev[int(g)] = rg['s']
    link_regions(regions, places)
    for p in places:
        if p['id'] in prev:
            p['slug'] = prev[p['id']]
            continue
        base = slugify(p['n'] if p['cc'] in FULL_COUNTRIES else p['ascii']) or str(p['id'])
        tries = [base] + [f'{base}-{slugify(q)}' for q in (p['p'], p['a2'], p['a1en'] or p['a1'], countries.get(p['cc'])) if q and slugify(q) and slugify(q) != base]
        p['slug'] = next((s for s in tries if s not in taken), f'{base}-{p["id"]}')
        taken.add(p['slug'])
        prev[p['id']] = p['slug']
    log('districts of towns', link_parts(places))
    with open(os.path.join(out, 'slugs.tsv'), 'w') as fh:
        fh.write('# geonameid\tslug: assigned once, never changed\n')
        for gid, slug in sorted(prev.items()):
            fh.write(f'{gid}\t{slug}\n')

    # by slug: small shards, as a place page reads one in its few milliseconds of CPU
    split = set()
    counts = collections.Counter()
    for n in range(3, 8):
        counts = collections.Counter(shard_key(p['slug'], split) for p in places)
        big = {k for k, c in counts.items() if c > SHARD_MAX and len(k) == n}
        if not big:
            break
        split |= big
    shards = collections.defaultdict(dict)
    for p in places:
        rec = {k: v for k, v in p.items() if v is not None and k not in ('ascii', 'slug', 'ka1', 'kd', 'km', 'kg')}
        shards[shard_key(p['slug'], split)][p['slug']] = rec
    write_dir(os.path.join(out, 'by-slug'), {k: json.dumps(v, ensure_ascii=False, separators=(',', ':')) for k, v in shards.items()})

    search = search_rows(places)
    write_dir(os.path.join(out, 'search'), {k: json.dumps(v, ensure_ascii=False, separators=(',', ':')) for k, v in search.items()})

    # sitemaps: per language the pages to index, each line the slug, the languages it is indexed in, its
    # country and its own language where it isn't the country's (the overview's at /<slug>, SEO.md 1)
    pages = {rg['s']: region_record(rg, regions) for rg in regions.values() if rg.get('s')}
    write_dir(os.path.join(out, 'regions'), {k: json.dumps(v, ensure_ascii=False, separators=(',', ':')) for k, v in pages.items()})
    # (the region pages in both languages, before the places: the overview's path rule is theirs too)
    region_rows = [f"{r['s']}\tde en fr it\t{r['cc']}\t{r.get('l') or ''}".rstrip('\t') for r in sorted(pages.values(), key=lambda r: -r['pop'])]
    chunks, sitemaps, listed = {}, {}, {}
    for lang in ('de', 'en', 'fr', 'it'):
        rows_ = region_rows + [f"{p['slug']}\t{' '.join(sitemap_langs(p))}\t{p['cc']}\t{p['l'] or ''}".rstrip('\t') for p in places if lang in sitemap_langs(p)]
        listed[lang] = len(rows_)
        sitemaps[lang] = (len(rows_) + SITEMAP_URLS - 1) // SITEMAP_URLS
        for i in range(0, len(rows_), SITEMAP_URLS):
            chunks[f'{lang}-{i // SITEMAP_URLS}'] = '\n'.join(rows_[i : i + SITEMAP_URLS])
    write_dir(os.path.join(out, 'sitemap'), chunks, '.txt')
    meta = {'build': build, 'places': len(places), 'regions': len(pages), 'sitemaps': sitemaps, 'listed': listed, 'split': sorted(split)}
    write_index(layer, meta, keep=('overview',))
    log(meta, 'shards', len(shards), 'search keys', len(search))
    if a.upload:
        upload(a.out)


# kind words in GeoNames' district names: (prefix or suffix, the slug's word, the German name's word)
DISTRICT_WORDS = [
    ('Kreisfreie Stadt ', 'stadt', ''), ('Stadtkreis ', 'stadt', ''), (' Stadt', 'stadt', ''),
    ('Landkreis ', 'landkreis', 'Landkreis'), ('Kreis ', 'kreis', 'Kreis'), ('Städteregion ', 'staedteregion', 'Städteregion'),
    ('Regionalverband ', 'regionalverband', 'Regionalverband'), ('Region ', 'region', 'Region'),
    ('Politischer Bezirk ', 'bezirk', 'Bezirk'), ('Bezirk ', 'bezirk', 'Bezirk'), ('Wahlkreis ', 'wahlkreis', 'Wahlkreis'),
    ('Verwaltungskreis ', 'verwaltungskreis', 'Verwaltungskreis'), (' Electoral District', 'wahlkreis', 'Wahlkreis'), (' District', 'bezirk', 'Bezirk'),
]


def fold(s: str) -> str:
    """A name without its accents, as English writes German names ("Wurttemberg")."""
    return unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode().lower()


def short_name(gid: str, best: dict, shortest: dict) -> str | None:
    """A region's short name: the shortest of its names where the best one ends with it ("Berlin" for
    "Land Berlin", "Zürich" for "Kanton Zürich"), else the best (not "Nideristaraich", a dialect's)."""
    b, s = best.get(gid), shortest.get(gid)
    return s if s and (not b or b.endswith(s)) else b


def region_key(cc: str, a1: str, a2: str, a3: str) -> str | None:
    """A place's (or a district's own row's) district: Germany's by its Kreis (ADM3), elsewhere by ADM2."""
    levels = REGION_LEVELS.get(cc)
    if not levels or len(levels) < 2:
        return None
    return f'{cc}.{a1}.{a3}' if levels[1] == 'ADM3' else f'{cc}.{a1}.{a2}'


def sitemap_langs(p: dict) -> list[str]:
    """The languages whose page of a place the sitemaps list: all it's indexed in in the full countries (the game's);
    elsewhere English and its own (its region's German in South Tyrol). The others stay indexable, but a new site's few
    crawls shouldn't go to the German, French and Italian pages of every town in Nigeria (SEO.md 7)."""
    langs = (p['x'] or '').split()
    if p['cc'] in FULL_COUNTRIES:
        return langs
    keep = {'en', p.get('l') or COUNTRY_LANG.get(p['cc'])} | ({'de'} if p.get('kg') else set())
    return [l for l in langs if l in keep]


def municipality(cc: str, a1: str, a3: str, a4: str) -> str | None:
    """A place's municipality: Germany's by its Gemeinde (ADM4), Austria's and Switzerland's by ADM3 (ADM4 is a town's
    Bezirk there); Vienna is its state (its districts are its ADM3, the town itself has none)."""
    if cc == 'AT' and a1 == '09':
        return 'AT.09'
    code = a4 if cc == 'DE' else a3
    return f'{cc}.{a1}.{code}' if code and cc in FULL_COUNTRIES else None


def link_parts(places: list) -> int:
    """The districts of towns of PARTS_MIN_POP people or more: every other place of the town's municipality gets the town
    (`up`: slug, names, country, own language), whatever GeoNames calls it (Köln's Eil and Zündorf are towns there). The
    town is its municipality's biggest place that isn't a part of one; returns how many places got one."""
    towns = {}
    for p in places:
        k = p['km']
        if k and p['f'] != 'PPLX' and (k not in towns or p['pop'] > towns[k]['pop']):
            towns[k] = p
    n = 0
    for p in places:
        t = towns.get(p['km'])
        if t and t is not p and t['pop'] >= PARTS_MIN_POP:
            p['up'] = {'s': t['slug'], **{k: t[k] for k in ('n', 'en', 'de', 'fr', 'it', 'l', 'cc') if t.get(k)}}
            n += 1
    return n


def region_keys(p: dict) -> list:
    """The keys of the regions a place is in: its state's and district's, its country's where that is its state."""
    return [p['ka1'], p['kd'], p['cc']]


def district_name(cc: str, names: list[str]) -> tuple[str, str, str]:
    """A district's slug word, German kind word and core name from its names (the German ones, then
    GeoNames'): the first with a kind word, else the last (GeoNames'), a Landkreis in Germany and a Bezirk elsewhere; names
    with Kreis in them ("Erzgebirgskreis", "Alb-Donau-Kreis") stand alone."""
    for n in names:
        for w, slug_word, de_word in DISTRICT_WORDS:
            if w.endswith(' ') and n.startswith(w):
                return slug_word, de_word, n[len(w):].strip()
            if w.startswith(' ') and n.endswith(w):
                return slug_word, de_word, n[: -len(w)].strip()
    n = names[-1]
    if re.search(r'kreis\b', n, re.I):
        return '', '', n
    return ('landkreis', 'Landkreis', n) if cc == 'DE' else ('bezirk', 'Bezirk', n)


def make_regions(adm, rows, places, local, shortest, english, english_short, admin1, other=None, other_short=None) -> dict:
    """The states and districts of REGION_LEVELS by GeoNames id: names (German, English, French and
    Italian where GeoNames has them), the slug each wants, people, where; whether it's a town (CITY_SHARE);
    its places (most populous first, no parts of towns); its own language (its people's most)."""
    other, other_short = other or {'fr': {}, 'it': {}}, other_short or {'fr': {}, 'it': {}}
    regions, by_key = {}, {}
    for gid, r in adm.items():
        cc = r[8]
        state = r[7] in ('ADM1', 'PCLI')
        # (a country as its state: its places' key is the country's, region_keys)
        key = cc if r[7] == 'PCLI' else f'{cc}.{r[10]}' if state else region_key(cc, r[10], r[11], r[12])
        if state:
            core = short_name(gid, local, shortest) or r[1]
            core = re.sub(r'^(Kanton|Canton de|Canton du|Cantone|Land) ', '', core)
            word = STATE_WORD[cc]
            de = f'Kanton {core}' if cc == 'CH' else core
            # ("Canton of Zurich", but "Thuringia", not "Free State of Thuringia")
            en = (english.get(gid) if cc == 'CH' else short_name(gid, english, english_short)) or admin1.get(key, (core,))[0]
            want = slugify(f'{word} {core}')
            # ("Canton de Genève", "Cantone dei Grigioni"; "Bavière", not "État libre de Bavière")
            more = {l: (other[l].get(gid) if cc == 'CH' else short_name(gid, other[l], other_short[l])) for l in ('fr', 'it')}
        else:
            slug_word, de_word, core = district_name(cc, [x for x in (local.get(gid), shortest.get(gid)) if x] + [r[1]])
            de = f'{de_word} {core}'.strip()
            en = f'{core} District' if de_word else core
            want = slugify(f'{slug_word} {core}')
            # ("District de la Glâne", "Distretto di Vallemaggia": where GeoNames has a name with its kind word;
            # not its canton's, which GeoNames gives some: Bezirk Zürich's "Canton de Zurich")
            state_names = {n for g2, r2 in adm.items() if r2[7] == 'ADM1' and r2[8] == cc and r2[10] == r[10] for n in (other['fr'].get(g2), other['it'].get(g2))}
            more = {l: (n[:1].upper() + n[1:] if (n := other[l].get(gid)) and n != core and n not in state_names else None) for l in ('fr', 'it')}
        # (no English name that is the German one without its umlauts: "Baden-Wurttemberg")
        regions[gid] = {'k': 'state' if state else 'district', 'key': key, 'cc': cc, 'n': de, 'en': en if fold(en) != fold(de) else None, 'want': want,
                        **{l: n if n and n != de else None for l, n in more.items()},
                        'lat': round(float(r[4]), 5), 'lon': round(float(r[5]), 5), 'tz': r[17], 'pop': int(r[14] or 0),
                        'city': not state and slug_word == 'stadt', 'places': [], 'state_n': None}
        by_key[key] = gid
    for p in places:  # most populous first
        for k in region_keys(p):
            if k in by_key and p['f'] != 'PPLX':
                regions[by_key[k]]['places'].append(p)
    for g, rg in regions.items():
        if rg['k'] == 'district':
            st = by_key.get(rg['key'].rsplit('.', 1)[0])
            rg['up'] = st
            rg['state_n'] = regions[st]['n'] if st else None
        # its own language: the one most of its people speak (Canton de Vaud: French, Fribourg too; Bern German)
        speak = collections.Counter()
        for p in rg['places']:
            speak[p.get('l') or COUNTRY_LANG.get(p['cc'])] += p['pop'] or 1
        own = speak.most_common(1)[0][0] if speak else None
        rg['l'] = own if own and own != COUNTRY_LANG.get(rg['cc']) else None
        biggest = rg['places'][0] if rg['places'] else None
        rg['pop'] = rg['pop'] or sum(p['pop'] for p in rg['places'])
        rg['town'] = biggest
        if biggest and rg['pop'] and biggest['pop'] >= CITY_SHARE * rg['pop']:
            rg['city'] = True
        elif rg['city'] and not biggest:
            rg['city'] = False
    return regions


def link_regions(regions: dict, places: list):
    """Each place's state and district pages (r1, r2) and the district's name (a3, a3en), where there are pages."""
    by_key = {rg['key']: rg for rg in regions.values()}
    for p in places:
        st, d = by_key.get(p['ka1']) or by_key.get(p['cc']), by_key.get(p['kd'])
        if st and st.get('s'):
            p['r1'] = st['s']
        if d:
            p['a3'], p['a3en'], p['a3fr'], p['a3it'] = d['n'], d['en'], d.get('fr'), d.get('it')
            if d.get('s'):
                p['r2'] = d['s']


def region_record(rg: dict, regions: dict) -> dict:
    """A region page's record (FORMAT.md): names, where, people, its state; a state's districts and the
    towns that are districts of their own; the towns, most populous first, [slug, name, English name, people,
    French name, Italian name] (the last ones left out where they're the name)."""

    def tail(x: list) -> list:
        while len(x) > 4 and x[-1] is None:
            x.pop()
        return x

    town = lambda p: tail([p['slug'], p['n'], p['en'], p['pop'], p.get('fr'), p.get('it')])
    rec = {'s': rg['s'], 'k': rg['k'], 'cc': rg['cc'], 'n': rg['n'], 'en': rg['en'], 'fr': rg.get('fr'), 'it': rg.get('it'), 'l': rg.get('l'),
           'lat': rg['lat'], 'lon': rg['lon'], 'tz': rg['tz'], 'pop': rg['pop']}
    if rg['k'] == 'district' and rg['up'] and regions[rg['up']].get('s'):
        up = regions[rg['up']]
        # [slug, German, English, French, Italian]
        rec['up'] = [up['s'], up['n'], up['en'], up.get('fr'), up.get('it')]
        while len(rec['up']) > 3 and rec['up'][-1] is None:
            rec['up'].pop()
    if rg['k'] == 'state':
        kids = sorted((d for d in regions.values() if d['k'] == 'district' and d.get('up') and regions[d['up']] is rg), key=lambda d: (-d['pop'], d['n']))
        rec['kids'] = [tail([d['s'], d['n'], d['en'], d['pop'], d.get('fr'), d.get('it')]) for d in kids if d.get('s')]
        rec['cities'] = [town(d['town']) for d in kids if not d.get('s') and d['town']]
    n = REGION_TOWNS[rg['k']]
    rec['towns'] = [town(p) for p in rg['places'][:n]]
    rec['more'] = max(0, len(rg['places']) - n)
    return {k: v for k, v in rec.items() if v not in (None, [], 0) or k == 'pop'}


def shard_key(slug: str, split: set[str]) -> str:
    """The slug's first three letters, a letter more for each prefix that is split (as functions/_places.ts)."""
    key = slug[:3]
    while key in split and len(slug) > len(key):
        key = slug[: len(key) + 1]
    return key


def write_dir(path: str, files: dict[str, str], ext: str = '.json'):
    os.makedirs(path, exist_ok=True)
    for f in os.listdir(path):
        os.remove(os.path.join(path, f))
    for k, v in files.items():
        with open(os.path.join(path, k + ext), 'w') as fh:
            fh.write(v)


def r2_public():
    """The public bucket world-public (data.goplayearth.com, SCALE.md 2), where the site reads the place index and the
    forecast, as an S3 client and bucket name: R2_ACCOUNT_ID, R2_PUBLIC_ACCESS_KEY_ID, R2_PUBLIC_SECRET_ACCESS_KEY
    (R2_PUBLIC_BUCKET, default world-public)."""
    if not os.environ.get('R2_PUBLIC_ACCESS_KEY_ID'):
        raise SystemExit('R2_PUBLIC_ACCESS_KEY_ID and R2_PUBLIC_SECRET_ACCESS_KEY: the token of world-public, please')
    import boto3

    s3 = boto3.client(
        's3',
        endpoint_url=f'https://{os.environ["R2_ACCOUNT_ID"]}.r2.cloudflarestorage.com',
        aws_access_key_id=os.environ['R2_PUBLIC_ACCESS_KEY_ID'],
        aws_secret_access_key=os.environ['R2_PUBLIC_SECRET_ACCESS_KEY'],
        region_name='auto',
    )
    return s3, os.environ.get('R2_PUBLIC_BUCKET', 'world-public')


# A layer of builds (places/, places/overview/): <layer>/<build>/… never changes, <layer>/index.json names the
# build and carries its meta (split, sitemaps, …). The layout before had the files at <layer>/ and meta.json there.
IMMUTABLE = 'public, max-age=31536000, immutable'
INDEX_CACHE = 'public, max-age=60'


def build_dir(layer: str) -> str:
    """The folder of a local layer's build (index.json's), else the layer itself (the layout before, or none yet)."""
    try:
        with open(os.path.join(layer, 'index.json')) as fh:
            return os.path.join(layer, json.load(fh)['build'])
    except (OSError, KeyError, ValueError):
        return layer


def write_index(layer: str, meta: dict, keep: tuple[str, ...] = ()):
    """<layer>/index.json for the build meta['build'], and the layer's other builds and files left out of it removed (but `keep`)."""
    import shutil

    for name in os.listdir(layer):
        if name in (meta['build'], 'index.json') or name in keep:
            continue
        path = os.path.join(layer, name)
        shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    with open(os.path.join(layer, 'index.json'), 'w') as fh:
        json.dump(meta, fh)


def remote_index(s3, bucket: str, layer: str) -> dict | None:
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=f'{layer}/index.json')['Body'].read())
    except s3.exceptions.NoSuchKey:
        return None


def remote_build_prefix(s3, bucket: str, layer: str) -> str:
    """Where the published build's files are: <layer>/<build>, or <layer> in the layout before."""
    index = remote_index(s3, bucket, layer)
    return f"{layer}/{index['build']}" if index else layer


def upload(root: str):
    """The place index's build under <root>/places to world-public (upload_build)."""
    upload_to(root, *r2_public())


def upload_to(root: str, s3, bucket: str):
    upload_build(root, 'places', s3, bucket, keep=('places/overview/',))


def upload_build(root: str, layer: str, s3, bucket: str, keep: tuple[str, ...] = ()):
    """
    <root>/<layer>'s build to <layer>/<build>/ (cached for good), then <layer>/index.json (a minute); then the
    layer's files that are neither this build's nor the one it replaces (open pages may still read that one
    for a minute) removed, the layout before's too; `keep`: prefixes another job writes (places/overview/).
    """
    with open(os.path.join(root, layer, 'index.json'), 'rb') as fh:
        index_body = fh.read()
    build = json.loads(index_body)['build']
    before = (remote_index(s3, bucket, layer) or {}).get('build')
    existing = {}
    for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=f'{layer}/'):
        for o in page.get('Contents', []):
            existing[o['Key']] = o['ETag'].strip('"')
    local = {}
    for d, _, fs in os.walk(os.path.join(root, layer, build)):
        for f in fs:
            path = os.path.join(d, f)
            local[os.path.relpath(path, root).replace(os.sep, '/')] = path

    def put(key: str):
        body = open(local[key], 'rb').read()
        if existing.get(key) == hashlib.md5(body).hexdigest():
            return 0
        ctype = 'application/json' if key.endswith('.json') else 'text/plain; charset=utf-8'
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=ctype, CacheControl=IMMUTABLE)
        return 1

    with cf.ThreadPoolExecutor(16) as pool:
        n = sum(pool.map(put, sorted(local)))
    # (the index last: it never names a build not all there)
    s3.put_object(Bucket=bucket, Key=f'{layer}/index.json', Body=index_body, ContentType='application/json', CacheControl=INDEX_CACHE)
    kept = [f'{layer}/{build}/'] + ([f'{layer}/{before}/'] if before and before != build else []) + list(keep)
    gone = [k for k in existing if k not in local and k != f'{layer}/index.json' and not any(k.startswith(p) for p in kept)]
    for i in range(0, len(gone), 1000):
        s3.delete_objects(Bucket=bucket, Delete={'Objects': [{'Key': k} for k in gone[i : i + 1000]]})
    log(bucket, layer, build, 'uploaded', n, 'of', len(local), 'kept', before, 'deleted', len(gone))


if __name__ == '__main__':
    main()
