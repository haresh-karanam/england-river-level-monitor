import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import coverage_report as c
import riverwatch as r


class CoverageTests(unittest.TestCase):
    def test_utc_quarter_hours_across_midnight(self):
        now = r.utc('2026-12-25T01:04:00+01:00')
        rows = [('2026-12-24T23:15:00Z', 1), ('2026-12-24T23:45:00Z', 1)]
        result = c.coverage(rows, now, 1)
        self.assertEqual(result['window_start_utc'], '2026-12-24T23:15:00Z')
        self.assertEqual(result['window_end_utc'], '2026-12-25T00:00:00Z')
        self.assertEqual((result['expected_slots'], result['observed_slots']), (4, 2))
        self.assertEqual([g['includes_latest_slot'] for g in result['missing_ranges']], [False, True])

    def test_gap_coalesces_and_off_grid_does_not_fill_slot(self):
        now = r.utc('2026-12-25T00:10:00Z')
        rows = [('2026-12-24T23:15:00Z', 1)] * 2 + [('2026-12-24T23:31:00Z', 2)]
        result = c.coverage(rows, now, 1)
        self.assertEqual(result['off_grid_timestamps'], 1)
        self.assertEqual(result['missing_ranges'], [{'start_utc': '2026-12-24T23:30:00Z',
            'end_utc': '2026-12-25T00:00:00Z', 'slots': 3, 'includes_latest_slot': True}])

    def test_no_readings_is_one_missing_range(self):
        result = c.coverage([], r.utc('2026-12-25T00:00:00Z'), 24)
        self.assertEqual(result['missing_slots'], 96)
        self.assertEqual(result['missing_ranges'][0]['slots'], 96)
        self.assertEqual(len(result['missing_ranges']), 1)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(r.HERE / 'coverage_report.py'), *map(str, args)],
                              text=True, capture_output=True)

    def test_real_sample_cli_counts(self):
        run = self.cli()
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result['source'], 'recorded sample')
        self.assertEqual(result['as_of_utc'], '2026-12-25T01:52:57Z')
        self.assertEqual([x['observed_slots'] for x in result['gauges']], [95, 95, 94, 77])

    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'not-created.db'
            run = self.cli('--db', path)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(run.stdout, '')
            self.assertFalse(path.exists())

    def test_existing_database_is_read_only(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'test.db'
            db = r.connection(path)
            db.close()
            before = path.read_bytes()
            run = self.cli('--db', path, '--hours', 1)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(run.stdout)['gauges'][0]['missing_slots'], 4)
            self.assertEqual(path.read_bytes(), before)
