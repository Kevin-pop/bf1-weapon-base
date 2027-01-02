"""Unit & integration tests for SkinRelocator and Fusion auto-skin conversion."""
from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "plugin" / "BF1WeaponBase" / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from split_mod_core.binary_io import FbmodReader, encode_cas, write_fbmod_streaming
from split_mod_core.constants import H_FROSTY_LOC, H_MVDB, H_TABLE, H_TEXT
from split_mod_core.ebx_codec import parse_ebx, walk_ebx_instances
from split_mod_core.fuser import fuse_mods
from split_mod_core.skin_relocator import (
    SkinRelocator,
    make_skin_slug,
    patch_weapon_ebx_add_skins,
    write_standalone_skin_fbmod,
)

BASE_DIR = Path(r"D:\FrostyTool\BF1Resource")


def _make_pure_tex_mod(
    dest: Path,
    *,
    title: str,
    chunk_seed: bytes,
    tex_res_name: str = "gameplay/weapons/smg/berettam1918/t_berettam1918_cs",
) -> Path:
    """Create a synthetic pure weapon texture-override .fbmod."""
    cguid = uuid.UUID("df86de0f-c853-69b4-0710-f54ffff44491")
    res_payload = bytearray(128)
    res_payload[28:44] = cguid.bytes_le
    # RES extra_bytes: res_type (u32) + res_rid (u64) + meta_len (u32) + meta (16B)
    res_extra = struct.pack("<IQI", 0x6BDE20BA, 0xC60F6219CCCC0E2D, 16) + (b"\x00" * 16)
    chunk_payload = chunk_seed * 64
    specs = [
        {
            "kind": "res",
            "name": tex_res_name,
            "size": len(res_payload),
            "flags": 1,
            "handler": 0,
            "user_data": "",
            "bundles": (),
            "extra_bytes": res_extra,
            "payload_bytes": encode_cas(bytes(res_payload)),
        },
        {
            "kind": "chunk",
            "name": str(cguid),
            "size": len(chunk_payload),
            "flags": 0,
            "handler": 0,
            "user_data": "",
            "bundles": (),
            "extra_bytes": b"\x00" * 24,
            "payload_bytes": encode_cas(chunk_payload),
        },
    ]
    details = [title, "TestAuthor", "Skins", "1.0", "Pure texture override", ""]
    write_fbmod_streaming(dest, "bf1", 0, details, specs)
    return dest


