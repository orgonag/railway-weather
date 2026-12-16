"""Validate public data contracts; fail on missing locations/units/time arrays."""
import json
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from refresh_drainage_week import CST, locations
import upstream_weather
from refresh_region_snow import DEPTH_BREAKS_CM, MIN_COVERAGE, MIN_PIXELS, areas as snow_areas
from refresh_station_snow import COLLECTION, RADIUS_KM, WINDOW_DAYS
from refresh_temperature_forecast import HOURLY_WEATHER, validate_daily, validate_hourly_series
from refresh_temperature_observations import finite
from refresh_water_coverage import distance_km, rail_segments

root=Path(__file__).resolve().parents[1]
data=root/'public/data'
def require(condition,message):
    if not condition: raise ValueError(message)
def numeric(v):return v is None or (isinstance(v,(int,float)) and math.isfinite(v))
def time(v):return datetime.fromisoformat(v.replace('Z','+00:00'))


def zoned(value):
    stamp = time(value)
    require(stamp.tzinfo is not None, 'Missing acquisition or analysis time zone')
    return stamp


def validate_amounts(row, fields):
    for key in fields:
        value = row[key]
        require(value is None or finite(value) and value >= 0, f'Invalid quantity: {key}')


def validate_peak_rain(day):
    # Retained points acquired before hourly peaks were recorded have neither field.
    if 'peakRain1hMm' not in day and 'peakRain1hEnd' not in day:
        return
    require('peakRain1hMm' in day and 'peakRain1hEnd' in day, 'Incomplete peak rain fields')
    total, peak, end = day['rainMm'], day['peakRain1hMm'], day['peakRain1hEnd']
    if total is None:
        require(peak is None and end is None, 'Incomplete rain day cannot have a peak')
        return
    require(finite(peak) and 0 <= peak <= total and peak + 0.001 >= total/24,
            'Peak hourly rain inconsistent with daily total')
    if total == 0:
        require(end is None, 'Dry day cannot have a rain event time')
        return
    require(peak > 0 and isinstance(end, str), 'Missing peak rain amount or time')
    stamp = zoned(end)
    start = datetime.fromisoformat(day['date']).replace(tzinfo=CST)
    require(stamp.tzinfo == CST and stamp.minute == stamp.second == stamp.microsecond == 0
            and start < stamp <= start+timedelta(days=1), 'Invalid peak rain hour ending in CST')


def validate_drainage_point(point, fetched):
    acquired = zoned(point['fetchedAt'])
    require(acquired <= fetched, 'Drainage retrieval after file timestamp')
    for key, grid in [('lat', 'gridLat'), ('lon', 'gridLon')]:
        require(finite(point[grid]) and abs(point[grid]-point[key]) <= 1, 'Unexpected weather grid location')
    # Retained points must keep the calendar window of their own acquisition.
    start = acquired.astimezone(CST).date() - timedelta(days=7)
    days = point['days']
    require([d['date'] for d in days] == [(start+timedelta(days=i)).isoformat() for i in range(14)],
            'Drainage days do not match the Saskatchewan retrieval date')
    for day in days:
        validate_amounts(day, ('rainMm', 'snowfallCm', 'snowDepthCm', 'sweMm'))
        validate_peak_rain(day)
        high, low, thaw = day['highC'], day['lowC'], day['thawHours']
        if point.get('model') == 'ecmwf_ifs':
            validate_amounts(day, ('positiveDegreeDays', 'endSweMm'))
            mean, heat = day['meanC'], day['positiveDegreeDays']
            if high is None:
                require(mean is None and heat is None, 'Temperature gap cannot supply daily heat')
            else:
                require(finite(mean) and finite(heat) and finite(low) and finite(high)
                        and low <= mean <= high and max(0, mean - .001) <= heat <= max(high, 0) + .001,
                        'Inconsistent daily mean or heat')
        if high is None and low is None and thaw is None:
            continue
        require(finite(high) and finite(low) and high >= low and type(thaw) is int and 0 <= thaw <= 24
                and (high > 0) == (thaw > 0) and (low > 0) == (thaw == 24),
                'Inconsistent drainage temperatures or thaw hours')


