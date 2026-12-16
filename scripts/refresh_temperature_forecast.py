#!/usr/bin/env python3
"""Cache Regina calendar-day forecasts and hourly weather at observing stations."""
import datetime as dt
import json
import math
from pathlib import Path
import urllib.parse
from urllib.error import HTTPError
from open_meteo import ForecastCooldown, get_json
from refresh_water_coverage import atomic_json

DATA = Path(__file__).resolve().parents[1] / 'public/data'
ENDPOINT = 'https://api.open-meteo.com/v1/forecast'
CST = dt.timezone(dt.timedelta(hours=-6))
DAILY_UNITS = {'temperature_2m_max': '°C', 'temperature_2m_min': '°C', 'rain_sum': 'mm',
               'showers_sum': 'mm', 'snowfall_sum': 'cm', 'weather_code': 'wmo code'}

HOURLY_WEATHER = {'rain': ('rainMm', 'mm'), 'showers': ('rainMm', 'mm'),
                  'snowfall': ('snowfallCm', 'cm'), 'weather_code': ('weatherCode', 'wmo code'),
                  'wind_gusts_10m': ('gustKmh', 'km/h'), 'wind_speed_10m': ('windKmh', 'km/h')}


def numeric(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def validate_hourly_series(field, values, count):
    if not isinstance(values, list) or len(values) != count:
        raise ValueError(f'Invalid hourly series length: {field}')
    for value in values:
        if value is None:
            continue
        if not numeric(value) or value < 0:
            raise ValueError(f'Invalid hourly value: {field}')
        if field == 'weatherCode' and (value != int(value) or value > 99):
            raise ValueError('Invalid hourly WMO weather code')


def hourly_weather(row, count, required):
    weather = {}
    for key, (field, unit) in HOURLY_WEATHER.items():
        if key not in row['hourly'] and key not in row['hourly_units'] and not required:
            continue
        if row['hourly_units'].get(key) != unit:
            raise ValueError(f'Invalid hourly unit: {key}')
        values = row['hourly'].get(key)
        validate_hourly_series(field, values, count)
        if key not in ('rain', 'showers'):
            weather[field] = values
    rain, showers = row['hourly'].get('rain'), row['hourly'].get('showers')
    if rain is not None and showers is not None:
        weather['rainMm'] = [None if r is None or s is None else round(r + s, 3)
                             for r, s in zip(rain, showers)]
    return weather


def validate_daily(daily, fetched, require_week=True):
    dates = [dt.date.fromisoformat(s) for s in daily['time']]
    if not 1 <= len(dates) <= 16 or daily['time'] != [d.isoformat() for d in dates]:
        raise ValueError('Invalid Saskatchewan forecast dates')
    if any(b-a != dt.timedelta(days=1) for a, b in zip(dates, dates[1:])):
        raise ValueError('Saskatchewan forecast dates are not consecutive')
    if require_week:
        retrieved = dt.datetime.fromisoformat(fetched.replace('Z', '+00:00'))
        if retrieved.tzinfo is None:
            raise ValueError('Forecast retrieval timestamp lacks a timezone')
        today = retrieved.astimezone(CST).date()
        if dates[0] > today or dates[-1] < today + dt.timedelta(days=6):
            raise ValueError('Forecast must include today and the next six Saskatchewan days')
    for key in ('highC', 'lowC', 'rainMm', 'snowfallCm', 'weatherCode'):
        values = daily[key]
        if (not isinstance(values, list) or len(values) != len(dates)
                or any(v is not None and not numeric(v) for v in values)):
            raise ValueError(f'Invalid daily forecast array: {key}')
        if key in ('rainMm', 'snowfallCm') and any(v is not None and v < 0 for v in values):
            raise ValueError(f'Negative daily amount: {key}')
        if key == 'weatherCode' and any(v is not None and (v != int(v) or not 0 <= v <= 99) for v in values):
            raise ValueError('Invalid daily WMO weather code')
    if any(hi is not None and lo is not None and hi < lo for hi, lo in zip(daily['highC'], daily['lowC'])):
        raise ValueError('Daily high is below low')


def daily_forecast(row, local_times, temperature, fetched, require_week):
    source, units = row['daily'], row['daily_units']
    dates = source['time']
    if not isinstance(dates, list) or units.get('time') != 'iso8601':
        raise ValueError('Invalid local forecast date units')
    for key, expected in DAILY_UNITS.items():
        values = source.get(key)
        if (units.get(key) != expected or not isinstance(values, list) or len(values) != len(dates)
                or any(v is not None and not numeric(v) for v in values)):
            raise ValueError(f'Invalid source units or values: {key}')
    if any(v is not None and v < 0 for key in ('rain_sum', 'showers_sum') for v in source[key]):
        raise ValueError('Negative liquid precipitation')
    reported_hours = {}
    for hour, value in zip(local_times, temperature):
        date = hour.date().isoformat()
        reported_hours[date] = reported_hours.get(date, 0) + int(value is not None)
    if dates != list(reported_hours):
        raise ValueError('Daily dates do not match local forecast hours')
    daily = {'time': dates, 'highC': list(source['temperature_2m_max']), 'lowC': list(source['temperature_2m_min']),
             'rainMm': [None if rain is None or showers is None else round(rain + showers, 3)
                        for rain, showers in zip(source['rain_sum'], source['showers_sum'])],
             'snowfallCm': source['snowfall_sum'], 'weatherCode': source['weather_code']}
    validate_daily(daily, fetched, require_week)
    for i, date in enumerate(dates):
        if reported_hours[date] != 24:
            daily['highC'][i] = daily['lowC'][i] = None
    return daily


def parse(rows, stations, fetched, url, require_daily=False, require_hourly=False):
    if not isinstance(rows, list):
        rows = [rows]
    if len(rows) != len(stations):
        raise ValueError('Forecast location count mismatch')
    result = {}
    for row, station in zip(rows, stations):
        local = 'daily' in row or 'daily_units' in row or require_daily
        timezone = CST if local else dt.timezone.utc
        if (row.get('hourly_units', {}).get('temperature_2m') != '°C'
                or row.get('utc_offset_seconds') != (-21600 if local else 0)
                or local and row.get('timezone') != 'America/Regina'):
            raise ValueError('Forecast units or timezone mismatch')
        for key, source in [('latitude', 'lat'), ('longitude', 'lon')]:
            if not isinstance(row.get(key), (int, float)) or not math.isfinite(row[key]) or abs(row[key] - station[source]) > 1:
                raise ValueError('Forecast location mismatch')
        times = row.get('hourly', {}).get('time', [])
        values = row.get('hourly', {}).get('temperature_2m', [])
        if not 1 <= len(times) <= 300 or len(times) != len(values):
            raise ValueError('Invalid hourly arrays')
        parsed = [dt.datetime.fromisoformat(t.replace('Z', '+00:00')) for t in times]
        if any(t.minute or t.second or t.microsecond or (t.tzinfo and t.utcoffset() != timezone.utcoffset(None)) for t in parsed):
            raise ValueError('Invalid forecast hour')
        parsed = [t.replace(tzinfo=timezone) for t in parsed]
        if any(b-a != dt.timedelta(hours=1) for a, b in zip(parsed, parsed[1:])):
            raise ValueError('Forecast hours are not continuous')
        if any(v is not None and not numeric(v) for v in values):
            raise ValueError('Invalid forecast value')
        result[station['id']] = {'stationId': station['id'], 'fetchedAt': fetched, 'sourceUrl': url,
            'requestedLatitude': station['lat'], 'requestedLongitude': station['lon'],
            'gridLatitude': row['latitude'], 'gridLongitude': row['longitude'],
            'hourly': {'time': [t.astimezone(dt.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
                                for t in parsed], 'temperatureC': values, **hourly_weather(row, len(times), require_hourly)}}
        if local:
            result[station['id']]['daily'] = daily_forecast(row, parsed, values, fetched, require_daily)
    return result


def main():
    stations = json.loads((DATA/'temperature-observations.json').read_text())['stations']
    output = DATA/'temperature-forecast.json'
    previous = json.loads(output.read_text()).get('stations', {}) if output.exists() else {}
    snapshot = {'fetchedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'stations': {s['id']: previous[s['id']] for s in stations if s['id'] in previous}, 'errors': []}
    for i in range(0, len(stations), 10):
        batch = stations[i:i+10]
        url = ENDPOINT+'?'+urllib.parse.urlencode({'latitude': ','.join(str(s['lat']) for s in batch),
            'longitude': ','.join(str(s['lon']) for s in batch), 'hourly': ','.join(['temperature_2m', *HOURLY_WEATHER]),
            'daily': ','.join(DAILY_UNITS), 'forecast_days': 8, 'past_days': 1,
            'timezone': 'America/Regina', 'temperature_unit': 'celsius', 'precipitation_unit': 'mm', 'wind_speed_unit': 'kmh'})
        try:
            snapshot['stations'].update(parse(get_json(url), batch, dt.datetime.now(dt.timezone.utc).isoformat(), url, require_daily=True, require_hourly=True))
        except Exception as error:
            snapshot['errors'].append({'stations': [s['id'] for s in batch], 'error': str(error)})
            if isinstance(error, ForecastCooldown) or isinstance(error, HTTPError) and error.code == 429:
                break
    atomic_json(output, snapshot)
    print(f"Temperature outlooks: {len(snapshot['stations'])}/{len(stations)} stations; {len(snapshot['errors'])} failed batches")
    if snapshot['errors']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
