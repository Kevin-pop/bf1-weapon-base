"""Regression checks for exported sound references, including stock-style melee routing."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"skills/bf1-weapon-mod/scripts"))
from audit_world import check_firing_audio


class FireRouteTest(unittest.TestCase):
    def setUp(self):
        self.config = bytes(range(1,33))
        self.graph = bytes(range(33,65))
        self.slot = {"Sound": self.config, "SoundRemotePlayer": self.config}
        self.configs = {self.config: ("private/sound/alternate", self.graph)}
        self.types = {self.graph[:16]: (self.graph, "SoundPatchAsset")}

    def check(self, melee=False):
        return check_firing_audio(self.slot, self.configs, self.types, melee)

    def test_resolved_pair(self):
        self.assertEqual(self.check()["configuration"], "private/sound/alternate")
        self.types[self.graph[:16]] = (self.graph[:16]+bytes(16), "SoundPatchAsset")
        with self.assertRaises(ValueError):
            self.check()

    def test_missing_remote(self):
        self.slot["SoundRemotePlayer"] = None
        with self.assertRaises(ValueError):
            self.check()
        self.assertEqual(self.check(True)["remote"], "melee-default")
        self.slot["SoundRemotePlayer"] = ("internal", 1)
        with self.assertRaises(ValueError):
            self.check(True)
        del self.slot["SoundRemotePlayer"]
        with self.assertRaises(ValueError):
            self.check(True)

    def test_bad_patch(self):
        self.types.clear()
        with self.assertRaises(ValueError):
            self.check()
        self.assertTrue(self.check(True)["external"])
        self.types[self.graph[:16]] = (self.graph, "SoundWaveAsset")
        with self.assertRaises(ValueError):
            self.check(True)
        self.configs.clear()
        with self.assertRaises(ValueError):
            self.check(True)

    def test_wrong_remote(self):
        self.slot["SoundRemotePlayer"] = self.graph
        for melee in (False, True):
            with self.assertRaises(ValueError):
                self.check(melee)
