"""Tests for the HTTP service, using a cache seeded from the recorded sample."""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

import api
import riverwatch as r

SAMPLE = r.HERE / 'sample' / 'ea-river-stage.json'


def seed(path):
    """Write the bundled real snapshot into a SQLite cache and return its capture time."""
    payload = json.loads(SAMPLE.read_text(encoding='utf-8'))
    as_of = r.utc(payload['captured_at'])
    db = r.connection(path)
    with db:
        for gauge in r.GAUGES:
            section = payload['stations'][gauge.measure]
            items = [{'measure': f'{r.ROOT}/id/measures/{gauge.measure}',
                      'dateTime': stamp, 'value': value} for stamp, value in section['readings']]
            rows, skipped = r.parse_readings({'items': items}, gauge, as_of)
            r.store(db, gauge, rows, skipped, as_of)
    db.close()
    return as_of


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'cache.db'
        self.captured = seed(self.path)
        self.client = TestClient(api.create_app(self.path, clock=lambda: self.captured))

    def test_health_reports_a_ready_cache(self):
        body = self.client.get('/health').json()
        self.assertEqual((body['status'], body['database'], body['gauges']), ('ok', 'ready', 4))
        self.assertEqual(body['as_of_utc'], '2026-12-25T01:52:57Z')

    def test_health_stays_up_without_a_cache(self):
        client = TestClient(api.create_app(Path(self.temp.name) / 'absent.db'))
        response = client.get('/health')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['database'], 'missing')
        self.assertEqual(response.json()['status'], 'degraded')

    def test_data_endpoints_explain_a_missing_cache(self):
        client = TestClient(api.create_app(Path(self.temp.name) / 'absent.db'))
        for url in ('/gauges', '/gauges/1491TH', '/gauges/1491TH/readings', '/coverage'):
            with self.subTest(url=url):
                response = client.get(url)
                self.assertEqual(response.status_code, 503)
                self.assertIn('riverwatch.py', response.json()['detail'])

    def test_gauges_carry_age_and_feed_result(self):
        body = self.client.get('/gauges').json()
        self.assertEqual(len(body['gauges']), 4)
        first, last = body['gauges'][0], body['gauges'][-1]
        self.assertEqual((first['station_reference'], first['name']), ('1491TH', 'Kings Mill'))
        self.assertEqual(first['latest_reading_utc'], '2026-12-25T01:30:00Z')
        self.assertEqual(first['level_masd'], 1.468)
        self.assertEqual(first['data_status'], 'Recent')
        self.assertEqual(first['feed_check'], 'ok')
        self.assertEqual(last['name'], 'Hemingford')
        self.assertEqual(last['latest_reading_utc'], '2026-12-24T21:00:00Z')
        self.assertAlmostEqual(last['age_hours'], 4.88, places=2)

    def test_old_reading_is_flagged_delayed(self):
        client = TestClient(api.create_app(self.path, clock=lambda: self.captured + timedelta(hours=24)))
        body = client.get('/gauges').json()
        self.assertEqual([g['data_status'] for g in body['gauges']], ['Delayed'] * 4)

    def test_single_gauge_and_unknown_reference(self):
        body = self.client.get('/gauges/1029TH').json()
        self.assertEqual((body['name'], body['river']), ('Bourton Dickler', 'River Dikler'))
        for url in ('/gauges/NOPE', '/gauges/NOPE/readings', '/gauges/NOPE/coverage'):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_readings_window_is_bounded_and_sorted(self):
        full = self.client.get('/gauges/1491TH/readings?hours=24').json()
        self.assertEqual(full['count'], 95)
        self.assertEqual(full['unit'], 'mASD')
        stamps = [row['observed_at_utc'] for row in full['readings']]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(full['readings'][-1], {'observed_at_utc': '2026-12-25T01:30:00Z', 'level': 1.468})
        short = self.client.get('/gauges/1491TH/readings?hours=1').json()
        self.assertEqual(short['count'], 3)
        for bad in (0, 49, -1, 'abc'):
            with self.subTest(hours=bad):
                self.assertEqual(self.client.get(f'/gauges/1491TH/readings?hours={bad}').status_code, 422)

    def test_coverage_matches_the_cli_report(self):
        body = self.client.get('/coverage?hours=24').json()
        self.assertEqual([g['observed_slots'] for g in body['gauges']], [95, 95, 94, 77])
        self.assertEqual(body['gauges'][3]['missing_ranges'][0]['slots'], 19)
        one = self.client.get('/gauges/1491TH/coverage?hours=24').json()
        self.assertEqual((one['expected_slots'], one['observed_slots']), (96, 95))
        self.assertEqual(one['missing_ranges'][0]['start_utc'], '2026-12-25T01:45:00Z')

    def test_cache_path_can_come_from_the_environment(self):
        import os
        previous = os.environ.get('RIVERWATCH_DB')
        os.environ['RIVERWATCH_DB'] = str(self.path)
        self.addCleanup(lambda: os.environ.pop('RIVERWATCH_DB') if previous is None
                        else os.environ.__setitem__('RIVERWATCH_DB', previous))
        client = TestClient(api.create_app(clock=lambda: self.captured))
        self.assertEqual(client.get('/gauges').status_code, 200)
        self.assertEqual(len(client.get('/gauges').json()['gauges']), 4)

    def test_requests_do_not_change_the_cache(self):
        before = self.path.read_bytes()
        for url in ('/gauges', '/gauges/1491TH/readings', '/coverage'):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
