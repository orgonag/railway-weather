"""Publish a complete, dated snapshot of ECCC weather alert polygons for the corridor."""
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

DATA = Path(__file__).resolve().parents[1] / "public" / "data"
ITEMS = "https://api.weather.gc.ca/collections/weather-alerts/items"
BOUNDS = [-113, 49, -100, 55]
FIELDS = ("alert_code", "alert_type", "alert_name_en", "alert_text_en", "feature_id",
          "feature_name_en", "status_en", "validity_datetime", "publication_datetime",
          "expiration_datetime")


def valid_time(value):
    parsed = datetime.fromisoformat(value)
    return parsed.tzinfo is not None


def compact(feature):
    properties = feature["properties"]
    geom = feature["geometry"]
    if not feature.get("id") or not all(isinstance(properties.get(k), str) and properties[k].strip()
                                        for k in FIELDS if k != "alert_text_en"):
        raise ValueError("Invalid ECCC alert properties")
    if not all(valid_time(properties[k]) for k in ("publication_datetime", "validity_datetime", "expiration_datetime")):
        raise ValueError("Alert time lacks timezone")
    polygons = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"] if geom["type"] == "MultiPolygon" else []
    if not polygons or not all(p and all(len(r) >= 4 and r[0] == r[-1] and all(
            len(pt) >= 2 and all(isinstance(v, (int, float)) and math.isfinite(v) for v in pt[:2])
            for pt in r) for r in p) for p in polygons):
        raise ValueError("Invalid ECCC alert geometry")
    return {"type": "Feature", "id": feature["id"], "geometry": geom,
            "properties": {k: properties.get(k) for k in FIELDS}}


def fetch_page(url):
    with urlopen(Request(url, headers={"Accept": "application/geo+json", "User-Agent": "RailwayWeather/1.0"}), timeout=25) as r:
        return json.load(r)


def snapshot(read=fetch_page):
    url = ITEMS + "?bbox=" + ",".join(map(str, BOUNDS)) + "&limit=100&f=json"
    source = url
    visited = set()
    alerts = {}
    while url:
        if url in visited or len(visited) >= 30:
            raise ValueError("Incomplete ECCC alert pagination")
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc, parsed.path) != ("https", "api.weather.gc.ca", "/collections/weather-alerts/items"):
            raise ValueError("Invalid ECCC alert page URL")
        visited.add(url)
        page = read(url)
        if page.get("type") != "FeatureCollection" or not isinstance(page.get("features"), list):
            raise ValueError("Invalid ECCC alert collection")
        for feature in page["features"]:
            item = compact(feature)
            alerts[item["id"]] = item
        next_link = next((link["href"] for link in page["links"] if link.get("rel") == "next"), None)
        if not next_link and isinstance(page.get("numberMatched"), int) and len(alerts) < page["numberMatched"]:
            raise ValueError("Truncated ECCC alert collection")
        url = urljoin(url, next_link) if next_link else None
    return {"fetchedAt": datetime.now(timezone.utc).isoformat(), "sourceUrl": source, "bounds": BOUNDS,
            "alerts": list(alerts.values())}


if __name__ == "__main__":
    result = snapshot()
    path = DATA / "warnings.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(result, separators=(",", ":"), ensure_ascii=False) + "\n")
    os.replace(temp, path)
    print(f"ECCC weather alerts: {len(result['alerts'])} records checked at {result['fetchedAt']}")
