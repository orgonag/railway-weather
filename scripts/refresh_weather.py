"""Refresh Open-Meteo corridor point forecasts using bounded sequential requests."""
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from open_meteo import ForecastCooldown, get_json

from refresh_water_coverage import atomic_json

DATA = Path(__file__).resolve().parents[1] / 'public/data'
HOURLY = 'temperature_2m,precipitation,rain,showers,snow_depth,snowfall,weather_code,precipitation_probability,wind_speed_10m,wind_gusts_10m,wind_direction_10m,soil_temperature_0cm,soil_moisture_0_to_1cm'


def batch(samples):
    query = urlencode(dict(latitude=','.join(str(s['lat']) for s in samples),
                           longitude=','.join(str(s['lon']) for s in samples),
                           hourly=HOURLY, current='temperature_2m,precipitation,weather_code,wind_speed_10m,wind_gusts_10m',
                           past_days=1, forecast_days=5, timezone='GMT', wind_speed_unit='kmh'))
    result = get_json('https://api.open-meteo.com/v1/forecast?' + query)
    rows = result if isinstance(result, list) else [result]
    if len(rows) != len(samples):
        raise ValueError('Weather response count mismatch')
    stamp = datetime.now(timezone.utc).isoformat()
    points = {}
    for sample, row in zip(samples, rows):
        if row.get('utc_offset_seconds') != 0 or abs(row['latitude'] - sample['lat']) > 1 or abs(row['longitude'] - sample['lon']) > 1:
            raise ValueError('Unexpected point coordinates or time zone')
        hours = row['hourly']
        if not hours['time'] or not all(len(hours[key]) == len(hours['time']) for key in HOURLY.split(',')):
            raise ValueError('Incomplete hourly forecast arrays')
        points[sample['id']] = dict(sampleId=sample['id'], fetchedAt=stamp, latitude=row['latitude'],
                                    longitude=row['longitude'], current=row.get('current'), hourly=hours)
    return points


def main():
    samples = json.loads((DATA / 'network.json').read_text())['samples']
    output = DATA / 'weather.json'
    previous = json.loads(output.read_text())['points'] if output.exists() else {}
    updates, errors = {}, []
    for index in range(0, len(samples), 10):
        try:
            updates.update(batch(samples[index:index + 10]))
        except (ValueError, KeyError, OSError) as exc:
            errors.append(f'Batch {index // 10 + 1}: {exc}')
            if isinstance(exc, ForecastCooldown) or isinstance(exc, HTTPError) and exc.code == 429:
                break
        if index + 10 < len(samples):
            time.sleep(2)
    if not updates:
        raise RuntimeError('No forecasts fetched; dated snapshot retained. ' + ' '.join(errors))
    atomic_json(output, dict(fetchedAt=datetime.now(timezone.utc).isoformat(),
                             source='Open-Meteo Forecast API; modelled conditions and forecasts, not station observations',
                             points={**previous, **updates}, errors=errors))
    print(f'Updated {len(updates)}/{len(samples)} corridor forecasts; {len(errors)} errors.')
    if errors:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
