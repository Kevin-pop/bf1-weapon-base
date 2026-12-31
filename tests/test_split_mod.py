import hashlib
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin" / "BF1WeaponBase"
TOOLS = PLUGIN / "tools"
SRC = PLUGIN / "src"

sys.path.insert(0, str(TOOLS))
import export_base_assets
import split_mod


def _djb2(name: str) -> int:
    h = 5381
    for b in name.encode("utf-8"):
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    return h


def _pad16(buf: bytearray):
    while len(buf) % 16:
        buf.append(0)


def _make_cas_raw(data: bytes) -> bytes:
    n = len(data)
    return struct.pack(">IBBH", n, 0, 0x70 | (n >> 16), n & 0xFFFF) + data


def _build_ebx(imports: list[bytes], fields: list[tuple[int, int, int, int]], classes: list[tuple[int, int, int]],
               insts: list[tuple[int, int]], arrays: list[tuple[int, int, int]],
               strings: bytes, objs: bytes, body: bytes, exported: int = 1) -> bytes:
    hdr = bytearray(64)
    des = bytearray()
    for fh, ft, fcls, foff in fields:
        des += struct.pack("<IHHII", fh, ft, fcls, foff, 0)
    for cname, fstart, fcount in classes:
        des += struct.pack("<IIBBH4s", _djb2(cname), fstart, fcount, 0, 0, b"\0" * 4)
    for cidx, cnt in insts:
        des += struct.pack("<HH", cidx, cnt)
    _pad16(des)

    arr_tbl = bytearray()
    for off, cnt, typ in arrays:
        arr_tbl += struct.pack("<III", off, cnt, typ)
    _pad16(arr_tbl)

    pre = bytearray(hdr)
    for im in imports:
        assert len(im) == 32
        pre += im
    pre += des
    pre += arr_tbl
    _pad16(pre)

    strs = bytearray(strings)
    _pad16(strs)
    ob = bytearray(objs)
    _pad16(ob)
    bd = bytearray(body)
    _pad16(bd)

    struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(ob) + len(bd), len(imports))
    struct.pack_into("<6H", pre, 16, len(insts), exported, 0, len(classes), len(fields), 0)
    struct.pack_into("<3I", pre, 28, len(strs), len(arrays), len(ob))
    return bytes(pre + strs + ob + bd)


def _make_kit(imports: list[bytes], arr0_indices: list[int], arr1_indices: list[int]) -> bytes:
    body = bytearray()
    # arr0
    if arr0_indices:
        off0 = len(body) + 4
        body += struct.pack("<I", len(arr0_indices))
        for idx in arr0_indices:
            body += struct.pack("<I", 0x80000000 | idx)
        _pad16(body)
    else:
        off0 = 0
    # arr1
    if arr1_indices:
        off1 = len(body) + 4
        body += struct.pack("<I", len(arr1_indices))
        for idx in arr1_indices:
            body += struct.pack("<I", 0x80000000 | idx)
        _pad16(body)
    else:
        off1 = 0
    objs = bytearray(32)
    struct.pack_into("<II", objs, 16, 0, 1)
    return _build_ebx(
        imports=imports,
        fields=[(_djb2("Primary"), 0, 0, 0), (_djb2("Secondary"), 0, 0, 4)],
        classes=[("Kit", 0, 2)],
        insts=[(0, 1)],
        arrays=[(off0, len(arr0_indices), 2), (off1, len(arr1_indices), 2)],
        strings=b"\0",
        objs=bytes(objs),
        body=bytes(body),
    )


