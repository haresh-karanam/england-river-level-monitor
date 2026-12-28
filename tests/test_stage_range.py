"""Tests for the station stage scale: parsing, storage and the range comparison."""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

import api
import riverwatch as r
from test_api_service import seed

GAUGE = r.GAUGES[0]
SCALES = r.HERE / 'sample' / 'ea-stage-scales.json'


def station(gauge=GAUGE, **scale):
    payload = {'datum': 54.0, 'scaleMax': 4.0, 'typicalRangeLow': 1.631, 'typicalRangeHigh': 2.4,
               'maxOnRecord': {'value': 2.785, 'dateTime': '2024-11-27T01:30:00'}}
    payload.update(scale)
    return {'items': {'stationReference': gauge.reference,
                      'measures': [{'@id': f'{r.ROOT}/id/measures/{gauge.measure}'}],
                      'stageScale': payload}}


class ParseTests(unittest.TestCase):
    def test_published_values_are_read(self):
        self.assertEqual(r.parse_scale(station(), GAUGE), {
            'typical_low': 1.631, 'typical_high': 2.4, 'scale_max': 4.0, 'datum': 54.0,
            'max_on_record': 2.785, 'max_on_record_at': '2024-11-27T01:30:00'})

    def test_single_measure_dict_is_accepted(self):
        payload = station()
        payload['items']['measures'] = payload['items']['measures'][0]
        self.assertEqual(r.parse_scale(payload, GAUGE)['typical_high'], 2.4)

    def test_missing_optional_values_are_none(self):
        parsed = r.parse_scale(station(scaleMax=None, datum=None, maxOnRecord={}), GAUGE)
        self.assertIsNone(parsed['scale_max'])
        self.assertIsNone(parsed['datum'])
        self.assertIsNone(parsed['max_on_record'])
        self.assertIsNone(parsed['max_on_record_at'])

    def test_rejects_bad_payloads(self):
        cases = {
            'no item': {'items': []},
            'wrong station': {'items': {**station()['items'], 'stationReference': '9999'}},
            'no stage scale': {'items': {k: v for k, v in station()['items'].items() if k != 'stageScale'}},
            'inverted range': station(typicalRangeLow=3.0, typicalRangeHigh=2.0),
            'text range': station(typicalRangeLow='1.6'),
            'nan range': station(typicalRangeHigh=float('nan')),
            'boolean range': station(typicalRangeLow=True),
            'missing high': station(typicalRangeHigh=None),
        }
        for name, payload in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                r.parse_scale(payload, GAUGE)

    def test_rejects_a_station_without_our_measure(self):
        payload = station()
        payload['items']['measures'] = [{'@id': f'{r.ROOT}/id/measures/9999-level-stage-i-15_min-mASD'}]
        with self.assertRaisesRegex(ValueError, 'does not publish'):
            r.parse_scale(payload, GAUGE)


