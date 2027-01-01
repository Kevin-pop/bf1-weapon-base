"""Unit tests for `split_mod_core.vehicle_relocator` (standalone vehicle relocation)."""
from __future__ import annotations

import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any

# Support running both inside `bf1-weapon-base-pr/tests` and standalone in sandbox.
_THIS_DIR = Path(__file__).resolve().parent
_REPO_TOOLS = _THIS_DIR.parent / "plugin" / "BF1WeaponBase" / "tools"
if _REPO_TOOLS.exists() and str(_REPO_TOOLS) not in sys.path:
    sys.path.insert(0, str(_REPO_TOOLS))
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from split_mod_core.binary_io import FbmodReader
from split_mod_core.ebx_codec import _djb2, parse_ebx, walk_ebx_instances
from split_mod_core.vehicle_relocator import (
    VEHICLE_ARCHETYPE_REGISTRY,
    AttackPlaneArchetypeStrategy,
    GenericVehicleArchetypeStrategy,
    LightTankArchetypeStrategy,
    RelocatedRecord,
    VehicleRegistryMounter,
    VehicleRelocator,
)


def _pad16(buf: bytearray) -> None:
    rem = len(buf) % 16
    if rem:
        buf.extend(b"\x00" * (16 - rem))


def _build_simple_ebx(
    *,
    file_guid: bytes,
    inst_guid: bytes,
    root_class: str,
    imports: list[bytes],
    asset_path_str: str | None = None,
    res_rid: int | None = None,
) -> bytes:
    """Synthesize a valid Frosty EBX v2 asset with optional CString and ResourceRef fields."""
    names = [root_class, "Name", "MeshRes"]
    names_blob = b"\x00".join(n.encode("ascii") for n in names) + b"\x00"

    fields: list[tuple[int, int, int, int]] = []
    payload = bytearray()
    cur_off = 8

    strs = bytearray(b"\x00")
    if asset_path_str is not None:
        soff = len(strs)
        strs.extend(asset_path_str.encode("utf-8") + b"\x00")
        fields.append((_djb2("Name"), 7 << 4, 0, cur_off))
        payload.extend(struct.pack("<I", soff))
        cur_off += 4
    if res_rid is not None:
        if cur_off % 8:
            pad = 8 - (cur_off % 8)
            payload.extend(b"\x00" * pad)
            cur_off += pad
        fields.append((_djb2("MeshRes"), 23 << 4, 0, cur_off))
        payload.extend(struct.pack("<Q", res_rid))
        cur_off += 8
    if cur_off == 8:
        fields.append((_djb2("Name"), 7 << 4, 0, 8))
        payload.extend(struct.pack("<I", 0))
        cur_off = 12

    sz = cur_off
    classes = [(root_class, 0, len(fields), 4, 0, sz)]
    insts = [(0, 1)]

    objs = bytearray(inst_guid + payload)
    _pad16(objs)
    _pad16(strs)
    body = bytearray()

    des = bytearray(names_blob)
    for fh, ft, fcls, fdo in fields:
        des.extend(struct.pack("<IHHII", fh, ft, fcls, fdo, 0))
    for cname, fs, fc, align, typ, csz in classes:
        des.extend(struct.pack("<IIBBHHH", _djb2(cname), fs, fc, align, typ, csz, 0))
    for cidx, cnt in insts:
        des.extend(struct.pack("<HH", cidx, cnt))
    _pad16(des)

    pre = bytearray(64)
    for imp in imports:
        pre.extend(imp)
    pre.extend(des)
    _pad16(pre)

    struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(objs) + len(body), len(imports))
    struct.pack_into("<6H", pre, 16, len(insts), 1, 0, len(classes), len(fields), len(names_blob))
    struct.pack_into("<3I", pre, 28, len(strs), 0, len(objs))
    pre[40:56] = file_guid
    return bytes(pre + strs + objs + body)


class _FakeModReader:
    def __init__(self, records: list[dict[str, Any]], payloads: dict[tuple[str, str], bytes]) -> None:
        self.records = records
        self._payloads = payloads

    def read_unpacked(self, rec: dict[str, Any]) -> bytes:
        return self._payloads[(rec["kind"], rec["name"])]