def validate_upstream(payload, fetched, network):
    plan = upstream_weather.plan()
    feed = payload['upstream']
    require(feed['source'] == plan['source'] and feed['extra'] == plan['extra'], 'Unexpected upstream plan')
    chains = {t['properties']['id']: t['properties']['subdivision'] for t in network['tracks']['features']}
    require(all(chains.get(s['chainId']) == s['subdivision'] for s in feed['extra']), 'Broken reach link')
    sites = {p['id'] for p in network['samples']+feed['extra']}
    expected = {b['id']: b for b in plan['basins']}
    groups = feed['basins']
    require([b['id'] for b in groups] == list(expected) or (payload['errors'] and not groups),
            'Missing or duplicate upstream areas')
    for group in groups:
        source = expected[group['id']]
        require(group['model'] == 'ecmwf_ifs' and set(group['sites']) <= sites and
                group['requested'] == len(source['probes']) and
                all(group[k] == source[k] for k in ('name', 'sites', 'stations')), 'Upstream source mismatch')
        if group['fetchedAt'] is None:
            require(payload['errors'] and not group['cells'], 'Undated model data')
            continue
        stamp = zoned(group['fetchedAt'])
        require(stamp <= fetched, 'Basin timestamp after feed')
        dates = [(stamp.astimezone(CST).date()+timedelta(days=i)).isoformat() for i in range(7)]
        grids, probes = set(), set()
        for cell in group['cells']:
            i = cell['probe']
            require(type(i) is int and 0 <= i < group['requested'] and i not in probes, 'Repeated basin probe')
            probe = source['probes'][i]
            grid = cell['gridLon'], cell['gridLat']
            require(grid not in grids and all(finite(v) for v in grid) and
                    all(probe[k] == cell[k] for k in ('lat', 'lon')) and
                    upstream_weather.accepted(probe, dict(longitude=grid[0], latitude=grid[1])),
                    'Upstream grid outside boundary or duplicate')
            grids.add(grid)
            probes.add(i)
            require([d['date'] for d in cell['days']] == dates, 'Upstream days out of order')
            for d in cell['days']:
                validate_amounts(d, ('rainMm', 'peakRain1hMm', 'positiveDegreeDays'))
                require(d['lossMm'] is None or finite(d['lossMm']), 'Invalid basin snow-water change')
                rain, peak = d['rainMm'], d['peakRain1hMm']
                require((rain is None and peak is None) or
                        (rain is not None and peak is not None and peak <= rain <= peak*24+.001),
                        'Invalid basin rain peak')


def validate_snow_sources(payload, fetched, points):
    valid = zoned(payload['time'])
    require(valid <= fetched, 'Future CaLDAS analysis')
    require(any(p['sweMm'] is not None for p in points), 'No usable CaLDAS snow water values')
    for key, layer in [('sweMm', 'SnowWaterEquiv'), ('snowDepthCm', 'SnowDepth')]:
        if not any(p[key] is not None for p in points):
            continue
        source = urlsplit(payload['sources'][key])
        query = parse_qs(source.query)
        require(source.scheme == 'https' and source.netloc == 'geo.weather.gc.ca'
                and query.get('coverageid') == ['CaLDAS-NSRPS_2.5km_'+layer]
                and all(len(query.get(k, [])) == 1 and zoned(query[k][0]) == valid
                        for k in ('time', 'dim_reference_time')), 'Wrong CaLDAS source or analysis time')


def validate_region_snow(payload, fetched):
    require(payload.get('source') == 'ECCC CaLDAS-NSRPS', 'Unknown regional snow source')
    require(fetched-zoned(payload['time']) <= timedelta(hours=24), 'Stale regional analysis at retrieval')
    if 'grid' in payload:
        grid = payload['grid']
        require(all(type(grid[k]) is int and grid[k] > 0 for k in ('width','height'))
                and all(finite(grid[k]) for k in ('west','north','dx','dy'))
                and grid['dx'] > 0 and grid['dy'] > 0 and grid['width'] * grid['height'] <= 250000
                and -112 <= grid['west'] < grid['west']+grid['width']*grid['dx'] <= -100
                and 49 <= grid['north']-grid['height']*grid['dy'] < grid['north'] <= 56,
                'Invalid snow map bounds')
        require(grid['depthBreaksCm'] == list(DEPTH_BREAKS_CM)
                and isinstance(grid['depthBands'], str) and len(grid['depthBands']) == grid['width'] * grid['height']
                and re.fullmatch(r'[0-6-]+',grid['depthBands']) and grid['depthBands'].strip('-'),
                'Invalid snow map classes')
    points = []
    for group, expected in snow_areas().items():
        require(payload[group].keys() == expected.keys(), 'Unexpected regional snow areas')
        for key, (name, _) in expected.items():
            row = payload[group][key]
            require(row['name'] == name, 'Mismatched regional snow area')
            require(all(finite(row[field]) and 0 <= row[field] < 1e20
                        for field in ('sweMm', 'snowDepthCm')), 'Invalid paired regional snow')
            require(finite(row['coverageFraction']) and MIN_COVERAGE <= row['coverageFraction'] <= 1
                    and type(row['sampleCount']) is int and type(row['pixelCount']) is int
                    and MIN_PIXELS <= row['sampleCount'] <= row['pixelCount'], 'Invalid regional snow coverage')
            points.append(row)
    validate_snow_sources(payload, fetched, points)