class ContextTests(unittest.TestCase):
    scale = {'typical_low': 1.0, 'typical_high': 2.0}

    def test_bands_include_the_boundaries(self):
        cases = [(0.99, 'below typical range'), (1.0, 'within typical range'),
                 (1.5, 'within typical range'), (2.0, 'within typical range'),
                 (2.01, 'above typical range')]
        for level, status in cases:
            with self.subTest(level=level):
                self.assertEqual(r.scale_context(level, self.scale)['range_status'], status)

    def test_position_is_reported_even_outside_the_band(self):
        self.assertEqual(r.scale_context(1.5, self.scale)['percent_of_typical_range'], 50.0)
        self.assertEqual(r.scale_context(0.5, self.scale)['percent_of_typical_range'], -50.0)

    def test_missing_range_or_level(self):
        for level, scale in ((1.5, None), (1.5, {'typical_low': None, 'typical_high': None})):
            with self.subTest(level=level, scale=scale):
                self.assertEqual(r.scale_context(level, scale),
                                 {'range_status': 'no published range', 'percent_of_typical_range': None})
        self.assertEqual(r.scale_context(None, self.scale),
                         {'range_status': 'no reading', 'percent_of_typical_range': None})


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.db = r.connection(':memory:')
        self.addCleanup(self.db.close)

    def test_round_trip_and_update(self):
        r.store_scale(self.db, GAUGE, r.parse_scale(station(), GAUGE), r.utc('2026-12-28T14:00:00Z'))
        stored = r.read_scale(self.db, GAUGE)
        self.assertEqual((stored['typical_low'], stored['result']), (1.631, 'ok'))
        r.store_scale(self.db, GAUGE, {'typical_low': 1.0, 'typical_high': 2.0}, r.utc('2026-12-28T15:00:00Z'))
        self.assertEqual(r.read_scale(self.db, GAUGE)['typical_low'], 1.0)

    def test_failed_refresh_keeps_the_published_range(self):
        r.store_scale(self.db, GAUGE, r.parse_scale(station(), GAUGE), r.utc('2026-12-28T14:00:00Z'))

        def getter(url):
            if url == GAUGE.station:
                raise OSError('unavailable')
            gauge = next(g for g in r.GAUGES if url in (g.source, g.station))
            return {'items': [{'measure': f'{r.ROOT}/id/measures/{gauge.measure}',
                               'dateTime': '2026-12-28T13:00:00Z', 'value': 1.0}]}

        status = r.refresh(self.db, getter, lambda: r.utc('2026-12-28T14:05:00Z'))
        self.assertTrue(all(line[4].startswith('scale error') for line in status))
        stored = r.read_scale(self.db, GAUGE)
        self.assertEqual(stored['typical_low'], 1.631)
        self.assertEqual(stored['checked_at'], '2026-12-28T14:05:00Z')

    def test_committed_scales_match_their_sources(self):
        payload = json.loads(SCALES.read_text(encoding='utf-8'))
        self.assertEqual(payload['captured_at'], '2026-12-28T14:45:25Z')
        for gauge in r.GAUGES:
            section = payload['stations'][gauge.measure]
            self.assertEqual(section['source'], gauge.station)
            self.assertLess(section['scale']['typical_low'], section['scale']['typical_high'])
        scales = r.load_scales(SCALES)
        self.assertEqual(scales[r.GAUGES[3].measure]['typical_high'], 0.32)
        self.assertEqual(r.scale_context(0.204, scales[r.GAUGES[3].measure])['range_status'],
                         'within typical range')


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / 'cache.db'
        self.captured = seed(path)
        scales = r.load_scales(SCALES)
        db = r.connection(path)
        with db:
            for gauge in r.GAUGES:
                r.store_scale(db, gauge, scales[gauge.measure], self.captured)
        db.close()
        self.client = TestClient(api.create_app(path, clock=lambda: self.captured))

    def test_gauges_expose_the_published_range(self):
        body = self.client.get('/gauges').json()
        first = body['gauges'][0]
        self.assertEqual(first['typical_range_masd'], [1.631, 2.4])
        self.assertEqual(first['range_status'], 'below typical range')
        self.assertEqual(first['max_on_record_masd'], 2.785)
        self.assertEqual(first['scale_result'], 'ok')
        self.assertEqual([g['range_status'] for g in body['gauges']],
                         ['below typical range', 'below typical range', 'within typical range',
                          'within typical range'])

    def test_single_gauge_and_absent_range(self):
        self.assertEqual(self.client.get('/gauges/E21136').json()['range_status'],
                         'within typical range')

    def test_without_a_scale_the_endpoint_still_answers(self):
        path = Path(self.temp.name) / 'bare.db'
        seed(path)
        client = TestClient(api.create_app(path, clock=lambda: self.captured))
        first = client.get('/gauges').json()['gauges'][0]
        self.assertIsNone(first['typical_range_masd'])
        self.assertEqual(first['range_status'], 'no published range')
        self.assertEqual(first['scale_result'], 'not fetched')


if __name__ == '__main__':
    unittest.main()
