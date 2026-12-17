#!/usr/bin/env python3
"""
The rain radar's longer forecast (RADAR.md): DWD's ICON-D2 (2.2 km over Germany, a run every 3 hours to
+48 h) as frames of rain rate (every 15 minutes for the hours next, then hourly), on a regular grid over Germany, for the map's slider after the
radar's two-hour nowcast. One file on R2, radar/model.bin (FORMAT.md), rewritten each run.

Rain rate: the grid-scale rain, snow and graupel rates (PRR_GSP + PRS_GSP + PRG_GSP, kg m-2 s-1, at the
step's time, as the radar's), in mm/h. ICON-D2 permits convection at 2.2 km, so they are nearly all of it.
Its grid is triangles (an unstructured grid, CLAT/CLON): each pixel takes its nearest cell.

  python rainmodel.py --out out                # the latest complete run, into out/model.bin
  python rainmodel.py --out out --upload       # ... and to R2 (R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET)
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import random
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

import numpy as np

BASE = 'https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p'
RATES = ['PRR_GSP', 'PRS_GSP', 'PRG_GSP']
# the frames (minutes after the run): every 15 minutes from 3 h to 12 h, hourly else, to 48 h (the
# user 2026-12-17: "slightly more fine-grained for the upcoming hours"). The site shows them after the
# radar's nowcast, which ends 3-5 h after the run it's shown with (published ~1.2 h after the run, used
# 3 h): 15 minutes from there to some 6 h after now. The first hours kept hourly for a site without radar.
STEPS = [60, 120, 180] + list(range(195, 721, 15)) + list(range(780, 48 * 60 + 1, 60))
# the grid: Germany and a margin, 0.02° (some 2.2 km north-south, 1.4 east-west)
WEST, EAST, SOUTH, NORTH, D = 5.4, 15.6, 47.0, 55.3, 0.02
COLS, ROWS = round((EAST - WEST) / D), round((NORTH - SOUTH) / D)
KEY = 'radar/model.bin'
UA = 'gota-rainmodel-job'


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def value(mm_h: np.ndarray) -> np.ndarray:
    """The map's rain value (src/radarBundle.ts rainValue): 0 dry (under 0.1 mm/h), else 1 + 40 log10(mm/h / 0.1), to 255."""
    v = np.zeros(mm_h.shape, np.uint8)
    wet = mm_h >= 0.1
    v[wet] = np.clip(np.round(1 + 40 * np.log10(mm_h[wet] / 0.1)), 1, 255).astype(np.uint8)
    return v


def fetch(url: str, patience: float = 300) -> bytes:
    """A file, tried again on errors (not a 404) for up to `patience` seconds."""
    deadline, attempt, last = time.monotonic() + patience, 0, None
    while True:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': UA}), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = f'HTTP {e.code}'
            if e.code == 404:
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = str(e)
        attempt += 1
        wait = min(30, 2**attempt) * (0.5 + random.random())
        if time.monotonic() + wait > deadline:
            break
        time.sleep(wait)
    raise RuntimeError(f'{url}: {last}')


def step_url(param: str, run: str, step_min: int) -> str:
    return f'{BASE}/{param}/r/{urllib.parse.quote(run)}/s/PT{step_min // 60:03d}H{step_min % 60:02d}M.grib2'


def latest_run() -> str:
    """The newest run whose last step of every rate is out (its directory names, 2026-12-17T06:00)."""
    # (the listing's links encode the colon: 2026-12-17T06%3A00/)
    listing = urllib.parse.unquote(fetch(f'{BASE}/{RATES[0]}/r/').decode())
    runs = sorted(set(re.findall(r'href="(\d{4}-\d\d-\d\dT\d\d:\d\d)/"', listing)), reverse=True)
    for run in runs[:4]:
        try:
            for p in RATES:
                urllib.request.urlopen(urllib.request.Request(step_url(p, run, STEPS[-1]), method='HEAD', headers={'User-Agent': UA}), timeout=30).close()
            return run
        except urllib.error.HTTPError:
            continue
    raise RuntimeError('no complete ICON-D2 run')


