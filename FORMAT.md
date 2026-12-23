# Data layout on R2

What the jobs here write and the site reads: its Pages Functions (`functions/_forecast.ts`,
`functions/_places.ts` in the game's repository) and, for the routes, the browser. Change both
together and bump `format`.

## Forecast: `weather/forecast/global/`

`latest.json`: the newest complete run, `{ path: "weather/forecast/global/2026102500/", ...meta }`
(cached 5 minutes). Each run's files lie under its own path and never change; after a new run the
job keeps the one before for 90 s (a Function may still read it: they keep latest.json a minute), then
deletes it: R2 bills each day's peak, so two runs side by side for hours would count every day.

`<run>/meta.json`:

| key | |
|---|---|
| `format` | 2 (1: `forecast.bin` the plain records, no `blocks.bin`; the site reads both) |
| `model`, `resolution` | `"ECMWF IFS"`, `0.1` (degrees) |
| `run` | the run's time, `"2026-10-25T00:00:00Z"` |
| `steps` | hours after the run: 0–144 every 3 h, 150–240 every 6 h (65 steps) |
| `fields` | the bytes of a step, in order (below) |
| `record` | bytes per cell: steps × fields (650) |
| `cells` | cells in `forecast.bin` |
| `block` | cells per packed block (32) |
| `grid` | `rows`, `cols`, `lat0`, `lon0` (the first cell's centre, north-west), `dlat` (negative), `dlon` |

`<run>/cells.bin`: which grid cells are stored (land and coast, north of 60° S) and where.

- 32-byte header: `u32` magic `GWC1`, `u32` rows, `u32` cols, `f32` lat0, lon0, dlat, dlon, padding.
- A row table: per grid row three `u32`: cells stored in the rows before it, index of its first span,
  number of spans.
- The spans: `u16` pairs, first and one-past-last column of a run of stored cells.

All little-endian. A cell at row `r = round((lat − lat0) / dlat)`, column
`c = round(((lon − lon0) mod 360) / dlon)` is stored if a span of row `r` contains `c`; its record is
number `before[r] + (c − start)` plus the lengths of the row's spans before that one.

`<run>/forecast.bin`: the records, in that order, `record` bytes each. Within one, the steps in order,
each `fields` bytes. 255 is missing in every field.

They are stored in blocks of `block` records (the last may be shorter), each block deflated on its own
(raw deflate, no zlib or gzip header). Inflated, a block holds its records field-major (a record's
first field over all steps, then the second …), and each byte is the difference, mod 256, to the step
before (the first step: to 0), then of that to the record before in the block (the first: to 0). To
read record `i`: block `b = floor(i / block)`, its bytes from `blocks.bin`'s `u32` at `b` to the one at
`b + 1`; inflate, sum the differences over the block's records up to `i mod block`, then over the
steps. Lossless; 2.6 times smaller than the plain records (STORAGE.md 2).

`<run>/blocks.bin`: `u32` (little-endian) byte offsets of the blocks in `forecast.bin`, one per block
and the file's end.

| field | byte | value |
|---|---|---|
| `temp` | (°C + 60) × 2 | 2 m temperature |
| `precip` | √mm × 20 | precipitation since the step before |
| `snow` | √mm × 20 | of which snowfall (water) |
| `cloud` | % × 2 | total cloud cover |
| `wind` | km/h | 10 m wind |
| `windDir` | ° × 254 / 360 | where it comes from |
| `gust` | km/h | strongest 10 m gust since the step before (0 at step 0) |
| `humidity` | % | 2 m relative humidity (from temperature and dew point) |
| `pressure` | hPa − 900 | mean sea level pressure |
| `cape` | √(J/kg) × 3 | most unstable CAPE (thunderstorm potential) |

## Places: `places/`

From GeoNames (CC BY 4.0): every populated place in DE, AT, CH and LI, elsewhere those of 500 people or
more.

A layer of builds (`places.py` `upload_build`, since 2026-12-23): `index.json` names the build and carries its meta,
the files below lie under `<build>/` and never change (cached for good: `max-age=31536000, immutable`), the index
a minute (`max-age=60`, uploaded last: a new build shows within a minute). An upload keeps the build it replaces
(pages still reading it) and removes older ones. `overview/` is a layer of its own, the same way. The layout before:
`meta.json` and the files at `places/` (the readers fall back to it where there is no `index.json`).

- `index.json`: `{ build, places, regions, sitemaps, listed, split }`; `sitemaps` and `listed` per language
  (`{ de, en, fr, it }`: files, pages); `split` lists the slug prefixes whose places are sharded by a letter more.
- `<build>/slugs.tsv`: `geonameid<TAB>slug` of every place and region page ever given a slug. A slug, once given, is kept.
- `<build>/by-slug/<prefix>.json`: `{ slug: place }` for the slugs starting with `<prefix>`: their first three
  letters, or more while the prefix is in `split`. A place: `id` (GeoNames), `n` (local name; German in
  Switzerland), `en`, `de`, `fr`, `it` (English, German, French and Italian names if different), `l` (its own
  language where it isn't its country's: `fr`, `it` in Romandie and Ticino by BFS' language areas; its overview
  at /<slug> is in it), `lat`, `lon`, `cc` (country), `a1` (state) with `a1en`, `a1de`, `a1fr` and `a1it`, `a2` (district), `p` (the municipality, for districts and villages), `pop`, `f` (GeoNames
  feature code), `tz`, `ele` (m), `x` (the languages whose page search engines should index, e.g.
  `"de en"`; absent: none); in DE, AT and CH `r1` and `r2` (the slugs of its state's and district's
  pages, where they have one) and `a3`, `a3en`, `a3fr`, `a3it` (its district's German, English, French and
  Italian names: a Landkreis in Germany, a Bezirk elsewhere); a district of a town of 50,000 people or more `up`, its
  town (`s` slug, `n`, `en`, `de`, `fr`, `it`, `l`, `cc`): every other place of the town's municipality. Absent keys are empty.
- `<build>/regions/<slug>.json`: a region page's record (SEO.md 4): the states and districts of DE, AT and CH
  (Germany's districts are its Kreise, GeoNames ADM3) that aren't one town (a kreisfreie Stadt, Wien).
  `s` slug, `k` (`state`, `district`), `cc`, `n` German name, `en`, `fr`, `it` if different, `l` (its own
  language as a place's: most of its people's), `lat`, `lon`,
  `tz`, `pop`; a district's `up` `[slug, German, English, French, Italian]` (its state); a state's `kids`
  `[[slug, German, English, pop, French, Italian]]` (its districts) and `cities` (its towns that are districts of their own);
  `towns` `[[slug, local name, English or null, pop, French, Italian]]` (French and Italian left out at the end where none), most populous first, at most 100 (state) or 300
  (district), and `more` how many there are beyond.
- `<build>/search/<abc>.json`: `[name, slug, region, country, population, own language, names]` (own language only where it's `l`, `''` before names; names `{n, en, de, fr, it}` only where they differ by language, the search shows the reader's) for each word of each place's names
  starting with `abc` (normalised: lower case, umlauts spelled out, no accents), most populous first.
- `<build>/sitemap/<lang>-<n>.txt`: the pages of language `lang` (`de`, `en`, `fr`, `it`) for sitemap `n`, 10,000 a file, a
  line each: the slug, the languages listed (the place's `x`; outside DE, AT, CH, LI only English and its own), its country and its `l`, tab-separated (older builds: no country, no `l`); the
  region pages first, with `x` `de en fr it`.
- `overview/` (written by `overview.py`, not `places.py`, whose upload leaves it alone): `index.json`
  `{ build, places, split, kinds }` (`kinds`: `{ de, en, fr, it }` the files of `kinds/`), under `<build>/` `kinds/<lang>-<n>.txt`
  the kinds pages to index (towns of 5,000 people or more and big towns' districts, a kind with 3 places or more), a line each:
  slug, the place's `x`, the kind's preset id; `parts.txt` the big towns' districts, a slug a line, the liveliest first (rendered
  ahead by the deploy); and `<prefix>.json` `{ slug: record }`, sharded as `by-slug/` but by its own
  `split`. A record (absent keys: none): `near` the towns nearby, nearest first (`s` slug, `n`, `en`, `de`
  names as a place's, `cc`, `d` km); `parts` the same for a big town's districts, the most places round them first, and for a
  district its 8 nearest neighbours (`n` without the town: "Ehrenfeld"); `kinds` `[[preset id, count]]`, the most first, within `km` (Germany,
  from `pois/`); `trips` the best named day trips within 40 km (`n` name, `k` discover kind, `d` km, `i` its ID in discover/);
  `dry` and `rain` the best within 25 km outside and surely under a roof (as `trips`, the first up to 3 in the place itself, `h` its OSM `opening_hours` where tagged and short), and
  `inside` `[[preset id, count]]` the kinds under a roof round it within `km` (the page's "what to do today");
  `routes` named routes passing within 8 km (`id` OSM relation, `n`, `a` activity, `len` km, `d` km).

## Routes: `routes/`

From OpenStreetMap (© OpenStreetMap contributors, ODbL) by `routes.py`: the signed routes (route
relations) worth listing, with elevation from AWS Terrain Tiles. Read by the 2D map's Routes tab
(ROUTES.md). Built by hand for now and uploaded with the map data (`npm run deploy-data` from
`public/data/routes/`).

`index.json` (the only file under a fixed name): `build`; `extract` and `extractDate` (the OSM data's
time); `cellZoom` (10); `cells` (`"x/y"` of the cells that have routes); `detailShards` (64); `counts`
per activity; `attribution`. Each build's files lie under `<build>/` and never change; a rebuild
writes a new build and drops the old one.

**Lines** are flat integer arrays: the first point's longitude and latitude in 1e-5 degrees (~1 m),
then each next point's differences, `[lon0, lat0, dlon1, dlat1, …]`.

`<build>/cell/<x>-<y>.json`: `{ routes: [...] }`, every listed route touching the z10 tile `x`, `y`
(~25 km), its summary and its line within the tile:

| key | |
|---|---|
| `id` | the OSM relation ID |
| `activity` | `hiking`, `cycling`, `mtb`, `running`, `horse`, `skating`, `winter` |
| `route` | `route=*` as tagged (`hiking`, `foot`, `bicycle`, `fitness_trail`, …) |
| `name` | `name`, else `ref`; `ref` too when both are tagged |
| `network` | `lwn`, `rwn`, `nwn`, `iwn`, `lcn`, … as tagged |
| `symbol` | `osmc:symbol` split: `way` (the waymark's colour), `bg`, `fg`, `text`, `textColor`; or only `way` from `colour` |
| `length` | m along the main line (one-way sections' two branches counted half each) |
| `up`, `down`, `high`, `low` | climb and descent, highest and lowest point (m) |
| `loop` | a round trip (tagged, or the line closes on itself) |
| `parts` | how many pieces the line is in (gaps up to 1 km are kept) |
| `continues` | the route goes on beyond the extract (another country) |
| `difficulty` | `easy`, `moderate`, `hard` |
| `minutes` | estimated time (absent for running: the client applies the runner's pace) |
| `sac`, `mtb` | hardest `sac_scale` and `mtb:scale` over 100 m or more, where tagged |
| `surface` | length shares of `paved`, `unpaved`, `unknown` (over 1 %) |
| `partOf` | the name of the topmost superroute or route master it belongs to |
| `bbox` | `[west, south, east, north]` |
| `start` | a line of one point: where the main line starts |
| `preview` | the whole route in at most 64 points, as lines (pieces), for the card |
| `detail` | `[shard, offset, length]`: its record in `detail/<shard>.bin` |
| `line` | its lines within the tile (and 2 % around it), simplified to 20 m, for the map |

`<build>/detail/<n>.bin`: gzipped JSON records one after another, one per route (`id % 64`), each read
with one byte range (`detail` above): `id`; `lines` (the main line's pieces at 5 m, in the order
they're followed: the start at the first piece's first point, the end at the last one's last); `back` (the other branch of one-way sections) and `side`
(alternatives, approaches, excursions: one line per way); `profileStep` (100) and `profile` (per
piece, `{ from, ele }`: its distance from the start and the elevation every `profileStep` m);
`surface`; `ways` (length shares of `path`, `track`, `cycleway`, `street`, `road`, `other`); `along`
(up to 60 places within 100 m of the line, by `at`, m from the start: `kind` one of `viewpoint`,
`peak`, `shelter`, `hut`, `water`, `toilets`, `food`, `sight`; `name`, `ele` for peaks, `pos` a
one-point line); `there` (the nearest `station` within 1 km, `bus_stop` and `parking` within 500 m of
the start, `end` 0, and of the end of an A → B route, `end` 1: `dist` m, `name`, `pos`); and as
tagged `name_de`, `name_en`, `name_fr`, `name_it`, `from`, `to`, `operator`, `website`, `wikidata`, `wikipedia`,
`description`, `description_de`, `description_en`, `description_fr`, `description_it`, `distance`.

## Scenic spots: `discover/`

From OpenStreetMap (© OpenStreetMap contributors, ODbL), AWS Terrain Tiles and Wikidata (CC0) by
`discover.py`: places worth starting the game at, each with where to start and look (DISCOVER.md).
Read by the start page's Discover button and the game (`src/discover.ts`). Built by hand for now and
uploaded with the map data (`npm run deploy-data` from `public/data/discover/`).

`index.json` (the only file under a fixed name): `format` (1); `build`; `extract` and `extractDate`;
`kinds`: per kind its `count`, `shards` and `game` (false: a day trip only, never picked by Discover); `featured` (how many hand-picked); `cellZoom` (9) and
`cells` (`"x-y"` of the map tiles that have spots); `attribution`.

`<build>/cell/<x>-<y>.json`: `{ spots: [...] }`, every spot in the z9 tile `x`, `y` (~78 × 50 km),
each with its `kind` too: the spots near a point (the start page's near me).

`<build>/featured.json`: `{ spots: [...] }`, the hand-picked spots (`jobs/discover-featured.tsv`) in
the file's order, each with its `kind` too; they're in their kinds' shards as well. Each build's files lie under `<build>/`
and never change; a rebuild writes a new build and drops the old one.

`<build>/<kind>-<n>.json`: `{ spots: [...] }`, about 120 spots of one kind (`viewpoint`, `peak`,
`waterfall`, `castle`, `landmark`, `oldtown`, `river`, `lake`, `coast`, `beach`, `rocks`, `vineyard`,
`bridge`, `mill`; day trips only: `museum`, `zoo`, `fun`, `bath`, `cave`, `garden`, `winter`); a spot is in shard `fnv1a(id) mod shards` (32-bit FNV-1a of its UTF-8 bytes), so
its kind and ID find it.

| key | |
|---|---|
| `id` | `n`, `w` or `r` and the OSM ID; with `.<i>` a point along a river, lake shore or coast; `v<x>_<y>` a 500 m vineyard block |
| `lat`, `lon` | the sight |
| `score` | 3 and up, within its kind (fame from the Wikipedias with an article, and the view) |
| `at` | `[lat, lon]`: where the start is (the sight itself, or standing off it) |
| `look` | the compass bearing to look (0 north, 90 east) |
| `mode` | `drone` (all for now) |
| `alt` | the drone's height over the ground at `at` (m); the game lifts it over roofs and treetops there |
| `name` | as tagged, where it has one |
| `region` | the landscape it lies in (a nature park without "Naturpark", a valley, a range), where mapped |
| `town` | the town it's near (GeoNames, larger ones from further) |
| `tags` | what the day trips' details show, where tagged: `website`, `contact:website`, `opening_hours`, `phone`, `addr:*`, `wikipedia`, `description` |
| `ele`, `height`, `year`, `area` | the card's one fact, where there is one: a summit's or viewpoint's height (m), a waterfall's (m), the year built, a lake's area (km²) |

## Exploring: `explore/`

From OpenStreetMap (© OpenStreetMap contributors, ODbL), Wikidata (CC0), Wikipedia (CC BY-SA 4.0) and
Wikimedia Commons (each image's own licence) by `explore.py`: the sights on the ground and the facts
for the lines along the way (EXPLORE.md). Read by the game (`src/explore.ts`). Built by hand for now
and uploaded with the map data (`npm run deploy-data` from `public/data/explore/`).

`index.json` (the only file under a fixed name): `format` (1); `build`; `extract` and `extractDate`;
`cellZoom` (10) and `cells` (`"x-y"` of the tiles that have a file); `counts`; `cities`: `[name, lat, lon, population]` of the cities of 100,000 or more, the largest first; `states`: per state's
name (as the game's regions have it) its `q`, `pop`, `d` (description), `capital` and `sp` (its specialities, as a town's); `attribution`.

`<build>/cell/<x>-<y>.json.gz`: gzipped JSON, everything in the z10 tile `x`, `y` (~25 × 16 km).
Each build's files lie under `<build>/` and never change; a rebuild writes a new build and drops the
old one. A text in the game's languages (`Both`) is `{ de, en, fr, it }` with what there is (Wikivoyage's tips: `de`, `en`). Absent keys are empty.

- `sights`: most famous first, each:

| key | |
|---|---|
| `id` | `n`, `w` or `r` and the OSM ID |
| `k` | the icon: `gone` (what once stood there), `church`, `castle`, `ruins`, `museum`, `monument`, `tower`, `mill`, `bridge`, `station`, `nature`, `park`, `leisure`, `building`, `viewpoint`, `sight` |
| `f` | fame: the Wikipedias with an article (bot wikis not counted); 0 from OSM only |
| `lat`, `lon` | where (a node, an area's centroid, a line's middle) |
| `n`, `ne` | the name as tagged (else the item's label), and `name:en` where different |
| `q` | the Wikidata item |
| `d` | what it is: the item's description (Both) |
| `b` | built: `{ y }` a year, `{ dec }` a decade, `{ c }` a century (negative: BC); P571, else OSM `start_date` |
| `h` | height (m): P2048, else OSM `height` |
| `a`, `s` | architects (Both each, P84), style (Both, P149) |
| `u`, `li` | 1: UNESCO World Heritage; a listed monument (P1435) |
| `x`, `w` | the article's first sentences (plain text, ≤ ~420 characters) and its title (Both) |
| `img` | a picture: the article's free image, else the item's (P18): `f` the Commons file, `a` author, `lic` licence |
| `g` | more pictures (as `img`), up to 4 from its Commons category (P373), for those with 5 or more articles |
| `gone` | when it was demolished or ceased (P576), as `b` |
| `beyond` | 1: from Wikidata only (an item with a coordinate and an article that no OSM feature carries; `id` is the item) |
| `o` | what OSM says: `historic`, `heritage` (1), `ruins` (1), `architect`, `inscription`, `description` |

- `streets`: `{ name: [q, …] }`, the streets in the tile with `name:etymology:wikidata`, and `people`:
  `{ q: { l, d, born, died, w, img } }` whom (or what) they're named after (not towns: an item with a
  population); `born` and `died` as `b` above. `streetAt`: `{ name: [[lat, lon], …] }` where they are:
  their ways' middles, 100 m apart at least, up to 8 a tile.
- `rivers`: `[{ n, q, kind, line }]`, rivers and canals (`kind: "canal"`) touching the tile, each way's
  line simplified to 20 m (as the routes' lines: 1e-5°, first point then differences); and `waters`:
  `{ q: { l, d, len, mouth, w } }`, length (km, P2043) and where it flows into (Both, P403).
- `waters` also have `to` (where the mouth flows on, as Both, up to the sea: Elbe → Nordsee) and `img`.
- `roads`: `[{ q, line }]`, the member ways of the Autobahnen', Bundesstraßen' and railway lines' route
  relations (a road's section without an item takes its ref's), 30 m simplified; and `routes`:
  `{ q: { kind, ref, n, d, len, b, x, w, img } }`: `road` or `railway`, the ref most of its sections
  have, the item's label, description, length (km), opened (`b`), the article's first sentences.
- `geology`: `{ lat, lon, dlat, dlon, rows, units }`, the GÜK250 (© BGR, Hannover, GeoNutzV; changed)
  over the tile: from its north-west corner, rows of `dlat` (0.0025°) and columns of `dlon` (0.004°),
  each row as runs `[unit, length, …]` (unit 1-based into `units`, 0 none); a unit: `rock`, `how`,
  `age` (Both), `since` (years ago it began). And `ice`: `[{ kind, line }]`, the `weichsel`, `saale`
  and `elster` glaciations' limits.
- `plants`: `[{ id, kind, name, meadow, trees, ha, line }]`, OSM's orchards and vineyards of 0.5 ha or
  more touching the tile: `orchard` or `vineyard`, a meadow orchard (1), `trees` as tagged, the area,
  the outline (15 m simplified); a vineyard's `wine`, its wine region (its nearest town's, as one of a town's `sp`).
- `tips`: `[{ id, k, ty, sub, n, lat, lon, q, x, a, hours, price, ci, co, ad, img, url, le }]`,
  Wikivoyage's listings in the tile (German and English guides, CC BY-SA; E5.1) with a few words, hours
  or a website, not on a sight: the group (`see`, `do`, `eat`, `drink`, `buy`, `sleep`, `nature`, `view`,
  `religion`, `health`, `go`, `other`: by its type, else its section or template), its type and
  subtypes (keys into index.json's `wvTypes` `{ key: [de, en] }` and `wvSub` `{ key: [de, en, group] }`:
  group 1 the price class, 2 stars, 3 and on facilities and cuisine), the name, the description and the guide's article (Both: the same place in both guides is one tip),
  hours and price (Both), check-in, check-out, the address, a picture (as `img`), the website, when it
  was last edited (`le`, "2021-05"). A tip on a sight is the sight's `v` (the same without `id`, `k`,
  `n`, `lat`, `lon`, `q`).
- `towns` also have `ev`: `[{ l, d, y, w, img, f }]` up to 5 events there (an item that is an occurrence,
  not a sight; by its P131, else the nearest town), the best known first; `days` an event's as
  `{ k: "event", md, y, t, f, e }` (`e` as one of `ev`).
- `days`: `[{ k, md, y, s, t, f, p }]`, dates to the day (Gregorian, from 1583; E5.1 on this day):
  `born` (a town's `t` person `p`, as `people`'s, with `f` their sitelinks), `built` (P571), `opened`
  (P1619), `gone` (P576), `event` (P585) of the sight `s` in the tile; `md` month × 100 + day, `y` the year.
- `towns` also have `old`: up to 4 old photos (as `img`, with `y` the year where Commons has it).
- E5.4: `towns` and `sights` also have `films` and `set`: `[{ l, y, k, w }]` up to 4 works shot there (P915)
  and set there (P840) with 5 or more sitelinks, the best known first: the title (Both), the year (P577),
  what it is (`film`, `series`, `episode`, `book`, `comic`, `song`, `music`, `album`, `game`, `play`,
  `opera`, `musical`; by its P31) and its articles. `towns` also `lived` and `died`: up to 4 people who
  lived (P551) or died (P20) there, not one born there (as `people`'s), and `sp`: `[{ n, k, t, gi, w? }]` its
  protected specialities (eAmbrosia, the EU's register; where each comes from: jobs/specialities.tsv, by
  the towns' P131 units): the name, `PDO`/`PGI`/`GI`, `food`/`wine`/`spirit`, the register's id, its
  Wikipedia article `{ de, en? }` (the table's `wiki`, English by its language link).
- `census`: `[[lat, lon, people, age, rent, owners, empty, built], …]`, Zensus 2022's square kilometres
  in the tile (© Destatis, dl-de/by-2-0): average age, net cold rent (€/m²), owners (%), empty homes
  (%), the decade most houses were built in (0 before 1919, 1 1919–1949, 2 1950s … 8 2010–2015, 9 2016
  on); `null` where the census keeps it back.
- `towns`: `[{ n, q, place, lat, lon, pop, first, d, img, born }]`, places with an item: population (P1082, the
  latest), first mentioned (P1249, else P571), a picture (P18), and up to 6 people born there (P19, three
  or more sitelinks, the best known first; each as `people`'s).

## The places' kinds: `pois/<build>/`

Written by `pois.py` (POIS.md P4): every object in Germany of a kind the map's places tab lists (iD's presets as
`src/poiPresets.json` matches them; trees left out), for the map and the tab across Germany. `<build>` is the
extract's timestamp (`202611262121`). Each file is gzipped JSON (`gzJson.ts` reads it either way) and never
changes; a new build is a new folder.

The grid: degrees from `lat0`, `lon0` (47.0, 5.4); level 0 cells 0.4° × 0.6° (~44 × 41 km), level 1 0.1° × 0.15°
(~11 km), level 2 0.025° × 0.0375° (~2.8 km), each split 4 × 4 into the next. A cell's `i` (north) and `j` (east):
`floor((lat − lat0) / dlat)`, `floor((lon − lon0) / dlon)`.

`meta.json`: `format` (2), `build`, `rows` (the kinds' preset ids in the order the files number them: a client maps
them to its own rows by id), `grid` (`lat0`, `lon0`, `levels`: `[dlat, dlon]` each, `q`), `places`, `counts` (per row).

`index.json.gz`: `{ k: { <row>: [i, j, n, lat, lon, …] } }`, the row's places in each level-0 cell: how many and
their mean position (4 decimals).

`c/<I>_<J>.json.gz`: a level-0 cell's `{ k: { <row>: [i, j, n, lat, lon, …] } }`, its level-2 cells (`i`, `j`
0–15 within it).

`p/<i>_<j>.json.gz` (format 2): a level-1 cell's places, `{ names: [...], k: { <row>: [ys, xs, names, ids] } }`, each
kind's in columns, sorted north: `ys` the steps north from the one before (the first from the cell's south edge),
`xs` from its west edge, both in `grid.q`ths of the cell (4095: ~2.7 m); `names` an index into `names` each (−1:
none); `ids` the OSM objects of the named ones only, in order: node id × 4, way × 4 + 1, relation × 4 + 2 (an area
at its largest outer ring's middle). (Format 1 had `[y, x, name, id, …]` at 0–65535 and every id: 206 MB.)

`names.pack` (POIS.md P6): every named place for the main search across Germany, but stops' positions, town signs
and hydrants, one of a name and kind within ~100 m. Filed under each word of the name (`search.ts words()`) but
generic ones and those in more than 1,000 names, unless the name has nothing rarer ("Freiwillige Feuerwehr Glindow"
under `glindow` only), by its first three letters, one more where a shard holds more than 4,000 (as
`search/streets.pack`). The shards one after another, each gzipped on its own, read by byte range: `{ t: [towns],
n: [names: 0 the one before again], k: [rows], y: [...], x: [...], w: [towns' indexes] }`, sorted by name, `y` and
`x` in 1e-4° from `lat0`, `lon0`; the town as the search's streets have it (the nearest town or village, nearer
for villages, and the district if that is nearer: "Glindow, Werder (Havel)"). `names.json.gz`: `{ dir: { <prefix>:
[offset, length] }, split: [prefixes filed one letter further] }`. 2.53 M names, 86 MB (build 202611262121-2).

`pois/index.json`: `{ build, format }`, the build in use, uploaded after its files.

## Rain model: `radar/model.bin`

Written by `rainmodel.py` after each ICON-D2 run (every 3 hours); read by the map (src/radar.ts, RADAR.md)
after the radar's two-hour nowcast (`radar/now.bin`, the Worker's; its layout in src/radarBundle.ts).

- bytes 0–3 `GRM1`, 4–7 `u32` little-endian: the header's length; the header, JSON:
  `{ format: 1, model: "ICON-D2", run, bounds: [west, north, east, south], size: [cols, rows], frames: [{ t, o, n }] }`
  (`t` the frame's time, ISO; `o`, `n` its offset after the header and length). Frames at 1, 2, 3 h after
  the run, every 15 minutes from 3:15 to 12 h, then hourly to 48 h (rainmodel.py STEPS); a reader takes
  their times, not a fixed step.
- Each frame: `cols × rows` bytes, rows from the north, zlib-deflated. A byte is the rain rate's value:
  0 dry (under 0.1 mm/h), else `1 + 40 log10(mm/h / 0.1)` rounded, to 255 (1 at 0.1 mm/h, 41 at 1, 81 at 10).
- The grid: regular in degrees, 0.02°, over 5.4–15.6° E, 47.0–55.3° N (510 × 415). Each pixel the nearest
  ICON cell's rain + snow + graupel rate (PRR_GSP + PRS_GSP + PRG_GSP).
- R2 metadata `run` (the run's directory name): a job finding it the latest skips.
