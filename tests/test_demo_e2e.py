"""End-to-end test of zero-API-key offline `relay demo`."""
import unittest

from agent_relay import demo


class DemoE2ETest(unittest.TestCase):
    def test_offline_demo_passes(self):
        res = demo.run_demo(keep=False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["landed"]["committed"])
        self.assertTrue(res["landed"]["cleaned"])