def validate_station_snow(payload, fetched, network):
    segments = rail_segments(network)
    today = fetched.astimezone(CST).date()
    seen = set()
    require(payload['stations'] and payload['sourceUrl'] == COLLECTION+'?f=html', 'Missing ECCC snow observations')
    for s in payload['stations']:
        sid, day = s['id'], date.fromisoformat(s['date'])
        require(re.fullmatch(r'[A-Za-z0-9]{5,12}', sid) and sid not in seen and s['name'].strip(),
                'Invalid or duplicate snow station')
        seen.add(sid)
        require(day.isoformat() == s['date'] and 0 <= (today-day).days < WINDOW_DAYS
                and s['sourceUrl'] == f'{COLLECTION}/items/{sid}.{day.year}.{day.month}.{day.day}?f=html',
                'Snow measurement date or source does not match station')
        depth = s['snowDepthCm']
        require(finite(depth) and depth >= 0 and float(depth).is_integer(), 'Invalid measured snow depth')
        require(finite(s['lat']) and finite(s['lon']) and -90 <= s['lat'] <= 90 and -180 <= s['lon'] <= 180
                and distance_km([s['lon'], s['lat']], segments) <= RADIUS_KM, 'Snow station outside rail corridor')


def validate_drainage_feed(name, payload, network):
    fetched = zoned(payload['fetchedAt'])
    require(isinstance(payload['errors'], list), 'Missing feed errors list')
    if name == 'region-snow.json':
        validate_region_snow(payload, fetched)
        return
    if name == 'station-snow.json':
        validate_station_snow(payload, fetched, network)
        return
    if name == 'drainage-week.json':
        require(payload.get('source', '').startswith('Open-Meteo'), 'Missing drainage weather source')
    else:
        require(name == 'track-snow.json' and payload.get('source') == 'ECCC CaLDAS-NSRPS',
                'Unknown track analysis source')
    points = payload['points']
    # Restored legacy forecasts and the independent CaLDAS analysis include structures.
    if 'pointScope' in payload:
        require(name == 'drainage-week.json' and payload['pointScope'] == 'track' and 'upstream' in payload,
                'Unexpected drainage point scope or missing upstream plan')
    expected = {p['id']: p for p in locations(network, include_structures='pointScope' not in payload)}
    if name == 'drainage-week.json' and 'upstream' in payload:
        validate_upstream(payload, fetched, network)
        expected.update({p['id']: p for p in payload['upstream']['extra']})
    require(points and points.keys() <= expected.keys(), 'Empty feed or unknown track location')
    if name == 'track-snow.json' or not payload['errors']:
        require(points.keys() == expected.keys(), 'Missing track location')
    for sid, point in points.items():
        require(all(point[k] == expected[sid][k] for k in ('lat', 'lon')), 'Track location moved')
        if name == 'drainage-week.json':
            validate_drainage_point(point, fetched)
        else:
            validate_amounts(point, ('snowDepthCm', 'sweMm'))
    if name == 'track-snow.json':
        validate_snow_sources(payload, fetched, points.values())
    else:
        require(any(day[field] is not None for p in points.values() for day in p['days']
                    for field in ('highC', 'rainMm', 'snowfallCm', 'snowDepthCm')),
                'Drainage weather has no usable model values')


