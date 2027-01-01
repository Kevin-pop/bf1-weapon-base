"""Unit and end-to-end EBX merge tests for split_mod_core.field_decisions."""
from __future__ import annotations

import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parents[1] / "plugin" / "BF1WeaponBase" / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from split_mod_core.ebx_codec import parse_ebx
from split_mod_core.ebx_merger import try_three_way_merge_ebx
from split_mod_core.field_decisions import (
    BatchRule,
    DecisionCollector,
    DecisionManifest,
    EbxScalarCodec,
    FTYPE_BOOL,
    FTYPE_FLOAT32,
    FTYPE_INT32,
    FieldDecisionResolver,
)


def _djb2(s: str) -> int:
    h = 5381
    for b in s.encode("ascii"):
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    return h


def _build_three_float_ebx(max_health: float, move_speed: float, armor_scale: float) -> bytes:
    """Build a minimal valid Frosty EBX v2 binary with 1 exported instance holding 3 Float32 fields."""
    names = ["VeniceSoldierHealthModuleData", "MaxHealth", "MoveSpeed", "ArmorScale"]
    name_blob = b"".join(n.encode("ascii") + b"\x00" for n in names)
    while len(name_blob) % 4:
        name_blob += b"\x00"

    # Field descriptor (16B): hash(4), type(2), classRef(2), dataOffset(4), secondOffset(4)
    ft_f32 = FTYPE_FLOAT32 << 4
    fields = b"".join([
        struct.pack("<IHHII", _djb2("MaxHealth"), ft_f32, 0, 8, 0),
        struct.pack("<IHHII", _djb2("MoveSpeed"), ft_f32, 0, 12, 0),
        struct.pack("<IHHII", _djb2("ArmorScale"), ft_f32, 0, 16, 0),
    ])
    # Class descriptor (16B): hash(4), fieldStart(4), fieldCount(1), align(1), type(2), size(2), secondSize(2)
    cls_desc = struct.pack("<IIBBHHH", _djb2("VeniceSoldierHealthModuleData"), 0, 3, 4, 0x0030, 20, 0)
    inst_desc = struct.pack("<HH", 0, 1)

    pre_meta = name_blob + fields + cls_desc + inst_desc
    pad_arr = (-len(pre_meta)) & 15
    pre_meta += b"\x00" * pad_arr

    str_at = 64 + len(pre_meta)
    strs = b"\x00" * 16

    # Exported instance with align=4: 16-byte GUID followed by (size - 8) = 12 bytes of fields
    inst_guid = uuid.UUID("11111111-2222-3333-4444-555555555555").bytes_le
    objs = inst_guid + struct.pack("<fff", max_health, move_speed, armor_scale)
    body = b""

    file_guid = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee").bytes_le
    hdr = bytearray(64)
    struct.pack_into(
        "<4I6H3I",
        hdr,
        0,
        0x0FB2D1CE,
        str_at,
        len(strs) + len(objs) + len(body),
        0,  # imports
        1,  # rep
        1,  # exp
        0,  # unk
        1,  # nc
        3,  # nf
        len(name_blob),
        len(strs),
        0,  # na
        len(objs),
    )
    hdr[40:56] = file_guid
    return bytes(hdr) + pre_meta + strs + objs + body


