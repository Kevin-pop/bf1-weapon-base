"""Two-way split, GUI/API and base-asset tests."""
from split_mod_helpers import *  # noqa: F401,F403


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
