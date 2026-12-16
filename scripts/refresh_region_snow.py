"""Daily ECCC snow estimates. One time lookup and two WCS grids for all areas."""
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
from urllib.parse import urlencode

from refresh_map_layers import (CAPABILITIES, DATA, PRODUCTS, bounds, fetch_raster,
                                get_bytes, iso, parse_time, product_from_capabilities)
from refresh_water_coverage import atomic_json

SUB = 4
MIN_COVERAGE = .90
MIN_PIXELS = 10
DEPTH = 'CaLDAS-NSRPS_2.5km_SnowDepth'
DEPTH_BREAKS_CM = (2, 5, 10, 20, 40)


def areas():
    regions = json.loads((DATA/'major-basins.geojson').read_text())['features']
    # The AAFC parent overlaps the WSA features. Gauge display outlines have been
    # simplified and cannot replace original WSC basin polygons for analysis.
    gauges = json.loads((DATA/'basins.geojson').read_text())['features']
    selected = {p['id']: (p['name'], f['geometry']) for f in regions
                if (p := f['properties'])['id'].startswith('WSA-MAJOR-')}
    original = {f['properties']['StationNum']: (f['properties']['NameNom'], f['geometry'])
                for f in gauges}
    if len(selected) != 6 or len(original) != 2:
        raise ValueError('Unexpected area inventory')
    return {'regions': selected, 'catchments': original}


def shared_box(groups, rail=()):
    boxes = [bounds(geometry) for group in groups.values() for _, geometry in group.values()]
    # Cover the Alberta end of the monitored railway as well as WSA's regions.
    boxes.extend((lon, lat, lon, lat) for lon, lat in rail)
    w, s, e, n = zip(*boxes)
    west, south, east, north = min(w)-.1, min(s)-.1, max(e)+.1, max(n)+.1
    if not (-112 <= west < east <= -100 and 49 <= south < north <= 56):
        raise ValueError('Outside regional WCS extraction envelope')
    return {'type': 'Polygon', 'coordinates': [[[west,south], [east,south], [east,north],
                                                 [west,north], [west,south]]]}