def values(grib: bytes) -> np.ndarray:
    import eccodes

    gid = eccodes.codes_new_from_message(grib)
    try:
        v = eccodes.codes_get_values(gid).astype(np.float64)
        if eccodes.codes_get(gid, 'bitmapPresent'):
            v[v == eccodes.codes_get(gid, 'missingValue')] = 0
        return v
    finally:
        eccodes.codes_release(gid)


def nearest(run: str) -> np.ndarray:
    """Each pixel's nearest ICON cell (rows from the north), by the cells' centres (CLAT/CLON, radians)."""
    from scipy.spatial import cKDTree

    lat, lon = (values(fetch(f'{BASE}/{p}/r/{urllib.parse.quote(run)}/s/PT000H00M.grib2')) for p in ('CLAT', 'CLON'))
    if np.abs(lat).max() < 3.2:  # radians
        lat, lon = np.degrees(lat), np.degrees(lon)
    xyz = lambda la, lo: np.stack([np.cos(np.radians(la)) * np.cos(np.radians(lo)), np.cos(np.radians(la)) * np.sin(np.radians(lo)), np.sin(np.radians(la))], -1)
    plat = NORTH - (np.arange(ROWS) + 0.5) * D
    plon = WEST + (np.arange(COLS) + 0.5) * D
    glon, glat = np.meshgrid(plon, plat)
    _, idx = cKDTree(xyz(lat, lon)).query(xyz(glat.ravel(), glon.ravel()))
    return idx.astype(np.int64)


def build(run: str) -> tuple[bytes, dict]:
    log('run', run)
    idx = nearest(run)
    t0 = dt.datetime.strptime(run, '%Y-%m-%dT%H:%M').replace(tzinfo=dt.timezone.utc)

    def frame(step: int) -> bytes:
        rate = sum(values(fetch(step_url(p, run, step))) for p in RATES) * 3600
        return zlib.compress(value(rate[idx]).tobytes(), 9)

    with cf.ThreadPoolExecutor(8) as pool:
        frames = list(pool.map(frame, STEPS))
    o, entries = 0, []
    for s, f in zip(STEPS, frames):
        entries.append({'t': (t0 + dt.timedelta(minutes=s)).strftime('%Y-%m-%dT%H:%M:%S.000Z'), 'o': o, 'n': len(f)})
        o += len(f)
    header = {'format': 1, 'model': 'ICON-D2', 'run': t0.strftime('%Y-%m-%dT%H:%M:%S.000Z'), 'bounds': [WEST, NORTH, EAST, SOUTH], 'size': [COLS, ROWS], 'frames': entries}
    h = json.dumps(header).encode()
    out = b'GRM1' + struct.pack('<I', len(h)) + h + b''.join(frames)
    log('frames', len(frames), len(out) // 1024, 'KB')
    return out, header


def r2():
    import boto3

    s3 = boto3.client(
        's3',
        endpoint_url=f'https://{os.environ["R2_ACCOUNT_ID"]}.r2.cloudflarestorage.com',
        aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],
        aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'],
        region_name='auto',
    )
    return s3, os.environ.get('R2_BUCKET', 'world-data')


def published() -> str | None:
    s3, bucket = r2()
    try:
        return s3.head_object(Bucket=bucket, Key=KEY)['Metadata'].get('run')
    except s3.exceptions.ClientError:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='out')
    ap.add_argument('--run', help='2026-12-17T06:00 (default: the latest complete)')
    ap.add_argument('--upload', action='store_true')
    a = ap.parse_args()
    run = a.run or latest_run()
    if a.upload and not a.run and published() == run:
        log('run', run, 'is published already')
        return
    data, header = build(run)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, 'model.bin'), 'wb') as fh:
        fh.write(data)
    if a.upload:
        s3, bucket = r2()
        s3.put_object(Bucket=bucket, Key=KEY, Body=data, ContentType='application/octet-stream', CacheControl='public, max-age=300', Metadata={'run': run})
        log('uploaded', KEY, header['run'])


if __name__ == '__main__':
    main()
