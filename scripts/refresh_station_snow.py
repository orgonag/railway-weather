#!/usr/bin/env python3
"""Acquire measured daily snow depth for stations within 75 km of mapped track.

The ECCC climate day is retained as a date. SNOW_ON_GROUND is depth in cm
(https://climate.weather.gc.ca/glossary_e.html), distinct from daily snowfall and SWE.
"""
import datetime as dt
import json
import re
import time
from urllib.error import URLError
from zoneinfo import ZoneInfo

from refresh_temperature_observations import (
    DATA, RADIUS_KM, coordinates, fetch_json, finite, query, scope_bbox,
)
from refresh_water_coverage import atomic_json, distance_km, rail_segments

COLLECTION = 'https://api.weather.gc.ca/collections/climate-daily'
FIELDS = 'CLIMATE_IDENTIFIER,STATION_NAME,LOCAL_DATE,SNOW_ON_GROUND,SNOW_ON_GROUND_FLAG'
PAGE_SIZE = 1000
MAX_PAGES = 12
WINDOW_DAYS = 7


def observations(bbox, start, end):
    """Read the bounded query in full. A partial download must not replace the last file."""
    offset = 0
    total = None
    seen = set()
    for _ in range(MAX_PAGES):
        url = query(COLLECTION + '/items', f='json', bbox=bbox, properties=FIELDS,
                    datetime=f'{start}/{end}', offset=offset, limit=PAGE_SIZE)
        try:
            page, _ = fetch_json(url, allow_next=True)
        except (TimeoutError, URLError) as error:
            if not isinstance(getattr(error, 'reason', error), TimeoutError):
                raise
            # Retry the same page once. Counts and duplicate detection still cover the full query.
            time.sleep(2)
            page, _ = fetch_json(url, allow_next=True)
        if total is None:
            total = page.get('numberMatched')
        rows = page['features']
        if (type(total) is not int or total < 0 or total > PAGE_SIZE * MAX_PAGES
                or page.get('numberMatched') != total or not isinstance(rows, list)
                or page.get('numberReturned') != len(rows) or len(rows) > PAGE_SIZE
                or offset + len(rows) > total):
            raise ValueError('Inconsistent ECCC daily observation counts')
        for row in rows:
            if not row.get('id') or row['id'] in seen:
                raise ValueError('Missing or duplicate daily record identifier')
            seen.add(row['id'])
            yield row
        offset += len(rows)
        if offset == total:
            return
        if not rows:
            break
    raise ValueError('Incomplete ECCC daily observation response')


def stations(rows, segments, start, end):
    latest = {}
    for row in rows:
        p = row['properties']
        depth = p['SNOW_ON_GROUND']
        # Trace, estimated and all other flagged values are withheld. Genuine zeroes remain.
        if (p['SNOW_ON_GROUND_FLAG'] not in (None, '') or not finite(depth)
                or depth < 0 or not float(depth).is_integer()):
            continue
        station_id, name = p['CLIMATE_IDENTIFIER'], p['STATION_NAME']
        stamp = p['LOCAL_DATE']
        if (not isinstance(station_id, str) or not re.fullmatch(r'[a-zA-Z0-9]{5,12}', station_id)
                or not isinstance(name, str) or not name.strip()
                or not isinstance(stamp, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}(?: 00:00:00)?', stamp)):
            raise ValueError('Invalid ECCC snow station or date')
        day = dt.date.fromisoformat(stamp[:10])
        if not start <= day <= end:
            continue
        if row['id'] != f'{station_id}.{day.year}.{day.month}.{day.day}':
            raise ValueError('Daily record does not match the station and date')
        lon, lat = coordinates(row)
        candidate = {'id': station_id, 'name': name.strip(), 'lat': lat, 'lon': lon,
                     'date': day.isoformat(), 'snowDepthCm': depth,
                     'sourceUrl': f"{COLLECTION}/items/{row['id']}?f=html"}
        old = latest.get(station_id)
        if old and old['date'] == candidate['date'] and old != candidate:
            raise ValueError('Conflicting daily depth measurements')
        if not old or old['date'] < candidate['date']:
            latest[station_id] = candidate
    return [item for _, item in sorted(latest.items())
            if distance_km([item['lon'], item['lat']], segments) <= RADIUS_KM]


def refresh():
    segments = rail_segments(json.loads((DATA / 'network.json').read_text()))
    end = dt.datetime.now(ZoneInfo('America/Regina')).date()
    start = end - dt.timedelta(days=WINDOW_DAYS - 1)
    selected = stations(observations(scope_bbox(segments), start, end), segments, start, end)
    if not selected:
        raise ValueError('No recent, unflagged snow depths near the mapped railway')
    result = {'fetchedAt': dt.datetime.now(dt.timezone.utc).isoformat(),
              'sourceUrl': COLLECTION + '?f=html', 'stations': selected, 'errors': []}
    atomic_json(DATA / 'station-snow.json', result)
    print(f'{len(selected)} measured snow depths within {RADIUS_KM} km of track, {start} through {end}')


if __name__ == '__main__':
    refresh()