def _make_ui_ebx(rows: list[tuple[str, bytes]], sub_types: tuple[int, int, int] = (6, 8, 4)) -> bytes:
    strs = bytearray(b"\0")
    objs = bytearray(60)
    body = bytearray()
    # arr0: dummy empty, arr1: list of internal object IDs
    arr1_off = 4
    body += struct.pack("<I", len(rows))
    for i in range(len(rows)):
        body += struct.pack("<I", 2 + i)  # root is id 1, items start at 2
    _pad16(body)
    arrays = [(0, 0, 0), (arr1_off, len(rows), 4)]
    for name, vec_data in rows:
        name_off = len(strs)
        strs += name.encode("ascii") + b"\0"
        row = bytearray(144)
        struct.pack_into("<I", row, 12, name_off)
        # Write 0xffffffff sentinel for unset optional string fields to test handling
        for soff in (20, 24, 28, 32, 36, 40, 44, 64, 68):
            struct.pack_into("<I", row, soff, 0xFFFFFFFF)
        # Sub-array at offset 0 (4B ref)
        a0 = len(arrays)
        off0 = len(body) + 4
        body += struct.pack("<II", 1, 0x01020304)
        _pad16(body)
        arrays.append((off0, 1, sub_types[0]))
        struct.pack_into("<I", row, 0, a0)
        # Sub-array at offset 112 (8B vec2)
        a1 = len(arrays)
        off1 = len(body) + 4
        body += struct.pack("<I", len(vec_data) // 8) + vec_data
        _pad16(body)
        arrays.append((off1, len(vec_data) // 8, sub_types[1]))
        struct.pack_into("<I", row, 112, a1)
        # Sub-array at offset 116 (empty)
        a2 = len(arrays)
        arrays.append((0, 0, sub_types[2]))
        struct.pack_into("<I", row, 116, a2)
        objs += row
    # Keep cls=2 as last class to match base game UIWeaponMetaData layout (instCount=3).
    return _build_ebx(
        imports=[],
        fields=[],
        classes=[("Root", 0, 0), ("Pad", 0, 0), ("Item", 0, 0)],
        insts=[(0, 1), (1, 0), (2, len(rows))],
        arrays=arrays,
        strings=bytes(strs),
        objs=bytes(objs),
        body=bytes(body),
        exported=1,
    )


def _make_mvdb(imports: list[bytes], entries: list[tuple[int, int, list[tuple[int, int]]]]) -> bytes:
    body = bytearray()
    arrays = [(0, 0, 3)]
    ent_off = len(body) + 4
    body += struct.pack("<I", len(entries))
    ent_placeholder_pos = len(body)
    body += bytes(len(entries) * 12)
    _pad16(body)
    arrays.append((ent_off, len(entries), 4))  # index 1 = Entries
    for i, (mesh_idx, var_hash, mats) in enumerate(entries):
        mat_arr_idx = len(arrays)
        moff = len(body) + 4
        body += struct.pack("<I", len(mats))
        for m_idx, mv_idx in mats:
            mp = (0x80000000 | m_idx) if m_idx >= 0 else 0
            mvp = (0x80000000 | mv_idx) if mv_idx >= 0 else 0
            body += struct.pack("<II", mp, mvp)
        _pad16(body)
        arrays.append((moff, len(mats), 5))
        struct.pack_into("<III", body, ent_placeholder_pos + i * 12, 0x80000000 | mesh_idx, var_hash, mat_arr_idx)
    objs = bytearray(32)
    struct.pack_into("<I", objs, 20, 1)  # Entries at doff=12 -> objs[8+12=20] (real BF1 bias)
    return _build_ebx(
        imports=imports,
        fields=[(_djb2("Entries"), 0, 0, 12)],
        classes=[("MeshVariationDatabase", 0, 1)],
        insts=[(0, 1)],
        arrays=arrays,
        strings=b"\0",
        objs=bytes(objs),
        body=bytes(body),
        exported=1,
    )


def _make_loc_ebx(bin_guid: bytes, hist_guid: bytes) -> bytes:
    objs = bytearray(64)
    objs[24:40] = bin_guid   # BinaryChunk at doff=16 -> objs[8+16=24] (real BF1 bias)
    objs[44:60] = hist_guid  # HistogramChunk at doff=36 -> objs[8+36=44]
    return _build_ebx(
        imports=[],
        fields=[(_djb2("BinaryChunk"), 0, 0, 16), (_djb2("HistogramChunk"), 0, 0, 36)],
        classes=[("UIItemDescriptionAsset", 0, 2)],
        insts=[(0, 1)],
        arrays=[],
        strings=b"\0",
        objs=bytes(objs),
        body=b"",
        exported=1,
    )


def _make_loc_chunks(strings: dict[int, str], hist_chars: list[int] | None = None) -> tuple[bytes, bytes]:
    # Build histogram chunk (magic 0x39001, dataSize, count, values[256+...])
    values = [0] * 256
    char_to_byte = {}
    if hist_chars:
        for i, cp in enumerate(hist_chars):
            slot = 0x98 + i
            values[slot] = cp
            char_to_byte[chr(cp)] = slot
    hist = bytearray(struct.pack("<III", 0x00039001, 0, len(hist_chars or [])))
    for v in values:
        hist += struct.pack("<H", v)
    struct.pack_into("<I", hist, 4, len(hist) - 8)

    # Build strings chunk (magic 0x39000, dataSize, numStr, dataOff, strOff, name[128])
    s_blob = bytearray()
    entries = []
    for sid, txt in sorted(strings.items()):
        roff = len(s_blob)
        for ch in txt:
            if ord(ch) < 0x80:
                s_blob.append(ord(ch))
            else:
                s_blob.append(char_to_byte[ch])
        s_blob.append(0)
        entries.append((sid, roff))
    hdr = bytearray(struct.pack("<5I", 0x00039000, 0, len(entries), 140, 140 + 8 * len(entries)))
    hdr += b"Global".ljust(128, b"\0")
    tbl = b"".join(struct.pack("<II", sid, roff) for sid, roff in entries)
    chunk = bytearray(hdr + tbl + s_blob)
    struct.pack_into("<I", chunk, 4, len(chunk) - 8)
    return bytes(chunk), bytes(hist)


def _write_fbmod(path: Path, records: list[dict], title: str):
    specs = []
    for rec in records:
        data = rec.get("payload")
        s = {
            "kind": rec["kind"],
            "name": rec["name"],
            "size": rec.get("size", 0),
            "flags": rec.get("flags", 0),
            "handler": rec.get("handler", 0),
            "user_data": "",
            "bundles": (),
            "extra_bytes": rec.get("extra_bytes", b""),
        }
        if data is not None:
            s["payload_bytes"] = data
        specs.append(s)
    split_mod.write_fbmod_streaming(path, "bf1", 1386013, [title, "t", "cat", "1.0", "d", ""], specs)


def _find_csc():
    windir = os.environ.get("WINDIR")
    if not windir:
        return None
    p = Path(windir) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    return str(p) if p.exists() else None


class SplitModTests(unittest.TestCase):
    def test_split_mod_creates_composable_weapons_and_features(self):
        import uuid
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            vdir = td / "base_assets"
            (vdir / "ebx").mkdir(parents=True)
            (vdir / "loc").mkdir(parents=True)

            # Shared imports (32 bytes each)
            g_stock_a = bytes([0x01]) * 32
            g_stock_b = bytes([0x02]) * 32
            g_mod1_w1 = bytes([0x11]) * 32
            g_mod2_w1 = bytes([0x22]) * 32
            g_mesh_stock = bytes([0x30]) * 32
            g_mesh_1 = bytes([0x31]) * 32
            g_mesh_2 = bytes([0x32]) * 32
            g_mat = bytes([0x40]) * 32

            v_kit = _make_kit([g_stock_a, g_stock_b], [0], [])
            # Mod1 adds g_mod1_w1 to arr0 AND reuses base g_stock_b in previously-empty arr1!
            m1_kit = _make_kit([g_stock_a, g_stock_b, g_mod1_w1], [0, 2], [1])
            # Mod2 adds g_mod2_w1 to arr0 AND also adds g_stock_b to arr1 (overlap across mods!).
            m2_kit = _make_kit([g_stock_a, g_stock_b, g_mod2_w1], [0, 2], [1])

            v_ui = _make_ui_ebx([("ID_STOCK", struct.pack("<ff", 1.0, 2.0))], sub_types=(6, 8, 4))
            # Mod1 uses renumbered sub-array types (5, 7, 7) and inserts a row before ID_STOCK!
            m1_ui = _make_ui_ebx([
                ("ID_MOD1", struct.pack("<ff", 3.0, 4.0)),
                ("ID_STOCK", struct.pack("<ff", 1.0, 2.0)),
            ], sub_types=(5, 7, 7))
            m2_ui = _make_ui_ebx([
                ("ID_STOCK", struct.pack("<ff", 1.0, 2.0)),
                ("ID_MOD2", struct.pack("<ff", 5.0, 6.0)),
            ], sub_types=(6, 8, 4))

            v_mvdb = _make_mvdb([g_mesh_stock, g_mat], [(0, 0x100, [(1, -1)])])
            m1_mvdb = _make_mvdb([g_mesh_stock, g_mat, g_mesh_1], [(0, 0x100, [(1, -1)]), (2, 0x200, [(1, -1)])])
            m2_mvdb = _make_mvdb([g_mesh_stock, g_mat, g_mesh_2], [(0, 0x100, [(1, -1)]), (2, 0x300, [(1, -1)])])

            bin_guid = uuid.UUID("11111111-2222-3333-4444-555555555555").bytes_le
            hist_guid = uuid.UUID("66666666-7777-8888-9999-aaaaaaaaaaaa").bytes_le
            v_loc_ebx = _make_loc_ebx(bin_guid, hist_guid)
            v_str, v_hist = _make_loc_chunks({0x10: "Stock", 0x20: "漢"}, [ord("漢")])
            m1_str, m1_hist = _make_loc_chunks({0x10: "Stock", 0x20: "漢", 0x30: "Mod1"}, [ord("漢")])

            (vdir / "ebx" / "gameplay__kits__ahuassault.ebx").write_bytes(v_kit)
            (vdir / "ebx" / "ui__metadata__uiweaponmetadata.ebx").write_bytes(v_ui)
            (vdir / "ebx" / "gameplay__weapons__bundling__weaponsbundlecommon__meshvariationdb_win32.ebx").write_bytes(v_mvdb)
            (vdir / "ebx" / "localization__fs_us_loc.ebx").write_bytes(v_loc_ebx)
            (vdir / "loc" / "11111111-2222-3333-4444-555555555555.chunk").write_bytes(v_str)
            (vdir / "loc" / "66666666-7777-8888-9999-aaaaaaaaaaaa.chunk").write_bytes(v_hist)

            mod1_path = td / "mod1.fbmod"
            mod2_path = td / "mod2.fbmod"
            _write_fbmod(mod1_path, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": _make_cas_raw(m1_kit), "size": len(m1_kit)},
                {"kind": "ebx", "name": "ui/metadata/uiweaponmetadata", "payload": _make_cas_raw(m1_ui), "size": len(m1_ui)},
                {"kind": "ebx", "name": "gameplay/weapons/bundling/weaponsbundlecommon/meshvariationdb_win32", "payload": _make_cas_raw(m1_mvdb), "size": len(m1_mvdb)},
                {"kind": "ebx", "name": "localization/fs_us_loc", "payload": _make_cas_raw(v_loc_ebx), "size": len(v_loc_ebx)},
                {"kind": "chunk", "name": "11111111-2222-3333-4444-555555555555", "payload": _make_cas_raw(m1_str), "size": len(m1_str), "extra_bytes": bytes(24)},
                {"kind": "chunk", "name": "66666666-7777-8888-9999-aaaaaaaaaaaa", "payload": _make_cas_raw(m1_hist), "size": len(m1_hist), "extra_bytes": bytes(24)},
                {"kind": "ebx", "name": "gameplay/weapons/custom/m1_gun", "payload": _make_cas_raw(b"NEW-GUN-1"), "size": 9, "flags": 0x08},
                {"kind": "ebx", "name": "gameplay/vehicles/tank_tweak", "payload": _make_cas_raw(b"TANK-MOD"), "size": 8, "flags": 0},
                {"kind": "res", "name": "systems/shaderprogramdb", "payload": _make_cas_raw(b"SHD"), "size": 3, "extra_bytes": struct.pack("<IQI", 0xF04F0C81, 0, 0)},
            ], title="Mod1")
            _write_fbmod(mod2_path, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": _make_cas_raw(m2_kit), "size": len(m2_kit)},
                {"kind": "ebx", "name": "ui/metadata/uiweaponmetadata", "payload": _make_cas_raw(m2_ui), "size": len(m2_ui)},
                {"kind": "ebx", "name": "gameplay/weapons/bundling/weaponsbundlecommon/meshvariationdb_win32", "payload": _make_cas_raw(m2_mvdb), "size": len(m2_mvdb)},
                {"kind": "ebx", "name": "gameplay/weapons/custom/m2_gun", "payload": _make_cas_raw(b"NEW-GUN-2"), "size": 9, "flags": 0x08},
            ], title="Mod2")

            out_dir = td / "out"
            r1 = split_mod.split_mod(mod1_path, vdir, out_dir, owner="MOD1")
            r2 = split_mod.split_mod(mod2_path, vdir, out_dir, owner="MOD2")

            self.assertIsNotNone(r1["features_output"])
            self.assertEqual(r1["features_non_embed"], 2)  # tank_tweak + shaderprogramdb
            self.assertEqual(r1["converted"]["dropped_chunks"], 2)
            self.assertEqual(r1["converted"]["loc"], 1)
            self.assertIsNone(r2["features_output"])  # weapon-only mod produces no Features package

            w1 = split_mod.FbmodReader(Path(r1["weapons_output"]))
            w2 = split_mod.FbmodReader(Path(r2["weapons_output"]))
            f1 = split_mod.FbmodReader(Path(r1["features_output"]))
            self.assertEqual({x["name"] for x in f1.records}, {"gameplay/vehicles/tank_tweak", "systems/shaderprogramdb"})
            self.assertFalse(any(x["kind"] == "chunk" for x in w1.records))
            self.assertIn("ID_MOD1", next(w1.read_stored(x) for x in w1.records if x["name"] == "ui/metadata/uiweaponmetadata").decode())
            # Verify remapped sub-array types match base game (6, 8, 4), not mod1's (5, 7, 7)
            ui1_reg = next(w1.read_stored(x) for x in w1.records if x["name"] == "ui/metadata/uiweaponmetadata").decode()
            self.assertIn(";0/6/4/", ui1_reg)
            self.assertIn(";112/8/8/", ui1_reg)
            self.assertIn(";116/4/8/", ui1_reg)

            # Verify localization diff only emitted the added key 0x30 ("Mod1")
            loc_reg = next(w1.read_stored(x) for x in w1.records if x["name"] == "localization/fs_us_loc")
            sep = loc_reg.index(0)
            _, _, cnt = struct.unpack_from("<HHI", loc_reg, sep + 1)
            self.assertEqual(cnt, 1)

            csc = _find_csc()
            if csc:
                k1 = td / "k1.reg"
                k2 = td / "k2.reg"
                u1 = td / "u1.reg"
                u2 = td / "u2.reg"
                m1 = td / "m1.reg"
                m2 = td / "m2.reg"
                k1.write_bytes(next(w1.read_stored(x) for x in w1.records if x["name"] == "gameplay/kits/ahuassault"))
                k2.write_bytes(next(w2.read_stored(x) for x in w2.records if x["name"] == "gameplay/kits/ahuassault"))
                u1.write_bytes(next(w1.read_stored(x) for x in w1.records if x["name"] == "ui/metadata/uiweaponmetadata"))
                u2.write_bytes(next(w2.read_stored(x) for x in w2.records if x["name"] == "ui/metadata/uiweaponmetadata"))
                m1.write_bytes(next(w1.read_stored(x) for x in w1.records if x["name"].endswith("meshvariationdb_win32")))
                m2.write_bytes(next(w2.read_stored(x) for x in w2.records if x["name"].endswith("meshvariationdb_win32")))

                drv = td / "MergeTest.cs"
                exe = td / "MergeTest.exe"
                drv.write_text(r'''
using System;
using System.IO;
using WeaponLink;
class Program {
    static int Main(string[] a) {
        var kit = EbxTable.Merge(File.ReadAllBytes(a[0]), new[] {
            EbxEntry.Parse(File.ReadAllBytes(a[1])),
            EbxEntry.Parse(File.ReadAllBytes(a[2])),
        });
        var ui = EbxTable.Merge(File.ReadAllBytes(a[3]), new[] {
            EbxEntry.Parse(File.ReadAllBytes(a[4])),
            EbxEntry.Parse(File.ReadAllBytes(a[5])),
        });
        var mv = MvdbTable.Merge(File.ReadAllBytes(a[6]), new[] {
            MvdbEntry.Parse(File.ReadAllBytes(a[7])),
            MvdbEntry.Parse(File.ReadAllBytes(a[8])),
        });
        File.WriteAllBytes(a[9], kit);
        File.WriteAllBytes(a[10], ui);
        File.WriteAllBytes(a[11], mv);
        Console.WriteLine("MERGE_OK");
        return 0;
    }
}
''', encoding="utf-8")
                subprocess.run(
                    [csc, "-nologo", "-platform:x64", f"-out:{exe}", str(drv),
                     str(SRC / "Binary.cs"), str(SRC / "Ebx.cs"), str(SRC / "Mvdb.cs")],
                    check=True, capture_output=True,
                )
                ok = td / "k_out.ebx"
                ou = td / "u_out.ebx"
                om = td / "m_out.ebx"
                r = subprocess.run(
                    [str(exe),
                     str(vdir / "ebx" / "gameplay__kits__ahuassault.ebx"), str(k1), str(k2),
                     str(vdir / "ebx" / "ui__metadata__uiweaponmetadata.ebx"), str(u1), str(u2),
                     str(vdir / "ebx" / "gameplay__weapons__bundling__weaponsbundlecommon__meshvariationdb_win32.ebx"), str(m1), str(m2),
                     str(ok), str(ou), str(om)],
                    check=True, capture_output=True, text=True,
                )
                self.assertIn("MERGE_OK", r.stdout)
                mk = split_mod.parse_ebx(ok.read_bytes())
                self.assertEqual(mk["arrays"][0][1], 3)  # stock_a + mod1_w1 + mod2_w1
                self.assertEqual(mk["arrays"][1][1], 1)  # stock_b deduplicated across mod1 & mod2!
                mu = split_mod.parse_ebx(ou.read_bytes())
                self.assertEqual(mu["arrays"][1][1], 3)  # ID_STOCK + ID_MOD1 + ID_MOD2
                mm = split_mod._mvdb_entries(split_mod.parse_ebx(om.read_bytes()))
                self.assertEqual(len(mm), 3)  # 0x100 + 0x200 + 0x300

    def test_retag_frosty_loc_bfteamdata_merge_layout_and_overlap_audit(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            vdir = td / "base_assets"
            (vdir / "ebx").mkdir(parents=True)
            (vdir / "loc").mkdir(parents=True)

            # Build base BFTeamData with two arrays: arr[0] (kits), arr[1] (vehicles)
            g_s0 = bytes([0x01]) * 32
            g_kit = bytes([0x11]) * 32
            g_veh = bytes([0x22]) * 32
            v_team = _make_kit([g_s0], [0], [])
            m1_team = _make_kit([g_s0, g_kit], [0, 1], [])
            m2_team = _make_kit([g_s0, g_veh], [0], [1])
            (vdir / "ebx" / "gameplay__teams__bfteamdata_ahu.ebx").write_bytes(v_team)

            # Mod1 also carries a pre-existing Frosty 0xDECFF314 loc handler (with mixed-case name!)
            raw_loc_payload = split_mod.LOC_PREFIX + b"\x01\x00\xcd\xab\x00\x00\x00\x00"
            m1_path = td / "sf.fbmod"
            m2_path = td / "eh.fbmod"
            _write_fbmod(m1_path, [
                {"kind": "ebx", "name": "gameplay/teams/bfteamdata_ahu", "payload": _make_cas_raw(m1_team), "size": len(m1_team)},
                {"kind": "ebx", "name": "Localization/FS_ZH_Loc", "payload": raw_loc_payload, "size": len(raw_loc_payload), "handler": 0xDECFF314},
                {"kind": "res", "name": "gameplay/vehicles/tank_physics_win32", "payload": b"PHYS", "size": 4, "extra_bytes": struct.pack("<IQI", 0x91043F65, 0, 0)},
            ], title="SF")
            _write_fbmod(m2_path, [
                {"kind": "ebx", "name": "gameplay/teams/bfteamdata_ahu", "payload": _make_cas_raw(m2_team), "size": len(m2_team)},
                {"kind": "ebx", "name": "localization/fs_zh_loc", "payload": raw_loc_payload, "size": len(raw_loc_payload), "handler": 0x9478D67A},
            ], title="EH")

            out_dir = td / "out"
            r1 = split_mod.split_mod(m1_path, vdir, out_dir, owner="SF")
            r2 = split_mod.split_mod(m2_path, vdir, out_dir, owner="EH")
            self.assertEqual(r1["converted"]["refs"], 1)
            self.assertEqual(r1["converted"]["loc"], 1)
            self.assertEqual(r1["features_non_embed"], 0)  # physics RES kept in Weapons
            self.assertEqual(r1["uppercase_no_bundle"], ["ebx:Localization/FS_ZH_Loc"])

            w1 = split_mod.FbmodReader(Path(r1["weapons_output"]))
            w2 = split_mod.FbmodReader(Path(r2["weapons_output"]))
            loc1 = next(x for x in w1.records if "fs_zh_loc" in x["name"].casefold())
            self.assertEqual(loc1["name"], "localization/fs_zh_loc")  # forced lowercase
            self.assertEqual(loc1["handler"], 0x9478D67A)  # retagged from 0xDECFF314
            self.assertEqual(w1.read_stored(loc1), raw_loc_payload)

            # Overlap audit across both split Weapons packs: 2 handler overlaps, 0 non-handler overlaps!
            ov = split_mod.audit_overlaps([Path(r1["weapons_output"]), Path(r2["weapons_output"])])
            self.assertEqual(ov["handler_overlap_count"], 2)
            self.assertEqual(ov["non_handler_overlap_count"], 0)

            # Verify disjoint bfteamdata_ahu array merges cleanly with EbxTable.Merge
            csc = _find_csc()
            if csc:
                f1 = td / "t1.reg"
                f2 = td / "t2.reg"
                f1.write_bytes(next(w1.read_stored(x) for x in w1.records if x["name"] == "gameplay/teams/bfteamdata_ahu"))
                f2.write_bytes(next(w2.read_stored(x) for x in w2.records if x["name"] == "gameplay/teams/bfteamdata_ahu"))
                drv = td / "TeamMerge.cs"
                exe = td / "TeamMerge.exe"
                drv.write_text(r'''
using System;
using System.IO;
using WeaponLink;
class Program {
    static int Main(string[] a) {
        var m = EbxTable.Merge(File.ReadAllBytes(a[0]), new[] { EbxEntry.Parse(File.ReadAllBytes(a[1])), EbxEntry.Parse(File.ReadAllBytes(a[2])) });
        File.WriteAllBytes(a[3], m);
        return 0;
    }
}
''', encoding="utf-8")
                subprocess.run([csc, "-nologo", "-platform:x64", f"-out:{exe}", str(drv), str(SRC / "Binary.cs"), str(SRC / "Ebx.cs")], check=True, capture_output=True)
                mo = td / "team_out.ebx"
                subprocess.run([str(exe), str(vdir / "ebx" / "gameplay__teams__bfteamdata_ahu.ebx"), str(f1), str(f2), str(mo)], check=True, capture_output=True)
                parsed = split_mod.parse_ebx(mo.read_bytes())
                self.assertEqual(parsed["arrays"][0][1], 2)
                self.assertEqual(parsed["arrays"][1][1], 1)

    def test_check_ebx_layout_detects_shuffled_field_table(self):
        # Build a valid EBX header with 1 non-enum class whose 2 fields have descending offsets (8 then 4).
        hdr = bytearray(64)
        struct.pack_into("<I", hdr, 0, 0x0FB2D1CE)
        struct.pack_into("<I", hdr, 12, 0)  # 0 imports
        struct.pack_into("<HHH", hdr, 22, 1, 2, 16)  # 1 type, 2 fields, 16B type strings
        tstrs = b"BadType\0".ljust(16, b"\0")
        fields = struct.pack("<IHHII", 1, 0, 0, 8, 0) + struct.pack("<IHHII", 2, 0, 0, 4, 0)
        types = struct.pack("<IIBBH4s", _djb2("BadType"), 0, 2, 0, 0, b"\0" * 4)
        good_types = struct.pack("<IIBBH4s", _djb2("BadType"), 0, 2, 0, 0, b"\0" * 4)
        good_fields = struct.pack("<IHHII", 1, 0, 0, 4, 0) + struct.pack("<IHHII", 2, 0, 0, 8, 0)
        self.assertEqual(split_mod.check_ebx_layout(bytes(hdr + tstrs + fields + types)), ["BadType"])
        self.assertEqual(split_mod.check_ebx_layout(bytes(hdr + tstrs + good_fields + good_types)), [])

    def test_level_description_and_level_data_three_way_merge(self):
        def build_typed_ebx(names_list, fields, classes, insts, arrays, strings, objs, body, exported):
            hdr = bytearray(64)
            tstrs = bytearray()
            for nm in names_list:
                tstrs += nm.encode("ascii") + b"\0"
            _pad16(tstrs)
            des = bytearray(tstrs)
            for fh, ft, fcls, fdo in fields:
                des += struct.pack("<IHHII", fh, ft, fcls, fdo, 0)
            for cname, fstart, fcount, align, typ, sz in classes:
                des += struct.pack("<IIBBHHH", _djb2(cname), fstart, fcount, align, typ, sz, 0)
            for cidx, cnt in insts:
                des += struct.pack("<HH", cidx, cnt)
            _pad16(des)
            arr_tbl = bytearray()
            for off, cnt, typ in arrays:
                arr_tbl += struct.pack("<III", off, cnt, typ)
            _pad16(arr_tbl)
            pre = bytearray(hdr) + des + arr_tbl
            _pad16(pre)
            strs = bytearray(strings)
            _pad16(strs)
            ob = bytearray(objs)
            _pad16(ob)
            bd = bytearray(body)
            _pad16(bd)
            struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(ob) + len(bd), 0)
            struct.pack_into("<6H", pre, 16, len(insts), exported, 0, len(classes), len(fields), len(tstrs))
            struct.pack_into("<3I", pre, 28, len(strs), len(arrays), len(ob))
            return bytes(pre + strs + ob + bd)

        def make_desc(tex0, mesh0, bundles):
            strs = bytearray(b"\0")
            def add_s(s):
                p = len(strs)
                strs.extend(s.encode("ascii") + b"\0")
                return p
            body = bytearray()
            off0 = 4
            body += struct.pack("<I", len(bundles))
            for bh, bp, sb in bundles:
                body += struct.pack("<III", bh, add_s(bp), add_s(sb))
            _pad16(body)
            objs = bytearray(384)
            # r=0 LevelDescriptionAsset: exp=True, align=4, sz=68 -> fbase=8, OnDemandBundles at fdo=48 -> 56
            struct.pack_into("<I", objs, 56, 0)
            # r=1 MemoryLevelDescriptionComponent: exp=True, align=4, sz=296 -> fbase=84
            struct.pack_into("<9i", objs, 92, *([tex0] + [-1] * 8))
            struct.pack_into("<9i", objs, 128, *([mesh0] + [-1] * 8))
            names = ["LevelDescriptionAsset", "MemoryLevelDescriptionComponent",
                     "OnDemandBundles", "TextureStreamingPoolSize", "MeshStreamingPoolSize"]
            fields = [
                (_djb2("OnDemandBundles"), 0x41, 0, 48),
                (_djb2("TextureStreamingPoolSize"), 0x29, 0, 8),
                (_djb2("MeshStreamingPoolSize"), 0x29, 0, 44),
            ]
            classes = [
                ("LevelDescriptionAsset", 0, 1, 4, 0, 68),
                ("MemoryLevelDescriptionComponent", 1, 2, 4, 0, 296),
            ]
            return build_typed_ebx(names, fields, classes, [(0, 1), (1, 1)], [(off0, len(bundles), 14)], strs, objs, body, exported=2)

        def make_level_data(tex0, unlocks):
            body = bytearray()
            off0 = 4
            body += struct.pack("<I", len(unlocks))
            for u in unlocks:
                body += struct.pack("<I", u)
            _pad16(body)
            objs = bytearray(1056)
            # r=0 LevelData (exp, align=4, sz=184) -> fbase=8, UnlockIdTable at fdo=20 -> 28
            struct.pack_into("<I", objs, 28, 0)
            # r=1 DummySubWorld (exp, align=16, sz=176, cnt=3) -> 192..768
            # r=2 MemoryLevelDescriptionComponent (non-exp, align=4, sz=296) -> fbase=760
            struct.pack_into("<9i", objs, 768, *([tex0] + [-1] * 8))
            struct.pack_into("<9i", objs, 804, *([-1] * 9))
            names = ["LevelData", "DummySubWorld", "MemoryLevelDescriptionComponent",
                     "UnlockIdTable", "TextureStreamingPoolSize", "MeshStreamingPoolSize"]
            fields = [
                (_djb2("UnlockIdTable"), 0x29, 0, 20),
                (_djb2("TextureStreamingPoolSize"), 0x29, 0, 8),
                (_djb2("MeshStreamingPoolSize"), 0x29, 0, 44),
            ]
            classes = [
                ("LevelData", 0, 1, 4, 0, 184),
                ("DummySubWorld", 1, 0, 16, 0, 176),
                ("MemoryLevelDescriptionComponent", 1, 2, 4, 0, 296),
            ]
            return build_typed_ebx(names, fields, classes, [(0, 1), (1, 3), (2, 1)], [(off0, len(unlocks), 7)], b"\0", objs, body, exported=2)

        v_desc = make_desc(-1, -1, [(0x100, "Win32/stock", "sb/base")])
        a_desc = make_desc(1500000, -1, [(0x100, "Win32/stock", "sb/base"), (0x201, "Win32/a1", "sb/base"), (0x202, "Win32/a2", "sb/base")])
        b_desc = make_desc(1200000, 800000, [(0x100, "Win32/stock", "sb/base"), (0x201, "Win32/a1", "sb/base"), (0x301, "Win32/b1", "sb/sf")])

        v_ld = make_level_data(-1, [0x11, 0x22])
        a_ld = make_level_data(1500000, [0x11, 0x22])
        b_ld = make_level_data(-1, [0x11, 0x22, 0x33, 0x44])
        c_ld = make_level_data(-1, [0x11, 0x22, 0x44, 0x55])

        da, sa = split_mod.diff_level_ebx(v_desc, a_desc, "ModA")
        db, sb = split_mod.diff_level_ebx(v_desc, b_desc, "ModB")
        self.assertIsNotNone(da)
        self.assertIsNotNone(db)
        self.assertEqual(sa["ondemand_added"], 2)
        self.assertEqual(sb["ondemand_added"], 2)

        la, sla = split_mod.diff_level_ebx(v_ld, a_ld, "ModA")
        lb, slb = split_mod.diff_level_ebx(v_ld, b_ld, "ModB")
        lc, slc = split_mod.diff_level_ebx(v_ld, c_ld, "ModC")
        self.assertEqual(sla["max_i32"], 1)
        self.assertEqual(slb["unlocks_added"], 2)
        self.assertEqual(slc["unlocks_added"], 2)

        csc = _find_csc()
        if csc:
            with tempfile.TemporaryDirectory() as td:
                td = Path(td)
                (td / "vd.ebx").write_bytes(v_desc)
                (td / "da.reg").write_bytes(da)
                (td / "db.reg").write_bytes(db)
                (td / "vl.ebx").write_bytes(v_ld)
                (td / "la.reg").write_bytes(la)
                (td / "lb.reg").write_bytes(lb)
                (td / "lc.reg").write_bytes(lc)
                drv = td / "LvlMerge.cs"
                exe = td / "LvlMerge.exe"
                drv.write_text(r'''
using System;
using System.IO;
using WeaponLink;
class Program {
    static int Main(string[] a) {
        var d = EbxTable.Merge(File.ReadAllBytes(a[0]), new[] { EbxEntry.Parse(File.ReadAllBytes(a[1])), EbxEntry.Parse(File.ReadAllBytes(a[2])) });
        var l = EbxTable.Merge(File.ReadAllBytes(a[3]), new[] { EbxEntry.Parse(File.ReadAllBytes(a[4])), EbxEntry.Parse(File.ReadAllBytes(a[5])), EbxEntry.Parse(File.ReadAllBytes(a[6])) });
        File.WriteAllBytes(a[7], d);
        File.WriteAllBytes(a[8], l);
        return 0;
    }
}
''', encoding="utf-8")
                subprocess.run([csc, "-nologo", "-platform:x64", f"-out:{exe}", str(drv), str(SRC / "Binary.cs"), str(SRC / "Ebx.cs")], check=True, capture_output=True)
                od = td / "out_d.ebx"
                ol = td / "out_l.ebx"
                subprocess.run([str(exe), str(td / "vd.ebx"), str(td / "da.reg"), str(td / "db.reg"),
                                str(td / "vl.ebx"), str(td / "la.reg"), str(td / "lb.reg"), str(td / "lc.reg"),
                                str(od), str(ol)], check=True, capture_output=True)
                md = split_mod.parse_ebx(od.read_bytes())
                self.assertEqual(split_mod.check_ebx_layout(od.read_bytes()), [])
                self.assertEqual(struct.unpack_from("<i", md["objs"], 92)[0], 1500000)  # max(1500000, 1200000)
                self.assertEqual(struct.unpack_from("<i", md["objs"], 128)[0], 800000)
                self.assertEqual(md["arrays"][0][1], 4)  # 0x100, 0x201 (deduped), 0x202, 0x301
                # Ensure string "sb/base" was deduplicated rather than written 3 times
                self.assertEqual(md["strs"].count(b"sb/base\0"), 1)

                ml = split_mod.parse_ebx(ol.read_bytes())
                self.assertEqual(split_mod.check_ebx_layout(ol.read_bytes()), [])
                self.assertEqual(struct.unpack_from("<i", ml["objs"], 768)[0], 1500000)
                ao, ac, _ = ml["arrays"][0]
                self.assertEqual(ac, 5)  # 0x11, 0x22, 0x33, 0x44 (deduped), 0x55
                self.assertEqual(set(struct.unpack_from(f"<{ac}I", ml["body"], ao)), {0x11, 0x22, 0x33, 0x44, 0x55})

    def test_tex_patch_split_merge_and_conflict_detection(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            vdir = td / "base_assets"
            (vdir / "tex").mkdir(parents=True)
            chunk_guid = "e19eafe8-9625-accd-40e9-bc5026c243ff"
            size = 64 * 1024
            base = bytes([0xAA]) * size
            mod_a = bytearray(base)
            mod_b = bytearray(base)
            mod_c = bytearray(base)
            # Disjoint edits on 16B blocks
            mod_a[16:48] = bytes([0x11]) * 32
            mod_b[1024:1056] = bytes([0x22]) * 32
            # Mod C conflicts with Mod A on byte 16
            mod_c[16:32] = bytes([0x33]) * 16
            # Identical overlap helper
            mod_b_same = bytearray(mod_b)
            mod_b_same[16:32] = bytes([0x11]) * 16

            (vdir / "tex" / f"{chunk_guid}.chunk").write_bytes(base)
            import json
            (vdir / "tex" / f"{chunk_guid}.json").write_text(json.dumps({
                "res_name": "ui/static/lineartstatictextureswin32",
                "res_type": split_mod.H_TEX,
                "res_rid": 0x123456789ABCDEF0,
                "res_meta_hex": "00" * 16,
            }), encoding="utf-8")

            p_a = td / "a.fbmod"
            p_b = td / "b.fbmod"
            _write_fbmod(p_a, [{"kind": "chunk", "name": chunk_guid, "payload": _make_cas_raw(bytes(mod_a)), "size": size, "extra_bytes": b"\0" * 24}], title="ModA")
            _write_fbmod(p_b, [{"kind": "chunk", "name": chunk_guid, "payload": _make_cas_raw(bytes(mod_b)), "size": size, "extra_bytes": b"\0" * 24}], title="ModB")

            out_dir = td / "out"
            ra = split_mod.split_mod(p_a, vdir, out_dir, owner="ModA")
            rb = split_mod.split_mod(p_b, vdir, out_dir, owner="ModB")
            self.assertEqual(ra["converted"]["tex"], 1)
            self.assertEqual(rb["converted"]["tex"], 1)

            ov = split_mod.audit_overlaps([Path(ra["weapons_output"]), Path(rb["weapons_output"])])
            self.assertEqual(ov["handler_overlap_count"], 1)
            self.assertEqual(ov["non_handler_overlap_count"], 0)

            reader_a = split_mod.FbmodReader(Path(ra["weapons_output"]))
            reader_b = split_mod.FbmodReader(Path(rb["weapons_output"]))
            patch_a = reader_a.read_stored(next(x for x in reader_a.records if x["handler"] == split_mod.H_TEX))
            patch_b = reader_b.read_stored(next(x for x in reader_b.records if x["handler"] == split_mod.H_TEX))
            patch_b_same, _ = split_mod.diff_tex_chunk(base, bytes(mod_b_same), chunk_guid, "ModB")
            patch_c, _ = split_mod.diff_tex_chunk(base, bytes(mod_c), chunk_guid, "ModC")

            csc = _find_csc()
            if csc:
                (td / "v.bin").write_bytes(base)
                (td / "pa.bin").write_bytes(patch_a)
                (td / "pb.bin").write_bytes(patch_b)
                (td / "pbs.bin").write_bytes(patch_b_same)
                (td / "pc.bin").write_bytes(patch_c)
                drv = td / "TexMerge.cs"
                exe = td / "TexMerge.exe"
                drv.write_text(r'''
using System;
using System.IO;
using WeaponLink;
class Program {
    static int Main(string[] a) {
        var v = File.ReadAllBytes(a[0]);
        var m1 = TexPatch.Merge(v, new[] { TexPatch.Load(File.ReadAllBytes(a[1])), TexPatch.Load(File.ReadAllBytes(a[2])) });
        File.WriteAllBytes(a[5], m1);
        // Identical overlap succeeds
        TexPatch.Merge(v, new[] { TexPatch.Load(File.ReadAllBytes(a[1])), TexPatch.Load(File.ReadAllBytes(a[3])) });
        // Conflicting overlap must throw
        try {
            TexPatch.Merge(v, new[] { TexPatch.Load(File.ReadAllBytes(a[1])), TexPatch.Load(File.ReadAllBytes(a[4])) });
            return 2;
        } catch (InvalidDataException ex) {
            if (!ex.Message.Contains("conflicting texture patch")) return 3;
        }
        return 0;
    }
}
''', encoding="utf-8")
                subprocess.run([csc, "-nologo", "-platform:x64", f"-out:{exe}", str(drv), str(SRC / "Binary.cs"), str(SRC / "TexPatch.cs")], check=True, capture_output=True)
                out_m = td / "merged.bin"
                res = subprocess.run([str(exe), str(td / "v.bin"), str(td / "pa.bin"), str(td / "pb.bin"), str(td / "pbs.bin"), str(td / "pc.bin"), str(out_m)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                merged = out_m.read_bytes()
                self.assertEqual(merged[16:48], bytes([0x11]) * 32)
                self.assertEqual(merged[1024:1056], bytes([0x22]) * 32)
                self.assertEqual(merged[0:16], bytes([0xAA]) * 16)
                self.assertEqual(merged[48:1024], bytes([0xAA]) * (1024 - 48))

    def test_export_base_assets_scan_mods_and_dry_run(self):
        import export_base_assets
        import json
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            p_a = td / "a.fbmod"
            p_b = td / "b.fbmod"
            shared_diff = "e19eafe8-9625-accd-40e9-bc5026c243ff"
            shared_same = "006803ab-a887-48c9-9ae0-652e4f5273c7"
            _write_fbmod(p_a, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": b"K1", "size": 2},
                {"kind": "ebx", "name": "levels/mp/mp_amiens/mp_amiens/description", "payload": b"D1", "size": 2},
                {"kind": "res", "name": "animations/antanimations/levels/mp/mp_amiens/mp_amiens_win32_antstate", "payload": b"A1", "size": 2, "extra_bytes": struct.pack("<IQI", split_mod.H_ANT, 0, 0)},
                {"kind": "chunk", "name": shared_diff, "payload": b"TEX_A", "size": 5, "extra_bytes": b"\0" * 24},
                {"kind": "chunk", "name": shared_same, "payload": b"SAME!", "size": 5, "extra_bytes": b"\0" * 24},
            ], title="ModA")
            _write_fbmod(p_b, [
                {"kind": "ebx", "name": "gameplay/teams/bfteamdata_ahu", "payload": b"T1", "size": 2},
                {"kind": "ebx", "name": "levels/mp/mp_amiens/mp_amiens", "payload": b"L1", "size": 2},
                {"kind": "chunk", "name": shared_diff, "payload": b"TEX_B", "size": 5, "extra_bytes": b"\0" * 24},
                {"kind": "chunk", "name": shared_same, "payload": b"SAME!", "size": 5, "extra_bytes": b"\0" * 24},
            ], title="ModB")
            scan = export_base_assets.scan_mods([p_a, p_b])
            self.assertEqual(scan["ebx"], [
                "gameplay/kits/ahuassault",
                "gameplay/teams/bfteamdata_ahu",
                "levels/mp/mp_amiens/mp_amiens",
                "levels/mp/mp_amiens/mp_amiens/description",
            ])
            self.assertEqual(scan["ant"], ["animations/antanimations/levels/mp/mp_amiens/mp_amiens_win32_antstate"])
            self.assertEqual(scan["tex"], [shared_diff])  # identical chunk excluded

            res = subprocess.run(
                [sys.executable, "-B", str(TOOLS / "export_base_assets.py"),
                 "--mods", str(p_a), str(p_b), "--out", str(td / "out"), "--dry-run"],
                check=True, capture_output=True, text=True,
            )
            data = json.loads(res.stdout)
            self.assertEqual(data["ebx_count"], 4)
            self.assertEqual(data["ant_count"], 1)
            self.assertEqual(data["tex_chunks"], [shared_diff])

    def test_export_base_assets_reuses_existing_directory(self):
        import export_base_assets
        import json
        import uuid
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            out_dir = td / "base_assets"
            (out_dir / "ebx").mkdir(parents=True)
            (out_dir / "loc").mkdir(parents=True)
            (out_dir / "ant" / "mp_amiens").mkdir(parents=True)
            (out_dir / "tex").mkdir(parents=True)

            bin_g = uuid.UUID("11111111-1111-1111-1111-111111111111")
            hist_g = uuid.UUID("22222222-2222-2222-2222-222222222222")
            tex_g = "e19eafe8-9625-accd-40e9-bc5026c243ff"

            (out_dir / "ebx" / "gameplay__kits__ahuassault.ebx").write_bytes(b"EBX")
            (out_dir / "ebx" / "localization__fs_us_loc.ebx").write_bytes(_make_loc_ebx(bin_g.bytes_le, hist_g.bytes_le))
            (out_dir / "ant" / "mp_amiens" / "main.bin").write_bytes(b"ANT")
            (out_dir / "tex" / f"{tex_g}.chunk").write_bytes(b"TEX")
            (out_dir / "tex" / f"{tex_g}.json").write_text("{}", encoding="utf-8")

            p_a = td / "a.fbmod"
            p_b = td / "b.fbmod"
            _write_fbmod(p_a, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": b"K1", "size": 2},
                {"kind": "ebx", "name": "localization/fs_us_loc", "payload": b"L1", "size": 2},
                {"kind": "res", "name": "animations/antanimations/levels/mp/mp_amiens/mp_amiens_win32_antstate", "payload": b"A1", "size": 2, "extra_bytes": struct.pack("<IQI", split_mod.H_ANT, 0, 0)},
                {"kind": "chunk", "name": tex_g, "payload": b"TEX_A", "size": 5, "extra_bytes": b"\0" * 24},
            ], title="ModA")
            _write_fbmod(p_b, [
                {"kind": "chunk", "name": tex_g, "payload": b"TEX_B", "size": 5, "extra_bytes": b"\0" * 24},
            ], title="ModB")

            scan = export_base_assets.scan_mods([p_a, p_b])
            # Without loc chunks, fs_us_loc must be treated as missing
            miss, counts = export_base_assets.filter_missing(scan, out_dir)
            self.assertEqual(miss["ebx"], ["localization/fs_us_loc"])
            self.assertEqual(miss["ant"], [])
            self.assertEqual(miss["tex"], [])
            self.assertEqual(counts["ebx_existing"], 1)

            # Once loc chunks exist, running without --frosty/--game must succeed and skip export
            (out_dir / "loc" / f"{bin_g}.chunk").write_bytes(b"STR")
            (out_dir / "loc" / f"{hist_g}.chunk").write_bytes(b"HIST")
            res = subprocess.run(
                [sys.executable, "-B", str(TOOLS / "export_base_assets.py"),
                 "--mods", str(p_a), str(p_b), "--out", str(out_dir)],
                check=True, capture_output=True, text=True,
            )
            self.assertIn("already exist", res.stdout)
            self.assertIn("reusing existing files", res.stdout)
            summary = json.loads(res.stdout.split("\n\n")[0])
            self.assertEqual(summary["missing"], {"ebx": 0, "ant": 0, "tex": 0})
            self.assertEqual(summary["existing"], {"ebx": 2, "ant": 1, "tex": 1})


def _build_ebx_with_guid(
    file_guid: bytes,
    imports: list[bytes],
    fields: list[tuple[int, int, int, int]],
    classes: list[tuple[int, int, int]],
    insts: list[tuple[int, int]],
    arrays: list[tuple[int, int, int]],
    strings: bytes,
    objs: bytes,
    body: bytes,
    exported: int = 1,
) -> bytes:
    raw = bytearray(_build_ebx(imports, fields, classes, insts, arrays, strings, objs, body, exported))
    assert len(file_guid) == 16
    raw[40:56] = file_guid
    return bytes(raw)


def _make_simple_level_desc(pool_val: int) -> bytes:
    name_tbl = b"MemoryLevelDescriptionComponent\0TextureStreamingPoolSize\0"
    h_cls = _djb2("MemoryLevelDescriptionComponent")
    h_fld = _djb2("TextureStreamingPoolSize")
    hdr = bytearray(64)
    # 1 field (offset 0), 1 class (sz=48, align=4), 1 exported inst
    des = bytearray(name_tbl)
    des += struct.pack("<IHHII", h_fld, 0, 0, 0, 0)
    des += struct.pack("<IIBBHH2s", h_cls, 0, 1, 4, 0, 48, b"\0\0")
    # Fix class header: key(4), first(4), cnt(1), align(1), typ(2), sz(2), pad(2)
    class_off = len(name_tbl) + 16
    struct.pack_into("<IIBBHH2s", des, class_off, h_cls, 0, 1, 4, 0, 48, b"\0\0")
    des += struct.pack("<HH", 0, 1)
    _pad16(des)
    pre = hdr + des
    _pad16(pre)
    strs = bytearray(b"\0")
    _pad16(strs)
    objs = bytearray(64)
    # Exported inst: align=4 -> +16 header, fbase=16-8=8, fld_off=0 -> ints at offset 8
    struct.pack_into("<9i", objs, 8, *([pool_val] * 9))
    _pad16(objs)
    body = bytearray()
    _pad16(body)
    struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(objs) + len(body), 0)
    struct.pack_into("<6H", pre, 16, 1, 1, 0, 1, 1, len(name_tbl))
    struct.pack_into("<3I", pre, 28, len(strs), 0, len(objs))
    return bytes(pre + strs + objs + body)


class MultiModuleSplitTests(unittest.TestCase):
    def _build_synthetic_multi_mod(self, td: Path):
        import uuid
        base_dir = td / "base"
        (base_dir / "ebx").mkdir(parents=True)
        (base_dir / "loc").mkdir(parents=True)

        fg_stock = uuid.UUID("00000001-0000-0000-0000-000000000001").bytes_le
        fg_wep_new = uuid.UUID("10000001-0000-0000-0000-000000000001").bytes_le
        fg_wep_mesh = uuid.UUID("10000002-0000-0000-0000-000000000001").bytes_le
        fg_char_new = uuid.UUID("20000001-0000-0000-0000-000000000001").bytes_le
        fg_voice_new = uuid.UUID("30000001-0000-0000-0000-000000000001").bytes_le
        fg_veh_new = uuid.UUID("40000001-0000-0000-0000-000000000001").bytes_le
        fg_shared = uuid.UUID("50000001-0000-0000-0000-000000000001").bytes_le
        fg_mat = uuid.UUID("60000001-0000-0000-0000-000000000001").bytes_le

        imp_stock = fg_stock + b"\x01" * 16
        imp_wep = fg_wep_new + b"\x11" * 16
        imp_wep_mesh = fg_wep_mesh + b"\x12" * 16
        imp_char = fg_char_new + b"\x21" * 16
        imp_voice_new = fg_voice_new + b"\x31" * 16
        imp_veh = fg_veh_new + b"\x41" * 16
        imp_shared = fg_shared + b"\x51" * 16
        imp_mat = fg_mat + b"\x61" * 16

        shared_chunk_uuid = uuid.UUID("aaaa0001-0000-0000-0000-000000000001")
        voice_chunk_uuid = uuid.UUID("bbbb0001-0000-0000-0000-000000000001")

        # EBX payloads
        shared_ebx = _build_ebx_with_guid(fg_shared, [], [], [("S", 0, 0)], [(0, 1)], [], b"\0", shared_chunk_uuid.bytes_le + b"\0" * 16, b"")
        voice_new_ebx = _build_ebx_with_guid(fg_voice_new, [], [], [("V", 0, 0)], [(0, 1)], [], b"\0", voice_chunk_uuid.bytes_le + b"\0" * 16, b"")
        wep_new_ebx = _build_ebx_with_guid(fg_wep_new, [imp_shared], [], [("W", 0, 0)], [(0, 1)], [], b"\0ID_NEW_WEP\0", b"\0" * 16, b"")
        wep_mesh_ebx = _build_ebx_with_guid(fg_wep_mesh, [], [], [("M", 0, 0)], [(0, 1)], [], b"\0", b"\0" * 16, b"")
        veh_new_ebx = _build_ebx_with_guid(fg_veh_new, [imp_shared], [], [("Veh", 0, 0)], [(0, 1)], [], b"\0ID_NEW_VEH\0", b"\0" * 16, b"")
        char_new_ebx = _build_ebx_with_guid(fg_char_new, [imp_voice_new], [], [("C", 0, 0)], [(0, 1)], [], b"\0ID_NEW_CHAR\0", b"\0" * 16, b"")

        # Base tables
        v_kit = _make_kit([imp_stock], [0], [])
        m_kit = _make_kit([imp_stock, imp_wep, imp_char], [0, 1, 2], [])
        v_mvdb = _make_mvdb([imp_mat], [(0, 0x100, [(0, -1)])])
        m_mvdb = _make_mvdb([imp_mat, imp_wep_mesh, imp_char], [(0, 0x100, [(0, -1)]), (1, 0x200, [(0, -1)]), (2, 0x300, [(0, -1)])])

        bin_guid = uuid.UUID("11111111-2222-3333-4444-555555555555").bytes_le
        hist_guid = uuid.UUID("66666666-7777-8888-9999-aaaaaaaaaaaa").bytes_le
        v_loc_ebx = _make_loc_ebx(bin_guid, hist_guid)
        sid_wep = split_mod._fb_hash_string("ID_NEW_WEP")
        sid_char = split_mod._fb_hash_string("ID_NEW_CHAR")
        sid_misc = split_mod._fb_hash_string("ID_MISC_ONLY")
        v_str, v_hist = _make_loc_chunks({0x10: "Stock"})
        m_str, m_hist = _make_loc_chunks({0x10: "Stock", sid_wep: "NewWep", sid_char: "NewChar", sid_misc: "Misc"})

        v_lvl = _make_simple_level_desc(1000)
        m_lvl = _make_simple_level_desc(2500)

        (base_dir / "ebx" / "gameplay__kits__ahuassault.ebx").write_bytes(v_kit)
        (base_dir / "ebx" / "gameplay__weapons__bundling__weaponsbundlecommon__meshvariationdb_win32.ebx").write_bytes(v_mvdb)
        (base_dir / "ebx" / "localization__fs_us_loc.ebx").write_bytes(v_loc_ebx)
        (base_dir / "loc" / "11111111-2222-3333-4444-555555555555.chunk").write_bytes(v_str)
        (base_dir / "loc" / "66666666-7777-8888-9999-aaaaaaaaaaaa.chunk").write_bytes(v_hist)
        (base_dir / "ebx" / "levels__mp__mp_amiens__description.ebx").write_bytes(v_lvl)

        mod_path = td / "mega_pack.fbmod"
        _write_fbmod(mod_path, [
            {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": _make_cas_raw(m_kit), "size": len(m_kit)},
            {"kind": "ebx", "name": "gameplay/weapons/bundling/weaponsbundlecommon/meshvariationdb_win32", "payload": _make_cas_raw(m_mvdb), "size": len(m_mvdb)},
            {"kind": "ebx", "name": "localization/fs_us_loc", "payload": _make_cas_raw(v_loc_ebx), "size": len(v_loc_ebx)},
            {"kind": "chunk", "name": "11111111-2222-3333-4444-555555555555", "payload": _make_cas_raw(m_str), "size": len(m_str), "extra_bytes": bytes(24)},
            {"kind": "chunk", "name": "66666666-7777-8888-9999-aaaaaaaaaaaa", "payload": _make_cas_raw(m_hist), "size": len(m_hist), "extra_bytes": bytes(24)},
            {"kind": "ebx", "name": "levels/mp/mp_amiens/description", "payload": _make_cas_raw(m_lvl), "size": len(m_lvl)},
            # 1. Weapons (new + modified)
            {"kind": "ebx", "name": "gameplay/weapons/custom/new_rifle", "payload": _make_cas_raw(wep_new_ebx), "size": len(wep_new_ebx), "flags": 0x08},
            {"kind": "ebx", "name": "gameplay/weapons/custom/new_rifle_mesh", "payload": _make_cas_raw(wep_mesh_ebx), "size": len(wep_mesh_ebx), "flags": 0x08},
            {"kind": "ebx", "name": "gameplay/weapons/existing/stock_rifle", "payload": _make_cas_raw(b"TWEAK-STOCK-RIFLE"), "size": 17, "flags": 0},
            # 2. Maps assets
            {"kind": "ebx", "name": "levels/mp/mp_amiens/terrain_prop", "payload": _make_cas_raw(b"MAP-PROP"), "size": 8, "flags": 0},
            # 3. Characters (new + modified)
            {"kind": "ebx", "name": "characters/heroes/new_hero", "payload": _make_cas_raw(char_new_ebx), "size": len(char_new_ebx), "flags": 0x08},
            {"kind": "ebx", "name": "characters/soldiers/existing_soldier", "payload": _make_cas_raw(b"MOD-SOLDIER"), "size": 11, "flags": 0},
            # 4. Voices (new hard-coupled + modified existing voice)
            {"kind": "ebx", "name": "sound/vo/heroes/new_hero_vo", "payload": _make_cas_raw(voice_new_ebx), "size": len(voice_new_ebx), "flags": 0x08},
            {"kind": "ebx", "name": "sound/vo/stock/german_call", "payload": _make_cas_raw(b"STOCK-VO-REPL"), "size": 13, "flags": 0},
            {"kind": "chunk", "name": str(voice_chunk_uuid), "payload": _make_cas_raw(b"VOICE-AUDIO-BYTES"), "size": 17, "extra_bytes": bytes(24)},
            # 5. Vehicles (new)
            {"kind": "ebx", "name": "vehicles/tanks/new_tank", "payload": _make_cas_raw(veh_new_ebx), "size": len(veh_new_ebx), "flags": 0x08},
            # 6. Audio BGM & UI Icons
            {"kind": "ebx", "name": "sound/music/menu_theme", "payload": _make_cas_raw(b"BGM"), "size": 3, "flags": 0},
            {"kind": "ebx", "name": "ui/icons/custom_icon", "payload": _make_cas_raw(b"ICON"), "size": 4, "flags": 0x08},
            # 7. Shared read-only asset & Misc feature
            {"kind": "ebx", "name": "shared/common_mat", "payload": _make_cas_raw(shared_ebx), "size": len(shared_ebx), "flags": 0x08},
            {"kind": "chunk", "name": str(shared_chunk_uuid), "payload": _make_cas_raw(b"SHARED-TEX-CHUNK"), "size": 16, "extra_bytes": bytes(24)},
            {"kind": "ebx", "name": "gameplay/rules/global_balance", "payload": _make_cas_raw(b"GLOBAL-RULE"), "size": 11, "flags": 0},
        ], title="MegaPack")
        return mod_path, base_dir, str(shared_chunk_uuid), str(voice_chunk_uuid)

    def test_inspect_mod_reports_all_categories(self):
        with tempfile.TemporaryDirectory() as td:
            mod_path, _, _, _ = self._build_synthetic_multi_mod(Path(td))
            info = split_mod.inspect_mod(mod_path)
            by_key = {m["key"]: m for m in info["modules"]}
            self.assertEqual(by_key["weapons"]["new_count"], 2)
            self.assertEqual(by_key["weapons"]["modified_count"], 1)
            self.assertEqual(by_key["characters"]["new_count"], 1)
            self.assertEqual(by_key["characters"]["modified_count"], 1)
            self.assertEqual(by_key["voices"]["new_count"], 1)
            self.assertEqual(by_key["voices"]["modified_count"], 1)
            self.assertEqual(by_key["vehicles"]["new_count"], 1)
            self.assertEqual(by_key["audio_ui"]["count"], 2)
            self.assertTrue(any(
                hc["from_module"] == "characters" and hc["to_module"] == "voices"
                for hc in info["hard_coupled_dependencies"]
            ))

    def test_selective_modules_title_suffix_and_reminder(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mod_path, base_dir, _, _ = self._build_synthetic_multi_mod(td)
            res = split_mod.split_mod(mod_path, base_dir, td / "out", modules="1,4")
            outs = {m["bucket"]: m for m in res["modules_output"]}
            self.assertEqual(set(outs.keys()), {"weapons", "voices", "features"})
            self.assertIn("post_split_reminder", res)
            self.assertIn("移除或取消勾选原始 Mod", res["post_split_reminder"])
            # Verify internal ModTitle suffixes inside exported .fbmod archives
            w_rdr = split_mod.FbmodReader(Path(outs["weapons"]["output"]))
            self.assertIn("1_Weapons", w_rdr.details[0])
            f_rdr = split_mod.FbmodReader(Path(outs["features"]["output"]))
            self.assertIn("7_Features", f_rdr.details[0])
            self.assertEqual(res["internal_overlap_summary"]["conflict_count"], 0)

    def test_weapons_subtags_new_vs_modified(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mod_path, base_dir, _, _ = self._build_synthetic_multi_mod(td)
            res = split_mod.split_mod(mod_path, base_dir, td / "out", modules="weapons.new,weapons.modified")
            outs = {m["bucket"]: m for m in res["modules_output"]}
            self.assertIn("weapons.new", outs)
            self.assertIn("weapons.modified", outs)
            w_new = {r["name"] for r in split_mod.FbmodReader(Path(outs["weapons.new"]["output"])).records}
            w_mod = {r["name"] for r in split_mod.FbmodReader(Path(outs["weapons.modified"]["output"])).records}
            self.assertIn("gameplay/weapons/custom/new_rifle", w_new)
            self.assertNotIn("gameplay/weapons/existing/stock_rifle", w_new)
            self.assertIn("gameplay/weapons/existing/stock_rifle", w_mod)
            self.assertEqual(res["internal_overlap_summary"]["conflict_count"], 0)

    def test_independent_character_module_keeps_coupled_voice_and_pool(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mod_path, base_dir, _, voice_chunk = self._build_synthetic_multi_mod(td)
            res = split_mod.split_mod(mod_path, base_dir, td / "out", modules="3", no_features=True)
            self.assertEqual([m["bucket"] for m in res["modules_output"]], ["characters"])
            self.assertIsNone(res["features_output"])
            c_rdr = split_mod.FbmodReader(Path(res["modules_output"][0]["output"]))
            names = {r["name"] for r in c_rdr.records}
            self.assertIn("characters/heroes/new_hero", names)
            # Hard-coupled new voice + audio chunk MUST be included
            self.assertIn("sound/vo/heroes/new_hero_vo", names)
            self.assertIn(voice_chunk, names)
            # Unrelated existing voice replacement MUST NOT be pulled
            self.assertNotIn("sound/vo/stock/german_call", names)
            # max_i32 memory pool raise MUST be included for standalone safety
            lvl_rec = next(r for r in c_rdr.records if r["name"] == "levels/mp/mp_amiens/description")
            self.assertEqual(lvl_rec["handler"], split_mod.H_TABLE)
            self.assertIn("max_i32=", c_rdr.read_stored(lvl_rec).decode("utf-8"))

    def test_shared_policy_duplicate_shared_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mod_path, base_dir, shared_chunk, _ = self._build_synthetic_multi_mod(td)

            # duplicate
            r_dup = split_mod.split_mod(mod_path, base_dir, td / "dup", modules="1,5", shared_policy="duplicate")
            self.assertGreater(r_dup["duplicated_bytes"], 0)
            self.assertEqual(r_dup["shared_record_count"], 2)  # common_mat ebx + shared chunk
            dup_outs = {m["bucket"]: m for m in r_dup["modules_output"]}
            self.assertIn(shared_chunk, {r["name"] for r in split_mod.FbmodReader(Path(dup_outs["weapons"]["output"])).records})
            self.assertIn(shared_chunk, {r["name"] for r in split_mod.FbmodReader(Path(dup_outs["vehicles"]["output"])).records})

            # shared
            r_sh = split_mod.split_mod(mod_path, base_dir, td / "sh", modules="1,5", shared_policy="shared")
            sh_outs = {m["bucket"]: m for m in r_sh["modules_output"]}
            self.assertIn("shared", sh_outs)
            self.assertIn(shared_chunk, {r["name"] for r in split_mod.FbmodReader(Path(sh_outs["shared"]["output"])).records})
            self.assertNotIn(shared_chunk, {r["name"] for r in split_mod.FbmodReader(Path(sh_outs["weapons"]["output"])).records})

            # fallback
            r_fb = split_mod.split_mod(mod_path, base_dir, td / "fb", modules="1,5", shared_policy="fallback")
            fb_outs = {m["bucket"]: m for m in r_fb["modules_output"]}
            self.assertIn(shared_chunk, {r["name"] for r in split_mod.FbmodReader(Path(fb_outs["features"]["output"])).records})
            self.assertNotIn(shared_chunk, {r["name"] for r in split_mod.FbmodReader(Path(fb_outs["weapons"]["output"])).records})

    def test_handler_slicing_kits_mvdb_loc(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mod_path, base_dir, _, _ = self._build_synthetic_multi_mod(td)
            res = split_mod.split_mod(mod_path, base_dir, td / "out", modules="1,3")
            outs = {m["bucket"]: m for m in res["modules_output"]}
            w_rdr = split_mod.FbmodReader(Path(outs["weapons"]["output"]))
            c_rdr = split_mod.FbmodReader(Path(outs["characters"]["output"]))
            f_rdr = split_mod.FbmodReader(Path(outs["features"]["output"]))

            # Kits sliced: weapons and characters each get their own TableHandler entry
            import uuid
            w_hex = uuid.UUID("10000001-0000-0000-0000-000000000001").bytes_le.hex()
            c_hex = uuid.UUID("20000001-0000-0000-0000-000000000001").bytes_le.hex()
            w_kit = w_rdr.read_stored(next(r for r in w_rdr.records if r["name"] == "gameplay/kits/ahuassault")).decode()
            c_kit = c_rdr.read_stored(next(r for r in c_rdr.records if r["name"] == "gameplay/kits/ahuassault")).decode()
            self.assertIn(w_hex, w_kit)
            self.assertNotIn(c_hex, w_kit)
            self.assertIn(c_hex, c_kit)
            self.assertNotIn(w_hex, c_kit)

            # Localization sliced: ID_NEW_WEP -> weapons, ID_NEW_CHAR -> characters, ID_MISC_ONLY -> features
            def loc_texts(rdr):
                rec = next(r for r in rdr.records if r["name"] == "localization/fs_us_loc")
                raw = rdr.read_stored(rec)
                sep = raw.index(0)
                _, _, cnt = struct.unpack_from("<HHI", raw, sep + 1)
                pos = sep + 9
                txts = set()
                for _ in range(cnt):
                    pos += 4
                    end = pos
                    while raw[end:end + 2] != b"\0\0":
                        end += 2
                    txts.add(raw[pos:end].decode("utf-16-le"))
                    pos = end + 2
                return txts

            self.assertEqual(loc_texts(w_rdr), {"NewWep"})
            self.assertEqual(loc_texts(c_rdr), {"NewChar"})
            self.assertEqual(loc_texts(f_rdr), {"Misc"})
            self.assertEqual(res["internal_overlap_summary"]["conflict_count"], 0)

    def test_manager_list_default_pack_and_conflict_precheck(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mgr_dir = td / "FMM"
            mods_dir = mgr_dir / "Mods" / "bf1"
            other_dir = td / "other"
            mods_dir.mkdir(parents=True)
            other_dir.mkdir(parents=True)

            mod_a = mods_dir / "Alpha.fbmod"
            mod_b = mods_dir / "Beta.fbmod"
            mod_clean = td / "CleanNew.fbmod"
            mod_conf = td / "ConflictNew.fbmod"
            _write_fbmod(mod_a, [
                {"kind": "ebx", "name": "gameplay/weapons/existing/gun_a", "payload": _make_cas_raw(b"AAA"), "size": 3},
            ], title="Alpha Title")
            _write_fbmod(mod_b, [
                {"kind": "ebx", "name": "gameplay/weapons/existing/gun_b", "payload": _make_cas_raw(b"BBB"), "size": 3},
            ], title="Beta Title")
            _write_fbmod(mod_clean, [
                {"kind": "ebx", "name": "gameplay/weapons/custom/brand_new", "payload": _make_cas_raw(b"NEW"), "size": 3, "flags": 0x08},
            ], title="Clean Gun")
            _write_fbmod(mod_conf, [
                {"kind": "ebx", "name": "gameplay/weapons/existing/gun_b", "payload": _make_cas_raw(b"CCC"), "size": 3},
            ], title="Conflict Gun")
            _write_fbmod(other_dir / "Other.fbmod", [
                {"kind": "ebx", "name": "gameplay/weapons/existing/gun_b", "payload": _make_cas_raw(b"ZZZ"), "size": 3},
            ], title="Other Dir Mod")

            (mgr_dir / "ModManagerConfig.json").write_text(json.dumps({
                "Games": {"bf1": {"Packs": {"Default": ["Alpha.fbmod:True", "Beta.fbmod:False"]}}}
            }), encoding="utf-8")

            listed = split_mod.list_manager_mods(mods_dir, manager_dir=mgr_dir)
            self.assertEqual([m["display"] for m in listed], ["Alpha.fbmod (Alpha Title)", "Beta.fbmod (Beta Title)"])
            self.assertTrue(listed[0]["enabled_default"])
            self.assertFalse(listed[1]["enabled_default"])

            # Mode 1: all -> conflicts with Beta
            t_all = split_mod.resolve_compare_targets("all", mods_dir=mods_dir, manager_dir=mgr_dir)
            r_all = split_mod.check_mod_conflicts(mod_conf, t_all)
            self.assertFalse(r_all["is_clean"])
            self.assertEqual(r_all["direct_overlap_count"], 1)

            # Mode 2: default -> only Alpha enabled -> clean!
            t_def = split_mod.resolve_compare_targets("default", mods_dir=mods_dir, manager_dir=mgr_dir)
            r_def = split_mod.check_mod_conflicts(mod_conf, t_def)
            self.assertTrue(r_def["is_clean"])

            # Mode 3: custom dir -> conflicts with Other.fbmod
            t_cust = split_mod.resolve_compare_targets("custom", compare_dir=other_dir)
            r_cust = split_mod.check_mod_conflicts(mod_conf, t_cust)
            self.assertFalse(r_cust["is_clean"])

            # Mode 4: selected -> only Beta.fbmod -> conflicts
            t_sel = split_mod.resolve_compare_targets("selected", mods_dir=mods_dir, compare_files=["Beta.fbmod"])
            r_sel = split_mod.check_mod_conflicts(mod_conf, t_sel)
            self.assertFalse(r_sel["is_clean"])

            # Clean mod with --copy-if-clean copies into mods_dir
            subprocess.run(
                [sys.executable, "-B", str(TOOLS / "split_mod.py"),
                 "--check-conflicts", "--copy-if-clean",
                 "--input", str(mod_clean), "--manager-dir", str(mgr_dir)],
                check=True, capture_output=True, text=True,
            )
            self.assertTrue((mods_dir / "CleanNew.fbmod").exists())

    def test_gui_http_api_end_to_end(self):
        import json
        import threading
        import time
        import urllib.request
        import split_mod_gui

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mod_path, base_dir, _, _ = self._build_synthetic_multi_mod(td)
            mgr_dir = td / "FMM"
            mods_dir = mgr_dir / "Mods" / "bf1"
            mods_dir.mkdir(parents=True)
            _write_fbmod(mods_dir / "Existing.fbmod", [
                {"kind": "ebx", "name": "gameplay/weapons/existing/other_gun", "payload": _make_cas_raw(b"X"), "size": 1},
            ], title="Existing Mod")

            server, _ = split_mod_gui.create_server("127.0.0.1", 0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def post(ep, data):
                req = urllib.request.Request(
                    base_url + ep,
                    data=json.dumps(data).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            try:
                with opener.open(base_url + "/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertIn("战地 1 Mod 管理助手", html)
                    self.assertIn("selectAllCompareMods(true)", html)
                    self.assertIn("selectAllCompareMods(false)", html)
                    self.assertIn("全选", html)
                    self.assertIn("全不选", html)
                    self.assertNotIn("base.new", html.lower())

                _, lm = post("/api/list_mods", {"mods_dir": str(mods_dir), "manager_dir": str(mgr_dir)})
                self.assertEqual(lm["mods"][0]["display"], "Existing.fbmod (Existing Mod)")

                _, cc = post("/api/check_conflicts", {
                    "input": str(mod_path), "mods_dir": str(mods_dir), "manager_dir": str(mgr_dir), "compare_mode": "all"
                })
                self.assertTrue(cc["is_clean"])

                _, ins = post("/api/inspect", {"input": str(mod_path)})
                self.assertEqual(ins["filename"], "mega_pack.fbmod")

                code, sp = post("/api/split", {
                    "input": str(mod_path),
                    "base_dir": str(base_dir),
                    "out_dir": str(td / "gui_out"),
                    "modules": ["1", "3"],
                    "shared_policy": "duplicate",
                    "no_features": False,
                })
                self.assertEqual(code, 202)
                self.assertEqual(sp["status"], "started")

                for _ in range(50):
                    with opener.open(base_url + "/api/status", timeout=5) as resp:
                        st = json.loads(resp.read().decode("utf-8"))
                    if not st["running"]:
                        break
                    time.sleep(0.1)
                self.assertEqual(st["status"], "done")
                self.assertIn("移除或取消勾选原始 Mod", st["report"]["post_split_reminder"])
                self.assertTrue((td / "gui_out" / "mega_pack-1_Weapons.fbmod").exists())

                _, cp = post("/api/copy_to_manager", {"input": str(mod_path), "mods_dir": str(mods_dir)})
                self.assertTrue(Path(cp["dest"]).exists())

                # Built-in Chinese picker endpoints
                _, fl = post("/api/fs_list", {"path": str(td), "kind": "file"})
                self.assertIn("mega_pack.fbmod", [f["name"] for f in fl["files"]])
                _, mk = post("/api/fs_mkdir", {"parent": str(td), "name": "新建中文目录"})
                self.assertTrue(Path(mk["path"]).is_dir())
            finally:
                server.shutdown()
                server.server_close()

    def _write_synthetic_fbproject(self, path: Path, title: str, ebx_entries: list[tuple[str, bool]]):
        buf = bytearray(b"FROSTY\0\0")
        buf += struct.pack("<I", 14)
        buf += b"bf1\0"
        buf += struct.pack("<qqI", 0, 0, 1386013)
        for s in (title, "Author", "Weapon", "1.0", "Project desc"):
            buf += s.encode("utf-8") + b"\0"
        # 5 empty image blobs (icon + 4 screenshots)
        buf += struct.pack("<5i", 0, 0, 0, 0, 0)
        # 0 custom bundles
        buf += struct.pack("<i", 0)
        # ebx entries: count + (name\0, is_added)
        buf += struct.pack("<i", len(ebx_entries))
        for name, is_added in ebx_entries:
            buf += name.encode("utf-8") + b"\0" + struct.pack("<B", 1 if is_added else 0)
        path.write_bytes(bytes(buf))

    def test_fbproject_reader_list_inspect_and_conflict_check(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            in_dir = td / "inputs"
            sub_dir = in_dir / "sub"
            mods_dir = td / "mods"
            sub_dir.mkdir(parents=True)
            mods_dir.mkdir(parents=True)

            mod_a = in_dir / "ModA.fbmod"
            proj_b = sub_dir / "ProjB.fbproject"
            _write_fbmod(mod_a, [
                {"kind": "ebx", "name": "gameplay/weapons/custom/g1", "payload": _make_cas_raw(b"1"), "size": 1, "flags": 0x08},
            ], title="ModA Title")
            self._write_synthetic_fbproject(proj_b, "ProjB Title", [
                ("gameplay/weapons/custom/p_new", True),
                ("gameplay/weapons/existing/shared_gun", False),
            ])
            _write_fbmod(mods_dir / "Existing.fbmod", [
                {"kind": "ebx", "name": "gameplay/weapons/existing/shared_gun", "payload": _make_cas_raw(b"ORIG"), "size": 4},
            ], title="Existing Gun")

            flat = split_mod.list_input_files(in_dir, recursive=False)
            self.assertEqual([x["filename"] for x in flat], ["ModA.fbmod"])
            rec = split_mod.list_input_files(in_dir, recursive=True)
            self.assertEqual([(x["filename"], x["file_type"]) for x in rec], [("ModA.fbmod", "fbmod"), ("ProjB.fbproject", "fbproject")])
            self.assertIn("ProjB Title", rec[1]["display"])

            info = split_mod.inspect_mod(proj_b)
            self.assertEqual(info["file_type"], "fbproject")
            by_key = {m["key"]: m for m in info["modules"]}
            self.assertEqual(by_key["weapons"]["new_count"], 1)
            self.assertEqual(by_key["weapons"]["modified_count"], 1)

            cc = split_mod.check_mod_conflicts(proj_b, [mods_dir / "Existing.fbmod"])
            self.assertFalse(cc["is_clean"])
            self.assertEqual(cc["file_type"], "fbproject")
            self.assertEqual(cc["direct_overlap_count"], 1)

    def test_output_readme_and_file_descriptions(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mod_path, base_dir, _, _ = self._build_synthetic_multi_mod(td)
            out_dir = td / "out"
            res = split_mod.split_mod(mod_path, base_dir, out_dir, modules="1,3")
            readme_p = Path(res["readme_output"])
            self.assertTrue(readme_p.exists())
            readme = readme_p.read_text(encoding="utf-8")
            self.assertIn("移除或取消勾选", readme)
            for m in res["modules_output"]:
                self.assertTrue(m["description"])
                self.assertIn(m["filename"], readme)
                self.assertIn(m["title"], readme)
                self.assertIn(m["description"], readme)
                rdr = split_mod.FbmodReader(Path(m["output"]))
                self.assertIn(m["description"], rdr.details[4])

    def test_gui_batch_folder_fbmod_and_fbproject(self):
        import json
        import threading
        import time
        import urllib.request
        import split_mod_gui

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            in_dir = td / "batch_in"
            in_dir.mkdir(parents=True)
            mod_path, base_dir, _, _ = self._build_synthetic_multi_mod(td)
            batch_mod = in_dir / "mega_pack.fbmod"
            batch_mod.write_bytes(mod_path.read_bytes())
            proj_path = in_dir / "sample.fbproject"
            self._write_synthetic_fbproject(proj_path, "Sample Project", [
                ("gameplay/weapons/custom/proj_gun", True),
            ])
            mods_dir = td / "mods"
            mods_dir.mkdir(parents=True)

            server, _ = split_mod_gui.create_server("127.0.0.1", 0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def post(ep, data):
                req = urllib.request.Request(
                    base_url + ep,
                    data=json.dumps(data).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            try:
                _, li = post("/api/list_inputs", {"input_dir": str(in_dir), "recursive": True})
                self.assertEqual(len(li["files"]), 2)

                _, cc = post("/api/check_conflicts", {
                    "inputs": [str(batch_mod), str(proj_path)],
                    "mods_dir": str(mods_dir),
                    "compare_mode": "all",
                })
                self.assertTrue(cc["is_clean"])
                self.assertEqual(len(cc["results"]), 2)

                _, ins = post("/api/inspect", {"inputs": [str(batch_mod), str(proj_path)]})
                self.assertEqual(ins["item_count"], 2)

                _, cp = post("/api/copy_to_manager", {
                    "inputs": [str(batch_mod), str(proj_path)],
                    "mods_dir": str(mods_dir),
                })
                self.assertEqual(len(cp["copied"]), 1)
                self.assertEqual(cp["skipped_projects"], ["sample.fbproject"])

                out_dir = td / "batch_out"
                code, _ = post("/api/split", {
                    "inputs": [str(batch_mod), str(proj_path)],
                    "base_dir": str(base_dir),
                    "out_dir": str(out_dir),
                    "modules": ["1"],
                })
                self.assertEqual(code, 202)
                for _ in range(50):
                    with opener.open(base_url + "/api/status", timeout=5) as resp:
                        st = json.loads(resp.read().decode("utf-8"))
                    if not st["running"]:
                        break
                    time.sleep(0.1)
                self.assertEqual(st["status"], "done")
                self.assertEqual(st["report"]["skipped_projects"], ["sample.fbproject"])
                self.assertTrue((out_dir / "README.md").exists())
                self.assertIn("mega_pack-1_Weapons.fbmod", (out_dir / "README.md").read_text(encoding="utf-8"))
            finally:
                server.shutdown()
                server.server_close()

    def test_moddata_packs_and_preset_resolution(self):
        import json
        import threading
        import urllib.request
        import split_mod_gui

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mgr_dir = td / "FMM"
            mods_dir = mgr_dir / "Mods" / "bf1"
            moddata_dir = td / "Battlefield 1" / "ModData"
            custom_pack_dir = moddata_dir / "CustomPack"
            (custom_pack_dir / "Data").mkdir(parents=True)
            (moddata_dir / "Editor" / "patch").mkdir(parents=True)
            mods_dir.mkdir(parents=True)

            _write_fbmod(mods_dir / "Alpha.fbmod", [
                {"kind": "ebx", "name": "gameplay/weapons/existing/g_a", "payload": _make_cas_raw(b"A"), "size": 1},
            ], title="Alpha")
            _write_fbmod(mods_dir / "Beta.fbmod", [
                {"kind": "ebx", "name": "gameplay/weapons/existing/g_b", "payload": _make_cas_raw(b"B"), "size": 1},
            ], title="Beta")
            (mgr_dir / "ModManagerConfig.json").write_text(json.dumps({
                "Games": {
                    "bf1": {
                        "Packs": {
                            "Default": ["Alpha.fbmod:True", "Beta.fbmod:False"],
                            "CustomPack": ["Alpha.fbmod:False", "Beta.fbmod:True"],
                        }
                    }
                }
            }), encoding="utf-8")

            packs = split_mod.list_frosty_packs(manager_dir=mgr_dir, moddata_dir=moddata_dir)
            self.assertEqual(packs[0], "Default")
            self.assertIn("CustomPack", packs)
            self.assertIn("Editor", packs)

            # Resolving ModData\CustomPack (no .fbmod inside) maps to Packs["CustomPack"] -> Beta.fbmod
            targets = split_mod.resolve_compare_targets(
                "custom",
                mods_dir=mods_dir,
                manager_dir=mgr_dir,
                compare_dir=custom_pack_dir,
                moddata_dir=moddata_dir,
            )
            self.assertEqual([p.name for p in targets], ["Beta.fbmod"])

            # Verify GUI endpoints /api/list_packs and /api/list_mods with pack="CustomPack"
            server, _ = split_mod_gui.create_server("127.0.0.1", 0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base_url = f"http://127.0.0.1:{port}"

            def post(ep, data):
                req = urllib.request.Request(
                    base_url + ep,
                    data=json.dumps(data).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                lp = post("/api/list_packs", {"manager_dir": str(mgr_dir), "moddata_dir": str(moddata_dir)})
                self.assertIn("CustomPack", lp["packs"])
                lm = post("/api/list_mods", {"manager_dir": str(mgr_dir), "pack": "CustomPack"})
                by_name = {m["filename"]: m for m in lm["mods"]}
                self.assertFalse(by_name["Alpha.fbmod"]["enabled_pack"])
                self.assertTrue(by_name["Beta.fbmod"]["enabled_pack"])
            finally:
                server.shutdown()
                server.server_close()

    def test_gui_export_base_api_reuses_existing(self):
        import json
        import threading
        import time
        import urllib.request
        import split_mod_gui

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base_cache"
            (base_dir / "ebx").mkdir(parents=True)
            (base_dir / "ebx" / "gameplay__kits__ahuassault.ebx").write_bytes(b"EBX")
            mod_p = td / "m.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": b"K1", "size": 2},
            ], title="ModA")

            server, _ = split_mod_gui.create_server("127.0.0.1", 0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base_url = f"http://127.0.0.1:{port}"
            try:
                req = urllib.request.Request(
                    base_url + "/api/export_base",
                    data=json.dumps({"inputs": [str(mod_p)], "base_dir": str(base_dir)}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=10) as resp:
                    self.assertEqual(resp.status, 202)
                for _ in range(50):
                    with opener.open(base_url + "/api/status", timeout=5) as resp:
                        st = json.loads(resp.read().decode("utf-8"))
                    if not st["running"]:
                        break
                    time.sleep(0.1)
                self.assertEqual(st["status"], "done")
                self.assertEqual(st["report"]["action"], "export_base")
                self.assertTrue(st["report"]["reused_all"])
            finally:
                server.shutdown()
                server.server_close()


class FuseModsTests(unittest.TestCase):
    def _make_bwt1(self, guid_le: bytes, chunk_size: int, spans: list[tuple[int, bytes]], owner: str) -> bytes:
        import zlib
        body = bytearray(guid_le)
        body += struct.pack("<II", chunk_size, len(spans))
        for off, data in spans:
            body += struct.pack("<II", off, len(data)) + data
        comp = zlib.compressobj(6, zlib.DEFLATED, -15)
        zbody = comp.compress(bytes(body)) + comp.flush()
        return f"format=1\nname={owner}\n\0".encode("utf-8") + struct.pack("<I", split_mod.TEX_PATCH_MAGIC) + zbody

    def _make_bwl8(
        self,
        n_van: int,
        exports: list[tuple[bytes, int]],
        mod_stocks: list[tuple[int, int, object]],
        added_recs: list[tuple[bytes, list[int]]],
        owner: str,
        new_refl: bytes | None = None,
    ) -> bytes:
        import zlib
        body = bytearray()
        body += struct.pack("<IIII", n_van, len(added_recs), len(exports), len(mod_stocks))
        for guid, target in exports:
            body += guid + struct.pack("<I", target)
        for stock_idx, mode, payload in mod_stocks:
            body += struct.pack("<IB", stock_idx, mode)
            if mode == 0:
                rb, relocs = payload
                body += struct.pack("<i", len(relocs))
                if relocs:
                    body += struct.pack(f"<{len(relocs)}i", *relocs)
                body += struct.pack("<i", len(rb)) + rb
            else:
                body += struct.pack("<iiI", payload["field_off"], payload["elem_size"], payload["base_count"])
                ip = payload["in_place"]
                body += struct.pack("<i", len(ip))
                for slot, eb, erel in ip:
                    body += struct.pack("<I", slot) + eb + struct.pack("<i", len(erel))
                    if erel:
                        body += struct.pack(f"<{len(erel)}i", *erel)
                ap = payload["appends"]
                body += struct.pack("<i", len(ap))
                for eb, erel in ap:
                    body += eb + struct.pack("<i", len(erel))
                    if erel:
                        body += struct.pack(f"<{len(erel)}i", *erel)
        for rb, relocs in added_recs:
            body += struct.pack("<i", len(relocs))
            if relocs:
                body += struct.pack(f"<{len(relocs)}i", *relocs)
            body += struct.pack("<i", len(rb)) + rb
        if new_refl is not None:
            body += struct.pack("<i", len(new_refl)) + new_refl
        comp = zlib.compressobj(6, zlib.DEFLATED, -15)
        zbody = comp.compress(bytes(body)) + comp.flush()
        return f"format=8\nabi=1\nname={owner}\n\0".encode("utf-8") + struct.pack("<I", split_mod.ANT_DIFF_MAGIC) + zbody

    def test_merge_text_handler_payloads_table_and_mvdb(self):
        p1 = b"format=1\nname=A\nmax_i32=MemoryLevelDescriptionComponent.Pool+0,2048\nrow=1\nrow=2\n"
        p2 = b"format=1\nname=B\nmax_i32=MemoryLevelDescriptionComponent.Pool+0,4096\nrow=2\nrow=3\n"
        merged = split_mod.merge_text_handler_payloads(split_mod.H_TABLE, [p1, p2], "Fused_W").decode("utf-8")
        self.assertIn("name=Fused_W\n", merged)
        self.assertIn("max_i32=MemoryLevelDescriptionComponent.Pool+0,4096\n", merged)
        self.assertNotIn("2048", merged)
        self.assertEqual(merged.count("row=2"), 1)
        self.assertIn("row=3", merged)

        m1 = b"format=1\nname=A\nentry=aa\nentry=bb\n"
        m2 = b"format=1\nname=B\nentry=bb\nentry=cc\n"
        mm = split_mod.merge_text_handler_payloads(split_mod.H_MVDB, [m1, m2], "Fused_M").decode("utf-8")
        self.assertEqual(mm.splitlines(), ["format=1", "name=Fused_M", "entry=aa", "entry=bb", "entry=cc"])

    def test_merge_loc_handler_payloads_binary(self):
        p1 = split_mod.build_loc_reg([(0x11, "Hello"), (0x22, "Old")])
        p2 = split_mod.build_loc_reg([(0x22, "New"), (0x33, "World")])
        merged = split_mod.merge_loc_handler_payloads([p1, p2])
        self.assertIsNotNone(merged)
        self.assertTrue(merged.startswith(split_mod.LOC_PREFIX))
        # Re-check count and strings
        pos = len(split_mod.LOC_PREFIX)
        ver, marker, cnt = struct.unpack_from("<HHI", merged, pos)
        self.assertEqual((ver, marker, cnt), (1, 0xABCD, 3))
        self.assertIn("New".encode("utf-16-le"), merged)
        self.assertNotIn("Old".encode("utf-16-le"), merged)
        self.assertIsNone(split_mod.merge_loc_handler_payloads([b"BAD_LOC_DATA"]))

    def test_merge_tex_patch_payloads_bwt1(self):
        g = b"\x01" * 16
        p1 = self._make_bwt1(g, 64, [(0, b"AAAA"), (16, b"BBBB")], "A")
        p2 = self._make_bwt1(g, 64, [(4, b"CCCC"), (18, b"DD")], "B")
        merged, overlaps = split_mod.merge_tex_patch_payloads([p1, p2], "Fused_T")
        self.assertIsNotNone(merged)
        self.assertEqual(overlaps, 2)
        parsed = split_mod._parse_tex_patch_payload(merged)
        self.assertIsNotNone(parsed)
        mg, msz, mspans = parsed
        self.assertEqual((mg, msz), (g, 64))
        self.assertEqual(mspans, [(0, b"AAAACCCC"), (16, b"BBDD")])

        bad = self._make_bwt1(g, 128, [(0, b"AAAA")], "C")
        m_bad, _ = split_mod.merge_tex_patch_payloads([p1, bad], "Fused_T")
        self.assertIsNone(m_bad)

    def test_merge_ant_diff_payloads_bwl8_rebase_and_conflict(self):
        loc0 = split_mod.ANT_LOCAL
        rec0 = struct.pack(">I", loc0) + b"\0" * 12
        rec1 = struct.pack(">I", loc0) + b"\x11" * 12
        p1 = self._make_bwl8(
            n_van=10,
            exports=[(b"\xAA" * 16, loc0)],
            mod_stocks=[(2, 1, {"field_off": 48, "elem_size": 16, "base_count": 1, "in_place": [], "appends": [(rec0, [0])]})],
            added_recs=[(rec0, [0])],
            owner="A",
        )
        p2 = self._make_bwl8(
            n_van=10,
            exports=[(b"\xBB" * 16, loc0)],
            mod_stocks=[(2, 1, {"field_off": 48, "elem_size": 16, "base_count": 1, "in_place": [], "appends": [(rec1, [0])]})],
            added_recs=[(rec1, [0])],
            owner="B",
        )
        merged, stats = split_mod.merge_ant_diff_payloads([p1, p2], "Fused_ANT")
        self.assertIsNotNone(merged)
        self.assertEqual(stats["added"], 2)
        self.assertEqual(stats["exports"], 2)
        parsed = split_mod._parse_ant_diff_payload(merged)
        self.assertEqual(dict(parsed["exports"])[b"\xAA" * 16], loc0)
        self.assertEqual(dict(parsed["exports"])[b"\xBB" * 16], loc0 + 1)
        self.assertEqual(struct.unpack_from(">I", parsed["added_recs"][1][0], 0)[0], loc0 + 1)
        self.assertEqual(len(parsed["mod_stocks"][0][2]["appends"]), 2)
        self.assertEqual(struct.unpack_from(">I", parsed["mod_stocks"][0][2]["appends"][1][0], 0)[0], loc0 + 1)

        # Incompatible mode=0 stock edits must return None so fuse_mods isolates those mods
        c1 = self._make_bwl8(10, [], [(3, 0, (b"AAAA", []))], [], "A")
        c2 = self._make_bwl8(10, [], [(3, 0, (b"BBBB", []))], [], "B")
        mc, ms = split_mod.merge_ant_diff_payloads([c1, c2], "Fused_ANT")
        self.assertIsNone(mc)
        self.assertEqual(ms["status"], "stock_conflict")

        # Differing new_refl blobs must return refl_conflict instead of silently overwriting
        r1 = self._make_bwl8(10, [], [], [], "A", new_refl=b"REFL_ONE")
        r2 = self._make_bwl8(10, [], [], [], "B", new_refl=b"REFL_TWO")
        mr, mrs = split_mod.merge_ant_diff_payloads([r1, r2], "Fused_ANT")
        self.assertIsNone(mr)
        self.assertEqual(mrs["status"], "refl_conflict")

    def test_fuse_mods_clean_fusion_and_whole_mod_conflict_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            (base_dir / "ebx").mkdir(parents=True)
            base_kit = _make_kit([b"\x10" * 32], [], [])
            (base_dir / "ebx" / "gameplay__kits__ahuassault.ebx").write_bytes(base_kit)

            kit_a = _make_kit([b"\x10" * 32, b"\xAA" * 32], [1], [])
            kit_b = _make_kit([b"\x10" * 32, b"\xBB" * 32], [1], [])

            mod_a = td / "ModA.fbmod"
            mod_b = td / "ModB.fbmod"
            mod_c = td / "ModC.fbmod"
            mod_d = td / "ModD.fbmod"

            _write_fbmod(mod_a, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": _make_cas_raw(kit_a), "size": len(kit_a)},
                {"kind": "ebx", "name": "weapons/a_only/rifle", "payload": _make_cas_raw(b"WEP_A"), "size": 5, "flags": 0x08},
            ], title="ModA")
            _write_fbmod(mod_b, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": _make_cas_raw(kit_b), "size": len(kit_b)},
                {"kind": "ebx", "name": "weapons/b_only/rifle", "payload": _make_cas_raw(b"WEP_B"), "size": 5, "flags": 0x08},
            ], title="ModB")
            _write_fbmod(mod_c, [
                {"kind": "ebx", "name": "weapons/c_only/unique", "payload": _make_cas_raw(b"WEP_C"), "size": 5, "flags": 0x08},
                {"kind": "ebx", "name": "gameplay/shared/conflict_rule", "payload": _make_cas_raw(b"RULE_C"), "size": 6},
            ], title="ModC")
            _write_fbmod(mod_d, [
                {"kind": "ebx", "name": "weapons/d_only/unique", "payload": _make_cas_raw(b"WEP_D"), "size": 5, "flags": 0x08},
                {"kind": "ebx", "name": "gameplay/shared/conflict_rule", "payload": _make_cas_raw(b"RULE_D"), "size": 6},
            ], title="ModD")

            out_dir = td / "fused_out"
            rep = split_mod.fuse_mods(
                input_paths=[mod_a, mod_b, mod_c, mod_d],
                base_dir=base_dir,
                out_dir=out_dir,
                modules=["weapons"],
                fuse_name="Fused",
            )
            self.assertEqual(len(rep["fused_sources"]), 2)
            self.assertEqual(len(rep["conflicting_sources"]), 2)
            self.assertEqual(len(rep["fuse_conflicts"]), 1)
            self.assertEqual(rep["fuse_conflicts"][0]["name"], "gameplay/shared/conflict_rule")
            self.assertIn("直接覆盖冲突", rep["fuse_conflicts"][0]["reason_label"])

            fused_w = out_dir / "Fused_1_Weapons.fbmod"
            self.assertTrue(fused_w.exists())
            fw_rdr = split_mod.FbmodReader(fused_w)
            fw_names = {r["name"].casefold() for r in fw_rdr.records if r["kind"] == "ebx"}
            # ModA + ModB fused, handler merged
            self.assertIn("weapons/a_only/rifle", fw_names)
            self.assertIn("weapons/b_only/rifle", fw_names)
            self.assertIn("gameplay/kits/ahuassault", fw_names)
            kit_rec = next(r for r in fw_rdr.records if r["name"].casefold() == "gameplay/kits/ahuassault")
            self.assertEqual(kit_rec["handler"], split_mod.H_TABLE)
            kit_txt = fw_rdr.read_stored(kit_rec).decode("utf-8")
            self.assertIn(("aa" * 16), kit_txt)
            self.assertIn(("bb" * 16), kit_txt)
            # NONE of ModC or ModD's records leaked into Fused_*
            self.assertNotIn("weapons/c_only/unique", fw_names)
            self.assertNotIn("weapons/d_only/unique", fw_names)
            self.assertNotIn("gameplay/shared/conflict_rule", fw_names)

            # Conflict packs emitted standalone with is_conflict_pack=True
            c_packs = [m for m in rep["modules_output"] if m.get("is_conflict_pack")]
            self.assertTrue(any("ModC-" in m["filename"] for m in c_packs))
            self.assertTrue(any("ModD-" in m["filename"] for m in c_packs))
            self.assertTrue(all("冲突独立包" in m["title"] for m in c_packs))

            # README clearly reports clean fused mods AND conflicting mods + exact asset path
            readme = (out_dir / "README.md").read_text(encoding="utf-8")
            self.assertIn("无冲突与冲突隔离清单", readme)
            self.assertIn("ModA.fbmod", readme)
            self.assertIn("ModB.fbmod", readme)
            self.assertIn("ModC.fbmod", readme)
            self.assertIn("ModD.fbmod", readme)
            self.assertIn("gameplay/shared/conflict_rule", readme)
            self.assertIn("直接覆盖冲突", readme)

    def test_fuse_mods_size_sharding(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            big_a = _make_cas_raw(os.urandom(700 * 1024))
            big_b = _make_cas_raw(os.urandom(700 * 1024))
            mod_a = td / "BigA.fbmod"
            mod_b = td / "BigB.fbmod"
            _write_fbmod(mod_a, [
                {"kind": "ebx", "name": "weapons/big/a", "payload": big_a, "size": 700 * 1024, "flags": 0x08},
            ], title="BigA")
            _write_fbmod(mod_b, [
                {"kind": "ebx", "name": "weapons/big/b", "payload": big_b, "size": 700 * 1024, "flags": 0x08},
            ], title="BigB")
            out_dir = td / "out"
            rep = split_mod.fuse_mods(
                input_paths=[mod_a, mod_b],
                base_dir=base_dir,
                out_dir=out_dir,
                modules=["weapons"],
                fuse_name="Shard",
                max_part_mb=1,
            )
            names = [m["filename"] for m in rep["modules_output"]]
            self.assertEqual(names, ["Shard_1_Weapons_1.fbmod", "Shard_1_Weapons_2.fbmod"])
            titles = [m["title"] for m in rep["modules_output"]]
            self.assertIn("1/2", titles[0])
            self.assertIn("2/2", titles[1])

    def test_gui_split_fuse_mode_end_to_end(self):
        import json
        import threading
        import time
        import urllib.request
        import split_mod_gui

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            out_dir = td / "out"
            mod_a = td / "MA.fbmod"
            mod_b = td / "MB.fbmod"
            _write_fbmod(mod_a, [
                {"kind": "ebx", "name": "weapons/ma/one", "payload": _make_cas_raw(b"111"), "size": 3, "flags": 0x08},
            ], title="MA")
            _write_fbmod(mod_b, [
                {"kind": "ebx", "name": "weapons/mb/two", "payload": _make_cas_raw(b"222"), "size": 3, "flags": 0x08},
            ], title="MB")

            server, _ = split_mod_gui.create_server("127.0.0.1", 0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base_url = f"http://127.0.0.1:{port}"
            try:
                req = urllib.request.Request(
                    base_url + "/api/split",
                    data=json.dumps({
                        "inputs": [str(mod_a), str(mod_b)],
                        "base_dir": str(base_dir),
                        "out_dir": str(out_dir),
                        "modules": ["weapons"],
                        "output_mode": "fuse",
                        "fuse_name": "Pack",
                        "max_part_mb": 0,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=10) as resp:
                    self.assertEqual(resp.status, 202)
                for _ in range(80):
                    with opener.open(base_url + "/api/status", timeout=5) as resp:
                        st = json.loads(resp.read().decode("utf-8"))
                    if not st["running"]:
                        break
                    time.sleep(0.1)
                self.assertEqual(st["status"], "done", st.get("error"))
                self.assertEqual(st["report"]["mode"], "fuse")
                self.assertTrue((out_dir / "Pack_1_Weapons.fbmod").exists())
                self.assertTrue((out_dir / "README.md").exists())
            finally:
                server.shutdown()
                server.server_close()

    def test_new_kit_slot_routed_to_characters_module(self):
        rec = {"kind": "ebx", "name": "gameplay/kits/custom_hero", "flags": 0x08}
        self.assertEqual(split_mod.classify_record_tag(rec), "characters.new")

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            mod_p = td / "HeroMod.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "ebx", "name": "gameplay/kits/custom_hero", "payload": _make_cas_raw(b"HERO_KIT"), "size": 8, "flags": 0x08},
            ], title="HeroMod")

            info = split_mod.inspect_mod(mod_p)
            by_key = {m["key"]: m for m in info["modules"]}
            self.assertEqual(by_key["characters"]["count"], 1)
            self.assertEqual(by_key["characters"]["new_count"], 1)
            self.assertEqual(info["convertible_tables"]["kits_netreg"], 0)

            out_dir = td / "out"
            rep = split_mod.split_mod(mod_p, base_dir, out_dir, modules=["characters"])
            c_out = next(m for m in rep["modules_output"] if m["bucket"] == "characters")
            self.assertEqual(c_out["non_embed_records"], 1)
            self.assertIsNone(rep.get("features_output"))

    def test_filter_missing_skips_loc_chunks_in_tex(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            (out_dir / "loc").mkdir(parents=True)
            (out_dir / "tex").mkdir(parents=True)

            loc_guid = "05e57fc6-05d1-c7e7-c263-7ae362c90559"
            tex_guid = "e19eafe8-9625-accd-40e9-bc5026c243ff"

            (out_dir / "loc" / f"{loc_guid}.chunk").write_bytes(b"LOC")
            (out_dir / "tex" / f"{tex_guid}.chunk").write_bytes(b"TEX")
            (out_dir / "tex" / f"{tex_guid}.json").write_text("{}", encoding="utf-8")

            scan = {
                "ebx": [],
                "ant": [],
                "tex": [loc_guid, tex_guid],
            }
            missing, counts = export_base_assets.filter_missing(scan, out_dir)
            self.assertEqual(missing["tex"], [])
            self.assertEqual(counts["tex_missing"], 0)
            self.assertEqual(counts["tex_existing"], 1)
            self.assertEqual(counts["tex_skipped_loc"], 1)
            self.assertEqual(counts["tex_filtered"], [tex_guid])

    def test_subject_first_path_classification(self):
        cases = [
            ({"kind": "ebx", "name": "ui/icons/weapons/reflex_icon", "flags": 0x08}, "weapons.new"),
            ({"kind": "ebx", "name": "ui/textures/optics/red_dot", "flags": 0}, "weapons.modified"),
            ({"kind": "ebx", "name": "sound/weapons/custom_fire", "flags": 0x08}, "weapons.new"),
            ({"kind": "ebx", "name": "ui/icons/vehicles/tank", "flags": 0x08}, "vehicles.new"),
            ({"kind": "ebx", "name": "ui/icons/characters/hero", "flags": 0x08}, "characters.new"),
            ({"kind": "ebx", "name": "ui/icons/kits/medic", "flags": 0}, "characters.modified"),
            ({"kind": "ebx", "name": "ui/icons/menu_logo", "flags": 0x08}, "ui.icons"),
        ]
        for rec, expected in cases:
            with self.subTest(name=rec["name"], flags=rec["flags"]):
                self.assertEqual(split_mod.classify_record_tag(rec), expected)

    def test_exclusive_dep_absorption_keeps_custom_icon_in_weapons(self):
        import uuid
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()

            fg_wep = uuid.UUID("a1000001-0000-0000-0000-000000000001").bytes_le
            fg_icon = uuid.UUID("a2000001-0000-0000-0000-000000000001").bytes_le
            imp_icon = fg_icon + b"\x11" * 16

            icon_ebx = _build_ebx_with_guid(fg_icon, [], [], [("I", 0, 0)], [(0, 1)], [], b"\0", b"\0" * 16, b"")
            wep_ebx = _build_ebx_with_guid(fg_wep, [imp_icon], [], [("W", 0, 0)], [(0, 1)], [], b"\0", b"\0" * 16, b"")

            mod_p = td / "ReflexMod.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "ebx", "name": "gameplay/weapons/custom_reflex", "payload": _make_cas_raw(wep_ebx), "size": len(wep_ebx), "flags": 0x08},
                {"kind": "ebx", "name": "ui/icons/my_custom_sight", "payload": _make_cas_raw(icon_ebx), "size": len(icon_ebx), "flags": 0x08},
            ], title="ReflexMod")

            info = split_mod.inspect_mod(mod_p)
            by_key = {m["key"]: m for m in info["modules"]}
            self.assertEqual(by_key["weapons"]["count"], 2)
            self.assertEqual(by_key["audio_ui"]["count"], 0)

            rep = split_mod.split_mod(mod_p, base_dir, td / "out", modules="1,6")
            self.assertEqual(rep["shared_record_count"], 0)
            outs = {m["bucket"]: m for m in rep["modules_output"]}
            self.assertEqual(set(outs.keys()), {"weapons"})
            w_names = {r["name"] for r in split_mod.FbmodReader(Path(outs["weapons"]["output"])).records}
            self.assertIn("ui/icons/my_custom_sight", w_names)

    def test_bwt1_tex_patch_routed_by_res_name(self):
        import json
        import uuid
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            (base_dir / "tex").mkdir(parents=True)
            chunk_guid = str(uuid.UUID("c1000001-0000-0000-0000-000000000001"))
            base_data = b"\x00" * 64
            mod_data = b"\x00" * 16 + b"\xFF" * 16 + b"\x00" * 32
            (base_dir / "tex" / f"{chunk_guid}.chunk").write_bytes(base_data)
            (base_dir / "tex" / f"{chunk_guid}.json").write_text(
                json.dumps({
                    "res_name": "ui/art/weapons/custom_atlas",
                    "res_type": split_mod.H_TEX,
                    "res_rid": 12345,
                    "res_meta_hex": "",
                }),
                encoding="utf-8",
            )

            mod_p = td / "AtlasMod.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "chunk", "name": chunk_guid, "payload": _make_cas_raw(mod_data), "size": len(mod_data), "extra_bytes": bytes(24)},
            ], title="AtlasMod")

            rep = split_mod.split_mod(mod_p, base_dir, td / "out", modules="1,6")
            outs = {m["bucket"]: m for m in rep["modules_output"]}
            self.assertIn("weapons", outs)
            self.assertNotIn("audio_ui", outs)
            w_recs = split_mod.FbmodReader(Path(outs["weapons"]["output"])).records
            self.assertTrue(any(r["handler"] == split_mod.H_TEX and r["name"] == "ui/art/weapons/custom_atlas" for r in w_recs))

    def test_kits_fallback_prefers_populated_bucket(self):
        import uuid
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            (base_dir / "ebx").mkdir(parents=True)

            fg_stock = uuid.UUID("d0000001-0000-0000-0000-000000000001").bytes_le
            fg_unmatched = uuid.UUID("d0000002-0000-0000-0000-000000000001").bytes_le
            imp_stock = fg_stock + b"\x01" * 16
            imp_unmatched = fg_unmatched + b"\x02" * 16
            v_kit = _make_kit([imp_stock], [0], [])
            m_kit = _make_kit([imp_stock, imp_unmatched], [0, 1], [])
            (base_dir / "ebx" / "gameplay__kits__ahuassault.ebx").write_bytes(v_kit)

            mod_p = td / "CharOnly.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": _make_cas_raw(m_kit), "size": len(m_kit)},
                {"kind": "ebx", "name": "characters/heroes/only_hero", "payload": _make_cas_raw(b"HERO"), "size": 4, "flags": 0x08},
            ], title="CharOnly")

            rep = split_mod.split_mod(mod_p, base_dir, td / "out", modules="1,3")
            outs = {m["bucket"]: m for m in rep["modules_output"]}
            self.assertIn("characters", outs)
            self.assertNotIn("weapons", outs)
            c_recs = split_mod.FbmodReader(Path(outs["characters"]["output"])).records
            self.assertTrue(any(r["name"] == "gameplay/kits/ahuassault" and r["handler"] == split_mod.H_TABLE for r in c_recs))

    def test_expanded_subject_path_rules(self):
        self.assertEqual(split_mod.MODULE_DEFS["weapons"]["label"], "武器与配备相关")
        cases = [
            ({"kind": "ebx", "name": "gameplay/gadgets/assault/breechgun", "flags": 0}, "weapons.modified"),
            ({"kind": "ebx", "name": "gadgets/medic/medicalcrate_mesh", "flags": 0}, "weapons.modified"),
            ({"kind": "ebx", "name": "objects/props/medicalcrate_custom", "flags": 0}, "weapons.modified"),
            ({"kind": "ebx", "name": "ui/textures/persistence/gadgets/lineart/as_m320_he", "flags": 0x08}, "weapons.new"),
            ({"kind": "ebx", "name": "ui/ingame/customization/logic/weaponsocketsconfiguration", "flags": 0}, "weapons.modified"),
            ({"kind": "ebx", "name": "ui/metadata/uibattlepackskinmetadata", "flags": 0}, "weapons.modified"),
            ({"kind": "ebx", "name": "ui/metadata/uiweaponaccessorymetadata", "flags": 0}, "weapons.modified"),
            ({"kind": "ebx", "name": "ui/hud/vehiclehud/vhud_custom_tank", "flags": 0x08}, "vehicles.new"),
            ({"kind": "ebx", "name": "gameplay/vehiclespawnerprefabs/spawnerprefab_tanker", "flags": 0}, "vehicles.modified"),
            ({"kind": "ebx", "name": "gameplay/blueprintbundles/vehicles_spawnable_all", "flags": 0}, "vehicles.modified"),
            ({"kind": "ebx", "name": "gameplay/blueprintbundles/vehicle_custom_tank", "flags": 0x08}, "vehicles.new"),
            ({"kind": "ebx", "name": "ui/metadata/uivehiclemetadata", "flags": 0}, "vehicles.modified"),
            ({"kind": "ebx", "name": "ui/metadata/uivehicleaccessorymetadata", "flags": 0}, "vehicles.modified"),
            ({"kind": "ebx", "name": "gameplay/gamemodes/teams/teams_rusvsauh", "flags": 0}, "characters.modified"),
            ({"kind": "ebx", "name": "gameplay/specializations/flak", "flags": 0}, "characters.modified"),
            ({"kind": "ebx", "name": "persistence/unlocks/specializations/slink", "flags": 0x08}, "characters.new"),
            ({"kind": "ebx", "name": "ui/icons/specializations/flak", "flags": 0}, "characters.modified"),
            ({"kind": "ebx", "name": "fx/soldier/fx_camera_arditimask", "flags": 0}, "characters.modified"),
            ({"kind": "ebx", "name": "ui/ingame/hud/widgets/soldierstatushealthindicator", "flags": 0}, "ui.icons"),
        ]
        for rec, expected in cases:
            with self.subTest(name=rec["name"], flags=rec["flags"]):
                self.assertEqual(split_mod.classify_record_tag(rec), expected)

    def test_prebuilt_incremental_handlers_stay_with_subject(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            kit_patch = b"format=1\nname=TestMod\nappend_ref=00:00000000000000000000000000000000\n"
            inv_patch = b"format=1\nname=TestMod\nappend_ref=00:00000000000000000000000000000000\n"
            loc_patch = split_mod.build_loc_reg([(0x1234, "CustomName")])
            pool_patch = b"format=1\nname=TestMod_pool\nmax_i32=0:0=2048\n"

            mod_p = td / "PrebuiltWeapon.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "ebx", "name": "gameplay/weapons/custom_smg", "payload": _make_cas_raw(b"SMG"), "size": 3, "flags": 0x08},
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": kit_patch, "size": len(kit_patch), "handler": split_mod.H_TABLE},
                {"kind": "ebx", "name": "persistence/inventory/inventory", "payload": inv_patch, "size": len(inv_patch), "handler": split_mod.H_TABLE},
                {"kind": "ebx", "name": "localization/fs_zh_loc", "payload": loc_patch, "size": len(loc_patch), "handler": split_mod.H_TEXT},
                {"kind": "ebx", "name": "levels/mp/mp_amiens/description", "payload": pool_patch, "size": len(pool_patch), "handler": split_mod.H_TABLE},
            ], title="PrebuiltWeapon")

            info = split_mod.inspect_mod(mod_p)
            by_key = {m["key"]: m for m in info["modules"]}
            self.assertEqual(by_key["weapons"]["count"], 1)
            self.assertEqual(by_key["maps"]["count"], 0)
            self.assertEqual(by_key["features"]["count"], 0)

            rep = split_mod.split_mod(mod_p, base_dir, td / "out", modules="1,2,3,4,5,6", no_features=True)
            outs = {m["bucket"]: m for m in rep["modules_output"]}
            self.assertEqual(set(outs.keys()), {"weapons"})
            w_names = {r["name"] for r in split_mod.FbmodReader(Path(outs["weapons"]["output"])).records}
            self.assertIn("gameplay/weapons/custom_smg", w_names)
            self.assertIn("gameplay/kits/ahuassault", w_names)
            self.assertIn("persistence/inventory/inventory", w_names)
            self.assertIn("localization/fs_zh_loc", w_names)
            self.assertIn("levels/mp/mp_amiens/description", w_names)

    def test_specialization_kit_spec_routed_to_characters(self):
        import uuid
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            (base_dir / "ebx").mkdir(parents=True)

            fg_stock = uuid.UUID("e0000001-0000-0000-0000-000000000001").bytes_le
            fg_spec = uuid.UUID("e0000002-0000-0000-0000-000000000001").bytes_le
            imp_stock = fg_stock + b"\x01" * 16
            imp_spec = fg_spec + b"\x02" * 16
            v_spec = _make_kit([imp_stock], [0], [])
            m_spec = _make_kit([imp_stock, imp_spec], [0, 1], [])
            (base_dir / "ebx" / "gameplay__kits__assaultspec.ebx").write_bytes(v_spec)

            mod_p = td / "SpecAndWeapon.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "ebx", "name": "gameplay/kits/assaultspec", "payload": _make_cas_raw(m_spec), "size": len(m_spec)},
                {"kind": "ebx", "name": "gameplay/weapons/custom_pistol", "payload": _make_cas_raw(b"PISTOL"), "size": 6, "flags": 0x08},
            ], title="SpecAndWeapon")

            rep = split_mod.split_mod(mod_p, base_dir, td / "out", modules="1,3")
            outs = {m["bucket"]: m for m in rep["modules_output"]}
            self.assertIn("characters", outs)
            self.assertIn("weapons", outs)
            c_recs = split_mod.FbmodReader(Path(outs["characters"]["output"])).records
            w_recs = split_mod.FbmodReader(Path(outs["weapons"]["output"])).records
            self.assertTrue(any(r["name"] == "gameplay/kits/assaultspec" and r["handler"] == split_mod.H_TABLE for r in c_recs))
            self.assertFalse(any(r["name"] == "gameplay/kits/assaultspec" for r in w_recs))

    def test_fuse_mods_handles_empty_first_mod(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            mod_empty = td / "EmptyFirst.fbmod"
            mod_wep = td / "SecondWeapon.fbmod"
            _write_fbmod(mod_empty, [
                {"kind": "ebx", "name": "gameplay/rules/only_feature", "payload": _make_cas_raw(b"FEAT"), "size": 4, "flags": 0},
            ], title="EmptyFirst")
            _write_fbmod(mod_wep, [
                {"kind": "ebx", "name": "gameplay/weapons/custom_carbine", "payload": _make_cas_raw(b"CARB"), "size": 4, "flags": 0x08},
            ], title="SecondWeapon")

            rep = split_mod.fuse_mods(
                [mod_empty, mod_wep],
                base_dir,
                td / "out",
                modules=["weapons"],
                fuse_name="FusedTest",
                no_features=True,
            )
            self.assertTrue(any(m["bucket"] == "weapons" for m in rep["modules_output"]))
            self.assertTrue((td / "out" / "FusedTest_1_Weapons.fbmod").exists())

    def test_prebuilt_loc_in_pure_map_mod_stays_in_maps(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            loc_patch = split_mod.build_loc_reg([(0x5678, "MapLabel")])
            mod_p = td / "PureMapLoc.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "ebx", "name": "levels/mp/mp_amiens/prop_custom", "payload": _make_cas_raw(b"PROP"), "size": 4, "flags": 0x08},
                {"kind": "ebx", "name": "localization/fs_zh_loc", "payload": loc_patch, "size": len(loc_patch), "handler": split_mod.H_TEXT},
            ], title="PureMapLoc")

            rep = split_mod.split_mod(mod_p, base_dir, td / "out", modules="1,2", no_features=True)
            outs = {m["bucket"]: m for m in rep["modules_output"]}
            self.assertEqual(set(outs.keys()), {"maps"})
            m_names = {r["name"] for r in split_mod.FbmodReader(Path(outs["maps"]["output"])).records}
            self.assertIn("localization/fs_zh_loc", m_names)


    def test_detect_mod_version_duplicates(self):
        pending = [
            {"path": r"D:\in\AEK971-U7-0.4.0.fbmod", "filename": "AEK971-U7-0.4.0.fbmod", "title": "[0.4.0-Prototype] AEK-971"},
            {"path": r"D:\in\BF1_士兵模型替换_v45.fbmod", "filename": "BF1_士兵模型替换_v45.fbmod", "title": "BF1 Models"},
            {"path": r"D:\in\BF1_士兵模型替换_v44.fbmod", "filename": "BF1_士兵模型替换_v44.fbmod", "title": "BF1 Models"},
            {"path": r"D:\in\白色Aruruka_Annihilator.fbmod", "filename": "白色Aruruka_Annihilator.fbmod", "title": "Ruruka White"},
            {"path": r"D:\in\紫色Aruruka_Annihilator.fbmod", "filename": "紫色Aruruka_Annihilator.fbmod", "title": "Ruruka Purple"},
        ]
        existing = [
            {"path": r"D:\mgr\AEK971-Prototype-0.3.0.fbmod", "filename": "AEK971-Prototype-0.3.0.fbmod", "title": "[0.3.0-Prototype] AEK-971"},
            {"path": r"D:\mgr\12G 10发弹仓-一键换弹.fbmod", "filename": "12G 10发弹仓-一键换弹.fbmod", "title": "12G Fast Reload"},
            {"path": r"D:\mgr\12G 10发弹仓.fbmod", "filename": "12G 10发弹仓.fbmod", "title": "12G 10rd"},
        ]
        groups = split_mod.detect_mod_version_duplicates(pending, existing)
        self.assertEqual(len(groups), 2)
        by_scope = {g["scope"]: g for g in groups}
        self.assertIn("cross", by_scope)
        self.assertEqual(
            {it["filename"] for it in by_scope["cross"]["items"]},
            {"AEK971-U7-0.4.0.fbmod", "AEK971-Prototype-0.3.0.fbmod"},
        )
        self.assertIn("pending_only", by_scope)
        self.assertEqual(
            {it["filename"] for it in by_scope["pending_only"]["items"]},
            {"BF1_士兵模型替换_v45.fbmod", "BF1_士兵模型替换_v44.fbmod"},
        )

    def test_fuse_mods_source_grouped_base_shard(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            shared_tex = _make_cas_raw(os.urandom(100 * 1024))
            uniq_a = _make_cas_raw(os.urandom(700 * 1024))
            uniq_b = _make_cas_raw(os.urandom(700 * 1024))
            uniq_c = _make_cas_raw(os.urandom(200 * 1024))
            loc_a = split_mod.build_loc_reg([(0x1001, "ModA_Gun")])
            loc_b = split_mod.build_loc_reg([(0x1002, "ModB_Gun")])
            loc_c = split_mod.build_loc_reg([(0x1003, "ModC_Gun")])

            mod_a = td / "ModA.fbmod"
            mod_b = td / "ModB.fbmod"
            mod_c = td / "ModC.fbmod"
            _write_fbmod(mod_a, [
                {"kind": "ebx", "name": "weapons/mod_a/unique", "payload": uniq_a, "size": 700 * 1024, "flags": 0x08},
                {"kind": "ebx", "name": "weapons/common/shared_tex", "payload": shared_tex, "size": 100 * 1024, "flags": 0x08},
                {"kind": "ebx", "name": "localization/fs_zh_loc", "payload": loc_a, "size": len(loc_a), "handler": split_mod.H_TEXT},
            ], title="ModA")
            _write_fbmod(mod_b, [
                {"kind": "ebx", "name": "weapons/mod_b/unique", "payload": uniq_b, "size": 700 * 1024, "flags": 0x08},
                {"kind": "ebx", "name": "localization/fs_zh_loc", "payload": loc_b, "size": len(loc_b), "handler": split_mod.H_TEXT},
            ], title="ModB")
            _write_fbmod(mod_c, [
                {"kind": "ebx", "name": "weapons/mod_c/unique", "payload": uniq_c, "size": 200 * 1024, "flags": 0x08},
                {"kind": "ebx", "name": "weapons/common/shared_tex", "payload": shared_tex, "size": 100 * 1024, "flags": 0x08},
                {"kind": "ebx", "name": "localization/fs_zh_loc", "payload": loc_c, "size": len(loc_c), "handler": split_mod.H_TEXT},
            ], title="ModC")

            out_dir = td / "out"
            rep = split_mod.fuse_mods(
                input_paths=[mod_a, mod_b, mod_c],
                base_dir=base_dir,
                out_dir=out_dir,
                modules=["weapons"],
                fuse_name="BaseShard",
                max_part_mb=1,
            )
            outs = rep["modules_output"]
            self.assertEqual([m["filename"] for m in outs], ["BaseShard_1_Weapons_1.fbmod", "BaseShard_1_Weapons_2.fbmod"])
            m1, m2 = outs
            self.assertEqual(m1["source_mods"], ["ModA"])
            self.assertTrue(m1["standalone"])
            self.assertIsNone(m1["requires_base_shard"])
            self.assertIn("融合基座 1/2", m1["title"])

            self.assertEqual(m2["source_mods"], ["ModB", "ModC"])
            self.assertFalse(m2["standalone"])
            self.assertEqual(m2["requires_base_shard"], "BaseShard_1_Weapons_1.fbmod")
            self.assertIn("融合扩展 2/2", m2["title"])

            r1 = split_mod.FbmodReader(Path(m1["output"]))
            r2 = split_mod.FbmodReader(Path(m2["output"]))
            n1 = {r["name"] for r in r1.records}
            n2 = {r["name"] for r in r2.records}
            self.assertIn("weapons/common/shared_tex", n1)
            self.assertNotIn("weapons/common/shared_tex", n2)
            self.assertIn("weapons/mod_a/unique", n1)
            self.assertNotIn("weapons/mod_a/unique", n2)
            self.assertIn("weapons/mod_b/unique", n2)
            self.assertIn("weapons/mod_c/unique", n2)
            self.assertNotIn("weapons/mod_b/unique", n1)
            self.assertNotIn("weapons/mod_c/unique", n1)

            loc1 = r1.read_stored(next(r for r in r1.records if r["name"] == "localization/fs_zh_loc"))
            loc2 = r2.read_stored(next(r for r in r2.records if r["name"] == "localization/fs_zh_loc"))
            self.assertIn("ModA_Gun".encode("utf-16le"), loc1)
            self.assertNotIn("ModB_Gun".encode("utf-16le"), loc1)
            self.assertNotIn("ModC_Gun".encode("utf-16le"), loc1)
            self.assertNotIn("ModA_Gun".encode("utf-16le"), loc2)
            self.assertIn("ModB_Gun".encode("utf-16le"), loc2)
            self.assertIn("ModC_Gun".encode("utf-16le"), loc2)

            readme_txt = Path(rep["readme_output"]).read_text(encoding="utf-8")
            self.assertIn("BaseShard_1_Weapons_1.fbmod", readme_txt)
            self.assertIn("ModB、ModC", readme_txt)
            self.assertIn("融合基座", readme_txt)

            # Single oversized source stays intact in one file
            big_mod = td / "BigSingle.fbmod"
            big_data = _make_cas_raw(os.urandom(1200 * 1024))
            _write_fbmod(big_mod, [
                {"kind": "ebx", "name": "weapons/big/one", "payload": big_data, "size": 1200 * 1024, "flags": 0x08},
                {"kind": "ebx", "name": "weapons/big/two", "payload": _make_cas_raw(b"abc"), "size": 3, "flags": 0x08},
            ], title="BigSingle")
            rep_big = split_mod.fuse_mods(
                input_paths=[big_mod],
                base_dir=base_dir,
                out_dir=td / "out_big",
                modules=["weapons"],
                fuse_name="Over",
                max_part_mb=1,
            )
            self.assertEqual([m["filename"] for m in rep_big["modules_output"]], ["Over_1_Weapons.fbmod"])


if __name__ == "__main__":
    unittest.main()
