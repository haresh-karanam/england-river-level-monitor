"""Load recent Environment Agency river stage measurements into SQLite."""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ROOT = 'https://environment.data.gov.uk/flood-monitoring'
HERE = Path(__file__).resolve().parent
ATTRIBUTION = 'This uses Environment Agency flood and river level data from the real-time data API (Beta).'


@dataclass(frozen=True)
class Gauge:
    reference: str
    name: str
    river: str

    @property
    def measure(self):
        return f'{self.reference}-level-stage-i-15_min-mASD'

    @property
    def source(self):
        return f'{ROOT}/id/measures/{self.measure}/readings?_sorted&_limit=192'

    @property
    def station(self):
        return f'{ROOT}/id/stations/{self.reference}'


GAUGES = (
    Gauge('1491TH', 'Kings Mill', 'River Cherwell'),
    Gauge('1490TH', 'Oxford Botanical Gardens', 'River Cherwell'),
    Gauge('1029TH', 'Bourton Dickler', 'River Dikler'),
    Gauge('E21136', 'Hemingford', 'River Great Ouse'),
)


def utc(text):
    stamp = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('timestamp has no timezone')
    return stamp.astimezone(timezone.utc)


def iso(stamp):
    if stamp.tzinfo is None:
        raise ValueError('timestamp has no timezone')
    return stamp.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def fetch(url):
    request = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'river-stage-monitor/1.0'})
    with urlopen(request, timeout=15) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError('API response exceeds 2 MB')
    return json.loads(raw)


def parse_readings(payload, gauge, as_of):
    items = payload.get('items') if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError('API response has no items list')
    readings = {}
    skipped = 0
    for row in items:
        try:
            link = urlsplit(row['measure'])
            if (link.hostname != 'environment.data.gov.uk' or
                    link.path != f'/flood-monitoring/id/measures/{gauge.measure}'):
                raise ValueError('wrong measure')
            stamp = utc(row['dateTime'])
            value = row.get('value')
            if (stamp > as_of or not isinstance(value, (int, float)) or
                    isinstance(value, bool) or not math.isfinite(value)):
                raise ValueError('invalid reading')
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
            skipped += 1
            continue
        key = iso(stamp)
        if key in readings and readings[key] != value:
            raise ValueError('conflicting values for the same reading time')
        readings[key] = value
    return sorted(readings.items()), skipped


def connection(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript('''
        CREATE TABLE IF NOT EXISTS readings (
            measure TEXT NOT NULL, observed_at TEXT NOT NULL, level REAL NOT NULL,
            PRIMARY KEY (measure, observed_at)
        );
        CREATE TABLE IF NOT EXISTS feed_checks (
            measure TEXT PRIMARY KEY, checked_at TEXT NOT NULL,
            result TEXT NOT NULL, accepted INTEGER NOT NULL, skipped INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS station_scales (
            measure TEXT PRIMARY KEY, checked_at TEXT NOT NULL, result TEXT NOT NULL,
            typical_low REAL, typical_high REAL, scale_max REAL, datum REAL,
            max_on_record REAL, max_on_record_at TEXT
        );
    ''')
    return db


def store(db, gauge, rows, skipped, checked_at, result='ok'):
    db.executemany('''INSERT INTO readings VALUES (?, ?, ?)
                      ON CONFLICT (measure, observed_at) DO UPDATE SET level=excluded.level''',
                   [(gauge.measure, stamp, value) for stamp, value in rows])
    db.execute('''INSERT INTO feed_checks VALUES (?, ?, ?, ?, ?)
                  ON CONFLICT (measure) DO UPDATE SET checked_at=excluded.checked_at,
                  result=excluded.result, accepted=excluded.accepted, skipped=excluded.skipped''',
               (gauge.measure, iso(checked_at), result, len(rows), skipped))


def parse_scale(payload, gauge):
    """Read a station's published stage scale, in the same mASD units as its readings."""
    items = payload.get('items') if isinstance(payload, dict) else None
    if not isinstance(items, dict):
        raise ValueError('station response has no item')
    if items.get('stationReference') != gauge.reference:
        raise ValueError('station reference does not match the gauge')
    published = items.get('measures')
    published = [published] if isinstance(published, dict) else (published or [])
    links = [m.get('@id', '') if isinstance(m, dict) else str(m) for m in published]
    if not any(str(link).endswith(f'/measures/{gauge.measure}') for link in links):
        raise ValueError('station does not publish this measure')
    scale = items.get('stageScale')
    if not isinstance(scale, dict):
        raise ValueError('station has no published stage scale')

    def number(key, required=True):
        value = scale.get(key)
        if value is None and not required:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f'invalid {key}')
        return float(value)

    low, high = number('typicalRangeLow'), number('typicalRangeHigh')
    if low >= high:
        raise ValueError('typical range is inverted')
    record = scale.get('maxOnRecord')
    record = record if isinstance(record, dict) else {}
    value = record.get('value')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        record_value = record_time = None
    else:
        record_value = float(value)
        stamp = record.get('dateTime')
        record_time = stamp if isinstance(stamp, str) and len(stamp) <= 40 else None
    return {'typical_low': low, 'typical_high': high,
            'scale_max': number('scaleMax', required=False), 'datum': number('datum', required=False),
            'max_on_record': record_value, 'max_on_record_at': record_time}


