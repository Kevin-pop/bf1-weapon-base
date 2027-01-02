"""Unit tests for headless HandlerApply materialization and ModData-Plus builder (incl. dual-ModData)."""
from __future__ import annotations

import hashlib
import json
import struct
import sys
import tempfile
import unittest
import uuid
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "plugin" / "BF1WeaponBase" / "tools"
TESTS = Path(__file__).resolve().parent
for p in (TOOLS, TESTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from split_mod_helpers import _build_ebx, _djb2, _make_loc_chunks, _make_simple_level_desc, _write_fbmod, _find_csc
from split_mod_core.binary_io import encode_cas
from split_mod_core.constants import H_TABLE, H_TEXT, TEX_PATCH_MAGIC
from split_mod_core.frostbite_db import (
    CatEntry,
    CatFile,
    DbGuid,
    DbInt32,
    DbInt64,
    DbList,
    DbObject,
    DbSha1,
    read_db_object,
    strip_frostbite_sig,
    write_cat,
    write_db_object,
    write_sb_with_offsets,
)
from split_mod_core.handler_materialize import (
    materialize_ebx_table,
    materialize_loc,
    materialize_tex_patch,
)
from split_mod_core.handlers import build_loc_reg, decode_loc_chunk
from split_mod_core.moddata_plus_builder import (
    PLUS_MANIFEST_NAME,
    build_moddata_plus,
    remove_moddata_plus,
)
from split_mod_core.moddata_reader import ModDataReader


def _make_pool_ebx(pool_val: int) -> bytes:
    """Minimal valid EBX with MemoryLevelDescriptionComponent.TextureStreamingPoolSize (9x int32, align=4)."""
    return _make_simple_level_desc(pool_val)


def _make_two_field_ebx(val_a: int, val_b: int) -> bytes:
    """Minimal valid EBX with two independent int32 fields (DataContainer foff=8,12, align=4, sz=16)."""
    name_tbl = bytearray(b"TwoFields\0FieldA\0FieldB\0")
    while len(name_tbl) % 16 != 0:
        name_tbl.append(0)
    h_cls = _djb2("TwoFields")
    h_a = _djb2("FieldA")
    h_b = _djb2("FieldB")
    hdr = bytearray(64)
    des = bytearray(name_tbl)
    des += struct.pack("<IHHII", h_a, 49405, 0, 8, 0)
    des += struct.pack("<IHHII", h_b, 49405, 0, 12, 0)
    des += struct.pack("<IIBBHH2x", h_cls, 0, 2, 4, 0, 16)
    des += struct.pack("<HH", 0, 1)
    while (len(hdr) + len(des)) % 16 != 0:
        des.append(0)
    pre = hdr + des
    while len(pre) % 16 != 0:
        pre.append(0)
    strs = bytearray(16)
    objs = bytearray(32)
    struct.pack_into("<ii", objs, 16, val_a, val_b)
    struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(objs), 0)
    struct.pack_into("<6H", pre, 16, 1, 1, 0, 1, 2, len(name_tbl))
    struct.pack_into("<3I", pre, 28, len(strs), 0, len(objs))
    return bytes(pre + strs + objs)


def _make_tex_patch(name: str, guid: uuid.UUID, chunk_size: int, spans: list[tuple[int, bytes]]) -> bytes:
    body = bytearray(guid.bytes_le)
    body.extend(struct.pack("<II", chunk_size, len(spans)))
    for off, data in spans:
        body.extend(struct.pack("<II", off, len(data)))
        body.extend(data)
    co = zlib.compressobj(level=6, wbits=-15)
    z = co.compress(bytes(body)) + co.flush()
    return f"format=1\nname={name}\n\0".encode("utf-8") + struct.pack("<I", TEX_PATCH_MAGIC) + z


def _pack_cas(dir_path: Path, payloads: list[bytes], cas_index: int = 1) -> list[CatEntry]:
    dir_path.mkdir(parents=True, exist_ok=True)
    buf = bytearray()
    entries: list[CatEntry] = []
    for p in payloads:
        off = len(buf)
        buf.extend(p)
        entries.append(CatEntry(sha1=hashlib.sha1(p).digest(), offset=off, size=len(p), logical_offset=0, cas_index=cas_index))
    (dir_path / f"cas_{cas_index:02d}.cas").write_bytes(bytes(buf))
    (dir_path / "cas.cat").write_bytes(write_cat(CatFile(entries=entries)))
    return entries