def validate_all(data):
    network=json.loads((data/'network.json').read_text())
    weather=json.loads((data/'weather.json').read_text())
    gauges=json.loads((data/'gauges.json').read_text())
    basins=json.loads((data/'basins.geojson').read_text())
    subs={s['id'] for s in network['subdivisions']}
    require({'Hardisty','Wilkie','Sutherland','Wynyard','Tisdale'} <= subs,'Core scope missing')
    ids={s['id'] for s in network['samples']}
    require(len(ids)==len(network['samples']),'Duplicate sample IDs')
    for s in network['samples']:
        require(41.5 <= s['lat'] <= 83.5 and -141.5 <= s['lon'] <= -52,'Invalid sample coordinate')
        require(s['subdivision'] in subs and numeric(s['mp']),'Invalid sample metadata')
    require(ids <= weather['points'].keys(),'Weather snapshot missing sample records')
    for sample in ids:
        point=weather['points'][sample];time(point['fetchedAt']);hours=point['hourly'];times=hours['time']
        require(len(times)>0 and times==sorted(set(times)),f'Unordered weather times: {sample}')
        parsed=[time(t) for t in times]
        require(all((b-a).total_seconds()==3600 for a,b in zip(parsed,parsed[1:])),f'Non-hourly weather timeline: {sample}')
        for key in ['temperature_2m','precipitation','rain','snow_depth','wind_speed_10m','wind_gusts_10m']:
            require(len(hours[key])==len(times),f'Weather array length mismatch: {sample}/{key}')
            require(all(numeric(v) for v in hours[key]),f'Nonfinite weather value: {sample}/{key}')
        for key in ['precipitation','rain','snow_depth','wind_speed_10m','wind_gusts_10m']:
            require(all(v is None or v >= 0 for v in hours[key]),f'Negative weather quantity: {key}')
    for g in gauges['gauges']:
        require(numeric(g['levelM']) and numeric(g['dischargeM3s']),'Invalid gauge quantity')
        if g['time']:time(g['time'])
        else:require(g['levelM'] is None and g['dischargeM3s'] is None,'Undated gauge values')
    gauge_ids={g['station'] for g in gauges['gauges']}
    require(len(gauge_ids)==len(gauges['gauges']),'Duplicate gauge source identities')
    coverage=json.loads((data/'water-coverage.json').read_text())
    require(gauge_ids=={a['station'] for a in coverage['archives']},'Gauge/archive manifest mismatch')
    for g in gauges['gauges']:
        require(g.get('historyPath')==f"data/history/{g['station']}.json",'Unexpected history download path')
        history=json.loads((data/'history'/f"{g['station']}.json").read_text())
        require(history['station']==g['station'],'Wrong history station')
        for key,date_key in [('observations','time'),('daily','date')]:
            rows=history[key];dates=[r[date_key] for r in rows]
            require(dates==sorted(set(dates)),f'Duplicate/unordered {key}: {g["station"]}')
            for row in rows:
                time(row[date_key])
                require(numeric(row.get('levelM')) and numeric(row.get('dischargeM3s')),f'Invalid history value: {g["station"]}')
                if row.get('sourceType')=='derived-unit-values':
                    for metric,prefix in [('levelM','level'),('dischargeM3s','discharge')]:
                        if row.get(metric) is not None:
                            require('RWP-derived' in row.get(prefix+'Qualifier',''),'Unlabelled derived archive value')
                            require(not row.get(prefix+'Provenance',{}).get('excludedReasons'),'Excluded archive value became numeric')
    major=json.loads((data/'major-basins.geojson').read_text())
    require(len({f['properties']['id'] for f in major['features']})==len(major['features']),'Duplicate regional basin IDs')
    require(all(f['properties']['kind']=='major-drainage-basin' and f['properties'].get('sourceUrl') for f in major['features']),'Missing regional basin provenance')
    require({f['properties']['StationNum'] for f in basins['features']}=={'05MA011','05KB003'},'Wrong gauge basin polygons')
    catchments=json.loads((data/'gauge-catchments.geojson').read_text())
    catchment_ids={f['properties']['StationNum'] for f in catchments['features']}
    require(len(catchment_ids)==len(catchments['features']),'Duplicate gauge catchments')
    require(catchment_ids <= gauge_ids,'Catchment not in gauge catalogue')
    require(catchment_ids | set(catchments['missingStations']) == gauge_ids,'Catchment coverage mismatch')
    require(not catchment_ids & set(catchments['missingStations']),'Mapped catchment marked missing')
    require(all(f['properties'].get('sourceUrl') and f['properties'].get('geometryMethod') for f in catchments['features']),'Missing catchment provenance')
    temperatures=json.loads((data/'temperature-observations.json').read_text())
    require(len({s['id'] for s in temperatures['stations']})==len(temperatures['stations']),'Duplicate observed-temperature station IDs')
    for station in temperatures['stations']:
        sid=station['id']
        require(numeric(station['temperatureC']) and numeric(station['lat']) and numeric(station['lon']),'Invalid actual station temperature or coordinate')
        require(-90 <= station['lat'] <= 90 and -180 <= station['lon'] <= 180,'Observed station outside coordinate bounds')
        require(station['distanceToRailKm'] <= 75 and station.get('sourceUrl') and station.get('quality'),'Observed station scope/provenance missing')
        if station['observedAt']:
            require(time(station['observedAt']).tzinfo is not None,'Observation time lacks timezone')
        else:
            require(station['temperatureC'] is None,'Undated temperature observation')
        if station.get('historyPath'):
            require(station['historyPath']==f'data/temperature-history/{sid}.json','Unexpected temperature archive path')
            history=json.loads((data/'temperature-history'/f'{sid}.json').read_text())
            require(history['stationId']==sid and history['resolution']=='daily','Temperature archive identity/resolution mismatch')
            dates=[row['date'] for row in history['observations']]
            require(dates==sorted(set(dates)),f'Duplicate/unordered temperature dates: {sid}')
            for row in history['observations']:
                require(history['requestedStart'] <= row['date'] <= history['requestedEnd'],'Temperature day outside requested archive window')
                for key in ['mean','min','max']:
                    require(numeric(row[key+'TemperatureC']),'Nonfinite daily temperature')
                    if row[key+'Flag']:
                        require(row[key+'TemperatureC'] is None,'Flagged historical temperature treated as observed')
    print(f'Validated {len(subs)} subdivisions, {len(ids)} weather samples, {len(gauges["gauges"])} gauges with downloadable history, {len(major["features"])} regional basins, {len(catchment_ids)} displayed gauge catchments, two original analysis basins and {len(temperatures["stations"])} actual temperature stations ({sum(bool(s.get("historyPath")) for s in temperatures["stations"])} with daily archives).')

    # Forecasts share station identity, never the observed-value field.
    outlooks=json.loads((data/'temperature-forecast.json').read_text())
    station_by_id={s['id']:s for s in temperatures['stations']}
    require(set(outlooks['stations']) <= set(station_by_id),'Unknown outlook station')
    for sid, point in outlooks['stations'].items():
        require(point['stationId']==sid and point.get('sourceUrl'),'Outlook identity/provenance missing')
        require(time(point['fetchedAt']).tzinfo is not None,'Outlook timestamp lacks timezone')
        require(point['requestedLatitude']==station_by_id[sid]['lat'] and point['requestedLongitude']==station_by_id[sid]['lon'],'Outlook moved from observing station')
        hours=point['hourly']; times=[time(t) for t in hours['time']]
        require(0<len(times)<=300 and len(times)==len(hours['temperatureC']),'Invalid outlook arrays')
        require(all(t.tzinfo is not None and t.minute==0 and t.second==0 for t in times),'Invalid outlook hour')
        require(all((b-a).total_seconds()==3600 for a,b in zip(times,times[1:])),'Missing/duplicate outlook timestamps')
        require(all(numeric(v) for v in hours['temperatureC']),'Invalid forecast temperature')
        for field in {name for name, _ in HOURLY_WEATHER.values()}:
            if field in hours:
                validate_hourly_series(field, hours[field], len(times))
        if 'daily' in point:
            validate_daily(point['daily'], point['fetchedAt'])
    print(f"Validated {len(outlooks['stations'])} separate station outlooks.")
    for name in ('drainage-week.json', 'track-snow.json', 'region-snow.json', 'station-snow.json'):
        payload = json.loads((data/name).read_bytes())
        validate_drainage_feed(name, payload, network)
        count = sum(len(payload.get(key, {})) for key in ('points', 'stations', 'regions', 'catchments'))
        print(f"Validated {name} at {count} locations.")


if __name__ == '__main__':
    validate_all(data)