def store_scale(db, gauge, scale, checked_at, result='ok'):
    scale = scale or {}
    db.execute("""INSERT INTO station_scales VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                  ON CONFLICT (measure) DO UPDATE SET checked_at=excluded.checked_at, result=excluded.result,
                  typical_low=excluded.typical_low, typical_high=excluded.typical_high,
                  scale_max=excluded.scale_max, datum=excluded.datum,
                  max_on_record=excluded.max_on_record, max_on_record_at=excluded.max_on_record_at""",
               (gauge.measure, iso(checked_at), result, scale.get('typical_low'), scale.get('typical_high'),
                scale.get('scale_max'), scale.get('datum'),
                scale.get('max_on_record'), scale.get('max_on_record_at')))


def read_scale(db, gauge):
    row = db.execute('SELECT * FROM station_scales WHERE measure = ?', (gauge.measure,)).fetchone()
    return dict(row) if row else None


def scale_context(level, scale):
    """Where a reading sits against the station's own published typical range."""
    if not scale or scale.get('typical_low') is None or scale.get('typical_high') is None:
        return {'range_status': 'no published range', 'percent_of_typical_range': None}
    if level is None:
        return {'range_status': 'no reading', 'percent_of_typical_range': None}
    low, high = scale['typical_low'], scale['typical_high']
    if level < low:
        status = 'below typical range'
    elif level > high:
        status = 'above typical range'
    else:
        status = 'within typical range'
    return {'range_status': status,
            'percent_of_typical_range': round((level - low) / (high - low) * 100, 1)}


def load_scales(path):
    """Read a separately captured stage-scale file into the shape the dashboard uses."""
    payload = json.loads(path.read_text(encoding='utf-8'))
    with closing(connection(':memory:')) as db:
        with db:
            for gauge in GAUGES:
                section = payload['stations'][gauge.measure]
                if section['source'] != gauge.station:
                    raise ValueError('scale source does not match the gauge')
                store_scale(db, gauge, section['scale'], utc(payload['captured_at']))
        return {gauge.measure: read_scale(db, gauge) for gauge in GAUGES}


