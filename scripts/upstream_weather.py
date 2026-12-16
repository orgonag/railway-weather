"""Model probes inside gross WSC basins. No routed or area-average runoff."""
import datetime as dt
import gzip
import json
import math
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlencode

from open_meteo import ForecastCooldown, get_json
from refresh_water_coverage import point_in_geometry

PLAN = Path(__file__).resolve().parents[1]/'data/sources/upstream-grid.json.gz'
FIELDS = dict(temperature_2m='°C', snow_depth_water_equivalent='mm', rain='mm', showers='mm')


def plan():
    with gzip.open(PLAN, 'rt') as f:
        return json.load(f)


def measurements(h, start, date):
    """Index start is local midnight. Test snow from 06 CST to 06 three days later."""
    def valid(values, n, low=0):
        return len(values) == n and all(type(v) in (int, float) and math.isfinite(v) and v >= low for v in values)
    rain, showers = (h[k][start+1:start+25] for k in ('rain', 'showers'))
    liquid = [round(a+b, 3) for a, b in zip(rain, showers)] if valid(rain, 24) and valid(showers, 24) else []
    warmth = h['temperature_2m'][start+7:start+79]
    snow = h['snow_depth_water_equivalent'][start+6:start+79:72]
    return dict(date=date, rainMm=round(math.fsum(liquid), 3) if liquid else None,
                peakRain1hMm=max(liquid, default=None),
                lossMm=round(snow[0]-snow[1], 4) if valid(snow, 2) else None,
                positiveDegreeDays=math.fsum(max(t, 0) for t in warmth)/24 if valid(warmth, 72, -100) else None)


def accepted(probe, row):
    x, y = row['longitude'], row['latitude']
    return (abs(x-probe['lon']) <= .13 and abs(y-probe['lat']) <= .13
            and (probe['mask'] is None or point_in_geometry((x, y), probe['mask'])))


def fetch(group, today, endpoint, model):
    probes = group['probes']
    query = urlencode(dict(latitude=','.join(str(p['lat']) for p in probes),
                           longitude=','.join(str(p['lon']) for p in probes),
                           hourly=','.join(FIELDS), models=model, timezone='America/Regina',
                           forecast_days=10, temperature_unit='celsius', precipitation_unit='mm'))
    rows = get_json(endpoint+'?'+query)
    if not isinstance(rows, list) or len(rows) != len(probes):
        raise ValueError('Upstream response count mismatch')
    start = dt.datetime.combine(today, dt.time())
    expected = [(start+dt.timedelta(hours=i)).isoformat(timespec='minutes') for i in range(240)]
    seen, cells = set(), []
    for i, (probe, row) in enumerate(zip(probes, rows)):
        h, units = row['hourly'], row['hourly_units']
        if (row.get('location_id', 0) != i or row.get('utc_offset_seconds') != -21600
                or row.get('timezone') != 'America/Regina' or h['time'] != expected
                or any(len(h[k]) != len(expected) or (units.get(k) != u and
                       any(v is not None for v in h[k])) for k, u in FIELDS.items())):
            raise ValueError('Unexpected upstream model grid, units or hours')
        xy = (row['longitude'], row['latitude'])
        if xy in seen or not accepted(probe, row):
            continue
        seen.add(xy)
        cells.append(dict(probe=i, lat=probe['lat'], lon=probe['lon'], gridLat=xy[1], gridLon=xy[0],
                          days=[measurements(h, j, expected[j][:10]) for j in range(0, 168, 24)]))
    return cells


def refresh(groups, today, endpoint, model):
    results, errors = [], []
    stopped = False
    for group in groups:
        item = {key: group[key] for key in ('id', 'name', 'stations', 'sites')}
        item.update(requested=len(group['probes']), model=model, cells=[], fetchedAt=None)
        results.append(item)
        if stopped or item['requested'] < 3:
            continue
        try:
            cells = fetch(group, today, endpoint, model)
            item.update(cells=cells, fetchedAt=dt.datetime.now(dt.timezone.utc).isoformat())
        except (TypeError, ValueError, KeyError, OSError) as exc:
            errors.append(group['id']+' upstream: '+str(exc))
            stopped = isinstance(exc, ForecastCooldown) or isinstance(exc, HTTPError) and exc.code == 429
        if not stopped:
            time.sleep(2)
    return results, errors
