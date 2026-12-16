#!/usr/bin/env python3
"""Modelled drainage context for seven prior and seven current/next Regina days."""
import datetime as dt
import json
import math
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlencode

import upstream_weather
from open_meteo import ForecastCooldown, get_json
from refresh_water_coverage import atomic_json

DATA = Path(__file__).resolve().parents[1] / 'public/data'
ENDPOINT = 'https://api.open-meteo.com/v1/forecast'
CST = dt.timezone(dt.timedelta(hours=-6))
UNITS = {'temperature_2m': '°C', 'rain': 'mm', 'showers': 'mm', 'snowfall': 'cm',
         'snow_depth': 'm', 'snow_depth_water_equivalent': 'mm'}
BATCH_SIZE = 10
# Request a consistent model for the full snow-water time series. The default blend
# omits the field at many Prairie samples. Never difference this against CaLDAS.
MODEL = 'ecmwf_ifs'


def numeric(value):
    return type(value) in (float, int) and math.isfinite(value)


def structure_point(geometry):
    """Take the mapped point or the halfway distance along this structure alone."""
    coords = geometry['coordinates']
    if geometry['type'] == 'Point':
        return coords
    if geometry['type'] != 'LineString' or len(coords) < 2:
        raise ValueError('Expected a structure point or line')
    # Local equirectangular distance, as in the corridor gauge catalogue.
    lengths = [math.hypot((x2-x1)*math.cos(math.radians((y1+y2)/2)), y2-y1)
               for (x1, y1), (x2, y2) in zip(coords, coords[1:])]
    remaining = sum(lengths) / 2
    for a, b, length in zip(coords, coords[1:], lengths):
        if length > 0 and remaining <= length:
            return [round(x + (y-x)*remaining/length, 6) for x, y in zip(a, b)]
        remaining -= length
    raise ValueError('Empty structure length')


def locations(network, *, include_structures=True):
    points = [{k: sample[k] for k in ('id', 'lat', 'lon')} for sample in network['samples']]
    features = network['assets']['features'] if include_structures else ()
    for feature in features:
        props = feature['properties']
        if props['kind'] in ('bridge', 'culvert'):
            lon, lat = structure_point(feature['geometry'])
            points.append(dict(id=props['id'], lat=lat, lon=lon))
    if len({p['id'] for p in points}) != len(points):
        raise ValueError('Duplicate drainage location ID')
    for p in points:
        if not (numeric(p['lat']) and -90 <= p['lat'] <= 90 and numeric(p['lon']) and -180 <= p['lon'] <= 180):
            raise ValueError('Invalid drainage coordinates')
    return points


def interval_total(*series):
    if any(len(values) != 24 or None in values for values in series):
        return None
    return round(sum(sum(values) for values in series), 3)


def rain_summary(rain, showers, ends):
    """First maximum combined liquid interval. A dry day has no event time."""
    total = interval_total(rain, showers)
    if total is None:
        return None, None, None
    hourly = [round(r + s, 3) for r, s in zip(rain, showers)]
    peak = max(hourly)
    if not peak:
        return total, 0, None
    end = dt.datetime.fromisoformat(ends[hourly.index(peak)]).replace(tzinfo=CST)
    return total, peak, end.isoformat()