class VehicleRelocatorTests(unittest.TestCase):
    def _make_sample_a10_mod(self) -> tuple[_FakeModReader, dict[str, Any]]:
        fg_bp = b"\x01" * 16
        ig_bp = b"\x11" * 16
        fg_mesh = b"\x02" * 16
        ig_mesh = b"\x22" * 16
        fg_missile = b"\x03" * 16
        ig_missile = b"\x33" * 16
        fg_mvdb = b"\x04" * 16
        ig_mvdb = b"\x44" * 16
        fg_nr = b"\x05" * 16
        ig_nr = b"\x55" * 16
        fg_hud = b"\x06" * 16
        ig_hud = b"\x66" * 16
        fg_stock_ext = b"\x99" * 16
        ig_stock_ext = b"\x88" * 16

        old_rid = 0x1122334455667788
        chunk_uuid = uuid.UUID("a1000000-1111-2222-3333-444455556666")

        bp_name = "gameplay/vehicles/ger_halberstadt_clii/ger_halberstadt_clii"
        mesh_name = "gameplay/vehicles/ger_halberstadt_clii/ger_halberstadt_clii_mesh"
        missile_name = "gameplay/vehicles/ger_halberstadt_clii/a10_missile"
        mvdb_name = "gameplay/blueprintbundles/vehicle_air_fighter_ger_halberstadt_clii/meshvariationdb_win32"
        nr_name = "gameplay/blueprintbundles/vehicle_air_fighter_ger_halberstadt_clii_networkregistry_win32"
        hud_name = "ui/hud/vehiclehud/vhud2seater"

        bp_ebx = _build_simple_ebx(
            file_guid=fg_bp,
            inst_guid=ig_bp,
            root_class="VehicleBlueprint",
            imports=[fg_mesh + ig_mesh, fg_missile + ig_missile, fg_stock_ext + ig_stock_ext],
            asset_path_str=bp_name,
        )
        mesh_ebx = _build_simple_ebx(
            file_guid=fg_mesh,
            inst_guid=ig_mesh,
            root_class="CompositeMeshAsset",
            imports=[fg_stock_ext + ig_stock_ext],
            asset_path_str=mesh_name,
            res_rid=old_rid,
        )
        missile_ebx = _build_simple_ebx(
            file_guid=fg_missile,
            inst_guid=ig_missile,
            root_class="ProjectileBlueprint",
            imports=[],
            asset_path_str=missile_name,
        )
        mvdb_ebx = _build_simple_ebx(
            file_guid=fg_mvdb,
            inst_guid=ig_mvdb,
            root_class="MeshVariationDatabase",
            imports=[fg_mesh + ig_mesh],
        )
        nr_ebx = _build_simple_ebx(
            file_guid=fg_nr,
            inst_guid=ig_nr,
            root_class="NetworkRegistryAsset",
            imports=[fg_bp + ig_bp, fg_missile + ig_missile],
        )
        hud_ebx = _build_simple_ebx(
            file_guid=fg_hud,
            inst_guid=ig_hud,
            root_class="UIWidgetBlueprint",
            imports=[],
        )

        mesh_res = b"MESHSET_HDR\x00\x00\x00\x00\x00" + chunk_uuid.bytes_le + b"\xAB" * 32
        chunk_bytes = b"VERTEX_STREAM_DATA" * 8

        records = [
            {"kind": "ebx", "name": bp_name, "flags": 0x00, "size": len(bp_ebx)},
            {"kind": "ebx", "name": mesh_name, "flags": 0x00, "size": len(mesh_ebx)},
            {"kind": "ebx", "name": missile_name, "flags": 0x08, "size": len(missile_ebx)},
            {"kind": "ebx", "name": mvdb_name, "flags": 0x00, "size": len(mvdb_ebx)},
            {"kind": "ebx", "name": nr_name, "flags": 0x00, "size": len(nr_ebx)},
            {"kind": "ebx", "name": hud_name, "flags": 0x00, "size": len(hud_ebx)},
            {"kind": "res", "name": mesh_name, "flags": 0x00, "size": len(mesh_res), "res_type": 0x49B156D4, "res_rid": old_rid},
            {"kind": "chunk", "name": str(chunk_uuid), "flags": 0x08, "size": len(chunk_bytes)},
        ]
        payloads = {
            ("ebx", bp_name): bp_ebx,
            ("ebx", mesh_name): mesh_ebx,
            ("ebx", missile_name): missile_ebx,
            ("ebx", mvdb_name): mvdb_ebx,
            ("ebx", nr_name): nr_ebx,
            ("ebx", hud_name): hud_ebx,
            ("res", mesh_name): mesh_res,
            ("chunk", str(chunk_uuid)): chunk_bytes,
        }
        meta = {
            "fg_bp": fg_bp,
            "ig_bp": ig_bp,
            "fg_mesh": fg_mesh,
            "ig_mesh": ig_mesh,
            "fg_stock_ext": fg_stock_ext,
            "ig_stock_ext": ig_stock_ext,
            "old_rid": old_rid,
            "chunk_uuid": chunk_uuid,
            "bp_name": bp_name,
            "mesh_name": mesh_name,
            "hud_name": hud_name,
        }
        return _FakeModReader(records, payloads), meta

    def test_analyze_build_plan_relocate_and_audit(self) -> None:
        reader, meta = self._make_sample_a10_mod()
        relocator = VehicleRelocator()

        subgraphs = relocator.analyze(reader)
        self.assertEqual(len(subgraphs), 1)
        sg = subgraphs[0]
        self.assertEqual(sg.vehicle_key, "ger_halberstadt_clii")
        self.assertEqual(sg.archetype, "attack_plane")
        self.assertEqual(len(sg.ebx_records), 5)
        self.assertEqual(len(sg.res_records), 1)
        self.assertEqual(len(sg.chunk_records), 1)
        self.assertEqual(sg.shared_non_relocated, (meta["hud_name"],))
        self.assertTrue(sg.warnings)

        plan1 = relocator.build_plan(reader, sg, "A10-Warthog")
        plan2 = relocator.build_plan(reader, sg, "a10-warthog")
        self.assertEqual(plan1.new_slug, "a10-warthog")
        self.assertEqual(plan1.path_map, plan2.path_map)
        self.assertEqual(plan1.file_guid_map, plan2.file_guid_map)
        self.assertEqual(plan1.inst_guid_map, plan2.inst_guid_map)
        self.assertEqual(plan1.res_rid_map, plan2.res_rid_map)
        self.assertEqual(plan1.chunk_guid_map, plan2.chunk_guid_map)
        self.assertEqual(plan1.new_blueprint_name, "gameplay/vehicles/standalone/a10-warthog/a10-warthog")
        self.assertEqual(plan1.new_bundle_name, "gameplay/blueprintbundles/vehicle_air_fighter_a10-warthog")

        result = relocator.relocate(reader, sg, plan1)
        self.assertTrue(result.audit.passed, result.audit)
        self.assertEqual(result.audit.relocated_ebx_count, 5)
        self.assertEqual(result.audit.relocated_res_count, 1)
        self.assertEqual(result.audit.relocated_chunk_count, 1)
        self.assertGreaterEqual(result.stats["imports_remapped"], 5)
        self.assertGreaterEqual(result.stats["cstrings_remapped"], 3)
        self.assertEqual(result.stats["res_refs_remapped"], 1)
        self.assertEqual(result.stats["chunk_refs_remapped"], 1)

        by_new = {(r.kind, r.new_name): r for r in result.records}

        bp_rec = by_new[("ebx", plan1.new_blueprint_name)]
        bp_p = parse_ebx(bp_rec.payload)
        self.assertEqual(bp_rec.payload[40:56], plan1.file_guid_map[meta["fg_bp"]])
        self.assertEqual(bp_p["imports"][0], plan1.file_guid_map[meta["fg_mesh"]] + plan1.inst_guid_map[meta["ig_mesh"]])
        self.assertEqual(bp_p["imports"][2], meta["fg_stock_ext"] + meta["ig_stock_ext"])
        self.assertIn(plan1.new_blueprint_name.encode("utf-8") + b"\x00", bp_p["strs"])
        self.assertEqual(len(bp_p["strs"]) % 16, 0)

        new_mesh_name = "gameplay/vehicles/standalone/a10-warthog/a10-warthog_mesh"
        mesh_ebx_rec = by_new[("ebx", new_mesh_name)]
        mesh_res_rec = by_new[("res", new_mesh_name)]
        mesh_p = parse_ebx(mesh_ebx_rec.payload)
        new_rid = plan1.res_rid_map[meta["old_rid"]]
        self.assertEqual(mesh_res_rec.res_rid, new_rid)
        self.assertNotEqual(new_rid, meta["old_rid"])
        self.assertEqual(struct.unpack_from("<Q", mesh_p["objs"], 24)[0], new_rid)

        new_chunk_le = plan1.chunk_guid_map[meta["chunk_uuid"].bytes_le]
        new_chunk_str = str(uuid.UUID(bytes_le=new_chunk_le))
        self.assertIn(new_chunk_le, mesh_res_rec.payload)
        self.assertNotIn(meta["chunk_uuid"].bytes_le, mesh_res_rec.payload)
        self.assertIn(("chunk", new_chunk_str), by_new)

        self.assertEqual(result.spawn_hook_spec["archetype"], "attack_plane")
        self.assertTrue(result.spawn_hook_spec["additive_only"])
        self.assertEqual(result.spawn_hook_spec["blueprint_bundle"], plan1.new_bundle_name)

    def test_audit_catches_uppercase_and_stock_path_violations(self) -> None:
        reader, _ = self._make_sample_a10_mod()
        relocator = VehicleRelocator()
        sg = relocator.analyze(reader)[0]
        plan = relocator.build_plan(reader, sg, "a10_bad")

        bad_records = [
            RelocatedRecord(kind="ebx", old_name="x", new_name="gameplay/Vehicles/UpperCase", payload=b"", flags=0x08),
            RelocatedRecord(kind="res", old_name="y", new_name=sg.blueprint_name, payload=b"", flags=0x00),
        ]
        audit = relocator.audit_additive(plan, bad_records)
        self.assertFalse(audit.passed)
        self.assertEqual(audit.uppercase_paths, ["gameplay/Vehicles/UpperCase"])
        self.assertGreaterEqual(len(audit.violations), 2)

    def test_archetype_registry_ordering_and_resolution(self) -> None:
        names = [s.name for s in VEHICLE_ARCHETYPE_REGISTRY.strategies]
        self.assertEqual(names, ["attack_plane", "light_tank", "generic_vehicle"])
        self.assertIsInstance(
            VEHICLE_ARCHETYPE_REGISTRY.resolve("ger_halberstadt_clii", "gameplay/vehicles/ger_halberstadt_clii/ger_halberstadt_clii"),
            AttackPlaneArchetypeStrategy,
        )
        self.assertIsInstance(
            VEHICLE_ARCHETYPE_REGISTRY.resolve("fra_renault-ft17", "gameplay/vehicles/fra_renault-ft17/fra_renault-ft17"),
            LightTankArchetypeStrategy,
        )
        self.assertIsInstance(
            VEHICLE_ARCHETYPE_REGISTRY.resolve("markv_landship", "gameplay/vehicles/markv_landship/markv_landship"),
            GenericVehicleArchetypeStrategy,
        )

    def test_bfs_pulls_cross_folder_added_dependencies(self) -> None:
        fg_ft = b"\x31" * 16
        ig_ft = b"\x41" * 16
        fg_rack = b"\x32" * 16
        ig_rack = b"\x42" * 16
        fg_core = b"\x33" * 16
        ig_core = b"\x43" * 16

        ft_name = "gameplay/vehicles/fra_renault-ft17/fra_renault-ft17"
        rack_name = "gameplay/vehicles/calliope/fx/rack_fire"
        core_name = "gameplay/vehicles/calliope/fx/m8_core"

        ft_ebx = _build_simple_ebx(
            file_guid=fg_ft, inst_guid=ig_ft, root_class="VehicleBlueprint",
            imports=[fg_rack + ig_rack], asset_path_str=ft_name,
        )
        rack_ebx = _build_simple_ebx(
            file_guid=fg_rack, inst_guid=ig_rack, root_class="EffectBlueprint",
            imports=[fg_core + ig_core], asset_path_str=rack_name,
        )
        core_ebx = _build_simple_ebx(
            file_guid=fg_core, inst_guid=ig_core, root_class="EffectBlueprint",
            imports=[], asset_path_str=core_name,
        )

        reader = _FakeModReader(
            records=[
                {"kind": "ebx", "name": ft_name, "flags": 0x00, "size": len(ft_ebx)},
                {"kind": "ebx", "name": rack_name, "flags": 0x08, "size": len(rack_ebx)},
                {"kind": "ebx", "name": core_name, "flags": 0x08, "size": len(core_ebx)},
            ],
            payloads={
                ("ebx", ft_name): ft_ebx,
                ("ebx", rack_name): rack_ebx,
                ("ebx", core_name): core_ebx,
            },
        )
        relocator = VehicleRelocator()
        sgs = relocator.analyze(reader)
        self.assertEqual(len(sgs), 1)
        sg = sgs[0]
        self.assertEqual(sg.archetype, "light_tank")
        self.assertEqual({r["name"] for r in sg.ebx_records}, {ft_name, rack_name, core_name})

        plan = relocator.build_plan(reader, sg, "t34_calliope")
        self.assertEqual(
            plan.path_map[rack_name],
            "gameplay/vehicles/standalone/t34_calliope/deps/calliope/fx/rack_fire",
        )
        self.assertEqual(
            plan.path_map[core_name],
            "gameplay/vehicles/standalone/t34_calliope/deps/calliope/fx/m8_core",
        )
        res = relocator.relocate(reader, sg, plan)
        self.assertTrue(res.audit.passed, res.audit)
        self.assertEqual(res.audit.relocated_ebx_count, 3)
        self.assertEqual(res.stats["imports_remapped"], 2)

    def test_bfs_pulls_modified_subsystem_and_res_extra_bytes_chunks(self) -> None:
        fg_ft = b"\x51" * 16
        ig_ft = b"\x61" * 16
        fg_wep = b"\x52" * 16
        ig_wep = b"\x62" * 16
        fg_fx = b"\x53" * 16
        ig_fx = b"\x63" * 16

        ft_name = "gameplay/vehicles/fra_renault-ft17/fra_renault-ft17"
        wep_name = "gameplay/vehicles/common/weapondata/ft-17/fra_ft-17_37mm_he_firing"
        fx_name = "gameplay/vehicles/calliope/fx/rocket_blast"
        old_rid = 0x5566778899AABBCC
        chunk_uuid = uuid.UUID("c4110000-1111-2222-3333-444455556666")
        chunk_extra = b"\x01\x02\x03\x04" * 6

        ft_ebx = _build_simple_ebx(
            file_guid=fg_ft, inst_guid=ig_ft, root_class="VehicleBlueprint",
            imports=[fg_wep + ig_wep], asset_path_str=ft_name,
        )
        # Modified stock weapon EBX (flags=0x00) bridging to added Calliope FX EBX (flags=0x08)
        wep_ebx = _build_simple_ebx(
            file_guid=fg_wep, inst_guid=ig_wep, root_class="FiringFunctionData",
            imports=[fg_fx + ig_fx], asset_path_str=wep_name,
        )
        fx_ebx = _build_simple_ebx(
            file_guid=fg_fx, inst_guid=ig_fx, root_class="EffectBlueprint",
            imports=[], asset_path_str=fx_name, res_rid=old_rid,
        )
        # RES references chunk GUID only inside res_meta (extra_bytes[16:])
        res_meta = b"\xAA\xBB\xCC\xDD" + chunk_uuid.bytes_le + b"\xEE\xFF"
        res_extra = struct.pack("<IQI", 0x6BDE20BA, old_rid, len(res_meta)) + res_meta
        res_payload = b"RES_BODY_NO_CHUNK_GUID"
        chunk_payload = b"CALLIOPE_FX_CHUNK_DATA" * 4

        reader = _FakeModReader(
            records=[
                {"kind": "ebx", "name": ft_name, "flags": 0x00, "size": len(ft_ebx)},
                {"kind": "ebx", "name": wep_name, "flags": 0x00, "size": len(wep_ebx)},
                {"kind": "ebx", "name": fx_name, "flags": 0x08, "size": len(fx_ebx)},
                {
                    "kind": "res",
                    "name": fx_name,
                    "flags": 0x08,
                    "size": len(res_payload),
                    "res_type": 0x6BDE20BA,
                    "res_rid": old_rid,
                    "extra_bytes": res_extra,
                },
                {
                    "kind": "chunk",
                    "name": str(chunk_uuid),
                    "flags": 0x08,
                    "size": len(chunk_payload),
                    "extra_bytes": chunk_extra,
                },
            ],
            payloads={
                ("ebx", ft_name): ft_ebx,
                ("ebx", wep_name): wep_ebx,
                ("ebx", fx_name): fx_ebx,
                ("res", fx_name): res_payload,
                ("chunk", str(chunk_uuid)): chunk_payload,
            },
        )
        relocator = VehicleRelocator()
        sg = relocator.analyze(reader)[0]
        self.assertEqual({r["name"] for r in sg.ebx_records}, {ft_name, wep_name, fx_name})
        self.assertEqual(len(sg.res_records), 1)
        self.assertEqual(len(sg.chunk_records), 1)

        plan = relocator.build_plan(reader, sg, "t34_calliope")
        res = relocator.relocate(reader, sg, plan)
        self.assertTrue(res.audit.passed, res.audit)

        res_rec = next(r for r in res.records if r.kind == "res")
        new_rid = plan.res_rid_map[old_rid]
        new_cg = plan.chunk_guid_map[chunk_uuid.bytes_le]
        self.assertEqual(struct.unpack_from("<Q", res_rec.extra_bytes, 4)[0], new_rid)
        self.assertIn(new_cg, res_rec.extra_bytes[16:])
        self.assertNotIn(chunk_uuid.bytes_le, res_rec.extra_bytes[16:])

        chunk_rec = next(r for r in res.records if r.kind == "chunk")
        self.assertEqual(chunk_rec.extra_bytes, chunk_extra)

    def test_mounter_synthesizes_blueprint_bundle_and_writes_fbmod(self) -> None:
        reader, meta = self._make_sample_a10_mod()
        relocator = VehicleRelocator()
        sg = relocator.analyze(reader)[0]
        plan = relocator.build_plan(reader, sg, "a10_warthog")
        rel_res = relocator.relocate(reader, sg, plan)

        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td) / "base"
            ebx_dir = base_dir / "ebx"
            ebx_dir.mkdir(parents=True)

            # Synthetic vanilla BlueprintBundle EBX matching AttackPlaneArchetypeStrategy
            stock_bb_ebx = _build_simple_ebx(
                file_guid=b"\x77" * 16,
                inst_guid=b"\x78" * 16,
                root_class="BlueprintBundle",
                imports=[meta["fg_bp"] + meta["ig_bp"]],
            )
            bb_file = ebx_dir / "gameplay__blueprintbundles__vehicle_air_fighter_ger_halberstadt_clii.ebx"
            bb_file.write_bytes(stock_bb_ebx)

            out_fbmod = Path(td) / "a10_warthog.fbmod"
            mounter = VehicleRegistryMounter()
            mount_info = mounter.write_standalone_fbmod(
                rel_res,
                out_fbmod,
                base_dir=base_dir,
                title="A-10 Warthog Test",
                version="1.0",
            )
            self.assertTrue(mount_info["blueprint_bundle_synthesized"])
            self.assertTrue(mount_info["audit_passed"])
            self.assertEqual(mount_info["shuffled_ebx"], [])
            self.assertEqual(
                mount_info["bundle_name"],
                "win32/gameplay/blueprintbundles/vehicle_air_fighter_a10_warthog",
            )

            rd = FbmodReader(out_fbmod)
            kinds = [r["kind"] for r in rd.records]
            self.assertEqual(kinds.count("bundle"), 1)
            self.assertEqual(kinds.count("ebx"), 6)  # 5 relocated + 1 synthesized BlueprintBundle
            self.assertEqual(kinds.count("res"), 1)
            self.assertEqual(kinds.count("chunk"), 1)

            # Verify synthesized BlueprintBundle points to relocated VehicleBlueprint
            bb_rec = next(
                r for r in rd.records
                if r["kind"] == "ebx" and r["name"] == plan.new_bundle_name
            )
            bb_raw = rd.read_unpacked(bb_rec)
            bb_parsed = parse_ebx(bb_raw)
            self.assertEqual(
                bb_parsed["imports"][0],
                plan.file_guid_map[meta["fg_bp"]] + plan.inst_guid_map[meta["ig_bp"]],
            )
            self.assertNotEqual(bb_raw[40:56], b"\x77" * 16)

            # Verify every non-bundle, non-embed record is additive (flags & 0x08) and assigned to new bundle hash
            expected_hash = mount_info["bundle_hash"]
            self.assertEqual(
                [(r["kind"], r["name"], r["index"]) for r in rd.records[:5]],
                [
                    ("embed", "Icon", -1),
                    ("embed", "Screenshot0", -1),
                    ("embed", "Screenshot1", -1),
                    ("embed", "Screenshot2", -1),
                    ("embed", "Screenshot3", -1),
                ],
            )
            for rec in rd.records:
                if rec["kind"] not in ("bundle", "embed"):
                    self.assertTrue(rec["flags"] & 0x08, rec["name"])
                    self.assertIn(expected_hash, rec["bundles"])


if __name__ == "__main__":
    unittest.main()
