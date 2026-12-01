"""Batch decisions consume structured renderer reports."""
import importlib.util
import unittest
from pathlib import Path

path = Path(__file__).resolve().parents[1] / 'render/tools/capability.py'
spec = importlib.util.spec_from_file_location('wf_capability', path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class CapabilityTests(unittest.TestCase):
    def test_complete(self):
        r = {'ok': True, 'supported': True, 'fully_supported': True, 'capability': {'status': 'works'}}
        self.assertEqual(module.classify(r, 0, True), 'works')
        self.assertEqual(module.classify(r, 0, True, ['effect skipped']), 'partial')
        self.assertEqual(module.classify(r, 0, False), 'fails')
    def test_partial_and_unsupported(self):
        r = {'ok': True, 'supported': True, 'fully_supported': False, 'capability': {'status': 'partial'}}
        self.assertEqual(module.classify(r, 0, True), 'partial')
        self.assertEqual(module.classify({**r, 'supported': False}, 3, False), 'unsupported')
    def test_untrusted_or_legacy_reports(self):
        self.assertEqual(module.classify({}, 0, True), 'fails')
        self.assertEqual(module.classify({'ok': True, 'supported': True}, 0, True), 'partial')

if __name__ == '__main__': unittest.main()
