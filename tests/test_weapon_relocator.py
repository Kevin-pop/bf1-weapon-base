"""Unit tests for BF1 Weapon Standalone Relocation ("武器转独立包")."""
from __future__ import annotations

import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
TOOLS_DIR = TESTS_DIR.parent / "plugin" / "BF1WeaponBase" / "tools"
for _p in (str(TESTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from split_mod_core import binary_io as bio  # noqa: E402
from split_mod_core import ebx_codec as ec  # noqa: E402
from split_mod_core import weapon_relocator as wr  # noqa: E402
from test_param_tuner import _pack_ebx_v2  # noqa: E402


def _build_minimal_ebx(
    root_class: str,
    *,
    file_guid: bytes | None = None,
    imports: list[bytes] | None = None,
    extra_payload: bytes = b"",
) -> bytes:
    """Construct a minimal valid EBX v2 binary with 1 exported root instance."""
    inst_guid = uuid.uuid4().bytes_le
    # align=16: exported GUID is 16 bytes right before fbase, instance body size = 16 + len(extra_payload)
    body = b"\x00" * 16 + extra_payload
    if len(body) % 16:
        body += b"\x00" * (16 - (len(body) % 16))
    objs = inst_guid + body
    raw = _pack_ebx_v2(
        names=[root_class],
        fields_spec=[],
        classes_spec=[(root_class, 0, 0, 16, len(body))],
        inst_descs=[(0, 1)],
        objs=objs,
        imports=imports,
        exported_groups=1,
        file_guid=file_guid,
    )
    p = ec.parse_ebx(raw)
    ec.walk_ebx_instances(p)
    return raw


class _InMemoryReader:
    def __init__(self, records: list[dict], payloads: dict[str, bytes]) -> None:
        self.records = records
        self._payloads = payloads

    def read_unpacked(self, rec: dict) -> bytes:
        return self._payloads[rec["name"]]


class WeaponRelocatorTests(unittest.TestCase):
    def test_analyze_relocate_audit_and_write_fbmod(self) -> None:
        bullet_fg = uuid.uuid4().bytes_le
        bullet_raw = _build_minimal_ebx("BulletEntityData", file_guid=bullet_fg)

        mesh_fg = uuid.uuid4().bytes_le
        mesh_raw = _build_minimal_ebx("SkinnedMeshAsset", file_guid=mesh_fg)

        audio_chunk_uuid = uuid.uuid4()
        audio_chunk_le = audio_chunk_uuid.bytes_le
        snd_fg = uuid.uuid4().bytes_le
        snd_raw = _build_minimal_ebx("SoundWaveAsset", file_guid=snd_fg, extra_payload=audio_chunk_le)

        bp_fg = uuid.uuid4().bytes_le
        bp_raw = _build_minimal_ebx(
            "SoldierWeaponBlueprint",
            file_guid=bp_fg,
            imports=[
                bullet_fg + uuid.uuid4().bytes_le,
                mesh_fg + uuid.uuid4().bytes_le,
                snd_fg + uuid.uuid4().bytes_le,
            ],
        )

        shared_kit_raw = _build_minimal_ebx("VeniceSoldierCustomizationAsset")

        chunk_uuid = uuid.uuid4()
        chunk_le = chunk_uuid.bytes_le
        res_payload = b"MESH_HEADER_" + chunk_le + b"_TAIL"
        old_rid = 0x1122334455667788
        res_extra = struct.pack("<IQI", 0xABCD0001, old_rid, 0)

        bp_name = "gameplay/weapons/smg/mp18/mp18"
        mesh_name = "gameplay/weapons/smg/mp18/mp18_mesh1p_mesh"
        snd_name = "gameplay/weapons/smg/mp18/mp18_fire_wave"
        bullet_name = "gameplay/weapons/common/bullets/9x19mm_mp18"
        kit_name = "gameplay/kits/mpassault"
        chunk_name = str(chunk_uuid)
        audio_chunk_name = str(audio_chunk_uuid)

        records = [
            {"kind": "ebx", "name": bp_name, "flags": 0, "extra_bytes": b""},
            {"kind": "ebx", "name": mesh_name, "flags": 0, "extra_bytes": b""},
            {"kind": "ebx", "name": snd_name, "flags": 0, "extra_bytes": b""},
            {"kind": "ebx", "name": bullet_name, "flags": 0, "extra_bytes": b""},
            {"kind": "ebx", "name": kit_name, "flags": 0, "extra_bytes": b""},
            {"kind": "res", "name": mesh_name, "flags": 0, "res_type": 0xABCD0001, "res_rid": old_rid, "extra_bytes": res_extra},
            {"kind": "chunk", "name": chunk_name, "flags": 0, "extra_bytes": b"\x00" * 24},
            {"kind": "chunk", "name": audio_chunk_name, "flags": 0, "extra_bytes": b"\x00" * 24},
        ]
        payloads = {
            bp_name: bp_raw,
            mesh_name: mesh_raw,
            snd_name: snd_raw,
            bullet_name: bullet_raw,
            kit_name: shared_kit_raw,
            chunk_name: b"CHUNK_BYTES_PAYLOAD",
            audio_chunk_name: b"AUDIO_CHUNK_PAYLOAD",
        }
        # Give RES its own payload via key override
        class _Reader(_InMemoryReader):
            def read_unpacked(self, rec: dict) -> bytes:
                if rec["kind"] == "res":
                    return res_payload
                return super().read_unpacked(rec)

        reader = _Reader(records, payloads)
        rel = wr.WeaponRelocator()

        subgraphs = rel.analyze(reader)
        self.assertEqual(len(subgraphs), 1)
        sg = subgraphs[0]
        self.assertEqual(sg.weapon_key, "mp18")
        self.assertEqual(sg.weapon_class, "smg")
        self.assertEqual(sg.blueprint_name, bp_name)
        # BFS pulled in cross-folder bullet dependency, while excluding shared kit table
        ebx_names = {r["name"] for r in sg.ebx_records}
        self.assertEqual(ebx_names, {bp_name, mesh_name, snd_name, bullet_name})
        self.assertEqual(len(sg.res_records), 1)
        self.assertEqual(len(sg.chunk_records), 2)
        self.assertIn(audio_chunk_name.lower(), sg.audio_chunk_names)
        self.assertIn(kit_name, sg.shared_non_relocated)

        plan = rel.build_plan(reader, sg, "mp18_tactical")
        self.assertEqual(plan.new_blueprint_name, "gameplay/weapons/standalone/mp18_tactical/mp18_tactical")
        self.assertEqual(plan.path_map[mesh_name], "gameplay/weapons/standalone/mp18_tactical/mp18_tactical_mesh1p_mesh")
        self.assertEqual(plan.path_map[bullet_name], "gameplay/weapons/standalone/mp18_tactical/deps/common/bullets/9x19mm_mp18")
        # Pitfall I2: new RES RID must have low bit = 1
        self.assertEqual(plan.res_rid_map[old_rid] & 1, 1)

        res = rel.relocate(reader, sg, plan)
        self.assertTrue(res.audit.passed, f"Audit violations: {res.audit.violations}")
        self.assertEqual(res.audit.relocated_ebx_count, 4)
        self.assertEqual(res.audit.relocated_res_count, 1)
        self.assertEqual(res.audit.relocated_chunk_count, 2)
        self.assertEqual(res.stats["audio_chunks_registered"], 1)

        # Verify relocated blueprint imports now point to relocated bullet & mesh File GUIDs
        new_bp_rec = next(r for r in res.records if r.kind == "ebx" and r.new_name == plan.new_blueprint_name)
        bp_parsed = ec.parse_ebx(new_bp_rec.payload)
        imp_fgs = {imp[:16] for imp in bp_parsed["imports"]}
        self.assertIn(plan.file_guid_map[bullet_fg], imp_fgs)
        self.assertIn(plan.file_guid_map[mesh_fg], imp_fgs)

        # Verify RES payload chunk GUID was remapped and RES RID is odd (I2)
        new_res_rec = next(r for r in res.records if r.kind == "res")
        self.assertIn(plan.chunk_guid_map[chunk_le], new_res_rec.payload)
        self.assertNotIn(chunk_le, new_res_rec.payload)
        self.assertEqual(new_res_rec.res_rid & 1, 1)

        # Pitfall F1: SoundWaveAsset chunk must carry 0x5c4c462d chunks bundle hash
        audio_rec = next(r for r in res.records if r.kind == "chunk" and r.old_name == audio_chunk_name.lower())
        self.assertIn(wr.CHUNKS_BUNDLE_HASH, audio_rec.bundles)

        # Write standalone .fbmod and round-trip verify with FbmodReader (including Pitfall I1 ASCII title)
        mounter = wr.WeaponRegistryMounter()
        with tempfile.TemporaryDirectory() as td:
            out_fbmod = Path(td) / "mp18_tactical.fbmod"
            info = mounter.write_standalone_fbmod(res, out_fbmod, title="MP18 战术版 (Standalone)")
            self.assertTrue(out_fbmod.is_file())
            self.assertTrue(info["audit_passed"])
            self.assertTrue(info["rid_odd_ok"])
            self.assertEqual(info["audio_chunks_registered"], 1)
            self.assertEqual(info["shuffled_ebx"], [])
            # Pitfall I1: internal .fbmod title must be strictly ASCII
            self.assertTrue(all(32 <= ord(c) <= 126 for c in info["mod_title"]))
            # 5 mandatory embeds + 1 bundle + 4 ebx + 1 res + 2 chunks = 13 records
            self.assertEqual(info["records"], 13)
            verify_reader = bio.FbmodReader(out_fbmod)
            self.assertEqual(verify_reader.head, bio.BF1_STOCK_HEAD)
            self.assertEqual(
                [(r["kind"], r["name"], r["index"]) for r in verify_reader.records[:5]],
                [
                    ("embed", "Icon", -1),
                    ("embed", "Screenshot0", -1),
                    ("embed", "Screenshot1", -1),
                    ("embed", "Screenshot2", -1),
                    ("embed", "Screenshot3", -1),
                ],
            )
            kinds = [r["kind"] for r in verify_reader.records]
            self.assertEqual(kinds.count("embed"), 5)
            self.assertEqual(kinds.count("bundle"), 1)
            self.assertEqual(kinds.count("ebx"), 4)
            self.assertEqual(kinds.count("res"), 1)
            self.assertEqual(kinds.count("chunk"), 2)
            # Confirm F1 bundle hash persisted in written .fbmod chunk record
            written_audio = next(r for r in verify_reader.records if r["kind"] == "chunk" and r["name"].lower() == audio_rec.new_name.lower())
            self.assertIn(wr.CHUNKS_BUNDLE_HASH, written_audio["bundles"])

    def test_detect_res_only_mesh_weapons(self) -> None:
        """Pure-RES weapon mesh mods (0 EBX) should be surfaced by detect_res_only_mesh_weapons."""
        class _ResOnlyReader:
            records = [
                {
                    "kind": "res",
                    "name": "gameplay/weapons/shotguns/remingtonm10/remingtonm10_mesh1p_mesh",
                    "res_type": 0x49B156D4,
                },
                {
                    "kind": "res",
                    "name": "gameplay/weapons/shotguns/remingtonm10/remingtonm10_mesh3p_mesh",
                    "res_type": 0x49B156D4,
                },
                {
                    "kind": "res",
                    "name": "gameplay/weapons/shotguns/remingtonm10/t_remingtonm10_cs",
                    "res_type": 0x6BDE20BA,
                },
                {
                    "kind": "res",
                    "name": "gameplay/weapons/smg/mp18/t_mp18_cs",
                    "res_type": 0x6BDE20BA,
                },
            ]

        found = wr.WeaponRelocator.detect_res_only_mesh_weapons(_ResOnlyReader())
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["weapon_key"], "remingtonm10")
        self.assertEqual(found[0]["mesh_res_count"], 2)
        self.assertEqual(found[0]["texture_res_count"], 1)
        # Existing EBX-backed prefixes are skipped
        skipped = wr.WeaponRelocator.detect_res_only_mesh_weapons(
            _ResOnlyReader(),
            existing_prefixes=["gameplay/weapons/shotguns/remingtonm10/"],
        )
        self.assertEqual(skipped, [])

    def test_pure_res_meshset_relocation_updates_names_hashes_and_chunks(self) -> None:
        """_relocate_meshset_res should relocate FullName, ShortName, LOD names/hashes, and chunk GUIDs."""
        from split_mod_core import pure_res_weapon_cloner as prc

        old_cg = uuid.UUID("11111111-2222-3333-4444-555555555555").bytes_le
        new_cg = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee").bytes_le
        # Minimal synthetic MeshSet RES: header (0x80) + 1 LOD struct at 0x100 (0xA0 bytes) + 16B reloc table
        data = bytearray(0x200)
        struct.pack_into("<Q", data, 0x20, 0x100)  # lod0 pointer
        data[0x120:0x130] = old_cg  # chunk guid inside lod0
        reloc = b"\x00" * 16
        extra = bytearray(32)
        struct.pack_into("<IQIIII", extra, 0, 0x49B156D4, 0x123456789ABCDEF1, 16, len(data), 0, len(reloc))

        new_name = "gameplay/weapons/standalone/demo_gun/demo_gun_mesh1p_mesh"
        new_rid = 0x5555555555555555
        out_res, out_extra, out_hash = prc._relocate_meshset_res(
            bytes(data) + reloc,
            bytes(extra),
            new_mesh_name=new_name,
            new_rid=new_rid,
            chunk_guid_map={old_cg: new_cg},
        )
        new_dsz = struct.unpack_from("<I", out_extra, 16)[0]
        self.assertEqual(new_dsz + len(reloc), len(out_res))
        self.assertEqual(struct.unpack_from("<Q", out_extra, 4)[0], new_rid)
        self.assertIn(new_cg, out_res[:new_dsz])
        self.assertNotIn(old_cg, out_res[:new_dsz])
        full_off, short_off, name_hash = struct.unpack_from("<QQi", out_res, 0x58)
        self.assertEqual(name_hash, out_hash)
        self.assertTrue(out_res[full_off:].startswith(new_name.encode("ascii") + b"\x00"))
        self.assertTrue(out_res[short_off:].startswith(b"demo_gun_mesh1p_mesh\x00"))
        lod_dbg, lod_full, lod_short, _lod_h = struct.unpack_from("<QQQi", out_res, 0x100 + 0x80)
        self.assertTrue(out_res[lod_dbg:].startswith(f"Mesh:{new_name}_lod0".encode("ascii") + b"\x00"))
        self.assertEqual(lod_full, lod_dbg + 5)
        self.assertTrue(out_res[lod_short:].startswith(b"demo_gun_mesh1p_mesh_lod0\x00"))

    def test_pure_res_cstring_offset_and_loc_hash(self) -> None:
        from split_mod_core import pure_res_weapon_cloner as prc

        blob = b"Gameplay/Test\x00weapons/remingtonm10_1p_bpb\x00other\x00"
        self.assertEqual(prc._find_cstring_offset_ci(blob, "WEAPONS/REMINGTONM10_1P_BPB"), 14)
        self.assertIsNone(prc._find_cstring_offset_ci(blob, "weapons/missing_1p_bpb"))
        # Additive DJB2 seeded with 0xFFFFFFFF
        h = prc._loc_hash("A")
        self.assertEqual(h, ((0xFFFFFFFF * 33) + ord("A")) & 0xFFFFFFFF)


if __name__ == "__main__":
    unittest.main()