def _write_sb_and_toc(win32_dir: Path, sb_name: str, bundles: DbList) -> None:
    sb_bytes, offs = write_sb_with_offsets(bundles)
    (win32_dir / f"{sb_name}.sb").write_bytes(sb_bytes)
    t_bundles = DbList([
        DbObject([("id", bp), ("offset", DbInt64(bo)), ("size", DbInt64(bs))])
        for bp, bo, bs in offs
    ])
    toc_obj = DbObject([("bundles", t_bundles), ("chunks", DbList([])), ("cas", True), ("name", f"win32/{sb_name}")])
    (win32_dir / f"{sb_name}.toc").write_bytes(b"\x00\xd1\xce\x01" + b"\x00" * 552 + write_db_object(toc_obj))


class HandlerMaterializeTests(unittest.TestCase):
    def test_materialize_loc_round_trip(self):
        base_str, base_hist = _make_loc_chunks({0x1001: "Hello", 0x1002: "World"})
        delta = build_loc_reg([(0x1002, "BF1"), (0x1003, "NewSkin")])
        new_str, new_hist = materialize_loc(base_str, base_hist, [delta])
        decoded = decode_loc_chunk(new_str, new_hist)
        self.assertEqual(decoded[0x1001], "Hello")
        self.assertEqual(decoded[0x1002], "BF1")
        self.assertEqual(decoded[0x1003], "NewSkin")

    @unittest.skipUnless(_find_csc(), "Windows .NET Framework csc.exe required")
    def test_materialize_ebx_table_and_tex_patch(self):
        base_ebx = _make_pool_ebx(100)
        reg = b"format=1\nname=T1\nmax_i32=MemoryLevelDescriptionComponent.TextureStreamingPoolSize,250\n"
        merged = materialize_ebx_table(base_ebx, [reg])
        start = struct.unpack_from("<I", merged, 4)[0]
        nst = struct.unpack_from("<I", merged, 28)[0]
        got_val = struct.unpack_from("<i", merged, start + nst + 8)[0]
        self.assertEqual(got_val, 250)

        guid = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        base_chunk = b"\x00" * 64
        p1 = _make_tex_patch("P1", guid, 64, [(4, b"ABCD")])
        p2 = _make_tex_patch("P2", guid, 64, [(16, b"WXYZ")])
        patched = materialize_tex_patch(base_chunk, [p1, p2])
        self.assertEqual(patched[4:8], b"ABCD")
        self.assertEqual(patched[16:20], b"WXYZ")


