"""Tests for pc_id.py. Run with: python -m unittest discover tests"""
import hashlib
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pc_id  # noqa: E402

GUID = '0f8fad5b-d9cb-469f-a165-70867728950e'


class PcId(unittest.TestCase):
    def test_only_a_hash(self):
        self.assertEqual(pc_id.hash_guid(GUID), hashlib.sha256(f'antiafk-device-v1:{GUID}'.encode()).hexdigest())
        self.assertNotIn(GUID[:8], pc_id.hash_guid(GUID))

    def test_the_same_however_it_is_written(self):
        self.assertEqual(pc_id.hash_guid(f' {{{GUID.upper()}}}\n'), pc_id.hash_guid(GUID))

    def test_no_id_without_a_guid(self):
        for guid in (None, '', '  ', '00000000-0000-0000-0000-000000000000'):
            self.assertIsNone(pc_id.hash_guid(guid))
        pc_id.pc_id.cache_clear()
        with patch.object(pc_id, 'machine_guid', return_value=None):
            self.assertIsNone(pc_id.pc_id())
        pc_id.pc_id.cache_clear()

    @unittest.skipUnless(sys.platform == 'win32', "needs the Windows registry")
    def test_this_pc_has_one(self):
        self.assertRegex(pc_id.pc_id() or '', r'^[0-9a-f]{64}$')


if __name__ == '__main__':
    unittest.main()
