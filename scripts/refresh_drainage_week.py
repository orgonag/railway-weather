#!/usr/bin/env python3
"""Modelled drainage context for seven prior and seven current/next Regina days."""
import argparse
from collections import deque
import datetime as dt
from http.client import HTTPException
import json
import math
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlencode

import upstream_weather
from open_meteo import DRAINAGE_TIMEOUT, ForecastCooldown, get_json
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
    response = get_json(ENDPOINT + '?' + query, timeout=DRAINAGE_TIMEOUT, retry=False)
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


def this_cycle(row, started):
    """Successful work from this three-hour UTC window can be reused on a retry."""
    if not row or not row.get('fetchedAt') or row.get('model') != MODEL:
        return False
    when = dt.datetime.fromisoformat(row['fetchedAt'])
    return when <= started and when.timestamp() // 10800 == started.timestamp() // 10800


def main(budget=600):
    # Leave room for a final atomic write before the parent enforces its hard limit.
    deadline = time.monotonic() + budget - 5
    started = dt.datetime.now(dt.timezone.utc)
    network = json.loads((DATA / 'network.json').read_text())
    points = locations(network, include_structures=False)
    sampling = upstream_weather.plan() if 'tracks' in network else dict(extra=[], basins=[])
    points.extend(sampling['extra'])
    output = DATA / 'drainage-week.json'
    prior = json.loads(output.read_text()) if output.exists() else {}
    retry = bool(prior.get('errors'))
    # A failed point can keep its own timestamp only at its original coordinates.
    saved = {p['id']: prev for p in points if (prev := prior.get('points', {}).get(p['id']))
             and (prev.get('lat'), prev.get('lon')) == (p['lat'], p['lon'])}
    pending = [p for p in points if not (retry and this_cycle(saved.get(p['id']), started))]
    if len(pending) > BATCH_SIZE:
        pending.sort(key=lambda p: saved.get(p['id'], {}).get('fetchedAt') or '')
    jobs = [('track', pending[i:i+BATCH_SIZE]) for i in range(0, len(pending), BATCH_SIZE)]

    # Always publish the ordered basin roster. Missing groups have no cells or votes.
    old = {b['id']: b for b in prior.get('upstream', {}).get('basins', [])}
    basins = {}
    for group in sampling['basins']:
        key = group['id']
        meta = {k: group[k] for k in ('id', 'name', 'stations', 'sites')}
        meta.update(requested=len(group['probes']), model=MODEL)
        previous = old.get(key)
        if (retry and this_cycle(previous, started)
                and all(previous.get(k) == v for k, v in meta.items())):
            basins[key] = previous
        else:
            basins[key] = dict(meta, cells=[], fetchedAt=None)
    for group in sorted(sampling['basins'], key=lambda g: old.get(g['id'], {}).get('fetchedAt') or ''):
        if basins[group['id']]['fetchedAt'] is None:
            jobs.append(('basin', group))

    errors = []
    updated_points = updated_basins = 0

    def save(issues):
        atomic_json(output, dict(
            pointScope='track', source='Open-Meteo Forecast API · modelled hourly weather at track samples and added track points',
            upstream=dict(extra=sampling['extra'], basins=list(basins.values()), source=sampling.get('source')),
            fetchedAt=dt.datetime.now(dt.timezone.utc).isoformat(), points=saved, errors=issues))

    # First give every location a turn. Transient failures move to the back,
    # with a short pause before each retry pass and the same overall deadline.
    queue = deque((i, 0) for i in range(len(jobs)))
    previous_pass = 0
    while queue:
        index, attempt = queue.popleft()
        kind, job = jobs[index]
        delay = 2 if index or attempt else 0
        if attempt > previous_pass:
            delay = 5 * attempt
        previous_pass = attempt
        if time.monotonic() + DRAINAGE_TIMEOUT + delay >= deadline:
            errors.append(f'Time budget reached with {len(queue)+1} batches pending')
            break
        if delay:
            time.sleep(delay)
        today = dt.datetime.now(CST).date()
        try:
            if kind == 'track':
                result = batch(job, today)
            else:
                if len(job['probes']) < 3:
                    raise ValueError('Insufficient basin probes')
                result = upstream_weather.fetch(job, today, ENDPOINT, MODEL)
            acquired = dt.datetime.now(dt.timezone.utc)
            if acquired.astimezone(CST).date() != today:
                raise ValueError('Local date changed during request')
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, OSError, HTTPException) as exc:
            reason = type(getattr(exc, 'reason', exc)).__name__
            stop = isinstance(exc, ForecastCooldown)
            transient = isinstance(exc, (OSError, HTTPException))
            if isinstance(exc, HTTPError):
                reason = f'HTTP {exc.code}'
                stop = exc.code == 429 or bool(exc.headers and exc.headers.get('Retry-After'))
                transient = exc.code in (408, 502, 503, 504)
            message = f'{kind} batch {index+1}/{len(jobs)}, attempt {attempt+1}: {reason}'
            print(message, flush=True)
            if stop:
                errors.append(message)
                break
            if transient and attempt < 2:
                queue.append((index, attempt + 1))
            else:
                errors.append(message)
            continue
        if kind == 'track':
            saved.update(result)
            updated_points += len(result)
        else:
            basins[job['id']].update(cells=result, fetchedAt=acquired.isoformat())
            updated_basins += 1
        # A worker killed during a later request leaves this complete file for validation.
        if saved and queue:
            save([*errors, 'Refresh interrupted before all batches finished'])
    if not saved or not (updated_points or updated_basins):
        raise RuntimeError('No drainage updates. Prior file retained. ' + ' '.join(errors))
    save(errors)
    print(f'Updated {updated_points} track points and {updated_basins} basins. {len(errors)} issues.')
    if errors:
        raise SystemExit(1)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--budget', type=int, default=600)
    main(parser.parse_args().budget)
