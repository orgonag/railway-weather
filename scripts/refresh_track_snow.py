"""Sample Canadian land-surface snow analyses at each mapped track point and structure."""
from datetime import datetime, timezone
import json
import math
from urllib.parse import urlencode
from refresh_drainage_week import DATA, locations
from refresh_map_layers import (CAPABILITIES, PRODUCTS, fetch_raster, get_bytes,
                                iso, parse_time, product_from_capabilities)
from refresh_water_coverage import atomic_json


def sample(raster, location):
    # Nearest-neighbour geographic output. Outside the grid and NoData remain unknown.
    x = math.floor((location['lon']-raster['west'])/raster['dx'])
    y = math.floor((raster['north']-location['lat'])/raster['dy'])
    if not (0 <= x < raster['width'] and 0 <= y < raster['height']):
        return None
    value = raster['values'][y*raster['width']+x]
    if not math.isfinite(value) or value == raster.get('nodata') or value < 0 or value >= 1e20:
        return None
    return value


def envelope(points):
    lat = [p['lat'] for p in points]
    lon = [p['lon'] for p in points]
    # Pad the bounding box so that the outermost points are inside the extracted grid.
    w, e, s, n = min(lon)-.1, max(lon)+.1, min(lat)-.1, max(lat)+.1
    return {'type': 'Polygon', 'coordinates': [[[w,s],[w,n],[e,n],[e,s],[w,s]]]}


def build(points, valid):
    snapshot = dict(time=valid, points={}, errors=[], source='ECCC CaLDAS-NSRPS', sources={})
    for field, layer, scale in [('sweMm', PRODUCTS['snowpack'][2], 1),
                                ('snowDepthCm', 'CaLDAS-NSRPS_2.5km_SnowDepth', 100)]:
        try:
            grid, url = fetch_raster(layer, envelope(points), valid)
            snapshot['sources'][field] = url
        except (OSError, ValueError) as error:
            snapshot['errors'].append(f'{field}: {error}')
            grid = None
        for point in points:
            record = snapshot['points'].setdefault(point['id'], dict(lat=point['lat'], lon=point['lon']))
            value = sample(grid, point) if grid is not None else None
            record[field] = round(value*scale, 3) if value is not None else None
    if not any(p['sweMm'] is not None for p in snapshot['points'].values()):
        raise ValueError('No usable CaLDAS snow water values, retaining prior analysis')
    snapshot['fetchedAt'] = iso(datetime.now(timezone.utc))
    return snapshot


def main():
    points = locations(json.loads((DATA/'network.json').read_text()))
    url = CAPABILITIES+'&'+urlencode({'layers': PRODUCTS['snowpack'][2]})
    product = product_from_capabilities('snowpack', get_bytes(url, limit=1024*1024)[0])
    now = datetime.now(timezone.utc)
    valid = max((t for t in product['times'] if parse_time(t) <= now), default=None)
    if not valid:
        raise ValueError('No valid analysis time available')
    snapshot = build(points, valid)
    atomic_json(DATA/'track-snow.json', snapshot)
    print(valid, {k: sum(p[k] is not None for p in snapshot['points'].values())
                  for k in ('sweMm', 'snowDepthCm')}, snapshot['errors'])


if __name__ == '__main__':
    main()
