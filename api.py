"""HTTP service over the river gauge cache: freshness, history and coverage.

Run it:  uvicorn api:app --reload
Then open http://127.0.0.1:8000/docs for the generated API page.

The cache is the SQLite file written by riverwatch.py (set RIVERWATCH_DB to
point the service somewhere else). Every request opens it
read-only, so serving data can never change or refresh it. Refreshing stays an
explicit step: this service reports how old each reading is rather than
pretending a fetch happened.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query

import coverage_report as cov
import riverwatch as r

HERE = Path(__file__).resolve().parent
BY_REFERENCE = {gauge.reference: gauge for gauge in r.GAUGES}
HOURS = Query(default=24, ge=1, le=48, description='window length in hours, 1-48')


class CacheUnavailable(Exception):
    """The SQLite cache is missing or was never initialised."""


def open_cache(path: Path) -> sqlite3.Connection:
    """Open the cache read-only, refusing a file that has no reading tables."""
    if not path.exists():
        raise CacheUnavailable('no cache yet; run "python riverwatch.py" to fetch readings')
    try:
        db = sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.DatabaseError as exc:
        raise CacheUnavailable(f'cache is not a readable SQLite database ({type(exc).__name__})') from exc
    if not {'readings', 'feed_checks'} <= tables:
        db.close()
        raise CacheUnavailable('cache has no readings yet; run "python riverwatch.py"')
    return db


def gauge_payload(gauge: r.Gauge, status: dict, scale: dict | None = None) -> dict:
    context = r.scale_context(status['Level (mASD)'], scale)
    published = bool(scale) and scale.get('typical_low') is not None and scale.get('typical_high') is not None
    return {
        'station_reference': gauge.reference,
        'name': gauge.name,
        'river': gauge.river,
        'measure': gauge.measure,
        'latest_reading_utc': status['Latest UTC'],
        'level_masd': status['Level (mASD)'],
        'age_hours': status['Age (hours)'],
        'data_status': status['Data age'],
        'feed_checked_utc': status['Last check UTC'],
        'feed_check': status['Feed check'],
        'rows_skipped': status['Rows skipped'],
        'typical_range_masd': [scale['typical_low'], scale['typical_high']] if published else None,
        'range_status': context['range_status'],
        'percent_of_typical_range': context['percent_of_typical_range'],
        'max_on_record_masd': scale.get('max_on_record') if scale else None,
        'max_on_record_at': scale.get('max_on_record_at') if scale else None,
        'scale_checked_utc': scale.get('checked_at') if scale else None,
        'scale_result': scale.get('result') if scale else 'not fetched',
        'source': gauge.source,
    }


def coverage_payload(gauge: r.Gauge, rows: list, as_of: datetime, hours: int) -> dict:
    return {'station_reference': gauge.reference, 'name': gauge.name, **cov.coverage(rows, as_of, hours)}


def create_app(db_path: Path | None = None, clock=None) -> FastAPI:
    """Build the app. db_path and clock are injectable so tests can pin both."""
    cache = Path(db_path) if db_path else Path(os.environ.get('RIVERWATCH_DB', HERE / 'riverwatch.db'))
    now = clock or (lambda: datetime.now(timezone.utc))
    app = FastAPI(title='riverwatch-api', version='1.0.0',
                  description='Environment Agency river stage readings, freshness and coverage.')

    def statuses(as_of: datetime):
        with open_cache(cache) as db:
            return r.report(db, as_of), {g.measure: r.read_scale(db, g) for g in r.GAUGES}

    def gauge_or_404(reference: str) -> r.Gauge:
        gauge = BY_REFERENCE.get(reference)
        if gauge is None:
            raise HTTPException(status_code=404, detail=f'unknown station reference {reference}')
        return gauge

    def read(gauge, hours, as_of):
        with open_cache(cache) as db:
            return r.series(db, gauge, as_of, hours)

    @app.get('/health')
    def health():
        """Liveness plus whether the cache can serve data. Never fails on a missing cache."""
        as_of = now()
        try:
            open_cache(cache).close()
            return {'status': 'ok', 'database': 'ready', 'gauges': len(r.GAUGES), 'as_of_utc': r.iso(as_of)}
        except CacheUnavailable:
            return {'status': 'degraded', 'database': 'missing', 'gauges': len(r.GAUGES), 'as_of_utc': r.iso(as_of)}

    @app.get('/gauges')
    def gauges():
        """Latest reading and feed result for every configured gauge."""
        as_of = now()
        try:
            rows, scales = statuses(as_of)
        except CacheUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {'as_of_utc': r.iso(as_of),
                'gauges': [gauge_payload(g, s, scales[g.measure]) for g, s in zip(r.GAUGES, rows)]}

    @app.get('/gauges/{reference}')
    def gauge(reference: str):
        gauge_or_404(reference)
        as_of = now()
        try:
            rows, scales = statuses(as_of)
        except CacheUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        gauge = BY_REFERENCE[reference]
        status = next(s for g, s in zip(r.GAUGES, rows) if g.reference == reference)
        return gauge_payload(gauge, status, scales[gauge.measure])

    @app.get('/gauges/{reference}/readings')
    def readings(reference: str, hours: int = HOURS):
        """Stored readings in the window, oldest first, as ISO UTC timestamps."""
        gauge = gauge_or_404(reference)
        as_of = now()
        try:
            rows = read(gauge, hours, as_of)
        except CacheUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {'station_reference': gauge.reference, 'name': gauge.name, 'river': gauge.river,
                'hours': hours, 'as_of_utc': r.iso(as_of), 'count': len(rows),
                'unit': 'mASD',
                'readings': [{'observed_at_utc': stamp, 'level': value} for stamp, value in rows]}

    @app.get('/gauges/{reference}/coverage')
    def gauge_coverage(reference: str, hours: int = HOURS):
        """Missing 15-minute slots for one gauge in the window."""
        gauge = gauge_or_404(reference)
        as_of = now()
        try:
            return coverage_payload(gauge, read(gauge, hours, as_of), as_of, hours)
        except CacheUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get('/coverage')
    def coverage(hours: int = HOURS):
        """Missing 15-minute slots for every gauge in the window."""
        as_of = now()
        try:
            with open_cache(cache) as db:
                rows = {g.measure: r.series(db, g, as_of, hours) for g in r.GAUGES}
        except CacheUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {'as_of_utc': r.iso(as_of), 'hours': hours,
                'gauges': [coverage_payload(g, rows[g.measure], as_of, hours) for g in r.GAUGES]}

    return app


app = create_app()
