"""Bundle named ECCC community forecasts independently of the point-model provider."""
import json
import math
import os
import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

from refresh_warnings import BOUNDS, DATA, fetch_page

ITEMS = "https://api.weather.gc.ca/collections/citypageweather-realtime/items"


def english(field):
    return field.get("en") if isinstance(field, dict) else None


def timestamp(value):
    try:
        date = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return date if date.tzinfo is not None else None


def measurement(field, unit, low=None, high=None):
    if not isinstance(field, dict) or english(field.get("units")) != unit:
        return None
    value = english(field.get("value"))
    if type(value) not in (float, int) or not math.isfinite(value):
        return None
    if (low is not None and value < low) or (high is not None and value > high):
        return None
    return value


def observed_condition(current):
    if not isinstance(current, dict) or not isinstance(current.get("station"), dict):
        return None
    station = current["station"]
    code = english(station.get("code"))
    label = english(current.get("condition"))
    valid = english(current.get("timestamp"))
    if not isinstance(code, str) or not re.fullmatch("[A-Za-z0-9]{3}", code) or not isinstance(label, str) or not label.strip() or not timestamp(valid):
        return None

    def coordinate(key, directions, maximum):
        value = english(station.get(key))
        if not isinstance(value, str):
            return None
        match = re.fullmatch(r"(\d{1,3}\.\d{2})(" + directions + ")", value)
        if not match or float(match[1]) > maximum:
            return None
        return float(match[1]) * (-1 if match[2] in "SW" else 1)

    lat = coordinate("lat", "[NS]", 90)
    lon = coordinate("lon", "[EW]", 180)
    if lat is None or lon is None:
        return None
    return {"code": code.upper(), "lat": lat, "lon": lon, "validAt": valid, "label": label.strip()}


def hourly_forecast(group):
    if not isinstance(group, dict):
        return None
    issued = english(group.get("timestamp"))
    issue_time = timestamp(issued)
    rows = group.get("hourlyForecasts")
    if not issue_time or not isinstance(rows, list):
        return None
    hours = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        valid = row.get("timestamp")
        valid_time = timestamp(valid)
        if not valid_time or valid_time < issue_time or valid_time.minute or valid_time.second or valid_time.microsecond:
            continue
        if valid_time in hours:
            # Conflicting values for one valid hour cannot be resolved from source order.
            hours[valid_time] = None
            continue
        wind = row.get("wind") or {}
        wind = wind if isinstance(wind, dict) else {}
        direction = wind.get("direction") or {}
        direction = english(direction.get("value")) if isinstance(direction, dict) else None
        condition = english(row.get("condition"))
        values = {
            "temperatureC": measurement(row.get("temperature"), "C"),
            "precipitationChance": measurement(row.get("lop"), "%", 0, 100),
            "windKmh": measurement(wind.get("speed"), "km/h", 0),
            "gustKmh": measurement(wind.get("gust"), "km/h", 0),
            "visibilityKm": measurement(row.get("visibility"), "km", 0),
            "windDirection": direction.strip() if isinstance(direction, str) and direction.strip() else None,
            "condition": condition.strip() if isinstance(condition, str) and condition.strip() else None,
        }
        if any(value is not None for value in values.values()):
            hours[valid_time] = {"validAt": valid, **values}
    usable = [row for _, row in sorted(hours.items()) if row is not None]
    return {"issuedAt": issued, "hours": usable} if usable else None


def area_forecast(feature):
    p = feature["properties"]
    group = p.get("forecastGroup") or {}
    issued = (group.get("timestamp") or {}).get("en")
    coordinates = feature["geometry"]["coordinates"]
    if not timestamp(issued) or not group.get("forecasts"):
        return None
    if feature["geometry"]["type"] != "Point" or len(coordinates) != 2 or not all(map(math.isfinite, coordinates)):
        raise ValueError("Invalid ECCC forecast location")
    periods = []
    for forecast in group["forecasts"][:7]:
        name = forecast.get("period", {}).get("value", {}).get("en")
        summary = forecast.get("textSummary", {}).get("en")
        if name and summary:
            period = {"name": name, "summary": summary}
            abbreviated = english((forecast.get("abbreviatedForecast") or {}).get("textSummary"))
            if isinstance(abbreviated, str) and abbreviated.strip():
                period["shortSummary"] = abbreviated.strip()
            periods.append(period)
    if not periods:
        return None
    url = p["url"]["en"]
    if urlsplit(url).scheme != "https" or urlsplit(url).hostname != "weather.gc.ca":
        raise ValueError("Invalid ECCC city page link")
    result = {"id": feature["id"], "name": p["name"]["en"], "lat": coordinates[1], "lon": coordinates[0],
              "issuedAt": issued, "sourceUrl": url, "periods": periods}
    observation = observed_condition(p.get("currentConditions"))
    if observation:
        result["observation"] = observation
    hourly = hourly_forecast(p.get("hourlyForecastGroup"))
    if hourly:
        result["hourly"] = hourly
    return result


def snapshot(read=fetch_page):
    source = ITEMS + "?bbox=" + ",".join(map(str, BOUNDS)) + "&limit=100&f=json"
    url = source
    seen = set()
    forecasts = {}
    ids = set()
    errors = []
    while url:
        if urlsplit(url)._replace(query="", fragment="").geturl() != ITEMS or url in seen or len(seen) >= 15:
            raise ValueError("Invalid ECCC forecast pagination")
        seen.add(url)
        page = read(url)
        if page.get("type") != "FeatureCollection" or not isinstance(page.get("features"), list):
            raise ValueError("Invalid ECCC forecast response")
        for feature in page["features"]:
            key = feature["id"]
            ids.add(key)
            forecast = area_forecast(feature)
            if forecast:
                forecasts[key] = forecast
            else:
                errors.append(f"{key}: forecast unavailable")
        link = next((l["href"] for l in page["links"] if l.get("rel") == "next"), None)
        if not link and isinstance(page.get("numberMatched"), int) and len(ids) < page["numberMatched"]:
            raise ValueError("Truncated ECCC community forecasts")
        url = urljoin(url, link) if link else None
    if not forecasts:
        raise ValueError("No issued ECCC community forecasts available")
    return {"fetchedAt": datetime.now(timezone.utc).isoformat(), "sourceUrl": source, "forecasts": list(forecasts.values()), "errors": errors}


if __name__ == "__main__":
    result = snapshot()
    output = DATA / "official-forecasts.json"
    temp = output.with_suffix(".tmp")
    temp.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(temp, output)
    print(f"ECCC community forecasts: {len(result['forecasts'])}, missing: {len(result['errors'])}")