def pixel_weights(grid, geometry):
    """Even-odd scanlines through subpixel centres. Assign a partial weight to boundary pixels."""
    west, north = grid['west'], grid['north']
    dx, dy = grid['dx']/SUB, grid['dy']/SUB
    w, s, e, n = bounds(geometry)
    if (west > w or north < n or west+grid['width']*grid['dx'] < e
            or north-grid['height']*grid['dy'] > s):
        raise ValueError('Grid would clip a basin')
    if geometry['type'] not in ('Polygon', 'MultiPolygon'):
        raise ValueError('Expected polygon geometry')
    polygons = [geometry['coordinates']] if geometry['type'] == 'Polygon' else geometry['coordinates']
    rows = defaultdict(list)
    for polygon in polygons:
        cuts = defaultdict(list)
        for ring in polygon:
            if len(ring) < 4 or ring[0] != ring[-1]:
                raise ValueError('Unclosed basin ring')
            for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
                # Half-open intervals include each shared vertex once.
                first = math.ceil((north-max(y1,y2))/dy-.5)
                stop = math.ceil((north-min(y1,y2))/dy-.5)
                for row in range(first, stop):
                    lat = north-(row+.5)*dy
                    x = x1+(lat-y1)*(x2-x1)/(y2-y1)
                    cuts[row].append(math.ceil((x-west)/dx-.5))
        for row, edges in cuts.items():
            if len(edges) % 2:
                raise ValueError('Unpaired basin edge')
            edges.sort()
            rows[row].extend(zip(edges[::2], edges[1::2]))
    weights = defaultdict(float)
    for row, spans in rows.items():
        weight = math.cos(math.radians(north-(row+.5)*dy))
        offset = (row//SUB)*grid['width']
        previous = 0
        for left, right in sorted(spans):
            for column in range(max(previous, left), right):
                weights[offset+column//SUB] += weight
            previous = max(previous, right)
    return weights


def mean(swe, depth, geometry):
    for key in ('west', 'north', 'dx', 'dy', 'width', 'height'):
        if swe[key] != depth[key]:
            raise ValueError('Different WCS grids')
    weights = pixel_weights(swe, geometry)
    valid_weight = water = height = 0.
    count = 0
    for index, weight in weights.items():
        mm, metres = swe['values'][index], depth['values'][index]
        if not (0 <= mm < 1e20 and 0 <= metres < 1e20):
            continue
        if mm == swe.get('nodata') or metres == depth.get('nodata'):
            continue
        valid_weight += weight
        count += 1
        water += weight*mm
        height += weight*metres
    fraction = valid_weight / sum(weights.values()) if weights else 0.
    if count < MIN_PIXELS or fraction < MIN_COVERAGE:
        raise ValueError('Insufficient paired snow coverage')
    return dict(sweMm=round(water/valid_weight, 3), snowDepthCm=round(height*100/valid_weight, 3),
                coverageFraction=round(fraction, 6), sampleCount=count, pixelCount=len(weights))


def depth_grid(depth):
    """Preserve the north-to-south WCS grid as one display class per pixel."""
    def band(metres):
        if not 0 <= metres < 1e20 or metres == depth.get('nodata'):
            return '-'
        # Keep a genuinely bare cell distinct from a trace and missing data.
        return '0' if metres == 0 else str(1 + bisect_right(DEPTH_BREAKS_CM, metres * 100))

    grid = {k: depth[k] for k in ('width', 'height', 'west', 'north', 'dx', 'dy')}
    grid['depthBreaksCm'] = list(DEPTH_BREAKS_CM)
    grid['depthBands'] = ''.join(map(band, depth['values']))
    if len(grid['depthBands']) != grid['width'] * grid['height']:
        raise ValueError('Incomplete display grid')
    return grid


def build(groups, valid, rail=()):
    box = shared_box(groups, rail)
    swe, url = fetch_raster(PRODUCTS['snowpack'][2], box, valid)
    depth, depth_url = fetch_raster(DEPTH, box, valid)
    snapshot = dict(time=valid, source='ECCC CaLDAS-NSRPS', errors=[],
                    sources=dict(sweMm=url, snowDepthCm=depth_url),
                    grid=depth_grid(depth),
                    method='Paired WCS pixels weighted by latitude and 4×4 subpixel inclusion, '
                           'including holes. Minimum 90% valid weighted sample area and 10 pixels. '
                           'WSA generalized provincial regions and original WSC gross gauge basins '
                           'are independent. Estimates represent modelled snowpack across each area.')
    for kind, group in groups.items():
        snapshot[kind] = {key: dict(name=name, **mean(swe, depth, geom))
                          for key, (name, geom) in group.items()}
    snapshot['fetchedAt'] = iso(datetime.now(timezone.utc))
    return snapshot


def latest(times, now):
    candidates = [parse_time(t) for t in times if now-timedelta(hours=24) <= parse_time(t) <= now]
    if not candidates:
        raise ValueError('No recent CaLDAS analysis')
    return iso(max(candidates))


def main():
    url = CAPABILITIES+'&'+urlencode({'layers': PRODUCTS['snowpack'][2]})
    product = product_from_capabilities('snowpack', get_bytes(url, limit=1024*1024)[0])
    valid = latest(product['times'], datetime.now(timezone.utc))
    tracks = json.loads((DATA/'network.json').read_text())['tracks']['features']
    rail = (xy for track in tracks for xy in track['geometry']['coordinates'])
    snapshot = build(areas(), valid, rail)
    atomic_json(DATA/'region-snow.json', snapshot)
    print(valid, len(snapshot['regions']), 'regions and', len(snapshot['catchments']), 'gauge basins')


if __name__ == '__main__':
    main()