class ModDataPlusBuilderTests(unittest.TestCase):
    def _build_env(self, td: Path):
        game = td / "BF1"
        base_dir = td / "base_cache"
        (base_dir / "ebx").mkdir(parents=True)
        (game / "Data").mkdir(parents=True)
        (game / "Data" / "sentinel.txt").write_text("KEEP_GAME_DATA", encoding="utf-8")

        stock_patch = game / "Patch"
        mod_root = game / "ModData"
        (stock_patch / "win32").mkdir(parents=True)
        (stock_patch / "layout.toc").write_bytes(b"\x00\xd1\xce\x01" + b"\x00" * 552 + write_db_object(DbObject([])))

        # Base assets
        stock_two = _make_two_field_ebx(1, 2)
        base_a_two = _make_two_field_ebx(10, 2)   # edits FieldA only
        base_b_two = _make_two_field_ebx(1, 20)   # edits FieldB only
        base_b_conflict = _make_two_field_ebx(99, 2)  # conflicts with BaseA on FieldA
        stock_pool = _make_pool_ebx(100)
        base_a_only = encode_cas(b"BASE_A_ONLY_EBX")
        base_b_only = encode_cas(b"BASE_B_ONLY_EBX")
        overlay_added = encode_cas(b"OVERLAY_ADDED_EBX")
        overlay_chunk = encode_cas(b"OVERLAY_GLOBAL_CHUNK")

        bin_g = uuid.UUID("a1000000-0000-0000-0000-000000000001")
        hist_g = uuid.UUID("a1000000-0000-0000-0000-000000000002")
        loc_str, loc_hist = _make_loc_chunks({0x1001: "Stock"})
        loc_ebx = _build_ebx(
            imports=[],
            fields=[(_djb2("BinaryChunk"), 0, 0, 0), (_djb2("HistogramChunk"), 0, 0, 16)],
            classes=[("Loc", 0, 2)],
            insts=[(0, 1)],
            arrays=[],
            strings=b"\0",
            objs=bin_g.bytes_le + hist_g.bytes_le + b"\0" * 16,
            body=b"",
            exported=0,
        )

        # Save stock reference EBXs in base_cache
        (base_dir / "ebx" / "gameplay__weapons__shared_two.ebx").write_bytes(stock_two)
        (base_dir / "ebx" / "gameplay__weapons__pool_tbl.ebx").write_bytes(stock_pool)

        # Stock Patch
        s_cas = _pack_cas(stock_patch / "win32" / "inst", [
            encode_cas(stock_two),
            encode_cas(stock_pool),
            encode_cas(loc_ebx),
            encode_cas(loc_str),
            encode_cas(loc_hist),
        ])
        _write_sb_and_toc(stock_patch / "win32", "weapons", DbList([
            DbObject([
                ("path", "win32/weapons/main"),
                ("ebx", DbList([
                    DbObject([("name", "gameplay/weapons/shared_two"), ("sha1", DbSha1(s_cas[0].sha1)), ("originalSize", DbInt64(len(stock_two)))]),
                    DbObject([("name", "gameplay/weapons/pool_tbl"), ("sha1", DbSha1(s_cas[1].sha1)), ("originalSize", DbInt64(len(stock_pool)))]),
                    DbObject([("name", "localization/fs_zh_loc"), ("sha1", DbSha1(s_cas[2].sha1)), ("originalSize", DbInt64(len(loc_ebx)))]),
                ])),
                ("res", DbList([])),
                ("chunks", DbList([])),
            ])
        ]))
        c0_stock = b"\x00\xd1\xce\x01" + b"\x00" * 552 + write_db_object(DbObject([("chunks", DbList([
            DbObject([("id", DbGuid(bin_g.bytes_le)), ("sha1", DbSha1(s_cas[3].sha1)), ("logicalSize", DbInt32(len(loc_str)))]),
            DbObject([("id", DbGuid(hist_g.bytes_le)), ("sha1", DbSha1(s_cas[4].sha1)), ("logicalSize", DbInt32(len(loc_hist)))]),
        ]))]))
        (stock_patch / "win32" / "chunks0.toc").write_bytes(c0_stock)

        # Profile BaseA
        base_a = mod_root / "BaseA"
        (base_a / "Patch" / "win32").mkdir(parents=True)
        (base_a / "Patch" / "layout.toc").write_bytes((stock_patch / "layout.toc").read_bytes())
        (base_a / "Patch" / "mods.json").write_text(json.dumps([{"name": "BaseA", "version": "1.0", "file_name": "BaseA.fbmod", "category": "Base", "link": ""}]), encoding="utf-8")
        a_cas = _pack_cas(base_a / "Patch" / "win32" / "inst", [
            encode_cas(base_a_two),
            encode_cas(stock_pool),
            encode_cas(loc_ebx),
            base_a_only,
            encode_cas(loc_str),
            encode_cas(loc_hist),
        ])
        _write_sb_and_toc(base_a / "Patch" / "win32", "weapons", DbList([
            DbObject([
                ("path", "win32/weapons/main"),
                ("ebx", DbList([
                    DbObject([("name", "gameplay/weapons/shared_two"), ("sha1", DbSha1(a_cas[0].sha1)), ("originalSize", DbInt64(len(base_a_two)))]),
                    DbObject([("name", "gameplay/weapons/pool_tbl"), ("sha1", DbSha1(a_cas[1].sha1)), ("originalSize", DbInt64(len(stock_pool)))]),
                    DbObject([("name", "localization/fs_zh_loc"), ("sha1", DbSha1(a_cas[2].sha1)), ("originalSize", DbInt64(len(loc_ebx)))]),
                    DbObject([("name", "gameplay/weapons/base_a_only"), ("sha1", DbSha1(a_cas[3].sha1)), ("originalSize", DbInt64(15))]),
                ])),
                ("res", DbList([])),
                ("chunks", DbList([])),
            ])
        ]))
        c0_a = b"\x00\xd1\xce\x01" + b"\x00" * 552 + write_db_object(DbObject([("chunks", DbList([
            DbObject([("id", DbGuid(bin_g.bytes_le)), ("sha1", DbSha1(a_cas[4].sha1)), ("logicalSize", DbInt32(len(loc_str)))]),
            DbObject([("id", DbGuid(hist_g.bytes_le)), ("sha1", DbSha1(a_cas[5].sha1)), ("logicalSize", DbInt32(len(loc_hist)))]),
        ]))]))
        (base_a / "Patch" / "win32" / "chunks0.toc").write_bytes(c0_a)

        # Profile BaseB (for dual-ModData merge)
        base_b = mod_root / "BaseB"
        (base_b / "Patch" / "win32").mkdir(parents=True)
        (base_b / "Patch" / "layout.toc").write_bytes((stock_patch / "layout.toc").read_bytes())
        (base_b / "Patch" / "mods.json").write_text(json.dumps([{"name": "BaseB", "version": "2.0", "file_name": "BaseB.fbmod", "category": "Overlay", "link": ""}]), encoding="utf-8")
        b_cas = _pack_cas(base_b / "Patch" / "win32" / "inst", [encode_cas(base_b_two), base_b_only])
        _write_sb_and_toc(base_b / "Patch" / "win32", "weapons", DbList([
            DbObject([
                ("path", "win32/weapons/main"),
                ("ebx", DbList([
                    DbObject([("name", "gameplay/weapons/shared_two"), ("sha1", DbSha1(b_cas[0].sha1)), ("originalSize", DbInt64(len(base_b_two)))]),
                    DbObject([("name", "gameplay/weapons/base_b_only"), ("sha1", DbSha1(b_cas[1].sha1)), ("originalSize", DbInt64(15))]),
                ])),
                ("res", DbList([])),
                ("chunks", DbList([])),
            ])
        ]))
        (base_b / "Patch" / "win32" / "chunks0.toc").write_bytes(c0_stock)

        # Profile BaseConflict (true FieldA conflict with BaseA)
        base_c = mod_root / "BaseConflict"
        (base_c / "Patch" / "win32").mkdir(parents=True)
        (base_c / "Patch" / "layout.toc").write_bytes((stock_patch / "layout.toc").read_bytes())
        c_cas = _pack_cas(base_c / "Patch" / "win32" / "inst", [encode_cas(base_b_conflict)])
        _write_sb_and_toc(base_c / "Patch" / "win32", "weapons", DbList([
            DbObject([
                ("path", "win32/weapons/main"),
                ("ebx", DbList([
                    DbObject([("name", "gameplay/weapons/shared_two"), ("sha1", DbSha1(c_cas[0].sha1)), ("originalSize", DbInt64(len(base_b_conflict)))]),
                ])),
                ("res", DbList([])),
                ("chunks", DbList([])),
            ])
        ]))
        (base_c / "Patch" / "win32" / "chunks0.toc").write_bytes(c0_stock)

        # Overlay .fbmod with added EBX + H_TABLE + H_TEXT + global chunk
        ov_fbmod = td / "ExtraAddon.fbmod"
        chk_g = uuid.UUID("99999999-0000-0000-0000-000000000001")
        tbl_reg = b"format=1\nname=ADDON\nmax_i32=MemoryLevelDescriptionComponent.TextureStreamingPoolSize,300\n"
        loc_reg = build_loc_reg([(0x2001, "AddonName"), (0x2002, "新皮肤")])
        _write_fbmod(ov_fbmod, [
            {"kind": "ebx", "name": "gameplay/weapons/addon_new", "payload": overlay_added, "size": 17, "flags": 0x08},
            {"kind": "ebx", "name": "gameplay/weapons/pool_tbl", "payload": tbl_reg, "size": len(tbl_reg), "handler": H_TABLE},
            {"kind": "ebx", "name": "localization/fs_zh_loc", "payload": loc_reg, "size": len(loc_reg), "handler": H_TEXT},
            {"kind": "chunk", "name": str(chk_g), "payload": overlay_chunk, "size": 20, "flags": 0x02, "extra_bytes": b"\0" * 24},
        ], title="ExtraAddon")

        return game, base_dir, base_a, base_b, base_c, ov_fbmod, (bin_g, hist_g, chk_g)

    @unittest.skipUnless(_find_csc(), "Windows .NET Framework csc.exe required")
    def test_build_plus_with_fbmod_handlers_and_safe_remove(self):
        with tempfile.TemporaryDirectory() as td:
            game, base_dir, base_a, _base_b, _base_c, ov_fbmod, (bin_g, hist_g, chk_g) = self._build_env(Path(td))
            res = build_moddata_plus(base_a, [ov_fbmod], game_dir=game, base_dir=base_dir)
            plus_dir = Path(res["output_dir"])
            self.assertEqual(plus_dir.name, "BaseA-Plus")
            self.assertTrue((plus_dir / PLUS_MANIFEST_NAME).is_file())
            self.assertEqual(res["manifest"]["materialized_handlers"], {"H_TABLE": 1, "H_TEXT": 1})

            rdr = ModDataReader(plus_dir, game_dir=game, use_cache=False)
            by_k = {(r["kind"], r["name"]): r for r in rdr.records}
            self.assertIn(("ebx", "gameplay/weapons/base_a_only"), by_k)
            self.assertIn(("ebx", "gameplay/weapons/addon_new"), by_k)
            self.assertIn(("chunk", str(chk_g)), by_k)

            # Verify H_TABLE materialized to 300
            pool_raw = rdr.read_unpacked(by_k[("ebx", "gameplay/weapons/pool_tbl")])
            start = struct.unpack_from("<I", pool_raw, 4)[0]
            nst = struct.unpack_from("<I", pool_raw, 28)[0]
            self.assertEqual(struct.unpack_from("<i", pool_raw, start + nst + 8)[0], 300)

            # Verify H_TEXT materialized into loc chunks
            decoded = decode_loc_chunk(
                rdr.read_unpacked(by_k[("chunk", str(bin_g))]),
                rdr.read_unpacked(by_k[("chunk", str(hist_g))]),
            )
            self.assertEqual(decoded[0x1001], "Stock")
            self.assertEqual(decoded[0x2001], "AddonName")
            self.assertEqual(decoded[0x2002], "新皮肤")

            # Safe uninstall must NOT delete game Data sentinel
            remove_moddata_plus(plus_dir)
            self.assertFalse(plus_dir.exists())
            self.assertTrue((game / "Data" / "sentinel.txt").is_file())

    def test_build_plus_dual_moddata_three_way_merge_and_strict_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            game, base_dir, base_a, base_b, base_c, _ov_fbmod, _guids = self._build_env(Path(td))
            res = build_moddata_plus(base_a, [base_b], out_name="Combo-AB-Plus", game_dir=game, base_dir=base_dir)
            self.assertEqual(res["manifest"]["merged_ebx_count"], 1)
            self.assertEqual(res["manifest"]["overridden_conflicts"], [])

            plus_dir = Path(res["output_dir"])
            rdr = ModDataReader(plus_dir, game_dir=game, use_cache=False)
            by_k = {(r["kind"], r["name"]): r for r in rdr.records}
            self.assertIn(("ebx", "gameplay/weapons/base_a_only"), by_k)
            self.assertIn(("ebx", "gameplay/weapons/base_b_only"), by_k)

            # Verify merged TwoFields has FieldA=10 (from BaseA) AND FieldB=20 (from BaseB)!
            two_raw = rdr.read_unpacked(by_k[("ebx", "gameplay/weapons/shared_two")])
            start = struct.unpack_from("<I", two_raw, 4)[0]
            nst = struct.unpack_from("<I", two_raw, 28)[0]
            fa, fb = struct.unpack_from("<ii", two_raw, start + nst + 16)
            self.assertEqual((fa, fb), (10, 20))

            # Verify strict conflict rejects true FieldA conflict
            with self.assertRaises(ValueError):
                build_moddata_plus(base_a, [base_c], out_name="Conflict-Plus", game_dir=game, base_dir=base_dir, conflict_policy="strict")

            # Verify mods.json preserves both BaseA and BaseB
            mj = json.loads((plus_dir / "Patch" / "mods.json").read_text(encoding="utf-8"))
            self.assertEqual([m["name"] for m in mj], ["BaseA", "BaseB"])

            remove_moddata_plus(plus_dir)
            self.assertTrue((game / "Data" / "sentinel.txt").is_file())


if __name__ == "__main__":
    unittest.main()