def daily_values(row, today):
    if row.get('timezone') != 'America/Regina' or row.get('utc_offset_seconds') != -21600:
        raise ValueError('Invalid drainage time zone')
    data, units = row['hourly'], row['hourly_units']
    start = dt.datetime.combine(today - dt.timedelta(days=7), dt.time())
    times = data['time']
    # Request day eight for the last interval ending at midnight after day seven.
    if (units.get('time') != 'iso8601' or not isinstance(times, list) or not 337 <= len(times) <= 360
            or any(t != (start + dt.timedelta(hours=i)).isoformat(timespec='minutes')
                   for i, t in enumerate(times))):
        raise ValueError('Expected uninterrupted Regina hours including the final midnight')
    for name, unit in UNITS.items():
        values = data[name]
        if not isinstance(values, list) or len(values) != len(times):
            raise ValueError(f'Invalid series length for {name}')
        # Open-Meteo reports "undefined" for an unavailable model field.
        if units.get(name) == 'undefined' and all(value is None for value in values):
            continue
        if units.get(name) != unit or any(
                v is not None and (not numeric(v) or (name != 'temperature_2m' and v < 0))
                for v in values):
            raise ValueError(f'Invalid units or values for {name}')
    days = []
    for i in range(0, 14*24, 24):
        temperatures = data['temperature_2m'][i:i+24]
        complete = None not in temperatures
        # Amounts are sums over the preceding hour. Depth and SWE are midnight states.
        intervals = slice(i+1, i+25)
        rain, peak, peak_end = rain_summary(data['rain'][intervals], data['showers'][intervals], times[intervals])
        depth = data['snow_depth'][i]
        days.append(dict(
            date=times[i][:10],
            highC=max(temperatures) if complete else None,
            lowC=min(temperatures) if complete else None,
            meanC=round(math.fsum(temperatures)/24, 3) if complete else None,
            positiveDegreeDays=round(math.fsum(max(0, v) for v in temperatures)/24, 6) if complete else None,
            thawHours=sum(v > 0 for v in temperatures) if complete else None,
            rainMm=rain, peakRain1hMm=peak, peakRain1hEnd=peak_end,
            snowfallCm=interval_total(data['snowfall'][intervals]),
            snowDepthCm=round(depth*100, 3) if depth is not None else None,
            sweMm=data['snow_depth_water_equivalent'][i],
            endSweMm=data['snow_depth_water_equivalent'][i+24]))
    return days


def batch(points, today):
    query = urlencode(dict(latitude=','.join(str(p['lat']) for p in points),
                           longitude=','.join(str(p['lon']) for p in points),
                           hourly=','.join(UNITS), models=MODEL, timezone='America/Regina', past_days=7,
                           forecast_days=8, temperature_unit='celsius', precipitation_unit='mm'))
    response = get_json(ENDPOINT + '?' + query)
    fetched = dt.datetime.now(dt.timezone.utc).isoformat()
    rows = response if isinstance(response, list) else [response]
    if len(rows) != len(points):
        raise ValueError('Drainage response count mismatch')
    result = {}
    for i, (p, row) in enumerate(zip(points, rows)):
        lat, lon = row['latitude'], row['longitude']
        if (row.get('location_id', 0) != i or not numeric(lat) or not numeric(lon)
                or abs(lat-p['lat']) > 1 or abs(lon-p['lon']) > 1):
            raise ValueError('Drainage grid location mismatch')
        result[p['id']] = dict(lat=p['lat'], lon=p['lon'], gridLat=lat, gridLon=lon,
                               model=MODEL, fetchedAt=fetched, days=daily_values(row, today))
    return result


def main():
    network = json.loads((DATA / 'network.json').read_text())
    points = locations(network, include_structures=False)
    sampling = upstream_weather.plan() if 'tracks' in network else dict(extra=[], basins=[])
    points.extend(sampling['extra'])
    output = DATA / 'drainage-week.json'
    prior = json.loads(output.read_text())['points'] if output.exists() else {}
    today = dt.datetime.now(CST).date()
    updates, errors = {}, []
    for i in range(0, len(points), BATCH_SIZE):
        try:
            updates.update(batch(points[i:i+BATCH_SIZE], today))
        except (ValueError, KeyError, TypeError, OSError) as exc:
            errors.append(f'Batch {i//BATCH_SIZE+1}: {exc}')
            if isinstance(exc, ForecastCooldown) or isinstance(exc, HTTPError) and exc.code == 429:
                break
        if i + BATCH_SIZE < len(points):
            time.sleep(2)
    if not updates:
        raise RuntimeError('No drainage points fetched. Prior file retained. ' + ' '.join(errors))
    # Keep a failed point only at its original location with its original retrieval time.
    retained = {p['id']: prev for p in points if (prev := prior.get(p['id']))
                and (prev.get('lat'), prev.get('lon')) == (p['lat'], p['lon'])}
    # Missing basin batches never inherit a current timestamp or an old vote.
    basins, issues = upstream_weather.refresh(sampling['basins'], today, ENDPOINT, MODEL) if not errors else ([], [])
    errors.extend(issues)
    atomic_json(output, dict(
        pointScope='track',
        upstream=dict(extra=sampling['extra'], basins=basins, source=sampling.get('source')),
        source='Open-Meteo Forecast API · modelled hourly weather at track samples and added track points',
        fetchedAt=dt.datetime.now(dt.timezone.utc).isoformat(),
        points={**retained, **updates}, errors=errors))
    print(f'Updated {len(updates)}/{len(points)} drainage points. {len(errors)} failed batches.')
    if errors:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
