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
                self.assertTrue((out_dir / "Pack" / "Pack_1_Weapons.fbmod").exists())
                self.assertTrue((out_dir / "Pack" / "README.md").exists())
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
