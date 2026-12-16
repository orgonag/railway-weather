"""Open-Meteo request limits shared by forecast products on the same runner."""
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MAX_RETRY_WAIT = 65
# Drainage makes 44 sequential requests with two seconds between calls.
DRAINAGE_TIMEOUT = 10
COOLDOWN = Path(__file__).resolve().parents[1] / '.cache/open-meteo-retry-at'


class ForecastCooldown(OSError):
    pass


def read_retry_at():
    if COOLDOWN.exists():
        return datetime.fromisoformat(COOLDOWN.read_text().strip())
    return None


def save_retry_at(until):
    COOLDOWN.parent.mkdir(parents=True, exist_ok=True)
    COOLDOWN.write_text(until.isoformat())


def retry_delay(header, default, now=None):
    if header is None:
        return default
    try:
        return max(0, int(header))
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(header) - (now or datetime.now(timezone.utc))).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return default


def get_json(url, *, timeout=40, retry=True):
    until = read_retry_at()
    if until is not None and until > datetime.now(timezone.utc):
        raise ForecastCooldown(f'Provider requested waiting until {until.isoformat()}')
    for attempt in range(2):
        try:
            request = Request(url, headers={'User-Agent': 'RWP public weather dashboard (github.com/orgonag/railway-weather)'})
            with urlopen(request, timeout=timeout) as response:
                data = response.read(4_000_001)
                if len(data) > 4_000_000:
                    raise ValueError('Forecast response exceeds 4 MB')
                return json.loads(data)
        except HTTPError as error:
            if error.code not in {429, 502, 503, 504}:
                raise
            delay = retry_delay(error.headers.get('Retry-After'), 60 if error.code == 429 else 5)
            if error.code == 429 or error.headers.get('Retry-After'):
                save_retry_at(datetime.now(timezone.utc) + timedelta(seconds=min(delay, 365 * 86400)))
            if not retry or attempt or delay > MAX_RETRY_WAIT:
                raise
        except (TimeoutError, URLError):
            if not retry or attempt:
                raise
            delay = 5
        time.sleep(delay)
