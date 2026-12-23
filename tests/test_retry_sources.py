import tempfile
import unittest
from storage import SettingsStore


class RetrySourceTests(unittest.TestCase):
    def test_scoped_persistent_mapping(self):
        with tempfile.TemporaryDirectory() as d:
            path = d + "/test.sqlite3"
            store = SettingsStore(path)
            store.remember_retry_source(10, 20, 30, 40)
            store.close()
            store = SettingsStore(path)
            self.assertEqual(store.retry_source(10, 20, 40), 30)
            self.assertIsNone(store.retry_source(10, 20, 41))
            self.assertIsNone(store.retry_source(11, 20, 40))
            store.close()
