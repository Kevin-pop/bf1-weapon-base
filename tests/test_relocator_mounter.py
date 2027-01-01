import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "plugin" / "BF1WeaponBase" / "tools"))

from split_mod_core.constants import H_TABLE
from split_mod_core.relocator_mounter import (
    _resolve_kit_classes,
    _resolve_kit_prefixes,
    build_vehicle_mount_specs,
    build_weapon_kit_mount_specs,
    make_table_handler_spec,
    merge_table_handler_specs,
)
from split_mod_core.vehicle_relocator import RelocatedRecord

REAL_BASE_DIR = Path(r"D:\FrostyTool\BF1Resource")


class TestRelocatorMounter(unittest.TestCase):
    def test_resolve_kit_prefixes_splits_stock_and_custom(self):
        prefs, custom = _resolve_kit_prefixes("custom", ["ger", "gbr", "gensokyo_custom"])
        self.assertEqual(prefs, ["ger", "uk", "ukg"])
        self.assertEqual(custom, ["gensokyo_custom"])

    def test_resolve_kit_classes_splits_stock_and_custom(self):
        cls, custom = _resolve_kit_classes("custom", ["assault", "medic", "wizard_class"], "smg")
        self.assertEqual(cls, ["assault", "medic"])
        self.assertEqual(custom, ["wizard_class"])

    def test_make_table_handler_spec_lowercase_no_bundle(self):
        spec = make_table_handler_spec("Gameplay/Kits/GerAssault", "mp18_new", ["refs=13,39,aa"])
        self.assertEqual(spec["name"], "gameplay/kits/gerassault")
        self.assertEqual(spec["handler"], H_TABLE)
        self.assertEqual(spec["bundles"], ())
        self.assertEqual(spec["flags"], 0)
        self.assertIn(b"format=1\nname=mp18_new\nrefs=13,39,aa\n", spec["payload_bytes"])

    @unittest.skipUnless(REAL_BASE_DIR.is_dir(), "Requires local BF1Resource cache")
    def test_vehicle_mount_follows_donor_collections(self):
        specs, rep = build_vehicle_mount_specs(
            REAL_BASE_DIR,
            new_slug="a10_test",
            stock_bundle_name="gameplay/blueprintbundles/vehicle_air_fighter_ger_halberstadt_clii",
            new_bundle_name="gameplay/blueprintbundles/vehicle_a10_test",
            faction_mode="custom",
            target_factions=["ger", "gensokyo_custom"],
        )
        self.assertIn("gameplay/blueprintbundles/vehicles_pilot_class", rep["mounted_collections"])
        self.assertIn("gameplay/blueprintbundles/vehicles_spawnable_all", rep["mounted_collections"])
        self.assertEqual(rep["unmounted_custom_factions"], ["gensokyo_custom"])
        self.assertEqual(len(specs), len(rep["mounted_collections"]))
        for s in specs:
            self.assertEqual(s["handler"], H_TABLE)
            text = s["payload_bytes"].decode("utf-8")
            self.assertIn("0:gameplay/blueprintbundles/vehicle_a10_test", text)

    @unittest.skipUnless(REAL_BASE_DIR.is_dir(), "Requires local BF1Resource cache")
    def test_weapon_mount_all_four_infantry_classes_cross_class(self):
        mp18_raw = (REAL_BASE_DIR / "ebx" / "gameplay__weapons__smg__mp18__u_mp18_wep_trench.ebx").read_bytes()
        rec = RelocatedRecord(
            kind="ebx",
            old_name="gameplay/weapons/smg/mp18/u_mp18_wep_trench",
            new_name="gameplay/weapons/standalone/mp18_test/u_mp18_test_wep_trench",
            payload=mp18_raw,
        )
        specs, rep = build_weapon_kit_mount_specs(
            REAL_BASE_DIR,
            new_slug="mp18_test",
            weapon_class="smg",
            relocated_records=[rec],
            faction_mode="custom",
            target_factions=["ger", "gbr", "fra", "gensokyo_custom"],
            class_mode="custom",
            target_classes=["assault", "medic", "support", "scout"],
        )
        self.assertEqual(len(rep["mounted_kits"]), 16)
        self.assertEqual(len(specs), 16)
        self.assertEqual(rep["unmounted_custom_factions"], ["gensokyo_custom"])
        for s in specs:
            self.assertEqual(s["handler"], H_TABLE)
            self.assertIn("refs=", s["payload_bytes"].decode("utf-8"))

    def test_merge_table_handler_specs_combines_same_ebx_and_dedups_bundles(self):
        s1 = make_table_handler_spec("gameplay/kits/gerassault", "wep1", ["refs=13,39,aaaa"])
        s2 = make_table_handler_spec("gameplay/kits/gerassault", "wep2", ["refs=13,39,bbbb"])
        s3 = make_table_handler_spec("gameplay/kits/ukassault", "wep2", ["refs=12,30,bbbb"])
        asset_a = {"kind": "ebx", "name": "shared/a", "handler": 0, "bundles": (101,)}
        asset_a_dup = {"kind": "ebx", "name": "shared/a", "handler": 0, "bundles": (202,)}
        merged = merge_table_handler_specs([asset_a, s1, asset_a_dup, s2, s3], owner="my_pack")
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged[0]["bundles"], (101, 202))
        ger = next(x for x in merged if x["name"] == "gameplay/kits/gerassault")
        txt = ger["payload_bytes"].decode("utf-8")
        self.assertIn("name=my_pack\n", txt)
        self.assertIn("refs=13,39,aaaa", txt)
        self.assertIn("refs=13,39,bbbb", txt)

    def test_build_suggested_slugs_preserves_distinctive_suffix_and_unique(self):
        import split_mod_gui
        slugs = split_mod_gui._build_suggested_slugs(
            "SteelFront-1.1.0",
            ["ger_a7v_tigere", "ger_a7v_3485", "ger_a7v_3457", "ger_a7v_if1"],
            "standalone_veh",
        )
        self.assertEqual(
            slugs,
            [
                "steelfront_ger_a7v_tigere",
                "steelfront_ger_a7v_3485",
                "steelfront_ger_a7v_3457",
                "steelfront_ger_a7v_if1",
            ],
        )
        self.assertEqual(len(set(slugs)), 4)


if __name__ == "__main__":
    unittest.main()
