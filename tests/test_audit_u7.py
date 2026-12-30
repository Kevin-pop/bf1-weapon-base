"""ABI 1 contract, using no Frosty or game files."""
import hashlib
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/bf1-weapon-mod/scripts"))
import audit_gate
import audit_u7
import weapon_checks as wc
import weapon_job

KEY = hashlib.sha256(b"synthetic input").digest()
PROFILE = {"route-a": KEY.hex(), "route-b": KEY.hex()}
HEADER = b"format=7\nabi=1\nname=test\n\0"
LOCAL = audit_u7.LOCAL


def ints(*n):
    return struct.pack("<"+"I"*len(n), *n)


def unit(ref=LOCAL, fix=48, ops=(), owner=b"test", blob=None):
    prefix = (b"PRO7"+ints(len(owner))+owner+ints(8)+b"\1"+ints(0, 1)
              +bytes(range(16))+ints(LOCAL, 1))
    # One node with a self-reference and no shared group or dynamic fields.
    node = ints(0, 0, 0, 0, 0, 0, 0, 0xffffffff, 1, fix)
    if blob is None:
        data = bytearray(60)
        data[:8] = b"GD.DATAb"
        struct.pack_into(">II", data, 8, len(data), 56)
        struct.pack_into(">I", data, 48, ref)
        node += ints(len(data))+data
    else:
        node += ints(0)+blob+ints(52, audit_u7.FIRST)
    return prefix+node+ints(len(ops))+b"".join(ints(*op) for op in ops)


def directory(*blocks):
    data = HEADER + b"BWL7" + ints(len(blocks))
    for key, value in blocks:
        packed = zlib.compress(value, wbits=-15)
        data += key + ints(len(packed), len(value)) + packed
    return data


