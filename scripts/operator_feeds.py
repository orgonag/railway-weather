"""Validated feed refresh and per-source rollback for the operator dashboard."""
from dataclasses import dataclass
from datetime import date as calendar_date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from refresh_water_coverage import atomic_json, usable_gauge

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'public/data'
STATUS = 'feed-status.json'


@dataclass(frozen=True)
class Feed:
    label: str
    script: str
    outputs: tuple
    args: tuple = ()
    timeout: int = 240


FEEDS = {
    'warnings': Feed('Official warnings', 'refresh_warnings.py', ('warnings.json',)),
    'federalForecasts': Feed('ECCC area forecasts', 'refresh_official_forecasts.py', ('official-forecasts.json',)),
    'weather': Feed('Corridor forecasts', 'refresh_weather.py', ('weather.json',)),
    'temperatures': Feed('Station observations', 'refresh_temperature_observations.py', ('temperature-observations.json', 'temperature-history', 'temperature-forecast.json'), timeout=480),
    'outlooks': Feed('Station outlooks', 'refresh_temperature_forecast.py', ('temperature-forecast.json',)),
    'maps': Feed('Weather maps and radar', 'refresh_map_layers.py', ('map-layers.json',), ('--skip-snow',)),
    'snow': Feed('Basin snow water', 'refresh_map_layers.py', ('basin-snow.json',), ('--snow-only',)),
    'gauges': Feed('Stream gauges', 'refresh_water_coverage.py', ('gauges.json', 'water-coverage.json', 'hydrology.json', 'history'), ('--reuse-catalogue',), 900),
    'trackSnow': Feed('Track snow analysis', 'refresh_track_snow.py', ('track-snow.json',)),
    'regionSnow': Feed('Regional snow analysis', 'refresh_region_snow.py', ('region-snow.json',)),
    'stationSnow': Feed('Measured snow depth', 'refresh_station_snow.py', ('station-snow.json',), timeout=480),
    # Run the larger point request after other providers, sharing the Open-Meteo cooldown.
    'drainageWeek': Feed('Drainage track forecasts', 'refresh_drainage_week.py', ('drainage-week.json',), timeout=600),
}
FORECAST_FEEDS = {'weather', 'outlooks', 'drainageWeek'}
STATIC_BOUNDARIES = 'gauge-catchments.geojson'
DYNAMIC = {name for feed in FEEDS.values() for name in feed.outputs} | {STATIC_BOUNDARIES}


def utc():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def allowed(name):
    return name in DYNAMIC and '.' in name or bool(re.fullmatch(r'(?:history|temperature-history)/[A-Za-z0-9_-]+\.json', name))


def file_manifest(directory):
    files = {}
    for name in DYNAMIC:
        path = directory / name
        for item in sorted(path.glob('*.json')) if path.is_dir() else [path]:
            if item.is_file():
                key = item.relative_to(directory).as_posix()
                if not allowed(key):
                    raise ValueError(f'Unexpected data file: {key}')
                files[key] = digest(item.read_bytes())
    return files


