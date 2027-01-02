"""Unit tests for Frostbite DbObject/CatFile codecs and ModDataReader."""
from __future__ import annotations

import hashlib
import json
import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "plugin" / "BF1WeaponBase" / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from split_mod_core.binary_io import ModReaderFactory, encode_cas, list_input_files, record_source_path
from split_mod_core.conflicts import inspect_mod
from split_mod_core.frostbite_db import (
    CatEntry,
    CatFile,
    CatPatchEntry,
    DbFloat32,
    DbFloat64,
    DbGuid,
    DbInt32,
    DbInt64,
    DbList,
    DbObject,
    DbSha1,
    read_cat,
    read_db_object,
    write_cat,
    write_db_object,
)
from split_mod_core.moddata_reader import ModDataReader, is_moddata_dir


class FrostbiteDbTests(unittest.TestCase):
    def test_db_object_round_trip_all_types(self):
        guid_b = bytes(range(16))
        sha1_b = bytes(range(20))
        root = DbObject([
            ("name", "win32/ui"),
            ("flag", True),
            ("flag_off", False),
            ("i32", DbInt32(-42)),
            ("i64", DbInt64(1234567890123)),
            ("f32", DbFloat32(1.5)),
            ("f64", DbFloat64(3.141592653589793)),
            ("guid", DbGuid(guid_b)),
            ("sha1", DbSha1(sha1_b)),
            ("meta", b"\x01\x02\x03\x04"),
            ("items", DbList([
                DbObject([("k", "v1")]),
                DbObject([("k", "v2")]),
            ])),
        ])
        raw = write_db_object(root)
        parsed, end = read_db_object(raw)
        self.assertEqual(end, len(raw))
        self.assertEqual(parsed, root)
        self.assertEqual(write_db_object(parsed), raw)
        self.assertIsInstance(parsed["i32"], DbInt32)
        self.assertIsInstance(parsed["i64"], DbInt64)
        self.assertIsInstance(parsed["f32"], DbFloat32)
        self.assertIsInstance(parsed["f64"], DbFloat64)
        self.assertIsInstance(parsed["guid"], DbGuid)
        self.assertIsInstance(parsed["sha1"], DbSha1)
        self.assertEqual(parsed["meta"], b"\x01\x02\x03\x04")

    def test_cat_file_round_trip_with_sig(self):
        cat = CatFile(
            entries=[
                CatEntry(sha1=b"\x11" * 20, offset=0, size=128, logical_offset=0, cas_index=1),
                CatEntry(sha1=b"\x22" * 20, offset=128, size=256, logical_offset=0, cas_index=2),
            ],
            patches=[
                CatPatchEntry(sha1=b"\x33" * 20, base_sha1=b"\x44" * 20, delta_sha1=b"\x55" * 20),
            ],
        )
        raw = write_cat(cat, signed_header=True)
        self.assertEqual(raw[:4], b"\x00\xd1\xce\x01")
        self.assertEqual(len(raw), 556 + 24 + 2 * 36 + 60)
        parsed = read_cat(raw)
        self.assertEqual(parsed.entries, cat.entries)
        self.assertEqual(parsed.patches, cat.patches)
        self.assertEqual(parsed.trailing, b"")
        self.assertEqual(write_cat(parsed, signed_header=True), raw)
        self.assertEqual(parsed.by_sha1[b"\x22" * 20].offset, 128)


def _pack_cas_file(dir_path: Path, payloads: list[bytes], cas_index: int = 1) -> list[CatEntry]:
    dir_path.mkdir(parents=True, exist_ok=True)
    cas_buf = bytearray()
    entries: list[CatEntry] = []
    for p in payloads:
        off = len(cas_buf)
        cas_buf.extend(p)
        sha1 = hashlib.sha1(p).digest()
        entries.append(CatEntry(sha1=sha1, offset=off, size=len(p), logical_offset=0, cas_index=cas_index))
    (dir_path / f"cas_{cas_index:02d}.cas").write_bytes(bytes(cas_buf))
    (dir_path / "cas.cat").write_bytes(write_cat(CatFile(entries=entries)))
    return entries


def _make_sb(bundles: list[tuple[str, list[DbObject], list[DbObject], list[DbObject]]]) -> bytes:
    blist = DbList()
    for path, ebx, res, chunks in bundles:
        blist.append(DbObject([
            ("path", path),
            ("ebx", DbList(ebx)),
            ("res", DbList(res)),
            ("chunks", DbList(chunks)),
        ]))
    return write_db_object(DbObject([("bundles", blist)]))