class WireTest(unittest.TestCase):
    def setUp(self):
        inv = patch.object(audit_u7, "inventory", return_value=PROFILE)
        inv.start()
        self.addCleanup(inv.stop)

    def test_two_routes_one_bank(self):
        reg = wc.registration(directory((KEY, unit())))
        self.assertEqual(reg["exports"], [bytes(range(16)).hex()])
        self.assertEqual(reg["banks"][KEY.hex()]["relocations"], 1)
        self.assertEqual(reg["extensions"], ["format=7"])
        self.assertEqual(reg["actions"], {})
        self.assertTrue(wc.map_errors({"route-a": 1}, {"map_names": list(PROFILE)}))

    def test_corruption_rejected(self):
        data = directory((KEY, unit()))
        bad = (data.replace(b"abi=1", b"abi=2"), data.replace(b"format=7", b"format=7\nabi=1"),
               data[:-1], data+b"x", directory((KEY, unit()), (KEY, unit())),
               directory((bytes(32), unit())), directory((KEY, unit()), (bytes(32), b"wrong")),
               directory((KEY, unit(ref=LOCAL+1))), directory((KEY, unit(fix=49))),
               directory((KEY, unit(owner=b"other"))), directory((KEY, unit(blob=bytes(32)))),
               directory((KEY, unit()+b"x")))
        for i, item in enumerate(bad):
            with self.subTest(i=i), self.assertRaises(ValueError):
                wc.registration(item)

    def test_operations(self):
        a, b = audit_u7.FIRST, audit_u7.FIRST+1
        push, index = (3, a, 48, 16, LOCAL), (4, a, 64, 2, 0)
        works = (push, index, (5, a, 80, 4, 0), (1, b, 48, 16, LOCAL))
        reg = wc.registration(directory((KEY, unit(ops=works))))
        self.assertEqual(reg["banks"][KEY.hex()]["ops"], 4)
        for ops in [(index,), (push, (4, b, 64, 2, 0)), (push, (1, a, 48, 16, LOCAL)),
                    ((6, a, 48, 16, LOCAL),), ((2, a, 48, 4, LOCAL+1),)]:
            with self.subTest(ops=ops), self.assertRaises(ValueError):
                wc.registration(directory((KEY, unit(ops=ops))))

    def test_compatibility(self):
        reg = wc.registration(directory((KEY, unit())))
        for sha, build, fail in [(wc.LAB3, "0.3-lab3 public", True), (wc.U7, "0.7.0-lab1 public", False),
                                 (wc.U71, "0.7.1-lab1 public", False)]:
            result = dict(packages=[dict(animation=dict(registrations={"a": reg}))], errors=[], warnings=[])
            with patch.object(wc, "plugin_info", return_value={"sha256": sha, "build": build}):
                wc.plugin_match(result, "test.dll")
            self.assertEqual(bool(result["errors"]), fail)
            self.assertEqual(build in weapon_job.supported_builds(["ammo.1", "format=7"]), not fail)
            if fail:
                msg = result["errors"][0]
                self.assertEqual(audit_gate.grade("整组", audit_gate.classify(msg), "bad", msg), "bad")

    def test_reused_stock_clips(self):
        """A controller that points at a stock library clip needs one more waiting slot."""
        def controller(values, count=None):
            data = bytearray(64+4*len(values)+4)
            data[:8] = b"GD.DATAb"
            struct.pack_into(">II", data, 8, len(data), len(data)-4)
            struct.pack_into(">I", data, 36, audit_u7.CONTROLLER)
            struct.pack_into(">I", data, 48, len(values) if count is None else count)
            struct.pack_into(">Q", data, 56, 48)
            struct.pack_into(">"+"I"*len(values), data, 64, *values)
            return memoryview(data)

        def count(rec):
            return audit_u7.stock_clips(rec, audit_u7.audit_ant.u(rec, 12))
        self.assertEqual(count(controller([5, 5, 0, audit_u7.FIRST, LOCAL])), 2)
        with self.assertRaises(ValueError):
            count(controller([5], 9))
        for sizes, sha, build, errors, warnings in [
                ((6,), wc.U7, "0.7.0-lab1 public", 0, 0), ((4, 3), wc.U7, "0.7.0-lab1 public", 1, 0),
                ((28,), wc.U71, "0.7.1-lab1 public", 0, 0), ((28,), None, None, 0, 1)]:
            with self.subTest(sizes=sizes, build=build):
                packs = [dict(animation=dict(registrations={"map": dict(
                    extensions=["format=7"], owner=str(i), banks={"b": dict(stock_clips=n)})})) for i, n in enumerate(sizes)]
                result = dict(packages=packs, errors=[], warnings=[])
                with patch.object(wc, "plugin_info", return_value={"sha256": sha, "build": build}):
                    wc.plugin_match(result, "test.dll" if sha else None)
                hits = [[m for m in result[k] if m.startswith("Clip slots")] for k in ("errors", "warnings")]
                self.assertEqual([len(h) for h in hits], [errors, warnings])
                for msg in hits[0]:
                    self.assertEqual(audit_gate.classify(msg), "D27")

    def test_old_pose_limit(self):
        self.assertIn("0.3-lab3 public", weapon_job.supported_builds(["ammo.15", "ammo.bones"]))
        self.assertNotIn("0.3-lab3 public", weapon_job.supported_builds(["ammo.16"]))
        self.assertIn("0.7.0-lab1 public", weapon_job.supported_builds(["ammo.30"]))

    def test_u6_metadata(self):
        entries = dict(format="6", requires="bank,dispatch,conditions", entry="00"*16,
                       name="test", base="example", excludeLike="Knife")
        entries.update({"track.Hit": "11"*16, "dispatch.0": "Hit|a|b|c|d|allow"})
        self.assertEqual(wc.normalize_u6(entries)["clip.Hit"], "11"*16)
        with self.assertRaises(ValueError):
            wc.normalize_u6(dict(entries, requires="bank"))
        with self.assertRaises(ValueError):
            wc.normalize_u6(dict(entries, typo="x"))


if __name__ == "__main__":
    unittest.main()
