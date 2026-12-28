import unittest

from streamlit.testing.v1 import AppTest

import riverwatch as r


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.app = AppTest.from_file(str(r.HERE / 'app.py'), default_timeout=15).run()

    def test_initial_mode_is_offline_and_labels_capture_time(self):
        self.assertFalse(self.app.exception)
        self.assertEqual(self.app.radio[0].value, 'Recorded sample')
        self.assertIn('2026-12-25T01:52:57Z', self.app.info[0].value)
        self.assertEqual(len(self.app.dataframe[0].value), 4)
        self.assertTrue(self.app.get('vega_lite_chart') or self.app.get('arrow_vega_lite_chart'))
        self.assertIn('vs typical range', self.app.dataframe[0].value.columns)
        self.assertEqual(self.app.dataframe[0].value['vs typical range'].tolist(),
                         ['below typical range', 'below typical range',
                          'within typical range', 'within typical range'])

    def test_selecting_another_gauge_and_window_updates_chart_section(self):
        self.app.selectbox[0].set_value('Hemingford')
        self.app.selectbox[1].set_value(12)
        self.app.run()
        self.assertFalse(self.app.exception)
        self.assertIn('Hemingford', self.app.subheader[1].value)
        self.assertTrue(any('29 readings' in label.value for label in self.app.caption))


if __name__ == '__main__':
    unittest.main()
