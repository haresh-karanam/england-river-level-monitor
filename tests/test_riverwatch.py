import json
import unittest
from datetime import timedelta

import riverwatch as r

NOW = r.utc('2026-12-25T01:45:00Z')
GAUGE = r.GAUGES[0]


def station_payload(gauge=GAUGE, low=0.1, high=0.5, record=1.0):
    return {'items': {'stationReference': gauge.reference,
                      'measures': [{'@id': f'{r.ROOT}/id/measures/{gauge.measure}'}],
                      'stageScale': {'datum': 10.0, 'scaleMax': 2.0, 'typicalRangeLow': low,
                                     'typicalRangeHigh': high,
                                     'maxOnRecord': {'value': record, 'dateTime': '2024-11-27T01:30:00'}}}}


def row(gauge=GAUGE, stamp='2026-12-25T01:30:00Z', value=1.468):
    return {'measure': f'{r.ROOT}/id/measures/{gauge.measure}', 'dateTime': stamp, 'value': value}


class ParseTests(unittest.TestCase):
    def test_utc_and_signal(self):
        reading = row(stamp='2026-12-25T02:30:00+01:00', value=-0.1)
        readings, skipped = r.parse_readings({'items': [reading]}, GAUGE, NOW)
        self.assertEqual((readings, skipped), ([('2026-12-25T01:30:00Z', -0.1)], 0))

    def test_invalid_rows_are_counted(self):
        invalid = [row(value=True), row(value=float('nan')), row(value=None), row(value='0.21'),
                   row(stamp='2026-12-25T02:00:00Z'), row(stamp='2026-12-25T01:30:00'),
                   row(r.GAUGES[1]), None, {'measure': 'https://example.com/foreign'}]
        result = r.parse_readings({'items': [row(), *invalid]}, GAUGE, NOW)
        self.assertEqual(result, ([('2026-12-25T01:30:00Z', 1.468)], len(invalid)))

    def test_missing_items_raises(self):
        for payload in ([], {}, {'items': {}}, {'items': None}):
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, 'items list'):
                r.parse_readings(payload, GAUGE, NOW)

    def test_duplicate_rows_collapse_and_order(self):
        earlier = row(stamp='2026-12-25T01:15:00Z', value=1.465)
        readings, _ = r.parse_readings({'items': [row(), earlier, row()]}, GAUGE, NOW)
        self.assertEqual([v for _, v in readings], [1.465, 1.468])

    def test_conflicting_duplicates_fail(self):
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            r.parse_readings({'items': [row(), row(value=2)]}, GAUGE, NOW)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.db = r.connection(':memory:')
        self.addCleanup(self.db.close)

    def test_new_reading_and_revision_update_same_key(self):
        r.store(self.db, GAUGE, [('2026-12-25T01:30:00Z', 1)], 0, NOW)
        r.store(self.db, GAUGE, [('2026-12-25T01:30:00Z', 2)], 0, NOW)
        self.assertEqual(r.series(self.db, GAUGE, NOW, 1), [('2026-12-25T01:30:00Z', 2.)])

    def test_gauges_with_same_reading_time_are_separate(self):
        for i, gauge in enumerate(r.GAUGES):
            r.store(self.db, gauge, [('2026-12-25T01:30:00Z', i)], 0, NOW)
        self.assertEqual([row['Level (mASD)'] for row in r.report(self.db, NOW)], [0, 1, 2, 3])

    def test_freshness_uses_observation_time_and_boundary(self):
        r.store(self.db, GAUGE, [(r.iso(NOW - timedelta(hours=18)), 1.)], 0, NOW)
        current = r.report(self.db, NOW)
        self.assertEqual(current[0]['Data age'], 'Delayed')
        self.assertEqual(current[0]['Age (hours)'], 18)
        self.assertEqual(current[0]['Last check UTC'], r.iso(NOW))
        self.assertEqual(current[1]['Data age'], 'No reading')

    def test_partial_refresh_keeps_good_cache_and_records_failure(self):
        r.store(self.db, GAUGE, [(r.iso(NOW - timedelta(hours=1)), 1.)], 0, NOW)

        def getter(url):
            if url == GAUGE.source:
                raise OSError('unavailable')
            gauge = next(g for g in r.GAUGES if url in (g.source, g.station))
            if url == gauge.station:
                return station_payload(gauge)
            return {'items': [row(gauge)]}

        status = r.refresh(self.db, getter, lambda: NOW)
        self.assertEqual([line[1] for line in status], [0, 1, 1, 1])
        current = r.report(self.db, NOW)
        self.assertEqual(current[0]['Level (mASD)'], 1.)
        self.assertTrue(current[0]['Feed check'].startswith('feed error'))
        self.assertEqual(current[1]['Feed check'], 'ok')

    def test_empty_feed_does_not_replace_an_existing_reading(self):
        r.store(self.db, GAUGE, [('2026-12-25T01:30:00Z', 1.)], 0, NOW)
        r.refresh(self.db, lambda _: {'items': []}, lambda: NOW)
        result = r.report(self.db, NOW)[0]
        self.assertEqual(result['Level (mASD)'], 1.)
        self.assertEqual(result['Feed check'], 'no valid readings')

    def test_time_range_bounds_and_chart_gap(self):
        r.store(self.db, GAUGE, [('2026-12-25T00:30:00Z', 1.), ('2026-12-25T00:45:00Z', 2.),
                                 ('2026-12-25T01:00:00Z', 3.), ('2026-12-25T01:30:00Z', 4.),
                                 ('2026-12-25T02:00:00Z', 5.)], 0, NOW)
        rows = r.series(self.db, GAUGE, NOW, 1)
        self.assertEqual([value for _, value in rows], [2., 3., 4.])
        self.assertEqual([point['segment'] for point in r.segmented(rows)], [0, 0, 1])

    def test_csv_includes_units_and_utc(self):
        text = r.series_csv(GAUGE, [('2026-12-25T01:30:00Z', 1.468)])
        self.assertEqual(text.splitlines(), ['station_reference,observed_at_utc,level_mASD',
                                             '1491TH,2026-12-25T01:30:00Z,1.468'])

    def test_bundled_real_snapshot(self):
        as_of, report, series = r.snapshot(r.HERE / 'sample/ea-river-stage.json')
        self.assertEqual(as_of.date().isoformat(), '2026-12-25')
        self.assertEqual(len(report), 4)
        raw = json.loads((r.HERE / "sample/ea-river-stage.json").read_text())
        self.assertEqual(sum(len(station["readings"]) for station in raw["stations"].values()), 768)
        self.assertEqual(sum(map(len, series.values())), 745)
        self.assertEqual(report[0]['Level (mASD)'], 1.468)
        self.assertEqual(report[3]['Latest UTC'], '2026-12-24T21:00:00Z')


if __name__ == '__main__':
    unittest.main()
