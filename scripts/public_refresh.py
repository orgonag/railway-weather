#!/usr/bin/env python3
"""Restore, update or verify the public operator feeds on GitHub Pages.

Only the first publication uses refresh --initial. That mode validates the
already acquired seed without making network requests or re-dating observations.
Later jobs require the previous published manifest and all its verified data.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import io
import json
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from open_meteo import read_retry_at, save_retry_at
from operator_feeds import (DATA, FEEDS, STATUS, allowed, atomic_json, content_status,
                            digest, file_manifest, refresh_one, timestamp, utc)
from validate_data import validate_all


HOURS = {**dict.fromkeys(FEEDS, 3), 'warnings': 1, 'maps': 1, 'temperatures': 1,
         'gauges': 1, 'federalForecasts': 1, 'stationSnow': 6}
MAX_BYTES = 25_000_000
KEYS = ('label', 'state', 'checkedAt', 'lastSuccessAt', 'dataAt', 'dataTimeBasis', 'coverage',
        'archiveAttemptAt', 'archiveCheckedAt', 'retryPending')


def download(site, name, version):
    if name != STATUS and not allowed(name):
        raise ValueError('Unexpected feed filename')
    url = site.rstrip('/') + '/data/' + quote(name) + '?release=' + quote(version, safe='')
    request = Request(url, headers={'Accept-Encoding': 'gzip', 'Accept': 'application/json',
                                    'User-Agent': 'Railway weather feed verification'})
    with urlopen(request, timeout=30) as response:
        raw = response.read(MAX_BYTES+1)
        if len(raw) > MAX_BYTES:
            raise ValueError('Feed exceeds the transfer limit')
        if response.headers.get('Content-Encoding', '').lower() == 'gzip':
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(MAX_BYTES+1)
    if len(raw) > MAX_BYTES:
        raise ValueError('Feed exceeds the decoded size limit')
    json.loads(raw)
    return raw


def check_manifest(status):
    files = status.get('files')
    if (status.get('schemaVersion') != 1 or not status.get('runId') or not status.get('release')
            or not timestamp(status.get('checkedAt')) or set(status.get('feeds', {})) != set(FEEDS)
            or not isinstance(files, dict) or not files):
        raise ValueError('Missing or incomplete release manifest')
    for name, checksum in files.items():
        if not allowed(name) or not re.fullmatch('[0-9a-f]{64}', checksum):
            raise ValueError('Invalid feed manifest entry')
    for key, feed in FEEDS.items():
        record = status['feeds'][key]
        if (feed.outputs[0] not in files or not timestamp(record.get('checkedAt'))
                or record.get('state') not in ('updated', 'partial', 'retained', 'unavailable')):
            raise ValueError(f'Missing data or status for {key}')


def restore(site, data, run_id):
    status = json.loads(download(site, STATUS, run_id))
    check_manifest(status)
    local = file_manifest(data)
    if local.keys() != status['files'].keys():
        raise ValueError('Published inventory does not match the validated feed inventory')
    # Collect and check every changed file before replacing any local feed.
    with tempfile.TemporaryDirectory(dir=data.parent) as folder:
        def fetch(name):
            expected = status['files'][name]
            if local[name] != expected:
                raw = download(site, name, status['runId'])
                if digest(raw) != expected:
                    raise ValueError(f'Published checksum mismatch for {name}')
                path = Path(folder)/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
                return name
        with ThreadPoolExecutor(max_workers=4) as pool:
            changed = list(pool.map(fetch, local))
        for name in filter(None, changed):
            (Path(folder)/name).replace(data/name)
    return status


def validate_seed(data, status):
    check_manifest(status)
    if status['files'] != file_manifest(data):
        raise ValueError('Feed checksum mismatch')
    validate_all(data)
    for key, feed in FEEDS.items():
        payload = json.loads((data/feed.outputs[0]).read_bytes())
        _, observed, _ = content_status(key, payload)
        if observed != status['feeds'][key]['dataAt']:
            raise ValueError(f'Incorrect data time for {key}')


def due(key, previous, now):
    # Compare UTC slots to avoid accumulating scheduler delay on each update.
    seconds = HOURS[key]*3600
    checked = datetime.fromisoformat(timestamp(previous['checkedAt']))
    if (key in ('stationSnow', 'drainageWeek') and previous.get('state') in ('retained', 'unavailable')
            or key == 'drainageWeek' and previous.get('retryPending')):
        # Retry failed downloads on the next eligible job. Missing weather fields alone are not errors.
        return (now-checked).total_seconds() >= 600
    return int(checked.timestamp())//seconds < int(now.timestamp())//seconds


def archive_due(key, previous, now):
    """Stagger the weekly daily-record checks. A delayed job can still run later that day."""
    weekday = {'gauges': 6, 'temperatures': 0}.get(key)
    if weekday != now.weekday() or now.hour < 7:
        return False
    attempt = previous.get('archiveAttemptAt')
    return not attempt or datetime.fromisoformat(timestamp(attempt)).date() < now.date()


def refresh(args):
    now = datetime.now(timezone.utc)
    if args.initial:
        prior = json.loads((DATA/STATUS).read_bytes())
        age = (now-datetime.fromisoformat(timestamp(prior['checkedAt']))).total_seconds()
        if not 0 <= age <= 6*3600:
            raise ValueError('Initial publication requires a recently checked seed')
    else:
        prior = restore(args.site, DATA, args.run_id)
    validate_seed(DATA, prior)
    retry = prior.get('openMeteoRetryAt')
    if retry and timestamp(retry) > utc():
        save_retry_at(datetime.fromisoformat(retry))
    records = {}
    roster_changed = False
    for key, feed in FEEDS.items():
        previous = prior['feeds'][key]
        record = previous
        if not args.initial and due(key, previous, now):
            slow = archive_due(key, previous, now)

            def validate():
                validate_all(DATA)
                # An unreviewed station file would break the next restoration from the seed.
                if slow and file_manifest(DATA).keys() != prior['files'].keys():
                    raise ValueError('Archive changed the published inventory')

            record = refresh_one(key, feed, DATA, previous, slow=slow, validate=validate)
            if key in ('temperatures', 'gauges'):
                for field in ('archiveAttemptAt', 'archiveCheckedAt'):
                    if previous.get(field):
                        record[field] = previous[field]
                if slow:
                    record['archiveAttemptAt'] = record['checkedAt']
                    if record['state'] in ('updated', 'partial'):
                        record['archiveCheckedAt'] = record['checkedAt']
            if key == 'temperatures':
                roster_changed = record.get('outlooksChanged', False)
        elif key == 'outlooks' and roster_changed:
            # Retiring a moved station can change the newest remaining forecast.
            # Keep the original acquisition clock without calling the model twice.
            outlooks = json.loads((DATA/feed.outputs[0]).read_bytes())
            record = {**previous, 'state': 'partial', 'dataAt': content_status(key, outlooks)[1]}
            record.pop('coverage', None)
        records[key] = {name: record[name] for name in KEYS if name in record}
        records[key]['expectedIntervalHours'] = HOURS[key]
    status = dict(schemaVersion=1, release=args.release, runId=args.run_id,
                  checkedAt=prior['checkedAt'] if args.initial else utc(),
                  feeds=records, files=file_manifest(DATA))
    until = read_retry_at()
    if until and until > datetime.now(timezone.utc):
        status['openMeteoRetryAt'] = until.isoformat()
    validate_seed(DATA, status)
    atomic_json(DATA/STATUS, status)
    print(f"Validated {len(status['files'])} files for {args.run_id}")


def verify(args):
    for attempt in range(6):
        try:
            status = json.loads(download(args.site, STATUS, args.run_id))
            check_manifest(status)
            if status['runId'] != args.run_id or status['release'] != args.release:
                raise ValueError('The requested release is not visible')
            for key, feed in FEEDS.items():
                name = feed.outputs[0]
                data = download(args.site, name, args.run_id)
                if digest(data) != status['files'][name]:
                    raise ValueError(f'Published checksum mismatch for {name}')
                if content_status(key, json.loads(data))[1] != status['feeds'][key]['dataAt']:
                    raise ValueError(f'Published date mismatch for {key}')
            print(f'Verified {args.release} run {args.run_id}, including {len(FEEDS)} feed checksums and dates.')
            return
        except (OSError, ValueError, KeyError, EOFError):
            if attempt == 5:
                raise
            time.sleep(12)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('refresh', 'verify'))
    parser.add_argument('--site', required=True)
    parser.add_argument('--release', required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--initial', action='store_true')
    args = parser.parse_args()
    site = urlsplit(args.site)
    if site.scheme != 'https' or not site.hostname or site.username or site.query or site.fragment:
        parser.error('Expected an HTTPS site URL')
    if args.command == 'verify':
        verify(args)
    else:
        refresh(args)


if __name__ == '__main__':
    main()