def refresh(db, getter=fetch, clock=None):
    clock = clock or (lambda: datetime.now(timezone.utc))

    def pull(gauge):
        try:
            rows, skipped = parse_readings(getter(gauge.source), gauge, clock())
            readings = 'ok' if rows else 'no valid readings'
        except (OSError, ValueError) as exc:
            rows, skipped, readings = [], 0, f'feed error ({type(exc).__name__})'
        try:
            scale, scale_result = parse_scale(getter(gauge.station), gauge), 'ok'
        except (OSError, ValueError) as exc:
            scale, scale_result = None, f'scale error ({type(exc).__name__})'
        return gauge, rows, skipped, readings, scale, scale_result

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(pull, GAUGES))
    checked_at = clock()
    with db:
        for gauge, rows, skipped, readings, scale, scale_result in results:
            store(db, gauge, rows, skipped, checked_at, readings)
            store_scale(db, gauge, scale if scale is not None else read_scale(db, gauge),
                        checked_at, scale_result)
    return [(gauge.name, len(rows), skipped, readings, scale_result)
            for gauge, rows, skipped, readings, _, scale_result in results]


def snapshot(path):
    payload = json.loads(path.read_text(encoding='utf-8'))
    as_of = utc(payload['captured_at'])
    with closing(connection(':memory:')) as db:
        with db:
            for gauge in GAUGES:
                section = payload['stations'][gauge.measure]
                if section['source'] != gauge.source:
                    raise ValueError('snapshot source does not match gauge')
                items = [{'measure': f'{ROOT}/id/measures/{gauge.measure}', 'dateTime': stamp,
                          'value': value} for stamp, value in section['readings']]
                rows, skipped = parse_readings({'items': items}, gauge, as_of)
                if not rows or skipped:
                    raise ValueError('invalid row in bundled snapshot')
                store(db, gauge, rows, section['skipped'], as_of)
        return as_of, report(db, as_of), {g.measure: series(db, g, as_of, 48) for g in GAUGES}


def series(db, gauge, as_of, hours):
    return [tuple(row) for row in db.execute('''SELECT observed_at, level FROM readings
        WHERE measure=? AND observed_at>=? AND observed_at<=? ORDER BY observed_at''',
        (gauge.measure, iso(as_of - timedelta(hours=hours)), iso(as_of)))]


def report(db, as_of, stale_hours=18):
    result = []
    for gauge in GAUGES:
        last = db.execute('''SELECT observed_at, level FROM readings WHERE measure=?
            AND observed_at<=? ORDER BY observed_at DESC LIMIT 1''',
            (gauge.measure, iso(as_of))).fetchone()
        check = db.execute('SELECT * FROM feed_checks WHERE measure=?', (gauge.measure,)).fetchone()
        age = None if last is None else (as_of - utc(last['observed_at'])).total_seconds() / 3600
        status = 'No reading' if last is None else ('Delayed' if age >= stale_hours else 'Recent')
        result.append({'Gauge': gauge.name, 'River': gauge.river, 'Latest UTC': last[0] if last else None,
                       'Level (mASD)': last[1] if last else None, 'Age (hours)': round(age, 2) if age is not None else None,
                       'Data age': status, 'Last check UTC': check['checked_at'] if check else None,
                       'Feed check': check['result'] if check else 'Not checked',
                       'Rows skipped': check['skipped'] if check else None})
    return result


def segmented(rows):
    """Return chart rows with different group IDs across missing 15-minute samples."""
    group = 0
    previous = None
    for timestamp, level in rows:
        current = utc(timestamp)
        if previous is not None and current - previous > timedelta(minutes=15):
            group += 1
        yield {'observed_at': timestamp, 'level_mASD': level, 'segment': group}
        previous = current


def series_csv(gauge, rows):
    output = io.StringIO()
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(('station_reference', 'observed_at_utc', 'level_mASD'))
    writer.writerows((gauge.reference, timestamp, level) for timestamp, level in rows)
    return output.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=HERE / 'riverwatch.db')
    args = parser.parse_args(argv)
    with closing(connection(args.db)) as db:
        states = refresh(db)
    for name, count, skipped, readings, scale in states:
        print(f'{name}: readings {readings}, {count} valid, {skipped} skipped; stage scale {scale}')
    return int(any(readings != 'ok' for _, _, _, readings, _ in states))


if __name__ == '__main__':
    raise SystemExit(main())