class FieldDecisionsTests(unittest.TestCase):
    def test_export_edit_reload_and_apply_field_decisions(self) -> None:
        collector = DecisionCollector(
            mods=["ClassBuff.fbmod", "EliteArmor5000.fbmod"],
            default_policy="last_wins",
        )
        base_hp = struct.pack("<f", 100.0)
        mod_a_hp = struct.pack("<f", 500.0)
        mod_b_hp = struct.pack("<f", 5000.0)

        collector.add_field_conflict(
            asset="gameplay/soldiers/elite_sentry",
            class_name="VeniceSoldierHealthModuleData",
            field_name="MaxHealth",
            field_type=FTYPE_FLOAT32,
            base_raw=base_hp,
            mod_raws={"ClassBuff.fbmod": mod_a_hp, "EliteArmor5000.fbmod": mod_b_hp},
            instance_index=3,
        )
        collector.add_field_conflict(
            asset="gameplay/soldiers/elite_sentry",
            class_name="VeniceSoldierHealthModuleData",
            field_name="EnableArmor",
            field_type=FTYPE_BOOL,
            base_raw=struct.pack("<?", False),
            mod_raws={
                "ClassBuff.fbmod": struct.pack("<?", True),
                "EliteArmor5000.fbmod": struct.pack("<?", False),
            },
            instance_index=3,
        )
        collector.add_record_conflict(
            asset="fx/ve/gameplay/ve_gasmask",
            kind="ebx",
            reason="ebx_layout_mismatch",
            candidates=["Gensokyo.fbmod", "ClassBuff.fbmod"],
        )

        manifest = collector.build_manifest()
        self.assertEqual(len(manifest.field_decisions), 2)
        self.assertEqual(len(manifest.record_decisions), 1)
        hp_item = next(x for x in manifest.field_decisions if x.field_name == "MaxHealth")
        self.assertEqual(hp_item.choice, "EliteArmor5000.fbmod")
        self.assertEqual(hp_item.base_value, 100.0)
        self.assertEqual(hp_item.candidates["ClassBuff.fbmod"], 500.0)
        self.assertEqual(hp_item.candidates["EliteArmor5000.fbmod"], 5000.0)

        hp_item.choice = {"custom": 2500.0}
        en_item = next(x for x in manifest.field_decisions if x.field_name == "EnableArmor")
        en_item.choice = "base"
        manifest.record_decisions[0].choice = "Gensokyo.fbmod"

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "decisions.json"
            manifest.save(p)
            reloaded = DecisionManifest.load(p)

        resolver = FieldDecisionResolver(reloaded)

        raw_hp, src_hp = resolver.resolve_field(
            asset="gameplay/soldiers/elite_sentry",
            class_name="VeniceSoldierHealthModuleData",
            field_name="MaxHealth",
            field_type=FTYPE_FLOAT32,
            base_raw=base_hp,
            mod_raws={"ClassBuff.fbmod": mod_a_hp, "EliteArmor5000.fbmod": mod_b_hp},
            instance_index=99,
        )
        self.assertEqual(src_hp, "user:custom")
        self.assertAlmostEqual(struct.unpack("<f", raw_hp)[0], 2500.0, places=4)

        raw_en, src_en = resolver.resolve_field(
            asset="gameplay/soldiers/elite_sentry",
            class_name="VeniceSoldierHealthModuleData",
            field_name="EnableArmor",
            field_type=FTYPE_BOOL,
            base_raw=struct.pack("<?", False),
            mod_raws={
                "ClassBuff.fbmod": struct.pack("<?", True),
                "EliteArmor5000.fbmod": struct.pack("<?", False),
            },
            instance_index=3,
        )
        self.assertEqual(src_en, "user:base")
        self.assertEqual(raw_en, struct.pack("<?", False))

        chosen_rec = resolver.resolve_record(
            asset="fx/ve/gameplay/ve_gasmask",
            kind="ebx",
            available_mods=["Gensokyo.fbmod", "ClassBuff.fbmod"],
        )
        self.assertEqual(chosen_rec, "Gensokyo.fbmod")
        self.assertEqual(resolver.warnings, [])

    def test_end_to_end_ebx_three_way_merge_with_user_decisions(self) -> None:
        stock = _build_three_float_ebx(100.0, 1.0, 1.0)
        mod_a = _build_three_float_ebx(500.0, 1.25, 1.0)   # ClassBuff: MaxHealth=500, MoveSpeed=1.25
        mod_b = _build_three_float_ebx(5000.0, 1.0, 0.1)   # EliteArmor5000: MaxHealth=5000, ArmorScale=0.1
        mods = ["ClassBuff.fbmod", "EliteArmor5000.fbmod"]
        asset = "gameplay/soldiers/elite_sentry"

        # Pass 1: export conflict manifest without resolver
        collector = DecisionCollector(mods=mods)
        merged, stats = try_three_way_merge_ebx(
            stock,
            [mod_a, mod_b],
            asset_name=asset,
            mod_names=mods,
            decision_collector=collector,
        )
        self.assertIsNone(merged)
        self.assertEqual(stats["status"], "ebx_field_conflict")
        manifest = collector.build_manifest()
        self.assertEqual(len(manifest.field_decisions), 1)
        item = manifest.field_decisions[0]
        self.assertEqual(item.field_name, "MaxHealth")
        self.assertEqual(item.base_value, 100.0)
        self.assertEqual(item.candidates["ClassBuff.fbmod"], 500.0)
        self.assertEqual(item.candidates["EliteArmor5000.fbmod"], 5000.0)

        # Pass 2: user picks EliteArmor5000.fbmod -> keeps MoveSpeed=1.25 + ArmorScale=0.1 + MaxHealth=5000
        item.choice = "EliteArmor5000.fbmod"
        res_b = FieldDecisionResolver(manifest)
        merged_b, stats_b = try_three_way_merge_ebx(
            stock,
            [mod_a, mod_b],
            asset_name=asset,
            mod_names=mods,
            decision_resolver=res_b,
        )
        self.assertIsNotNone(merged_b)
        self.assertEqual(stats_b["status"], "merged")
        self.assertEqual(stats_b["decisions_applied"], 1)
        parsed_b = parse_ebx(merged_b)
        hp_b, spd_b, arm_b = struct.unpack_from("<fff", parsed_b["objs"], 16)
        self.assertAlmostEqual(hp_b, 5000.0, places=4)
        self.assertAlmostEqual(spd_b, 1.25, places=4)
        self.assertAlmostEqual(arm_b, 0.1, places=4)

        # Pass 3: user overrides with custom value 2500.0
        item.choice = {"custom": 2500.0}
        res_c = FieldDecisionResolver(manifest)
        merged_c, _ = try_three_way_merge_ebx(
            stock,
            [mod_a, mod_b],
            asset_name=asset,
            mod_names=mods,
            decision_resolver=res_c,
        )
        self.assertIsNotNone(merged_c)
        hp_c, spd_c, arm_c = struct.unpack_from("<fff", parse_ebx(merged_c)["objs"], 16)
        self.assertAlmostEqual(hp_c, 2500.0, places=4)
        self.assertAlmostEqual(spd_c, 1.25, places=4)
        self.assertAlmostEqual(arm_c, 0.1, places=4)

        # Pass 4: user reverts conflicting field to vanilla base (100.0) while keeping other non-conflicting fields
        item.choice = "base"
        res_d = FieldDecisionResolver(manifest)
        merged_d, _ = try_three_way_merge_ebx(
            stock,
            [mod_a, mod_b],
            asset_name=asset,
            mod_names=mods,
            decision_resolver=res_d,
        )
        self.assertIsNotNone(merged_d)
        hp_d, spd_d, arm_d = struct.unpack_from("<fff", parse_ebx(merged_d)["objs"], 16)
        self.assertAlmostEqual(hp_d, 100.0, places=4)
        self.assertAlmostEqual(spd_d, 1.25, places=4)
        self.assertAlmostEqual(arm_d, 0.1, places=4)

    def test_invalid_choice_falls_back_with_warning(self) -> None:
        manifest = DecisionManifest.from_dict({
            "schema_version": 1,
            "field_decisions": [
                {
                    "asset": "gameplay/test/a",
                    "class": "TestData",
                    "field": "Ammo",
                    "field_type_id": FTYPE_INT32,
                    "base": 10,
                    "candidates": {"ModA.fbmod": 20, "ModB.fbmod": 30},
                    "choice": "DeletedMod.fbmod",
                }
            ],
        })
        resolver = FieldDecisionResolver(manifest)
        raw, src = resolver.resolve_field(
            asset="gameplay/test/a",
            class_name="TestData",
            field_name="Ammo",
            field_type=FTYPE_INT32,
            base_raw=struct.pack("<i", 10),
            mod_raws={"ModA.fbmod": struct.pack("<i", 20), "ModB.fbmod": struct.pack("<i", 30)},
        )
        self.assertIsNone(raw)
        self.assertEqual(src, "")
        self.assertEqual(len(resolver.warnings), 1)

    def test_batch_rules_priority_and_incremental_reexport(self) -> None:
        stock = _build_three_float_ebx(100.0, 1.0, 1.0)
        mod_a = _build_three_float_ebx(500.0, 1.25, 0.5)
        mod_b = _build_three_float_ebx(5000.0, 1.5, 0.1)
        mods = ["ClassBuff.fbmod", "EliteArmor5000.fbmod"]
        asset = "gameplay/soldiers/elite_sentry"

        # Batch rule picks EliteArmor5000 for *Health*|*Armor*, ClassBuff for everything else
        # Explicit item overrides MoveSpeed to custom 1.35 (explicit > batch_rule)
        manifest = DecisionManifest(
            mods=mods,
            batch_rules=[
                BatchRule(asset_glob="gameplay/soldiers/*elite*", field_glob="*Health*|*Armor*", choice="EliteArmor5000.fbmod"),
                BatchRule(asset_glob="gameplay/soldiers/*", choice="ClassBuff.fbmod"),
            ],
            field_decisions=[
                # Explicit override beats batch rule
                DecisionCollector(mods=mods).add_field_conflict(
                    asset=asset,
                    class_name="VeniceSoldierHealthModuleData",
                    field_name="MoveSpeed",
                    field_type=FTYPE_FLOAT32,
                    base_raw=struct.pack("<f", 1.0),
                    mod_raws={"ClassBuff.fbmod": struct.pack("<f", 1.25), "EliteArmor5000.fbmod": struct.pack("<f", 1.5)},
                ),
            ],
        )
        manifest.field_decisions[0].choice = {"custom": 1.35}

        resolver = FieldDecisionResolver(manifest)
        merged, stats = try_three_way_merge_ebx(
            stock,
            [mod_a, mod_b],
            asset_name=asset,
            mod_names=mods,
            decision_resolver=resolver,
        )
        self.assertIsNotNone(merged)
        self.assertEqual(stats["decisions_applied"], 3)
        hp, spd, arm = struct.unpack_from("<fff", parse_ebx(merged)["objs"], 16)
        self.assertAlmostEqual(hp, 5000.0, places=4)   # from batch_rule #1
        self.assertAlmostEqual(spd, 1.35, places=4)    # from explicit custom override
        self.assertAlmostEqual(arm, 0.1, places=4)     # from batch_rule #1

        # Incremental re-export preserves batch_rules and kept choices, puts new conflicts first
        collector2 = DecisionCollector(mods=mods)
        collector2.add_field_conflict(
            asset=asset,
            class_name="VeniceSoldierHealthModuleData",
            field_name="MoveSpeed",
            field_type=FTYPE_FLOAT32,
            base_raw=struct.pack("<f", 1.0),
            mod_raws={"ClassBuff.fbmod": struct.pack("<f", 1.25), "EliteArmor5000.fbmod": struct.pack("<f", 1.5)},
        )
        collector2.add_field_conflict(
            asset=asset,
            class_name="VeniceSoldierHealthModuleData",
            field_name="MaxHealth",
            field_type=FTYPE_FLOAT32,
            base_raw=struct.pack("<f", 100.0),
            mod_raws={"ClassBuff.fbmod": struct.pack("<f", 500.0), "EliteArmor5000.fbmod": struct.pack("<f", 5000.0)},
        )
        reexported = collector2.build_manifest(previous=manifest)
        self.assertEqual(len(reexported.batch_rules), 2)
        self.assertEqual(reexported.field_decisions[0].field_name, "MaxHealth")
        self.assertEqual(reexported.field_decisions[0].status, "new")
        self.assertEqual(reexported.field_decisions[1].field_name, "MoveSpeed")
        self.assertEqual(reexported.field_decisions[1].status, "kept")
        self.assertEqual(reexported.field_decisions[1].choice, {"custom": 1.35})
        groups = reexported.summary_by_group()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["field_count"], 2)

    def test_scalar_codec_roundtrip(self) -> None:
        raw = EbxScalarCodec.encode(FTYPE_INT32, -42, expected_len=4)
        self.assertEqual(EbxScalarCodec.decode(FTYPE_INT32, raw), -42)
        raw_hex = EbxScalarCodec.encode(99, {"hex": "deadbeef"}, expected_len=4)
        self.assertEqual(EbxScalarCodec.decode(99, raw_hex), {"hex": "deadbeef"})


if __name__ == "__main__":
    unittest.main()
