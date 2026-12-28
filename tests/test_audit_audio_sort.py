"""Synthetic BF1 graph with mixed alignments, external pointers and an array of pointers."""
from pathlib import Path
import hashlib
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"skills/bf1-weapon-mod/scripts"))
from audio_ebx import decode
from audit_engine import unsorted_objects
from bf1_payload import h32
import fix_audio_exports as fix


def key(n):
    return bytes([n])*16


def make_graph(ids=(3, 1, 2), *, pointer=2):
    names = ["SoundPatchAsset", "Node", "array", "Next", "Links", "Value", "Target"]
    labels = bytearray(b"".join(n.encode()+b"\0" for n in names))
    fix.pad16(labels)
    head = bytearray(64) + key(6) + key(7) + labels
    fields = [("Next", 3, 0, 8), ("Links", 4, 2, 12), ("Target", 3, 0, 0),
              ("Value", 16, 0, 4), ("Value", 3, 0, 0)]
    for name, kind, ref, offset in fields:
        head.extend(struct.pack("<IHHII", h32(name), kind << 4, ref, offset, 0))
    for name, begin, size, align, step in [
            ("SoundPatchAsset", 0, 2, 4, 24), ("Node", 2, 2, 16, 16), ("array", 4, 1, 4, 4)]:
        head.extend(struct.pack("<IIBBHHH", h32(name), begin, size, align, 0, step, 0))
    head.extend(struct.pack("<4H", 0, 1, 1, 3))
    fix.pad16(head)
    head.extend(struct.pack("<6I", 0, 0, 0, 4, 3, 2))
    fix.pad16(head)
    objects = key(9)+struct.pack("<4I", pointer, 1, 0, 0)
    for uid, target in zip(ids, (3, 4, 0x80000000), strict=True):
        objects += key(uid)+struct.pack("<4I", target, uid * 100, 0, 0)
    objects += bytes(16)
    arrays = struct.pack("<4I", 3, 2, 4, 0)
    struct.pack_into("<4I6H3I", head, 0, 0x0fb2d1ce, len(head), len(objects)+len(arrays), 1,
                     2, 2, 2, 3, len(fields), len(labels), 0, 2, len(objects))
    head[40:56] = key(8)
    return bytes(head)+objects+arrays


def package():
    owner = bytearray(64)
    struct.pack_into("<I", owner, 12, 1)
    owner += key(8)+key(3)
    meta = bytearray(b"\x03bf1"+struct.pack("<I", 42)+b"Test 1.0\0tester\0test\0001.0\0description\0\0")
    meta.extend(struct.pack("<I", 2))
    table, body = bytearray(), bytearray()
    for i, raw in enumerate((make_graph(), bytes(owner))):
        block = fix.pack_blocks(raw)
        meta.extend(struct.pack("<Bi", 1, i)+f"asset{i}".encode()+b"\0")
        meta.extend(hashlib.sha1(block).digest()+struct.pack("<QBIBI", len(raw), 0, 0, 0, 0))
        table.extend(struct.pack("<QQ", len(body), len(block)))
        body.extend(block)
    return struct.pack("<8sIQI", b"FROSTY\0\1", 5, 24+len(meta), 2)+meta+table+body


class AudioOrder(unittest.TestCase):
    def test_graph_links(self):
        raw = make_graph()
        self.assertIn(key(8)+key(3), unsorted_objects(raw))
        fixed, info = fix.repair_graph(raw)
        self.assertEqual(info["internal_pointers"], 5)
        self.assertFalse(unsorted_objects(fixed))
        result = decode(fixed)
        self.assertEqual([uid for _, uid, _ in result], [key(8)+key(i) for i in (9, 1, 2, 3)])
        self.assertEqual(result[0][2], {"Next": 3, "Links": [3, 2, None]})
        self.assertEqual(result[3][2], {"Target": 1, "Value": 300})
        self.assertEqual(result[1][2], {"Target": 2, "Value": 100})
        self.assertEqual(result[2][2], {"Target": key(6)+key(7), "Value": 200})
        self.assertEqual(fix.repair_graph(fixed)[0], fixed)

    def test_invalid_graph(self):
        mixed = bytearray(make_graph())
        struct.pack_into("<H", mixed, 18, 1)
        for raw in [make_graph((2, 2, 1)), make_graph((0, 1, 2)), make_graph(pointer=9),
                    make_graph()[:-1], bytes(mixed)]:
            with self.assertRaises(ValueError):
                fix.repair_graph(raw)

    def test_side_by_side_build_and_read_only_default(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d)/"old-1.0.fbmod", Path(d)/"new-1.1.fbmod"
            src.write_bytes(package())
            self.assertEqual(fix.run(src)["graphs"][0]["failed_lookups"], 1)
            self.assertFalse(dst.exists())
            with self.assertRaises(ValueError):
                fix.run(src, src)
            self.assertEqual(fix.run(src, dst)["version"], "1.1")
            self.assertEqual(fix.run(dst)["graphs"], [])
            self.assertEqual(src.read_bytes(), package())
            with self.assertRaises(ValueError):
                fix.run(src, dst)

    def test_no_unnecessary_version(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d)/"v1.0.fbmod"
            src.write_bytes(package())
            dst = Path(d)/"v1.1.fbmod"
            fix.run(src, dst)
            unused = Path(d)/"v1.2.fbmod"
            self.assertNotIn("mod", fix.run(dst, unused))
            self.assertFalse(unused.exists())
