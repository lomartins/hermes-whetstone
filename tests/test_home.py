import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from whetstone.home import data_home


class HomeTests(unittest.TestCase):
    def test_new_home_is_default_and_wins_if_both_exist(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'HERMES_HOME': folder}, clear=True):
            base = Path(folder) / 'plugin-data'
            new = base / 'whetstone'
            self.assertEqual(data_home(), new)
            (base / 'engram').mkdir(parents=True)
            new.mkdir()
            self.assertEqual(data_home(), new)

    def test_existing_legacy_home_is_reported_without_printing_a_path(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'HERMES_HOME': folder}, clear=True):
            old = Path(folder) / 'plugin-data' / 'engram'
            old.mkdir(parents=True)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(data_home(), old)
            self.assertIn('legacy', stderr.getvalue())
            self.assertNotIn(folder, stderr.getvalue())
            self.assertFalse((old.parent / 'whetstone').exists())
