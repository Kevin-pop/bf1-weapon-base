"""Record classification rules: kits, weapon-owned UI icons."""
from split_mod_helpers import *  # noqa: F401,F403


def _rec(kind: str, name: str, flags: int = 0, handler: int = 0) -> dict:
    return {"kind": kind, "name": name, "flags": flags, "handler": handler}


class ClassifyRecordTagTests(unittest.TestCase):
    def test_existing_kit_edits_go_to_characters_modified(self):
        self.assertEqual(split_mod.classify_record_tag(_rec("ebx", "gameplay/kits/usaassault")), "characters.modified")

    def test_new_kit_goes_to_characters_new(self):
        self.assertEqual(split_mod.classify_record_tag(_rec("ebx", "gameplay/kits/mynewkit", flags=0x08)), "characters.new")

    def test_generic_hud_icon_stays_in_ui_icons(self):
        self.assertEqual(split_mod.classify_record_tag(_rec("ebx", "ui/textures/icons/hudicons/zz_01", flags=0x08)), "ui.icons")


class WeaponOwnedIconTests(unittest.TestCase):
    def _build(self, td: Path, meta_name: str) -> Path:
        icon_ref = "UI/Textures/Icons/HudIcons/ZZ_01"
        meta = f"format=1\nname=ZZ\nitem=1,1,28,72,00,28:{icon_ref},32:{icon_ref}\n".encode()
        res_extra = struct.pack("<IQI", split_mod.H_TEX, 1, 0)
        records = [
            {"kind": "ebx", "name": meta_name, "payload": meta, "size": len(meta), "handler": split_mod.H_TABLE},
            {"kind": "ebx", "name": "ui/textures/icons/hudicons/zz_01", "payload": _make_cas_raw(b"E"), "size": 1, "flags": 0x08},
            {"kind": "res", "name": "ui/textures/icons/hudicons/zz_01", "payload": _make_cas_raw(b"R"), "size": 1, "flags": 0x01, "extra_bytes": res_extra},
            {"kind": "ebx", "name": "ui/textures/icons/hudicons/other_01", "payload": _make_cas_raw(b"E"), "size": 1, "flags": 0x08},
        ]
        p = td / "WeaponIcons.fbmod"
        _write_fbmod(p, records, title="Weapon icons")
        return p

    def _counts(self, p: Path) -> dict:
        return {m["num"]: m["count"] for m in split_mod.inspect_mod(p)["modules"]}

    def test_icons_named_by_weapon_metadata_move_to_weapons(self):
        for meta_name in ("ui/metadata/uiweaponaccessorymetadata", "ui/metadata/uiweaponmetadata"):
            with self.subTest(meta=meta_name), tempfile.TemporaryDirectory() as td:
                counts = self._counts(self._build(Path(td), meta_name))
                # referenced icon (ebx + res) is in [1]; the accessory metadata table itself may add one more
                self.assertGreaterEqual(counts["1"], 2)
                self.assertEqual(counts["6"], 1)  # unreferenced icon stays generic UI


if __name__ == "__main__":
    unittest.main()
