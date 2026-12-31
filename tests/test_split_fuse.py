"""Multi-mod fusion tests."""
from split_mod_helpers import *  # noqa: F401,F403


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
                split_categories=True,
            )
            self.assertEqual(len(rep["fused_sources"]), 4)
            self.assertEqual(len(rep["conflicting_sources"]), 2)
            self.assertEqual(len(rep["fuse_conflicts"]), 1)
            self.assertEqual(rep["fuse_conflicts"][0]["name"], "gameplay/shared/conflict_rule")
            self.assertIn("直接覆盖冲突", rep["fuse_conflicts"][0]["reason_label"])

            fused_w = out_dir / "Fused_1_Weapons.fbmod"
            self.assertTrue(fused_w.exists())
            fw_rdr = split_mod.FbmodReader(fused_w)
            fw_names = {r["name"].casefold() for r in fw_rdr.records if r["kind"] == "ebx"}
            # ModA + ModB + non-conflicting weapons from ModC & ModD fused
            self.assertIn("weapons/a_only/rifle", fw_names)
            self.assertIn("weapons/b_only/rifle", fw_names)
            self.assertIn("weapons/c_only/unique", fw_names)
            self.assertIn("weapons/d_only/unique", fw_names)
            self.assertIn("gameplay/kits/ahuassault", fw_names)
            kit_rec = next(r for r in fw_rdr.records if r["name"].casefold() == "gameplay/kits/ahuassault")
            self.assertEqual(kit_rec["handler"], split_mod.H_TABLE)
            kit_txt = fw_rdr.read_stored(kit_rec).decode("utf-8")
            self.assertIn(("aa" * 16), kit_txt)
            self.assertIn(("bb" * 16), kit_txt)
            # Hard-conflicting record MUST NOT enter fused pack
            self.assertNotIn("gameplay/shared/conflict_rule", fw_names)

            # Conflict packs emit ONLY the conflicting bucket/records
            c_packs = [m for m in rep["modules_output"] if m.get("is_conflict_pack")]
            self.assertEqual(sorted(m["filename"] for m in c_packs), ["ModC-7_Features.fbmod", "ModD-7_Features.fbmod"])
            self.assertTrue(all("冲突独立包" in m["title"] for m in c_packs))
            for cp in c_packs:
                cp_names = {r["name"].casefold() for r in split_mod.FbmodReader(Path(cp["output"])).records if r["kind"] == "ebx"}
                self.assertEqual(cp_names, {"gameplay/shared/conflict_rule"})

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
                split_categories=True,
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

            with _gui_test_server(td) as (base_url, opener, _job, _srv):
                status, _ = _gui_post_json(opener, base_url + "/api/split", {
                    "inputs": [str(mod_a), str(mod_b)],
                    "base_dir": str(base_dir),
                    "out_dir": str(out_dir),
                    "modules": ["weapons"],
                    "output_mode": "fuse",
                    "fuse_name": "Pack",
                    "max_part_mb": 0,
                })
                self.assertEqual(status, 202)
                for _ in range(80):
                    _, st = _gui_get_json(opener, base_url + "/api/status")
                    if not st["running"]:
                        break
                    time.sleep(0.1)
                self.assertEqual(st["status"], "done", st.get("error"))
                self.assertEqual(st["report"]["mode"], "fuse")
                self.assertFalse(st["report"]["split_categories"])
                self.assertTrue((out_dir / "Pack" / "Pack.fbmod").exists())
                self.assertTrue((out_dir / "Pack" / "README.md").exists())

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
                split_categories=True,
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
                split_categories=True,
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
                split_categories=True,
            )
            self.assertEqual([m["filename"] for m in rep_big["modules_output"]], ["Over_1_Weapons.fbmod"])

    def test_fuse_mods_default_single_master_pack_and_hard_conflict_isolation(self):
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
                {"kind": "ebx", "name": "levels/mp/mp_amiens/prop_a", "payload": _make_cas_raw(b"MAP_A"), "size": 5, "flags": 0x08},
            ], title="ModA")
            _write_fbmod(mod_b, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": _make_cas_raw(kit_b), "size": len(kit_b)},
                {"kind": "ebx", "name": "weapons/b_only/rifle", "payload": _make_cas_raw(b"WEP_B"), "size": 5, "flags": 0x08},
                {"kind": "ebx", "name": "gameplay/rules/feat_b", "payload": _make_cas_raw(b"FEA_B"), "size": 5},
            ], title="ModB")
            _write_fbmod(mod_c, [
                {"kind": "ebx", "name": "weapons/c_only/unique", "payload": _make_cas_raw(b"WEP_C"), "size": 5, "flags": 0x08},
                {"kind": "ebx", "name": "gameplay/shared/conflict_rule", "payload": _make_cas_raw(b"RULE_C"), "size": 6},
            ], title="ModC")
            _write_fbmod(mod_d, [
                {"kind": "ebx", "name": "weapons/d_only/unique", "payload": _make_cas_raw(b"WEP_D"), "size": 5, "flags": 0x08},
                {"kind": "ebx", "name": "gameplay/shared/conflict_rule", "payload": _make_cas_raw(b"RULE_D"), "size": 6},
            ], title="ModD")

            out_dir = td / "fused_master"
            rep = split_mod.fuse_mods(
                input_paths=[mod_a, mod_b, mod_c, mod_d],
                base_dir=base_dir,
                out_dir=out_dir,
                modules=["weapons", "maps"],
                fuse_name="Master",
            )
            self.assertFalse(rep["split_categories"])
            self.assertEqual(len(rep["fused_sources"]), 4)
            self.assertEqual(len(rep["conflicting_sources"]), 2)

            non_conflict = [m for m in rep["modules_output"] if not m.get("is_conflict_pack")]
            self.assertEqual([m["filename"] for m in non_conflict], ["Master.fbmod"])
            self.assertEqual(non_conflict[0]["bucket"], "all")

            master_rdr = split_mod.FbmodReader(out_dir / "Master.fbmod")
            m_names = {r["name"].casefold() for r in master_rdr.records if r["kind"] == "ebx"}
            self.assertIn("weapons/a_only/rifle", m_names)
            self.assertIn("levels/mp/mp_amiens/prop_a", m_names)
            self.assertIn("weapons/b_only/rifle", m_names)
            self.assertIn("gameplay/rules/feat_b", m_names)
            self.assertIn("weapons/c_only/unique", m_names)
            self.assertIn("weapons/d_only/unique", m_names)
            self.assertIn("gameplay/kits/ahuassault", m_names)
            self.assertNotIn("gameplay/shared/conflict_rule", m_names)

            c_packs = sorted(m["filename"] for m in rep["modules_output"] if m.get("is_conflict_pack"))
            self.assertEqual(c_packs, ["ModC-Conflict.fbmod", "ModD-Conflict.fbmod"])
            for cf in c_packs:
                self.assertTrue((out_dir / cf).exists())
                cf_names = {r["name"].casefold() for r in split_mod.FbmodReader(out_dir / cf).records if r["kind"] == "ebx"}
                self.assertEqual(cf_names, {"gameplay/shared/conflict_rule"})

    def test_fuse_mods_record_level_conflict_carries_companion_res_and_chunk(self):
        import uuid
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            base_dir.mkdir()

            tex_name = "weapons/shared_skin/tex"
            chunk_a = uuid.UUID("a1000000-0000-0000-0000-000000000001")
            chunk_b = uuid.UUID("b2000000-0000-0000-0000-000000000002")
            res_a = b"\x00" * 16 + chunk_a.bytes_le
            res_b = b"\x00" * 16 + chunk_b.bytes_le

            mod_a = td / "SkinA.fbmod"
            mod_b = td / "SkinB.fbmod"
            _write_fbmod(mod_a, [
                {"kind": "ebx", "name": "weapons/a_only/rifle", "payload": _make_cas_raw(b"WEP_A"), "size": 5, "flags": 0x08},
                {"kind": "ebx", "name": tex_name, "payload": _make_cas_raw(b"EBX_SKIN_A"), "size": 10},
                {"kind": "res", "name": tex_name, "payload": _make_cas_raw(res_a), "size": len(res_a), "extra_bytes": struct.pack("<IQI", 0, 10, 0)},
                {"kind": "chunk", "name": str(chunk_a), "payload": _make_cas_raw(b"CHUNK_A_DATA"), "size": 12, "flags": 0x08, "extra_bytes": bytes(24)},
            ], title="SkinA")
            _write_fbmod(mod_b, [
                {"kind": "ebx", "name": "weapons/b_only/rifle", "payload": _make_cas_raw(b"WEP_B"), "size": 5, "flags": 0x08},
                {"kind": "ebx", "name": tex_name, "payload": _make_cas_raw(b"EBX_SKIN_B"), "size": 10},
                {"kind": "res", "name": tex_name, "payload": _make_cas_raw(res_b), "size": len(res_b), "extra_bytes": struct.pack("<IQI", 0, 10, 0)},
                {"kind": "chunk", "name": str(chunk_b), "payload": _make_cas_raw(b"CHUNK_B_DATA"), "size": 12, "flags": 0x08, "extra_bytes": bytes(24)},
            ], title="SkinB")

            out_dir = td / "out"
            rep = split_mod.fuse_mods([mod_a, mod_b], base_dir, out_dir, modules=["weapons"], fuse_name="FusedSkins")
            self.assertEqual(len(rep["fused_sources"]), 2)
            self.assertEqual(len(rep["conflicting_sources"]), 2)

            master_recs = [(r["kind"], r["name"].casefold()) for r in split_mod.FbmodReader(out_dir / "FusedSkins.fbmod").records if r["kind"] not in ("embed", "bundle")]
            self.assertIn(("ebx", "weapons/a_only/rifle"), master_recs)
            self.assertIn(("ebx", "weapons/b_only/rifle"), master_recs)
            self.assertNotIn(("ebx", tex_name), master_recs)
            self.assertNotIn(("res", tex_name), master_recs)
            self.assertNotIn(("chunk", str(chunk_a)), master_recs)
            self.assertNotIn(("chunk", str(chunk_b)), master_recs)

            ca_recs = {(r["kind"], r["name"].casefold()) for r in split_mod.FbmodReader(out_dir / "SkinA-Conflict.fbmod").records if r["kind"] not in ("embed", "bundle")}
            self.assertEqual(ca_recs, {("ebx", tex_name), ("res", tex_name), ("chunk", str(chunk_a))})
            cb_recs = {(r["kind"], r["name"].casefold()) for r in split_mod.FbmodReader(out_dir / "SkinB-Conflict.fbmod").records if r["kind"] not in ("embed", "bundle")}
            self.assertEqual(cb_recs, {("ebx", tex_name), ("res", tex_name), ("chunk", str(chunk_b))})
            self.assertEqual(rep["conflict_policy"], "asset")

            # Same inputs with conflict_policy="whole_mod": isolate entire conflicting mods, nothing enters fused pack
            out_whole = td / "out_whole"
            rep_w = split_mod.fuse_mods([mod_a, mod_b], base_dir, out_whole, modules=["weapons"], fuse_name="WholeSkins", conflict_policy="whole_mod")
            self.assertEqual(rep_w["conflict_policy"], "whole_mod")
            self.assertEqual(len(rep_w["fused_sources"]), 0)
            self.assertEqual(len(rep_w["conflicting_sources"]), 2)
            self.assertFalse((out_whole / "WholeSkins.fbmod").exists())
            wa_recs = {(r["kind"], r["name"].casefold()) for r in split_mod.FbmodReader(out_whole / "SkinA-Conflict.fbmod").records if r["kind"] not in ("embed", "bundle")}
            self.assertIn(("ebx", "weapons/a_only/rifle"), wa_recs)
            self.assertIn(("ebx", tex_name), wa_recs)
            self.assertIn(("chunk", str(chunk_a)), wa_recs)

    def _make_weapon_ebx(
        self,
        *,
        rof: float = 450.0,
        mag: int = 5,
        damage: float = 34.0,
        reload_time: float = 2.5,
        zooms: list[tuple[float, float]] | None = None,
        add_sight_export: bool = False,
        extra_import: bytes | None = None,
    ) -> bytes:
        """Build a realistic BF1 EBX v2 weapon asset with exported root, internal FiringData, and ZoomLevels struct array."""
        if zooms is None:
            zooms = [(55.0, 1.0)]
        names_list = [
            "WeaponData", "RateOfFire", "MagCapacity", "FiringPtr", "ZoomLevels",
            "FiringData", "Damage", "ReloadTime",
            "ZoomEntry", "Fov", "Speed",
            "array", "member",
            "SightAsset", "SightId",
        ]
        names_blob = b"\0".join(n.encode("ascii") for n in names_list) + b"\0"
        fields = [
            # WeaponData (0..3)
            (_djb2("RateOfFire"), 19 << 4, 0, 8),
            (_djb2("MagCapacity"), 15 << 4, 0, 12),
            (_djb2("FiringPtr"), 3 << 4, 1, 16),
            (_djb2("ZoomLevels"), 4 << 4, 3, 20),
            # FiringData (4..5)
            (_djb2("Damage"), 19 << 4, 0, 8),
            (_djb2("ReloadTime"), 19 << 4, 0, 12),
            # ZoomEntry (6..7)
            (_djb2("Fov"), 19 << 4, 0, 0),
            (_djb2("Speed"), 19 << 4, 0, 4),
            # array<ZoomEntry> (8)
            (_djb2("member"), 2 << 4, 2, 0),
            # SightAsset (9)
            (_djb2("SightId"), 15 << 4, 0, 8),
        ]
        # (name, fstart, fcount, align, typ, sz)
        classes = [
            ("WeaponData", 0, 4, 4, 0, 24),
            ("FiringData", 4, 2, 4, 0, 16),
            ("ZoomEntry", 6, 2, 4, 0, 8),
            ("array", 8, 1, 4, 0, 4),
            ("SightAsset", 9, 1, 4, 0, 12),
        ]

        imports = [b"\x11" * 32]
        if extra_import is not None:
            imports.append(extra_import)

        # Build body with array 0 (dummy empty) and array 1 (ZoomLevels)
        body = bytearray()
        arr1_off = 4
        body += struct.pack("<I", len(zooms))
        for fov, spd in zooms:
            body += struct.pack("<ff", fov, spd)
        _pad16(body)
        arrays = [(0, 0, 0), (arr1_off, len(zooms), 3)]

        # Build objs: align=4 -> exported inst has 16B GUID + (sz-8)B payload; internal inst has (sz-8)B payload
        objs = bytearray()
        wep_guid = b"\xAA" * 16
        sight_guid = b"\xBB" * 16
        if add_sight_export:
            insts = [(0, 1), (4, 1), (1, 1)]
            exp_groups = 2
            firing_ptr = 3  # 1-based: 1=WeaponData, 2=SightAsset, 3=FiringData
            objs += wep_guid + struct.pack("<fiII", rof, mag, firing_ptr, 1)
            objs += sight_guid + struct.pack("<i", 777)
            objs += struct.pack("<ff", damage, reload_time)
        else:
            insts = [(0, 1), (1, 1)]
            exp_groups = 1
            firing_ptr = 2  # 1-based: 1=WeaponData, 2=FiringData
            objs += wep_guid + struct.pack("<fiII", rof, mag, firing_ptr, 1)
            objs += struct.pack("<ff", damage, reload_time)
        _pad16(objs)

        des = bytearray(names_blob)
        for fh, ft, fcls, foff in fields:
            des += struct.pack("<IHHII", fh, ft, fcls, foff, 0)
        for cname, fs, fc, align, typ, sz in classes:
            des += struct.pack("<IIBBHHH", _djb2(cname), fs, fc, align, typ, sz, 0)
        for cidx, cnt in insts:
            des += struct.pack("<HH", cidx, cnt)
        _pad16(des)

        arr_tbl = bytearray()
        for off, cnt, typ in arrays:
            arr_tbl += struct.pack("<III", off, cnt, typ)
        _pad16(arr_tbl)

        pre = bytearray(64)
        for im in imports:
            pre += im
        pre += des
        pre += arr_tbl
        _pad16(pre)

        strs = bytearray(b"\0")
        _pad16(strs)

        struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(objs) + len(body), len(imports))
        struct.pack_into("<6H", pre, 16, len(insts), exp_groups, 0, len(classes), len(fields), len(names_blob))
        struct.pack_into("<3I", pre, 28, len(strs), len(arrays), len(objs))
        return bytes(pre + strs + objs + body)

    def test_encode_cas_round_trip(self):
        for sample in (b"", b"hello world" * 20, os.urandom(128), b"A" * 70000 + os.urandom(2048)):
            packed = split_mod.encode_cas(sample)
            self.assertEqual(split_mod.decode_cas(packed, len(sample)), sample)

    def test_export_base_scan_mods_detects_conflicting_weapon_ebx(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            mod_a = td / "SightMod.fbmod"
            mod_b = td / "StatMod.fbmod"
            _write_fbmod(mod_a, [
                {"kind": "ebx", "name": "gameplay/weapons/shotguns/browninga5/browninga5", "payload": _make_cas_raw(b"AAA1"), "size": 4, "flags": 0},
                {"kind": "ebx", "name": "gameplay/weapons/only_a", "payload": _make_cas_raw(b"ONLYA"), "size": 5, "flags": 0},
                {"kind": "ebx", "name": "gameplay/weapons/same_both", "payload": _make_cas_raw(b"SAME"), "size": 4, "flags": 0},
            ], title="SightMod")
            _write_fbmod(mod_b, [
                {"kind": "ebx", "name": "gameplay/weapons/shotguns/browninga5/browninga5", "payload": _make_cas_raw(b"BBB2"), "size": 4, "flags": 0},
                {"kind": "ebx", "name": "gameplay/weapons/same_both", "payload": _make_cas_raw(b"SAME"), "size": 4, "flags": 0},
            ], title="StatMod")

            scan = export_base_assets.scan_mods([mod_a, mod_b])
            self.assertIn("gameplay/weapons/shotguns/browninga5/browninga5", scan["ebx"])
            self.assertNotIn("gameplay/weapons/only_a", scan["ebx"])
            self.assertNotIn("gameplay/weapons/same_both", scan["ebx"])

    def test_try_three_way_merge_ebx_inplace_and_additive(self):
        stock = self._make_weapon_ebx(rof=450.0, mag=5, damage=34.0, reload_time=2.5, zooms=[(55.0, 1.0)])

        # 1) In-place + In-place (disjoint fields + array element)
        mod_rof = self._make_weapon_ebx(rof=600.0, mag=5, damage=34.0, reload_time=2.5, zooms=[(40.0, 1.0)])
        mod_mag = self._make_weapon_ebx(rof=450.0, mag=10, damage=68.0, reload_time=1.0, zooms=[(55.0, 1.0)])
        merged_ip, st_ip = split_mod.try_three_way_merge_ebx(stock, [mod_rof, mod_mag])
        self.assertIsNotNone(merged_ip, st_ip)
        self.assertEqual(st_ip["mode"], "inplace+inplace")
        p_ip = split_mod.parse_ebx(merged_ip)
        rof_v, mag_v = struct.unpack_from("<fi", p_ip["objs"], 16)
        dmg_v, rel_v = struct.unpack_from("<ff", p_ip["objs"], 32)
        fov_v, spd_v = struct.unpack_from("<ff", p_ip["body"], 4)
        self.assertAlmostEqual(rof_v, 600.0)
        self.assertEqual(mag_v, 10)
        self.assertAlmostEqual(dmg_v, 68.0)
        self.assertAlmostEqual(rel_v, 1.0)
        self.assertAlmostEqual(fov_v, 40.0)
        self.assertAlmostEqual(spd_v, 1.0)

        # 2) Structurally-additive (adds SightAsset export + import + 2nd ZoomEntry) + In-place numeric buff
        mod_sight = self._make_weapon_ebx(
            rof=450.0, mag=5, damage=34.0, reload_time=2.5,
            zooms=[(55.0, 1.0), (48.0, 1.25)],
            add_sight_export=True,
            extra_import=b"\x22" * 32,
        )
        merged_add, st_add = split_mod.try_three_way_merge_ebx(stock, [mod_sight, mod_mag])
        self.assertIsNotNone(merged_add, st_add)
        self.assertEqual(st_add["mode"], "additive+inplace")
        p_add = split_mod.parse_ebx(merged_add)
        self.assertEqual(p_add["exp"], 2)
        self.assertEqual(len(p_add["imports"]), 2)
        # WeaponData at 0: GUID(16) + rof(4) + mag(4) + firing_ptr(4) + arr_idx(4)
        rof_a, mag_a, fptr_a = struct.unpack_from("<fiI", p_add["objs"], 16)
        # SightAsset at 32: GUID(16) + sight_id(4) = 20 bytes -> FiringData at 52
        sight_id = struct.unpack_from("<i", p_add["objs"], 48)[0]
        dmg_a, rel_a = struct.unpack_from("<ff", p_add["objs"], 52)
        self.assertAlmostEqual(rof_a, 450.0)
        self.assertEqual(mag_a, 10)
        self.assertEqual(fptr_a, 3)
        self.assertEqual(sight_id, 777)
        self.assertAlmostEqual(dmg_a, 68.0)
        self.assertAlmostEqual(rel_a, 1.0)
        # Both zoom entries preserved
        self.assertEqual(p_add["arrays"][1][1], 2)
        self.assertAlmostEqual(struct.unpack_from("<f", p_add["body"], 12)[0], 48.0)

        # 3) True same-field conflict -> rejected cleanly
        mod_mag_alt = self._make_weapon_ebx(rof=450.0, mag=20, damage=34.0, reload_time=2.5, zooms=[(55.0, 1.0)])
        merged_bad, st_bad = split_mod.try_three_way_merge_ebx(stock, [mod_mag, mod_mag_alt])
        self.assertIsNone(merged_bad)
        self.assertEqual(st_bad["status"], "ebx_field_conflict")

    def test_fuse_mods_three_way_merges_weapon_ebx_and_falls_back_on_conflict(self):
        stock = self._make_weapon_ebx(rof=450.0, mag=5, damage=34.0, reload_time=2.5, zooms=[(55.0, 1.0)])
        mod_sight_raw = self._make_weapon_ebx(
            rof=450.0, mag=5, damage=34.0, reload_time=2.5,
            zooms=[(55.0, 1.0), (48.0, 1.25)],
            add_sight_export=True,
            extra_import=b"\x22" * 32,
        )
        mod_buff_raw = self._make_weapon_ebx(rof=450.0, mag=10, damage=68.0, reload_time=1.0, zooms=[(55.0, 1.0)])
        mod_buff_conflict_raw = self._make_weapon_ebx(rof=450.0, mag=15, damage=34.0, reload_time=2.5, zooms=[(55.0, 1.0)])

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base_dir = td / "base"
            (base_dir / "ebx").mkdir(parents=True)
            wep_name = "gameplay/weapons/shotguns/browninga5/browninga5"

            mod_sight = td / "SightMod.fbmod"
            mod_buff = td / "BuffMod.fbmod"
            mod_buff2 = td / "BuffMod2.fbmod"
            _write_fbmod(mod_sight, [
                {"kind": "ebx", "name": wep_name, "payload": split_mod.encode_cas(mod_sight_raw), "size": len(mod_sight_raw), "flags": 0},
            ], title="SightMod")
            _write_fbmod(mod_buff, [
                {"kind": "ebx", "name": wep_name, "payload": split_mod.encode_cas(mod_buff_raw), "size": len(mod_buff_raw), "flags": 0},
            ], title="BuffMod")
            _write_fbmod(mod_buff2, [
                {"kind": "ebx", "name": wep_name, "payload": split_mod.encode_cas(mod_buff_conflict_raw), "size": len(mod_buff_conflict_raw), "flags": 0},
            ], title="BuffMod2")

            # A) Missing stock EBX -> falls back to conflict isolation with ebx_base_missing
            rep_miss = split_mod.fuse_mods([mod_sight, mod_buff], base_dir, td / "out_miss", modules=["weapons"], fuse_name="Miss")
            self.assertEqual(len(rep_miss["fuse_conflicts"]), 1)
            self.assertEqual(rep_miss["fuse_conflicts"][0]["reason"], "ebx_base_missing")
            self.assertEqual(rep_miss["ebx_merged_count"], 0)

            # B) Provide stock EBX -> merges cleanly with 0 conflicts
            (base_dir / "ebx" / "gameplay__weapons__shotguns__browninga5__browninga5.ebx").write_bytes(stock)
            rep_ok = split_mod.fuse_mods([mod_sight, mod_buff], base_dir, td / "out_ok", modules=["weapons"], fuse_name="Ok")
            self.assertEqual(len(rep_ok["fuse_conflicts"]), 0)
            self.assertEqual(rep_ok["ebx_merged_count"], 1)
            self.assertEqual(len(rep_ok["fused_sources"]), 2)
            fused_path = Path(rep_ok["modules_output"][0]["output"])
            rdr = split_mod.FbmodReader(fused_path)
            wep_rec = next(r for r in rdr.records if r["name"] == wep_name)
            unpacked = rdr.read_unpacked(wep_rec)
            p = split_mod.parse_ebx(unpacked)
            self.assertEqual(p["exp"], 2)
            self.assertEqual(struct.unpack_from("<i", p["objs"], 20)[0], 10)
            self.assertAlmostEqual(struct.unpack_from("<f", p["objs"], 52)[0], 68.0)

            # C) True same-field conflict -> falls back to conflict isolation with ebx_field_conflict
            rep_cf = split_mod.fuse_mods([mod_buff, mod_buff2], base_dir, td / "out_cf", modules=["weapons"], fuse_name="Cf")
            self.assertEqual(len(rep_cf["fuse_conflicts"]), 1)
            self.assertEqual(rep_cf["fuse_conflicts"][0]["reason"], "ebx_field_conflict")
            self.assertEqual(rep_cf["ebx_merged_count"], 0)

    def test_check_mod_conflicts_ebx_three_way_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            base_dir = td / "base"
            (base_dir / "ebx").mkdir(parents=True)

            stock = self._make_weapon_ebx(rof=450.0, mag=5, damage=34.0, reload_time=2.5, zooms=[(55.0, 1.0)])
            mod_sight_raw = self._make_weapon_ebx(
                rof=450.0, mag=5, damage=34.0, reload_time=2.5,
                zooms=[(55.0, 1.0), (48.0, 1.25)],
                add_sight_export=True,
                extra_import=b"\x22" * 32,
            )
            mod_buff_raw = self._make_weapon_ebx(rof=450.0, mag=10, damage=68.0, reload_time=1.0, zooms=[(55.0, 1.0)])
            mod_buff_conflict_raw = self._make_weapon_ebx(rof=450.0, mag=15, damage=34.0, reload_time=2.5, zooms=[(55.0, 1.0)])
            wep_name = "gameplay/weapons/shotguns/browninga5/browninga5"

            mod_sight = td / "SightMod.fbmod"
            mod_buff = td / "BuffMod.fbmod"
            mod_buff2 = td / "BuffMod2.fbmod"
            _write_fbmod(mod_sight, [
                {"kind": "ebx", "name": wep_name, "payload": split_mod.encode_cas(mod_sight_raw), "size": len(mod_sight_raw), "flags": 0},
            ], title="SightMod")
            _write_fbmod(mod_buff, [
                {"kind": "ebx", "name": wep_name, "payload": split_mod.encode_cas(mod_buff_raw), "size": len(mod_buff_raw), "flags": 0},
            ], title="BuffMod")
            _write_fbmod(mod_buff2, [
                {"kind": "ebx", "name": wep_name, "payload": split_mod.encode_cas(mod_buff_conflict_raw), "size": len(mod_buff_conflict_raw), "flags": 0},
            ], title="BuffMod2")

            # No base EBX -> still direct conflict, flagged as needing base
            r_miss = split_mod.check_mod_conflicts(mod_sight, [mod_buff], base_dir=base_dir)
            self.assertEqual(r_miss["direct_overlap_count"], 1)
            self.assertEqual(r_miss["ebx_needs_base_count"], 1)
            self.assertEqual(r_miss["ebx_mergeable_count"], 0)
            self.assertEqual(r_miss["direct_overlaps"][0]["conflict_reason"], "ebx_base_missing")

            # With base EBX -> non-overlapping edits promoted to convertible/auto-resolvable
            (base_dir / "ebx" / "gameplay__weapons__shotguns__browninga5__browninga5.ebx").write_bytes(stock)
            r_ok = split_mod.check_mod_conflicts(mod_sight, [mod_buff], base_dir=base_dir)
            self.assertEqual(r_ok["direct_overlap_count"], 0)
            self.assertEqual(r_ok["convertible_overlap_count"], 1)
            self.assertEqual(r_ok["ebx_mergeable_count"], 1)
            self.assertTrue(r_ok["auto_resolvable"])
            self.assertEqual(r_ok["convertible_overlaps"][0]["merge_kind"], "ebx_3way")

            # True same-field conflict remains direct conflict
            r_cf = split_mod.check_mod_conflicts(mod_buff, [mod_buff2], base_dir=base_dir)
            self.assertEqual(r_cf["direct_overlap_count"], 1)
            self.assertEqual(r_cf["ebx_mergeable_count"], 0)
            self.assertEqual(r_cf["direct_overlaps"][0]["conflict_reason"], "ebx_field_conflict")

    def test_is_convertible_record_and_all_ebx_manifest(self) -> None:
        self.assertTrue(split_mod._is_convertible_record({"kind": "ebx", "name": "persistence/inventory/inventory", "flags": 0, "handler": 0}))
        self.assertTrue(split_mod._is_convertible_record({"kind": "ebx", "name": "ui/metadata/uiweaponaccessorymetadata", "flags": 0, "handler": 0}))
        self.assertTrue(split_mod._is_convertible_record({"kind": "ebx", "name": "gameplay/weapons/any_table", "flags": 0, "handler": split_mod.H_TABLE}))
        with tempfile.TemporaryDirectory() as tmp:
            mf = Path(tmp) / "manifest.txt"
            export_base_assets.write_manifest({"ebx": ["a/b"], "ant": [], "tex": []}, mf, all_ant=True, all_ebx=True)
            lines = mf.read_text(encoding="utf-8").splitlines()
            self.assertIn("EBX a/b", lines)
            self.assertIn("ALL_ANT", lines)
            self.assertIn("ALL_EBX", lines)

    def test_semantic_three_way_merge_appends_missing_imports(self) -> None:
        def _make_ptr_ebx(imp_list: list[bytes], ref_ptr: int, mag: int, add_extra_cls: bool = False) -> bytes:
            names = bytearray(b"WeaponData\0Ref\0Mag\0")
            f_ref = (_djb2("Ref"), 0x0030, 0, 8)
            f_mag = (_djb2("Mag"), 0x00D0, 0, 12)
            fields = [f_ref, f_mag]
            classes = [(_djb2("WeaponData"), 0, 2, 4, 0, 24)]
            insts = [(0, 1)]
            objs = bytearray(24)
            objs[0:16] = b"\xaa" * 16
            struct.pack_into("<Ii", objs, 16, ref_ptr, mag)
            if add_extra_cls:
                names += b"SightExtra\0Tag\0"
                fields.append((_djb2("Tag"), 0x00D0, 0, 8))
                classes.append((_djb2("SightExtra"), 2, 1, 4, 0, 20))
                insts.append((1, 1))
                extra_obj = bytearray(20)
                extra_obj[0:16] = b"\xbb" * 16
                struct.pack_into("<i", extra_obj, 16, 42)
                objs += extra_obj
            # Build EBX with explicit class/field layout
            des = bytearray(names)
            for fh, ft, fc, fo in fields:
                des += struct.pack("<IHHII", fh, ft, fc, fo, 0)
            for ch, cf, cnt, al, typ, sz in classes:
                des += struct.pack("<IIBBHH2s", ch, cf, cnt, al, typ, sz, b"\0\0")
            for ci, ic in insts:
                des += struct.pack("<HH", ci, ic)
            _pad16(des)
            pre = bytearray(64) + b"".join(imp_list) + des
            _pad16(pre)
            strs = bytearray(b"\0")
            _pad16(strs)
            _pad16(objs)
            body = bytearray()
            _pad16(body)
            struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(objs) + len(body), len(imp_list))
            struct.pack_into("<6H", pre, 16, len(insts), len(insts), 0, len(classes), len(fields), len(names))
            struct.pack_into("<3I", pre, 28, len(strs), 0, len(objs))
            return bytes(pre + strs + objs + body)

        imp_stock = b"\x11" * 32
        imp_a_only = b"\x22" * 32
        imp_b_only = b"\x33" * 32

        stock = _make_ptr_ebx([imp_stock], 0x80000000 | 0, mag=5)
        mod_a = _make_ptr_ebx([imp_stock, imp_a_only], 0x80000000 | 0, mag=5, add_extra_cls=True)
        mod_b = _make_ptr_ebx([imp_stock, imp_b_only], 0x80000000 | 1, mag=20)

        merged, st = split_mod.try_three_way_merge_ebx(stock, [mod_a, mod_b])
        self.assertIsNotNone(merged, st)
        self.assertEqual(st["status"], "merged")
        self.assertEqual(st.get("imports_added"), 1)
        p = split_mod.parse_ebx(merged)
        self.assertEqual(len(p["imports"]), 3)
        self.assertEqual(p["imports"][2], imp_b_only)
        ref_v, mag_v = struct.unpack_from("<Ii", p["objs"], 16)
        self.assertEqual(ref_v, 0x80000000 | 2)
        self.assertEqual(mag_v, 20)

    def _make_material_grid_ebx(
        self,
        *,
        mim: list[int],
        n_mats: int,
        imports: list[bytes],
        extra_insts: list[tuple[int, int]] | None = None,
        mprop_ptrs: dict[int, list[int]] | None = None,
        grid_ptrs: dict[tuple[int, int], list[int]] | None = None,
    ) -> bytes:
        """Build a minimal Frosty EBX v2 MaterialGridData asset for 3-way merge testing."""
        extra_insts = extra_insts or []
        mprop_ptrs = mprop_ptrs or {}
        grid_ptrs = grid_ptrs or {}

        names_list = [
            "MaterialGridData", "DefaultMaterial", "DefaultMaterialIndex",
            "MaterialPairs", "MaterialIndexMap", "MaterialProperties", "InteractionGrid",
            "MatDecl", "Val",
            "MaterialRelationPropertyPair", "PhysicsPropertyProperties", "PhysicsMaterialProperties",
            "MaterialInteractionGridRow", "Items",
            "MaterialRelationPropertyData", "Tag", "Ref",
            "array", "member",
        ]
        names_blob = b"\0".join(n.encode("ascii") for n in names_list) + b"\0"

        # Class indices:
        # 0: MaterialGridData (sz=36: +8 DefaultMaterial(4), +12 DefaultMaterialIndex(4),
        #                      +16 MaterialPairs(4), +20 MaterialIndexMap(4),
        #                      +24 MaterialProperties(4), +28 InteractionGrid(4), pad 4)
        # 1: MatDecl (struct, sz=4)
        # 2: MaterialPropertyPair (struct, sz=8)
        # 3: MaterialInteractionGridRow (struct, sz=4)
        # 4: MaterialRelationPropertyData (internal inst, sz=16: +8 Tag(4), +12 Ref(4))
        # 5: array<uint32>
        # 6: array<ptr>
        # 7: array<MaterialPropertyPair>
        # 8: array<MaterialInteractionGridRow>
        fields = [
            # MaterialGridData (0..5)
            (_djb2("DefaultMaterial"), 2 << 4, 1, 8),
            (_djb2("DefaultMaterialIndex"), 16 << 4, 0, 12),
            (_djb2("MaterialPairs"), 4 << 4, 5, 16),
            (_djb2("MaterialIndexMap"), 4 << 4, 5, 20),
            (_djb2("MaterialProperties"), 4 << 4, 7, 24),
            (_djb2("InteractionGrid"), 4 << 4, 8, 28),
            # MatDecl (6)
            (_djb2("Val"), 16 << 4, 0, 0),
            # MaterialPropertyPair (7..8)
            (_djb2("PhysicsPropertyProperties"), 4 << 4, 6, 0),
            (_djb2("PhysicsMaterialProperties"), 4 << 4, 6, 4),
            # MaterialInteractionGridRow (9)
            (_djb2("Items"), 4 << 4, 7, 0),
            # MaterialRelationPropertyData (10..11)
            (_djb2("Tag"), 15 << 4, 0, 8),
            (_djb2("Ref"), 3 << 4, 0, 12),
            # array<uint32> (12)
            (_djb2("member"), 16 << 4, 0, 0),
            # array<ptr> (13)
            (_djb2("member"), 3 << 4, 0, 0),
            # array<MaterialPropertyPair> (14)
            (_djb2("member"), 2 << 4, 2, 0),
            # array<MaterialInteractionGridRow> (15)
            (_djb2("member"), 2 << 4, 3, 0),
        ]
        classes = [
            ("MaterialGridData", 0, 6, 4, 0, 36),
            ("MatDecl", 6, 1, 4, 0, 4),
            ("MaterialRelationPropertyPair", 7, 2, 4, 0, 8),
            ("MaterialInteractionGridRow", 9, 1, 4, 0, 4),
            ("MaterialRelationPropertyData", 10, 2, 4, 0, 16),
            ("array", 12, 1, 4, 0, 4),
            ("array", 13, 1, 4, 0, 4),
            ("array", 14, 1, 4, 0, 4),
            ("array", 15, 1, 4, 0, 4),
        ]

        body = bytearray()
        arrays: list[tuple[int, int, int]] = [(0, 0, 0)]

        def _add_arr(raw: bytes, cnt: int, cls_idx: int) -> int:
            if cnt == 0:
                return 0
            # Pad so data starts at 16B boundary with 4B count prefix at ao - 4
            pad = (16 - ((len(body) + 4) % 16)) % 16
            body.extend(b"\0" * pad)
            body.extend(struct.pack("<I", cnt))
            ao = len(body)
            body.extend(raw)
            arrays.append((ao, cnt, cls_idx))
            return len(arrays) - 1

        mim_ai = _add_arr(struct.pack(f"<{len(mim)}I", *mim), len(mim), 5)

        mp_entries = bytearray()
        for i in range(n_mats):
            ptrs = mprop_ptrs.get(i, [])
            p_ai = _add_arr(struct.pack(f"<{len(ptrs)}I", *ptrs), len(ptrs), 6) if ptrs else 0
            mp_entries.extend(struct.pack("<II", p_ai, 0))
        mp_ai = _add_arr(bytes(mp_entries), n_mats, 7)

        row_ais: list[int] = []
        for r in range(n_mats):
            row_buf = bytearray()
            for c in range(n_mats):
                ptrs = grid_ptrs.get((r, c), [])
                c_ai = _add_arr(struct.pack(f"<{len(ptrs)}I", *ptrs), len(ptrs), 6) if ptrs else 0
                row_buf.extend(struct.pack("<II", c_ai, 0))
            row_ais.append(_add_arr(bytes(row_buf), n_mats, 7))
        ig_ai = _add_arr(struct.pack(f"<{len(row_ais)}I", *row_ais), n_mats, 8)
        _pad16(body)

        # Instances: 1 exported MaterialGridData + 1 stock internal + extra internal
        n_internal = 1 + len(extra_insts)
        insts = [(0, 1), (4, n_internal)]
        objs = bytearray()
        # Exported MaterialGridData: 16B GUID + (36-8)=28B payload
        objs.extend(b"\xCC" * 16)
        objs.extend(struct.pack("<IIIIIII", 1, 0, 0, mim_ai, mp_ai, ig_ai, 0))
        # Stock internal instance (index 2, 1-based): (16-8)=8B payload
        objs.extend(struct.pack("<iI", 100, 0x80000000 | 0))
        for tag, ref_ptr in extra_insts:
            objs.extend(struct.pack("<iI", tag, ref_ptr))
        _pad16(objs)

        des = bytearray(names_blob)
        for fh, ft, fcls, foff in fields:
            des.extend(struct.pack("<IHHII", fh, ft, fcls, foff, 0))
        for cname, fs, fc, align, typ, sz in classes:
            des.extend(struct.pack("<IIBBHHH", _djb2(cname), fs, fc, align, typ, sz, 0))
        for cidx, cnt in insts:
            des.extend(struct.pack("<HH", cidx, cnt))
        _pad16(des)

        arr_tbl = bytearray()
        for off, cnt, typ in arrays:
            arr_tbl.extend(struct.pack("<III", off, cnt, typ))
        _pad16(arr_tbl)

        pre = bytearray(64)
        for im in imports:
            pre.extend(im)
        pre.extend(des)
        pre.extend(arr_tbl)
        _pad16(pre)

        strs = bytearray(b"\0")
        _pad16(strs)

        struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(objs) + len(body), len(imports))
        struct.pack_into("<6H", pre, 16, len(insts), 1, 0, len(classes), len(fields), len(names_blob))
        struct.pack_into("<3I", pre, 28, len(strs), len(arrays), len(objs))
        return bytes(pre + strs + objs + body)

    def test_material_grid_three_way_merge_and_collision(self) -> None:
        imp0 = b"\x10" * 32
        imp_a = b"\xA0" * 32
        imp_b = b"\xB0" * 32

        stock = self._make_material_grid_ebx(
            mim=[0, 1, 0, 0],
            n_mats=2,
            imports=[imp0],
            mprop_ptrs={1: [2]},
            grid_ptrs={(0, 1): [2]},
        )
        # Mod A adds material 2 at MaterialIndexMap[2] + 1 internal instance (ptr=3) + imp_a
        mod_a = self._make_material_grid_ebx(
            mim=[0, 1, 2, 0],
            n_mats=3,
            imports=[imp0, imp_a],
            extra_insts=[(201, 0x80000000 | 1)],
            mprop_ptrs={1: [2], 2: [3]},
            grid_ptrs={(0, 1): [2], (2, 0): [3]},
        )
        # Mod B adds material 2 at MaterialIndexMap[3] + 1 internal instance (ptr=3) + imp_b
        mod_b = self._make_material_grid_ebx(
            mim=[0, 1, 0, 2],
            n_mats=3,
            imports=[imp0, imp_b],
            extra_insts=[(301, 0x80000000 | 1)],
            mprop_ptrs={1: [2], 2: [3]},
            grid_ptrs={(0, 1): [2], (0, 2): [3]},
        )
        # Mod C collides on MaterialIndexMap[2]
        mod_c = self._make_material_grid_ebx(
            mim=[0, 1, 2, 0],
            n_mats=3,
            imports=[imp0, imp_b],
            extra_insts=[(401, 0x80000000 | 1)],
            mprop_ptrs={1: [2], 2: [3]},
            grid_ptrs={(0, 1): [2]},
        )

        for order in ([mod_a, mod_b], [mod_b, mod_a]):
            merged, st = split_mod.try_three_way_merge_ebx(stock, order)
            self.assertIsNotNone(merged, st)
            self.assertEqual(st["status"], "merged")
            self.assertEqual(st["mode"], "material_grid")
            self.assertEqual(st["materials_stock"], 2)
            self.assertEqual(st["materials_merged"], 4)
            self.assertEqual(st["instances_added"], 2)
            p = split_mod.parse_ebx(merged)
            self.assertEqual(len(p["imports"]), 3)
            self.assertIn(imp_a, p["imports"])
            self.assertIn(imp_b, p["imports"])
            for ao, cnt, _ in p["arrays"]:
                if cnt > 0:
                    self.assertEqual(ao % 16, 0)
                    self.assertEqual(struct.unpack_from("<I", p["body"], ao - 4)[0], cnt)

        # True MaterialIndexMap slot collision must fail cleanly
        merged_bad, st_bad = split_mod.try_three_way_merge_ebx(stock, [mod_a, mod_c])
        self.assertIsNone(merged_bad)
        self.assertEqual(st_bad["status"], "ebx_field_conflict")

    def test_design_patterns_factory_builder_registries(self) -> None:
        # 1) ModReaderFactory
        with self.assertRaises(ValueError):
            split_mod.ModReaderFactory.open(Path("unsupported.xyz"))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sample.fbmod"
            _write_fbmod(p, [{"kind": "ebx", "name": "weapons/x", "payload": _make_cas_raw(b"123"), "size": 3}], title="S")
            rdr = split_mod.ModReaderFactory.open(p)
            self.assertIsInstance(rdr, split_mod.FbmodReader)
            self.assertEqual(len(rdr.records), 1)

        # 2) EbxBinaryBuilder
        stock = self._make_weapon_ebx(rof=450.0, mag=5, damage=34.0, reload_time=2.5, zooms=[(55.0, 1.0)])
        p_stock = split_mod.parse_ebx(stock)
        c_stock, i_stock = split_mod.walk_ebx_instances(p_stock)
        builder = split_mod.EbxBinaryBuilder(p_stock, c_stock, i_stock)
        imp_new = b"\xEE" * 32
        idx1 = builder.add_import(imp_new)
        idx2 = builder.add_import(imp_new)
        self.assertEqual(idx1, idx2)
        arr_i = builder.append_array(3, 1, struct.pack("<ff", 42.0, 1.5))
        self.assertGreater(arr_i, 0)
        rebuilt = builder.build()
        p_reb = split_mod.parse_ebx(rebuilt)
        self.assertEqual(len(p_reb["imports"]), 2)
        ao, cnt, _ = p_reb["arrays"][arr_i]
        self.assertEqual(cnt, 1)
        self.assertEqual(ao % 16, 0)
        self.assertEqual(struct.unpack_from("<I", p_reb["body"], ao - 4)[0], 1)

        # 3) EBX_MERGER_REGISTRY strategy chain ordering & extensibility
        names = [s.name for s in split_mod.EBX_MERGER_REGISTRY.strategies]
        self.assertEqual(names, ["material_grid", "inplace_additive", "semantic_fallback"])

        # 4) HANDLER_MERGER_REGISTRY dispatch
        for h in (split_mod.H_TABLE, split_mod.H_MVDB, split_mod.H_TEXT, split_mod.H_FROSTY_LOC, split_mod.H_TEX, split_mod.H_ANT):
            self.assertIsNotNone(split_mod.HANDLER_MERGER_REGISTRY.get(h))
        res_none, st_unk = split_mod.HANDLER_MERGER_REGISTRY.merge_group(0xDEADBEEF, [b"a", b"b"], "owner")
        self.assertIsNone(res_none)
        self.assertEqual(st_unk["status"], "unknown_handler")

        # 5) CONFLICT_POLICY_REGISTRY
        self.assertIsInstance(split_mod.CONFLICT_POLICY_REGISTRY.resolve("asset"), split_mod.AssetConflictPolicy)
        self.assertIsInstance(split_mod.CONFLICT_POLICY_REGISTRY.resolve("whole_mod"), split_mod.WholeModConflictPolicy)
        with self.assertRaises(ValueError):
            split_mod.CONFLICT_POLICY_REGISTRY.resolve("invalid_policy")


if __name__ == "__main__":
    unittest.main()