def timestamp(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('Invalid feed timestamp')
    date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise ValueError('Unzoned feed timestamp')
    return date.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def newest(values):
    return max((timestamp(value) for value in values if value), default=None)


def content_status(key, payload):
    """Measure the underlying observation, analysis or acquisition date independently from our check time."""
    if not isinstance(payload, dict):
        raise ValueError('Invalid feed payload')
    errors = bool(payload.get('errors'))
    if key == 'warnings':
        if not isinstance(payload['alerts'], list) or len(payload['bounds']) != 4:
            raise ValueError('Invalid warning feed')
        return 'updated', timestamp(payload['fetchedAt']), 'bulletin check'
    if key == 'federalForecasts':
        fetched = timestamp(payload['fetchedAt'])
        issues = (timestamp(f.get('issuedAt')) for f in payload['forecasts'])
        date = max((issue for issue in issues if issue and issue <= fetched), default=None)
        if not date:
            raise ValueError('No dated ECCC area forecasts')
        return 'partial' if errors else 'updated', date, 'latest ECCC forecast issue'
    if key in FORECAST_FEEDS:
        values = payload['stations' if key == 'outlooks' else 'points'].values()
        date = newest(p.get('fetchedAt') for p in values)
        basis = 'forecast retrieval'
        if key == 'drainageWeek':
            if not date:
                raise ValueError('No dated drainage forecasts')
            # Optional model SWE has narrower coverage than the weather fields.
            errors = errors or any(day[field] is None for p in values for day in p['days']
                                   for field in ('highC', 'lowC', 'rainMm', 'snowfallCm', 'snowDepthCm', 'thawHours'))
    elif key in {'trackSnow', 'regionSnow'}:
        points = (payload['points'].values() if key == 'trackSnow' else
                  [*payload['regions'].values(), *payload['catchments'].values()])
        date = timestamp(payload['time'])
        if not date or not any(p['sweMm'] is not None for p in points):
            raise ValueError('No dated snow water analysis')
        errors = errors or any(p['sweMm'] is None or p['snowDepthCm'] is None for p in points)
        basis = 'CaLDAS analysis'
    elif key == 'stationSnow':
        # A climate day has no reported observation time. Keep the date as published.
        date = max((calendar_date.fromisoformat(s['date']).isoformat() for s in payload['stations']), default=None)
        if not date:
            raise ValueError('No measured snow depths')
        basis = 'latest station climate date'
    elif key == 'temperatures':
        stations = payload['stations']
        date = newest(s.get('observedAt') for s in stations)
        if not stations or all('retained dated observation after refresh failure' in s['quality'] or s['quality'].startswith('Observation unavailable:') for s in stations):
            raise ValueError('No station responded successfully')
        basis = 'latest station observation'
    elif key == 'maps':
        date = newest(p.get('fetchedAt', payload['fetchedAt']) for p in payload['products'].values() if p.get('status') == 'available')
        basis = 'map catalogue retrieval'
    elif key == 'snow':
        date = newest(b.get('time') for b in payload['basins'] if b.get('sweMm') is not None)
        basis = 'latest snow analysis'
    else:
        gauges = payload['gauges']
        if not gauges:
            raise ValueError('Empty gauge catalogue')
        date = newest(g.get('time') for g in gauges)
        errors = bool(payload.get('refreshErrors'))
        if payload.get('checkedStations') == 0:
            raise ValueError('No gauge source returned current observations or a valid empty response')
        basis = 'latest gauge observation'
    return 'partial' if errors else 'updated', date, basis


def reading_coverage(key, payload, checked_at):
    """Count per-location evidence at check time, independently of a successful download."""
    now = datetime.fromisoformat(checked_at)
    if key == 'temperatures':
        rows, clock, fields = payload['stations'], 'observedAt', ('temperatureC',)
    elif key == 'gauges':
        rows, clock, fields = payload['gauges'], 'time', ()
    elif key in FORECAST_FEEDS:
        rows = payload['stations' if key == 'outlooks' else 'points'].values()
        clock, fields = 'fetchedAt', ()
    else:
        return None
    counts = dict(current=0, stale=0, missing=0, retained=0, maxAgeHours=3 if key == 'temperatures' else 6)
    for row in rows:
        try:
            age = (now - datetime.fromisoformat(row.get(clock))).total_seconds()
        except (ValueError, TypeError):
            age = -1
        if (age < 0 or key == 'gauges' and not usable_gauge(row)
                or fields and not any(type(row.get(field)) in (int, float) for field in fields)):
            counts['missing'] += 1
        elif age > counts['maxAgeHours'] * 3600:
            counts['stale'] += 1
        elif row.get('retained') or 'retained dated observation' in row.get('quality', ''):
            counts['retained'] += 1
        else:
            counts['current'] += 1
    return counts


def trim_outlooks(path, stations):
    """Retire forecasts at moved/deleted stations before validating the updated roster."""
    if not path.exists():
        return False
    coords = {s['id']: (s['lat'], s['lon']) for s in stations}
    payload = json.loads(path.read_bytes())
    old = payload['stations']
    keep = {sid: p for sid, p in old.items() if sid in coords and
            (p.get('requestedLatitude'), p.get('requestedLongitude')) == coords[sid]}
    if keep != old:
        atomic_json(path, {**payload, 'stations':keep})
    return set(keep) != set(coords) or keep != old


def copy_outputs(source, dest, names):
    for name in names:
        path = source / name
        if path.is_dir():
            shutil.copytree(path, dest / name)
        elif path.exists():
            shutil.copy2(path, dest / name)


def basin_progress(before, after):
    # Basin-only recovery must not change the time attributed to the track forecast.
    prior = {b['id']: timestamp(b.get('fetchedAt')) for b in before.get('upstream', {}).get('basins', [])}
    return any((timestamp(b.get('fetchedAt')) or '') > (prior.get(b['id']) or '')
               for b in after.get('upstream', {}).get('basins', []))


def refresh_one(key, feed, data, previous, slow=False, execute=subprocess.run, validate=None, clock=utc):
    path = data / feed.outputs[0]
    args = list(feed.args)
    limit = feed.timeout * 2 if slow else feed.timeout
    if key == 'drainageWeek':
        args.extend(['--budget', str(limit)])
    if key == 'temperatures' and slow:
        args.append('--history')
    if key == 'gauges' and not slow:
        args.append('--current-only')
    with tempfile.TemporaryDirectory() as temp:
        backup = Path(temp)
        copy_outputs(data, backup, feed.outputs)
        state, date, basis = 'unavailable', None, None
        last_success = previous.get('lastSuccessAt')
        changed = False
        try:
            try:
                result = execute([sys.executable, str(ROOT/'scripts'/feed.script), *args],
                                 timeout=limit, check=False)
                code = result.returncode
            except subprocess.TimeoutExpired:
                if key != 'drainageWeek' or not validate:
                    raise
                # The child is stopped. Never ship a half-written temporary file.
                path.with_suffix(path.suffix + '.tmp').unlink(missing_ok=True)
                # The worker checkpoints each complete batch in the staging area.
                # Run the same progress and full validation checks as a partial exit.
                print('Drainage deadline reached. Checking the last complete batch.', flush=True)
                code = 1
            fresh = json.loads(path.read_bytes())
            state, date, basis = content_status(key, fresh)
            unchanged = (backup / path.name).exists() and path.read_bytes() == (backup / path.name).read_bytes()
            if code and (unchanged or key not in FORECAST_FEEDS or state != 'partial'):
                raise ValueError(f'Command exited {code}')
            if (backup / path.name).exists() and (key in {'drainageWeek', 'trackSnow', 'regionSnow', 'stationSnow'}
                                                  or key in FORECAST_FEEDS and state == 'partial'):
                prior = json.loads((backup / path.name).read_bytes())
                old_date = content_status(key, prior)[1]
                if old_date and (not date or date < old_date):
                    raise ValueError('Source date regressed')
                if (key in FORECAST_FEEDS and state == 'partial' and date == old_date
                        and not (key == 'drainageWeek' and basin_progress(prior, fresh))):
                    raise ValueError('No newly acquired forecasts in partial response')
            if key == 'temperatures':
                changed = trim_outlooks(data/'temperature-forecast.json', json.loads(path.read_bytes())['stations'])
            if validate:
                validate()
            if state in {'updated', 'partial'}:
                last_success = clock()
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, subprocess.SubprocessError) as error:
            print(f'{key}: retaining previous validated data ({error})', flush=True)
            for name in feed.outputs:
                target = data / name
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink(missing_ok=True)
            copy_outputs(backup, data, feed.outputs)
            state, date, basis = 'unavailable', None, None
            if path.exists():
                try:
                    old_state, date, basis = content_status(key, json.loads(path.read_bytes()))
                    if old_state != 'unavailable':
                        state = 'retained'
                except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                    # An explicitly empty bootstrap feed can have no usable records yet.
                    pass
    record = dict(label=feed.label, state=state, checkedAt=clock(), lastSuccessAt=last_success,
                  dataAt=date, dataTimeBasis=basis, expectedIntervalHours=3)
    if state != 'unavailable':
        payload = json.loads(path.read_bytes())
        if key in ('gauges','temperatures'):
            # Report a failed check to open tabs without re-dating saved observations.
            payload['checkedAt'] = record['checkedAt']
            if state == 'retained':
                for row in payload['gauges' if key == 'gauges' else 'stations']:
                    row['retained'] = True
                    if key == 'gauges':
                        row['flowWindow'] = None
            elif changed:
                record['outlooksChanged'] = True
            atomic_json(path, payload)
        if key == 'drainageWeek' and payload.get('errors'):
            record['retryPending'] = True
        coverage = reading_coverage(key, payload, record['checkedAt'])
        if coverage:
            record['coverage'] = coverage
            if state == 'updated' and any(coverage[k] for k in ('missing', 'stale', 'retained')):
                record['state'] = 'partial'
    print(f"{key}: {record['state']}, source date {date}", flush=True)
    return record