class ModDataReaderTests(unittest.TestCase):
    def _build_fixture(self, td: Path) -> tuple[Path, Path, dict[str, bytes]]:
        game = td / "BF1"
        stock_patch = game / "Patch"
        mod_root = game / "ModData"
        profile = mod_root / "DemoProfile"
        mod_patch = profile / "Patch"

        (stock_patch / "win32").mkdir(parents=True)
        (mod_patch / "win32").mkdir(parents=True)
        (stock_patch / "layout.toc").write_bytes(b"\x00\xd1\xce\x01" + b"\x00" * 552 + write_db_object(DbObject([])))
        (mod_patch / "layout.toc").write_bytes(b"\x00\xd1\xce\x01" + b"\x00" * 552 + write_db_object(DbObject([])))
        (mod_patch / "mods.json").write_text(
            json.dumps([{"name": "Demo Pack", "version": "1.2", "category": "Weapons"}]),
            encoding="utf-8",
        )

        # Raw payloads (CAS-encoded)
        p_unchanged = encode_cas(b"SAME_EBX_DATA")
        p_stock_mod = encode_cas(b"STOCK_OLD_EBX")
        p_mod_edit = encode_cas(b"MOD_NEW_EBX_DATA")
        p_added_ebx = encode_cas(b"ADDED_EBX_PAYLOAD")
        p_added_res = encode_cas(b"ADDED_RES_PAYLOAD")
        p_added_chk = encode_cas(b"GLOBAL_CHUNK_DATA")

        s_entries = _pack_cas_file(stock_patch / "win32" / "inst", [p_unchanged, p_stock_mod])
        m_entries = _pack_cas_file(mod_patch / "win32" / "inst", [p_unchanged, p_mod_edit, p_added_ebx, p_added_res, p_added_chk])

        stock_sb = _make_sb([(
            "win32/weapons/test",
            [
                DbObject([("name", "gameplay/weapons/unchanged"), ("sha1", DbSha1(s_entries[0].sha1)), ("originalSize", DbInt64(13))]),
                DbObject([("name", "gameplay/weapons/edited"), ("sha1", DbSha1(s_entries[1].sha1)), ("originalSize", DbInt64(13))]),
            ],
            [],
            [],
        )])
        mod_sb = _make_sb([(
            "win32/weapons/test",
            [
                DbObject([("name", "gameplay/weapons/unchanged"), ("sha1", DbSha1(m_entries[0].sha1)), ("originalSize", DbInt64(13))]),
                DbObject([("name", "gameplay/weapons/edited"), ("sha1", DbSha1(m_entries[1].sha1)), ("originalSize", DbInt64(16))]),
                DbObject([("name", "gameplay/weapons/added"), ("sha1", DbSha1(m_entries[2].sha1)), ("originalSize", DbInt64(17))]),
            ],
            [
                DbObject([
                    ("name", "gameplay/weapons/added_tex"),
                    ("sha1", DbSha1(m_entries[3].sha1)),
                    ("originalSize", DbInt64(17)),
                    ("resType", DbInt32(0x6BDE20BA)),
                    ("resRid", DbInt64(0x123456789)),
                    ("resMeta", b"\xAA" * 16),
                ]),
            ],
            [],
        )])
        (stock_patch / "win32" / "weapons.sb").write_bytes(stock_sb)
        (mod_patch / "win32" / "weapons.sb").write_bytes(mod_sb)

        chk_guid = uuid.UUID("12345678-1234-5678-1234-567812345678")
        c0_stock = b"\x00\xd1\xce\x01" + b"\x00" * 552 + write_db_object(DbObject([("chunks", DbList([]))]))
        c0_mod = b"\x00\xd1\xce\x01" + b"\x00" * 552 + write_db_object(DbObject([("chunks", DbList([
            DbObject([("id", DbGuid(chk_guid.bytes_le)), ("sha1", DbSha1(m_entries[4].sha1)), ("logicalSize", DbInt32(17))]),
        ]))]))
        (stock_patch / "win32" / "chunks0.toc").write_bytes(c0_stock)
        (mod_patch / "win32" / "chunks0.toc").write_bytes(c0_mod)

        return mod_root, profile, {
            "edited": b"MOD_NEW_EBX_DATA",
            "added": b"ADDED_EBX_PAYLOAD",
            "added_tex": b"ADDED_RES_PAYLOAD",
            "chunk": b"GLOBAL_CHUNK_DATA",
        }

    def test_diff_reader_factory_list_and_inspect(self):
        with tempfile.TemporaryDirectory() as td:
            mod_root, profile, wants = self._build_fixture(Path(td))
            self.assertTrue(is_moddata_dir(profile))
            self.assertFalse(is_moddata_dir(mod_root))

            listed = list_input_files(mod_root)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["file_type"], "moddata")
            self.assertEqual(listed[0]["title"], "Demo Pack")
            self.assertGreater(listed[0]["bytes"], 0)

            rdr = ModReaderFactory.open(profile)
            self.assertIsInstance(rdr, ModDataReader)
            by_name = {(r["kind"], r["name"]): r for r in rdr.records}

            # Unchanged EBX must be excluded
            self.assertNotIn(("ebx", "gameplay/weapons/unchanged"), by_name)

            edited = by_name[("ebx", "gameplay/weapons/edited")]
            self.assertEqual(edited["flags"], 0x00)
            self.assertEqual(rdr.read_unpacked(edited), wants["edited"])
            self.assertTrue(record_source_path(rdr, edited).endswith("cas_01.cas"))

            added = by_name[("ebx", "gameplay/weapons/added")]
            self.assertEqual(added["flags"], 0x08)
            self.assertEqual(rdr.read_unpacked(added), wants["added"])

            added_res = by_name[("res", "gameplay/weapons/added_tex")]
            self.assertEqual(added_res["flags"], 0x08)
            self.assertEqual(added_res["res_type"], 0x6BDE20BA)
            self.assertEqual(added_res["res_rid"], 0x123456789)
            self.assertEqual(rdr.read_unpacked(added_res), wants["added_tex"])

            chk = by_name[("chunk", "12345678-1234-5678-1234-567812345678")]
            self.assertEqual(chk["flags"], 0x02)
            self.assertEqual(rdr.read_unpacked(chk), wants["chunk"])
            self.assertEqual(len(chk["extra_bytes"]), 24)

            info = inspect_mod(profile, scan_deps=False)
            self.assertEqual(info["total_records"], 4)
            self.assertGreater(info["total_bytes"], 0)
            w_mod = next(m for m in info["modules"] if m["key"] == "weapons")
            self.assertEqual(w_mod["count"], 3)


if __name__ == "__main__":
    unittest.main()
