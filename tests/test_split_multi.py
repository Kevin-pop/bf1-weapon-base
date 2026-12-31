"""0~7 module multi-split, classification and inspect tests."""
from split_mod_helpers import *  # noqa: F401,F403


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
            # Verify 1a/1b/3a/3b shorthand parsing & separate 3a/3b file/title output
            self.assertEqual(split_mod.parse_module_selection("3a,3b"), ["characters.new", "characters.modified"])
            res_sub = split_mod.split_mod(mod_path, base_dir, td / "out_sub", modules="3a,3b", no_features=True)
            sub_outs = {m["bucket"]: m for m in res_sub["modules_output"]}
            self.assertEqual(set(sub_outs.keys()), {"characters.new", "characters.modified"})
            self.assertTrue(sub_outs["characters.new"]["filename"].endswith("-3a_CharactersNew.fbmod"))
            self.assertTrue(sub_outs["characters.modified"]["filename"].endswith("-3b_CharactersModified.fbmod"))
            self.assertIn("3a_CharactersNew", split_mod.FbmodReader(Path(sub_outs["characters.new"]["output"])).details[0])
            self.assertIn("3b_CharactersModified", split_mod.FbmodReader(Path(sub_outs["characters.modified"]["output"])).details[0])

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
                self.assertTrue((td / "gui_out" / "mega_pack" / "mega_pack-1_Weapons.fbmod").exists())
                self.assertTrue((td / "gui_out" / "mega_pack" / "README.md").exists())

                _, cp = post("/api/copy_to_manager", {"input": str(mod_path), "mods_dir": str(mods_dir)})
                self.assertTrue(Path(cp["dest"]).exists())

                # Built-in Chinese picker endpoints
                _, fl = post("/api/fs_list", {"path": str(td), "kind": "file"})
                self.assertIn("mega_pack.fbmod", [f["name"] for f in fl["files"]])
                _, mk = post("/api/fs_mkdir", {"parent": str(td), "name": "新建中文目录"})
                self.assertTrue(Path(mk["path"]).is_dir())

                # External QA.md hot-reload endpoint
                with opener.open(base_url + "/api/qa", timeout=5) as resp:
                    qa_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(qa_res["ok"])
                self.assertGreaterEqual(len(qa_res["items"]), 6)

                hot_qa = td / "QA.md"
                hot_qa.write_text("# Hot QA\n\n## Q1 | 热刷新测试问题\n\n- 第一行说明\n", encoding="utf-8")
                orig_find_qa = split_mod_gui._find_qa_path
                try:
                    split_mod_gui._find_qa_path = lambda: hot_qa
                    with opener.open(base_url + "/api/qa", timeout=5) as resp:
                        qa_hot = json.loads(resp.read().decode("utf-8"))
                finally:
                    split_mod_gui._find_qa_path = orig_find_qa
                self.assertEqual(qa_hot["items"][0]["question"], "热刷新测试问题")
                self.assertIn("第一行说明", qa_hot["items"][0]["body_html"])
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
                self.assertTrue(m.get("fbmod_description"))
                self.assertIn(m["filename"], readme)
                self.assertIn(m["title"], readme)
                self.assertIn(m["description"], readme)
                rdr = split_mod.FbmodReader(Path(m["output"]))
                self.assertTrue(all(s.isascii() for s in rdr.details), f"non-ASCII details in {m['filename']}: {rdr.details}")
                self.assertIn(m["suffix"], rdr.details[0])
                self.assertIn(m["fbmod_description"], rdr.details[4])

    def test_fbmod_header_metadata_is_frosty_ascii_with_cjk_input(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            mod_a = td / "中文武器包.fbmod"
            split_mod.write_fbmod_streaming(
                mod_a,
                "bf1",
                1386013,
                ["中文主标题 | CJK Gun", "作者", "武器分类", "1.0", "中文描述\nEnglish keeps clean.", ""],
                [
                    {"kind": "ebx", "name": "weapons/cjk/gun", "payload_bytes": _make_cas_raw(b"gun"), "size": 3, "flags": 0x08, "handler": 0, "user_data": "", "bundles": (), "extra_bytes": b""},
                    {"kind": "ebx", "name": "gameplay/shared/rule", "payload_bytes": _make_cas_raw(b"r1"), "size": 2, "flags": 0x00, "handler": 0, "user_data": "", "bundles": (), "extra_bytes": b""},
                ],
            )
            out_split = td / "out_split"
            res = split_mod.split_mod(mod_a, base_dir, out_split, modules="1")
            for m in res["modules_output"]:
                rdr = split_mod.FbmodReader(Path(m["output"]))
                self.assertTrue(all(s.isascii() for s in rdr.details), f"non-ASCII split details: {rdr.details}")
                self.assertIn("CJK Gun", rdr.details[0])
                self.assertIn("English keeps clean.", rdr.details[4])

            out_classic = td / "out_classic"
            cres = split_mod.split_mod(mod_a, base_dir, out_classic)
            for key in ("weapons_output", "features_output"):
                if cres.get(key):
                    rdr = split_mod.FbmodReader(Path(cres[key]))
                    self.assertTrue(all(s.isascii() for s in rdr.details), f"non-ASCII classic details: {rdr.details}")
                    self.assertIn("CJK Gun", rdr.details[0])

            out_fuse = td / "out_fuse"
            fres = split_mod.fuse_mods([mod_a], base_dir, out_fuse, modules=["weapons"], fuse_name="我的融合包")
            for m in fres["modules_output"]:
                rdr = split_mod.FbmodReader(Path(m["output"]))
                self.assertTrue(all(s.isascii() for s in rdr.details), f"non-ASCII fused details: {rdr.details}")
                self.assertIn(m["suffix"], rdr.details[0])
                self.assertIn(m["fbmod_description"], rdr.details[4])

    def test_single_category_mod_skips_features_and_outputs_sole_category(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()
            mod_p = td / "OnlyWeaponSkin.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "res", "name": "xpack2/gameplay/weapons/maximsmg/t_maximsmg_cs", "payload": _make_cas_raw(b"TEX"), "size": 3, "flags": 0x01, "extra_bytes": struct.pack("<IQI", split_mod.H_TEX, 1, 0)},
                {"kind": "res", "name": "xpack2/gameplay/weapons/maximsmg/maximsmg_mesh1p_mesh", "payload": _make_cas_raw(b"MESH"), "size": 4, "flags": 0x00, "extra_bytes": struct.pack("<IQI", 0, 2, 0)},
            ], title="SMG 08/18 - Berry Birthday")

            out_dir = td / "out"
            res = split_mod.split_mod(mod_p, base_dir, out_dir, modules="3")
            outs = res["modules_output"]
            self.assertEqual([m["bucket"] for m in outs], ["weapons"])
            self.assertEqual([m["filename"] for m in outs], ["OnlyWeaponSkin-1_Weapons.fbmod"])
            self.assertFalse((out_dir / "OnlyWeaponSkin-7_Features.fbmod").exists())
            rdr = split_mod.FbmodReader(Path(outs[0]["output"]))
            self.assertEqual(rdr.details[0], "SMG 08/18 - Berry Birthday [1_Weapons]")

            # When no_features=True and user asked for characters on a weapons-only mod, emit nothing.
            out_empty = td / "out_empty"
            res_empty = split_mod.split_mod(mod_p, base_dir, out_empty, modules="3", no_features=True)
            self.assertEqual(res_empty["modules_output"], [])

    def test_companion_res_inherits_added_status_and_inspect_skips_loc_chunks(self):
        import uuid
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            (base_dir / "ebx").mkdir(parents=True)
            (base_dir / "loc").mkdir(parents=True)

            bin_g = uuid.UUID("a1000000-0000-0000-0000-000000000001")
            hist_g = uuid.UUID("a1000000-0000-0000-0000-000000000002")
            tex_chunk_g = uuid.UUID("b2000000-0000-0000-0000-000000000003")

            # Minimal localization EBX referencing BinaryChunk + HistogramChunk
            v_loc_str, v_loc_hist = _make_loc_chunks({0x1001: "Hello"})
            m_loc_str, m_loc_hist = _make_loc_chunks({0x1001: "Hello", 0x1002: "NewGun"})
            m_loc_ebx = _build_ebx(
                imports=[],
                fields=[(_djb2("BinaryChunk"), 0, 0, 0), (_djb2("HistogramChunk"), 0, 0, 16)],
                classes=[("Loc", 0, 2)],
                insts=[(0, 1)],
                arrays=[],
                strings=b"\0",
                objs=bytes(8) + bin_g.bytes_le + hist_g.bytes_le,
                body=b"",
            )
            (base_dir / "ebx" / "localization__fs_us_loc.ebx").write_bytes(m_loc_ebx)
            (base_dir / "loc" / f"{bin_g}.chunk").write_bytes(v_loc_str)
            (base_dir / "loc" / f"{hist_g}.chunk").write_bytes(v_loc_hist)

            tex_name = "gameplay/weapons/custom_gun/t_gun_cs"
            tex_ebx = _build_ebx(
                imports=[],
                fields=[],
                classes=[("Tex", 0, 0)],
                insts=[(0, 1)],
                arrays=[],
                strings=b"\0",
                objs=bytes(16),
                body=b"",
            )
            tex_res = b"\x00" * 16 + tex_chunk_g.bytes_le

            mod_p = td / "NewGun.fbmod"
            _write_fbmod(mod_p, [
                {"kind": "ebx", "name": tex_name, "payload": _make_cas_raw(tex_ebx), "size": len(tex_ebx), "flags": 0x08},
                {"kind": "res", "name": tex_name, "payload": _make_cas_raw(tex_res), "size": len(tex_res), "flags": 0x00, "extra_bytes": struct.pack("<IQI", 0, 10, 0)},
                {"kind": "chunk", "name": str(tex_chunk_g), "payload": _make_cas_raw(b"TEXDATA"), "size": 7, "flags": 0x02, "extra_bytes": bytes(24)},
                {"kind": "ebx", "name": "localization/fs_us_loc", "payload": _make_cas_raw(m_loc_ebx), "size": len(m_loc_ebx), "flags": 0x00},
                {"kind": "chunk", "name": str(bin_g), "payload": _make_cas_raw(m_loc_str), "size": len(m_loc_str), "flags": 0x02, "extra_bytes": bytes(24)},
                {"kind": "chunk", "name": str(hist_g), "payload": _make_cas_raw(m_loc_hist), "size": len(m_loc_hist), "flags": 0x02, "extra_bytes": bytes(24)},
            ], title="NewGun")

            info = split_mod.inspect_mod(mod_p)
            by_key = {m["key"]: m for m in info["modules"]}
            # Both EBX (flags=8), companion RES (flags=0), and linked tex chunk MUST all belong to 1a (weapons.new)
            self.assertEqual(by_key["weapons"]["subtags"]["weapons.new"]["count"], 3)
            self.assertEqual(by_key["weapons"]["subtags"]["weapons.modified"]["count"], 0)
            self.assertEqual(by_key["weapons"]["new_count"], 2)
            self.assertEqual(by_key["weapons"]["modified_count"], 0)
            # Localization chunks MUST NOT pollute 7_Features
            self.assertEqual(by_key["features"]["count"], 0)

            res = split_mod.split_mod(mod_p, base_dir, td / "out", modules="1a", no_features=True)
            self.assertEqual([m["bucket"] for m in res["modules_output"]], ["weapons.new"])
            out_recs = split_mod.FbmodReader(Path(res["modules_output"][0]["output"])).records
            out_names = {r["name"] for r in out_recs}
            self.assertIn(tex_name, out_names)
            self.assertIn(str(tex_chunk_g), out_names)
            # Verify both the EBX and companion RES are present in 1a_WeaponsNew
            self.assertEqual(sum(1 for r in out_recs if r["name"] == tex_name), 2)

            # DLC Elite Kits / fieldkits (xpack*/gameplay/fieldkits/*) classify under weapons [1]
            self.assertEqual(split_mod.classify_record_tag({"kind": "ebx", "name": "xpack1/gameplay/fieldkits/raider", "flags": 0}), "weapons.modified")
            self.assertEqual(split_mod.classify_record_tag({"kind": "ebx", "name": "xpack3/gameplay/fieldkits/spawnbeacon", "flags": 0}), "weapons.modified")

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
                self.assertTrue((out_dir / "mega_pack" / "mega_pack-1_Weapons.fbmod").exists())
                self.assertTrue((out_dir / "mega_pack" / "README.md").exists())
                self.assertIn("mega_pack-1_Weapons.fbmod", (out_dir / "mega_pack" / "README.md").read_text(encoding="utf-8"))

                # Splitting a second mod later into the same out_dir goes to its own subfolder without overwriting mega_pack/README.md
                mod2 = td / "second_mod.fbmod"
                mod2.write_bytes(mod_path.read_bytes())
                code2, _ = post("/api/split", {
                    "inputs": [str(mod2)],
                    "base_dir": str(base_dir),
                    "out_dir": str(out_dir),
                    "modules": ["1"],
                })
                self.assertEqual(code2, 202)
                for _ in range(50):
                    with opener.open(base_url + "/api/status", timeout=5) as resp:
                        st2 = json.loads(resp.read().decode("utf-8"))
                    if not st2["running"]:
                        break
                    time.sleep(0.1)
                self.assertEqual(st2["status"], "done")
                self.assertTrue((out_dir / "second_mod" / "second_mod-1_Weapons.fbmod").exists())
                self.assertTrue((out_dir / "second_mod" / "README.md").exists())
                self.assertIn("mega_pack-1_Weapons.fbmod", (out_dir / "mega_pack" / "README.md").read_text(encoding="utf-8"))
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

            orig_prefs_path = split_mod_gui._prefs_path
            split_mod_gui._prefs_path = lambda: td / "test_gui_prefs.json"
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
                split_mod_gui._prefs_path = orig_prefs_path
                server.shutdown()
                server.server_close()

    def test_gui_stop_endpoint_and_stale_run_isolation(self) -> None:
        import json
        import threading
        import urllib.request
        import split_mod_gui

        server, job = split_mod_gui.create_server("127.0.0.1", 0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base_url = f"http://127.0.0.1:{port}"
        try:
            with opener.open(base_url + "/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn('id="btn_stop_action"', html)
            self.assertIn('id="btn_stop_export"', html)
            self.assertIn("stopActiveJob()", html)
            self.assertIn("/api/stop", html)

            def _post_stop() -> dict:
                req = urllib.request.Request(
                    base_url + "/api/stop",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    return json.loads(resp.read().decode("utf-8"))

            idle_res = _post_stop()
            self.assertTrue(idle_res["ok"])
            self.assertFalse(idle_res["was_running"])

            self.assertTrue(job.start("job 1"))
            run_id_1, cancel_ev_1 = job.current_run()
            stopped_res = _post_stop()
            self.assertTrue(stopped_res["ok"])
            self.assertTrue(stopped_res["was_running"])
            self.assertEqual(stopped_res["status"], "stopped")
            self.assertTrue(cancel_ev_1.is_set())

            with opener.open(base_url + "/api/status", timeout=5) as resp:
                st = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(st["running"])
            self.assertEqual(st["status"], "stopped")

            # Restart immediately; stale callbacks from run 1 must be ignored.
            self.assertTrue(job.start("job 2"))
            run_id_2, cancel_ev_2 = job.current_run()
            self.assertNotEqual(run_id_1, run_id_2)
            self.assertFalse(cancel_ev_2.is_set())
            job.log("stale log", run_id=run_id_1)
            job.fail("stale err", run_id=run_id_1)
            job.finish({"stale": True}, run_id=run_id_1)
            snap = job.snapshot()
            self.assertTrue(snap["running"])
            self.assertEqual(snap["status"], "running")
            self.assertIsNone(snap["error"])
            self.assertIsNone(snap["report"])
            self.assertEqual(snap["logs"], ["job 2"])
        finally:
            server.shutdown()
            server.server_close()

    def test_gui_hot_reload_helpers_and_no_store_headers(self) -> None:
        """split_mod_gui.bat enables --reload, responses send Cache-Control: no-store, and file watcher tracks *.py."""
        import os
        import threading
        import urllib.request
        import split_mod_gui

        bat_path = split_mod_gui.TOOLS_DIR / "split_mod_gui.bat"
        bat_text = bat_path.read_text(encoding="utf-8")
        self.assertIn("--reload", bat_text)

        port = split_mod_gui._pick_free_port("127.0.0.1")
        self.assertGreater(port, 0)

        with tempfile.TemporaryDirectory() as td:
            watch_dir = Path(td)
            sample = watch_dir / "sample.py"
            sample.write_text("x = 1\n", encoding="utf-8")
            (watch_dir / "ignored.txt").write_text("hi\n", encoding="utf-8")
            m1 = split_mod_gui._watch_file_mtimes(watch_dir)
            self.assertEqual(set(m1.keys()), {"sample.py"})
            sample.write_text("x = 2\n", encoding="utf-8")
            os.utime(sample, ns=(m1["sample.py"] + 1_000_000, m1["sample.py"] + 1_000_000))
            m2 = split_mod_gui._watch_file_mtimes(watch_dir)
            self.assertNotEqual(m1["sample.py"], m2["sample.py"])

        server, _job = split_mod_gui.create_server("127.0.0.1", 0)
        try:
            srv_port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{srv_port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
            with opener.open(f"http://127.0.0.1:{srv_port}/api/status", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        finally:
            server.shutdown()
            server.server_close()
