"""Report observed vs expected 15-minute readings for each river gauge."""
import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

import riverwatch as r

STEP = timedelta(minutes=15)


def coverage(rows, as_of, hours):
    """Count exact UTC slots in the last N hours, ending at the latest elapsed slot."""
    end = as_of.astimezone(timezone.utc)
    end = end.replace(minute=end.minute // 15 * 15, second=0, microsecond=0)
    expected = hours * 4
    start = end - STEP * (expected - 1)
    stamps = {r.utc(timestamp) for timestamp, _ in rows}
    present = {t for t in stamps if start <= t <= end and (t - start) % STEP == timedelta(0)}
    off_grid = sum(start <= t <= end and t not in present for t in stamps)
    gaps = []
    for index in range(expected):
        slot = start + index * STEP
        if slot in present:
            continue
        if gaps and slot == gaps[-1][1] + STEP:
            gaps[-1][1] = slot
        else:
            gaps.append([slot, slot])
    return {
        'window_start_utc': r.iso(start), 'window_end_utc': r.iso(end),
        'expected_slots': expected, 'observed_slots': len(present),
        'missing_slots': expected - len(present), 'off_grid_timestamps': off_grid,
        'missing_ranges': [{'start_utc': r.iso(a), 'end_utc': r.iso(b),
                            'slots': (b - a) // STEP + 1,
                            'includes_latest_slot': b == end} for a, b in gaps],
    }


def make_report(as_of, gauges, observations, hours, source):
    return {'source': source, 'as_of_utc': r.iso(as_of), 'hours': hours, 'gauges': [
        {'station_reference': gauge.reference, 'measure': gauge.measure, 'name': gauge.name,
         'latest_reading_utc': status['Latest UTC'], 'feed_check': status['Feed check'],
         **coverage(observations[gauge.measure], as_of, hours)}
        for gauge, status in zip(r.GAUGES, gauges)
    ]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hours', type=int, choices=range(1, 49), default=24,
                        metavar='1-48', help='window length in hours (default: 24)')
    parser.add_argument('--db', type=Path, help='read the existing live cache instead of the recorded sample')
    args = parser.parse_args(argv)
    try:
        if args.db is None:
            as_of, gauges, observations = r.snapshot(r.HERE / 'sample/ea-river-stage.json')
            source = 'recorded sample'
        else:
            as_of = datetime.now(timezone.utc)
            source = 'live cache (not refreshed)'
            with closing(sqlite3.connect(args.db.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                db.row_factory = sqlite3.Row
                with db:
                    db.execute('BEGIN')
                    gauges = r.report(db, as_of)
                    observations = {g.measure: r.series(db, g, as_of, args.hours) for g in r.GAUGES}
        print(json.dumps(make_report(as_of, gauges, observations, args.hours, source), indent=2))
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        print(f'coverage report: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