@unittest.skipUnless(BASE_DIR.is_dir(), "Requires local BF1Resource base cache")
class TestSkinRelocator(unittest.TestCase):
    def test_make_skin_slug_deterministic_ascii(self) -> None:
        s1 = make_skin_slug("Nana_伯莱塔M1918冲锋枪", "berettam1918")
        s2 = make_skin_slug("Nana_伯莱塔M1918冲锋枪", "berettam1918")
        self.assertEqual(s1, s2)
        self.assertTrue(s1.isascii())
        self.assertTrue(s1.islower())

    def test_analyze_and_relocate_pure_texture_mod(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mod_p = _make_pure_tex_mod(td_p / "pure_skin_a.fbmod", title="Pure Skin A", chunk_seed=b"AAAA")
            rd = FbmodReader(mod_p)
            an = SkinRelocator.analyze(rd, BASE_DIR)
            self.assertTrue(an.is_pure_texture)
            self.assertEqual(len(an.candidates), 1)
            cand = an.candidates[0]
            self.assertEqual(cand.weapon_key, "berettam1918")
            self.assertTrue(cand.can_convert)
            self.assertEqual(len(cand.warnings), 0)

            res = SkinRelocator.relocate(rd, BASE_DIR, candidate=cand, skin_slug="skin_a", display_name="测试皮肤A")
            out_p = td_p / "out_skin_a.fbmod"
            info = write_standalone_skin_fbmod([res], BASE_DIR, out_p, title="Skin A")
            self.assertGreater(info["records"], 10)

            out_rd = FbmodReader(out_p)
            # Mandatory 5 Frosty embed placeholders (Icon + Screenshot0..3, index=-1) prevent FMM startup crash
            self.assertEqual(out_rd.head, 1386013)
            self.assertEqual(
                [(r["kind"], r["name"], r["index"]) for r in out_rd.records[:5]],
                [
                    ("embed", "Icon", -1),
                    ("embed", "Screenshot0", -1),
                    ("embed", "Screenshot1", -1),
                    ("embed", "Screenshot2", -1),
                    ("embed", "Screenshot3", -1),
                ],
            )
            # Validate every non-handler EBX round-trips cleanly
            regular_ebxs = [r for r in out_rd.records if r["kind"] == "ebx" and r["handler"] == 0]
            self.assertGreaterEqual(len(regular_ebxs), 4)
            for r in regular_ebxs:
                raw = out_rd.read_unpacked(r)
                e = parse_ebx(raw)
                walk_ebx_instances(e)

            # Ensure stock texture RES is NOT overwritten
            res_names = {r["name"].lower() for r in out_rd.records if r["kind"] == "res"}
            self.assertNotIn("gameplay/weapons/smg/berettam1918/t_berettam1918_cs", res_names)
            self.assertTrue(any("/skins/skin_a/t_berettam1918_cs" in nm for nm in res_names))

            # Ensure H_TABLE, H_MVDB, and H_TEXT handlers are emitted on real BF1 EBX paths
            handlers = {r["handler"] for r in out_rd.records if r["kind"] == "ebx" and r["handler"] != 0}
            self.assertIn(H_TABLE, handlers)
            self.assertIn(H_MVDB, handlers)
            self.assertIn(H_TEXT, handlers)
            loc_names = {r["name"].lower() for r in out_rd.records if r["handler"] == H_TEXT}
            self.assertEqual(
                loc_names,
                {"localization/fs_zh_loc", "localization/fs_wc_loc", "localization/fs_us_loc"},
            )
            table_names = {r["name"].lower() for r in out_rd.records if r["handler"] == H_TABLE}
            self.assertIn("gameplay/weapons/bundling/weaponsbundlecommon_networkregistry_win32", table_names)
            self.assertIn("levels/frontend/soldierpresentationsublevel_networkregistry_win32", table_names)
            self.assertIn("persistence/playertypeprofiles/mpprofile", table_names)
            self.assertIn("persistence/playertypeprofiles/spprofile", table_names)

    def test_patch_weapon_ebx_add_skins_idempotent_and_multi(self) -> None:
        wp = BASE_DIR / "ebx" / "gameplay__weapons__smg__berettam1918__berettam1918.ebx"
        stock_raw = wp.read_bytes()
        _, insts0 = walk_ebx_instances(parse_ebx(stock_raw))
        cnt0 = sum(1 for it in insts0 if it[2] == "WeaponObjectVariationModifier")

        ug1 = uuid.uuid4().bytes_le
        ug2 = uuid.uuid4().bytes_le
        p1 = patch_weapon_ebx_add_skins(stock_raw, [(ug1, 0x11112222, 0x33334444)])
        _, insts1 = walk_ebx_instances(parse_ebx(p1))
        self.assertEqual(sum(1 for it in insts1 if it[2] == "WeaponObjectVariationModifier"), cnt0 + 1)

        # Idempotent re-apply of ug1 + adding ug2 -> only +1 more
        p2 = patch_weapon_ebx_add_skins(p1, [(ug1, 0x11112222, 0x33334444), (ug2, 0x55556666, 0x77778888)])
        _, insts2 = walk_ebx_instances(parse_ebx(p2))
        self.assertEqual(sum(1 for it in insts2 if it[2] == "WeaponObjectVariationModifier"), cnt0 + 2)

    def test_fuse_auto_convert_two_conflicting_pure_texture_mods(self) -> None:
        """Two pure texture mods modifying the SAME stock texture fuse with ZERO conflicts when auto_convert_texture_skins=True."""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mod_a = _make_pure_tex_mod(td_p / "M1918_SkinA.fbmod", title="M1918 Skin A", chunk_seed=b"AAAA")
            mod_b = _make_pure_tex_mod(td_p / "M1918_SkinB.fbmod", title="M1918 Skin B", chunk_seed=b"BBBB")
            out_dir = td_p / "fused"

            rep = fuse_mods(
                input_paths=[mod_a, mod_b],
                base_dir=BASE_DIR,
                out_dir=out_dir,
                modules=["weapons"],
                fuse_name="FusedSkins",
                auto_convert_texture_skins=True,
            )
            self.assertEqual(len(rep["fuse_conflicts"]), 0)
            self.assertEqual(len(rep["auto_converted_skins"]), 2)
            self.assertEqual(len(rep["conflicting_sources"]), 0)

            fused_fbmod = Path(rep["modules_output"][0]["output"])
            self.assertTrue(fused_fbmod.is_file())
            rd = FbmodReader(fused_fbmod)
            # Weapon EBX should have stock + 2 WeaponObjectVariationModifier instances
            w_rec = next(
                r for r in rd.records
                if r["kind"] == "ebx" and r["name"].lower() == "gameplay/weapons/smg/berettam1918/berettam1918"
            )
            w_raw = rd.read_unpacked(w_rec)
            _, w_insts = walk_ebx_instances(parse_ebx(w_raw))
            stock_w = (BASE_DIR / "ebx" / "gameplay__weapons__smg__berettam1918__berettam1918.ebx").read_bytes()
            _, stock_insts = walk_ebx_instances(parse_ebx(stock_w))
            self.assertEqual(
                sum(1 for it in w_insts if it[2] == "WeaponObjectVariationModifier"),
                sum(1 for it in stock_insts if it[2] == "WeaponObjectVariationModifier") + 2,
            )

    def test_rejects_weapons_without_selectable_skin_menu(self) -> None:
        """Weapons without a selectable skin dropdown in BF1 UI (e.g. vehiclekits/c93carbine) must NOT convert."""
        with tempfile.TemporaryDirectory() as td:
            c93_mod = Path(td) / "c93_tex.fbmod"
            _make_pure_tex_mod(
                c93_mod,
                title="C93 Texture",
                chunk_seed=b"\x01\x02",
                tex_res_name="gameplay/weapons/vehiclekits/c93carbine/t_c93carbine_cs",
            )
            an = SkinRelocator.analyze(FbmodReader(c93_mod), BASE_DIR)
            self.assertFalse(an.is_pure_texture)
            self.assertEqual(len(an.candidates), 1)
            self.assertFalse(an.candidates[0].can_convert)
            self.assertIn("不支持选择皮肤", an.candidates[0].reason)

    def test_mesh_edit_mod_routes_recommendation_to_weapon(self) -> None:
        """Weapon mods carrying custom MeshSet RES should set has_mesh_edits=True and recommend 'weapon'."""
        class _DummyReader:
            path = Path("dummy_mesh_mod.fbmod")
            details = ("Dummy Mesh Mod",)
            records = [
                {
                    "kind": "res",
                    "name": "gameplay/weapons/shotguns/remingtonm10/t_remingtonm10_cs",
                    "res_type": 0x6BDE20BA,
                    "res_rid": 1,
                    "size": 16,
                    "extra_bytes": b"",
                },
                {
                    "kind": "res",
                    "name": "gameplay/weapons/shotguns/remingtonm10/remingtonm10_mesh1p_mesh",
                    "res_type": 0x49B156D4,
                    "res_rid": 2,
                    "size": 32,
                    "extra_bytes": b"",
                },
            ]

            def read_unpacked(self, rec):
                return b"\x00" * 64

        an = SkinRelocator.analyze(_DummyReader(), BASE_DIR)
        d = an.to_dict()
        self.assertFalse(d["is_pure_texture"])
        self.assertTrue(d["has_mesh_edits"])
        self.assertEqual(d["recommended_target"], "weapon")
        self.assertEqual(len(d["candidates"]), 1)
        c = d["candidates"][0]
        self.assertTrue(c["has_mesh_edits"])
        self.assertEqual(c["recommended_target"], "weapon")
        self.assertEqual(c["mesh_res_count"], 1)
        self.assertTrue(any("新增武器 Mod" in w for w in c["warnings"]))


if __name__ == "__main__":
    unittest.main()
