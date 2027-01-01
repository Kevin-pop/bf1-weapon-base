"""Unit tests for Parameter Workshop (param_tuner) loading, reachability, ROF, and folding."""
import json
import struct
import tempfile
import unittest
import uuid
from pathlib import Path

from split_mod_helpers import _djb2
from split_mod_core import param_tuner as pt


def _pack_ebx_v2(
    *,
    names: list[str],
    fields_spec: list[tuple[str, int, int, int]],
    classes_spec: list[tuple[str, int, int, int, int]],
    inst_descs: list[tuple[int, int]],
    objs: bytes,
    arrays_meta: list[tuple[int, int, int]] | None = None,
    arrays_data: bytes = b"",
    imports: list[bytes] | None = None,
    exported_groups: int = 1,
    file_guid: bytes | None = None,
) -> bytes:
    """Assemble a valid Frostbite EBX v2 binary compatible with parse_ebx / walk_ebx_instances."""
    imps = imports or []
    arrs = arrays_meta or []
    fg = file_guid or uuid.uuid4().bytes_le
    assert len(fg) == 16

    # Type-name table (null-terminated ASCII strings right after imports)
    type_names = bytearray()
    seen: set[str] = set()
    for nm in names:
        if nm not in seen:
            seen.add(nm)
            type_names.extend(nm.encode("ascii") + b"\x00")
    while len(type_names) % 16:
        type_names.append(0)

    f_des = bytearray()
    for fname, ftype, fcls, foff in fields_spec:
        f_des += struct.pack("<IHHII", _djb2(fname), ftype, fcls, foff, 0)

    c_des = bytearray()
    for cname, fstart, fcnt, calign, csz in classes_spec:
        c_des += struct.pack("<IIBBHHH", _djb2(cname), fstart, fcnt, calign, 0x0020, csz, 0)

    i_des = bytearray()
    for ci, cnt in inst_descs:
        i_des += struct.pack("<HH", ci, cnt)

    meta = bytearray(64)
    for im in imps:
        assert len(im) == 32
        meta += im
    meta += type_names
    meta += f_des
    meta += c_des
    meta += i_des
    while len(meta) % 16:
        meta.append(0)
    for off, cnt, typ in arrs:
        meta += struct.pack("<III", off, cnt, typ)
    while len(meta) % 16:
        meta.append(0)

    start = len(meta)
    strs = b"\x00" * 16  # empty string table (16-byte aligned)
    objs_padded = bytearray(objs)
    while len(objs_padded) % 16:
        objs_padded.append(0)
    payload = strs + bytes(objs_padded) + arrays_data
    size = len(payload)

    struct.pack_into("<4I", meta, 0, 0x0FB2D1CE, start, size, len(imps))
    struct.pack_into(
        "<6H",
        meta,
        16,
        len(inst_descs),
        exported_groups,
        len(inst_descs),
        len(classes_spec),
        len(fields_spec),
        len(type_names),
    )
    struct.pack_into("<3I", meta, 28, len(strs), len(arrs), len(objs_padded))
    meta[40:56] = fg
    return bytes(meta) + payload


def _build_minimal_root_ebx(
    root_class: str,
    *,
    file_guid: bytes | None = None,
    imports: list[bytes] | None = None,
) -> bytes:
    """Build a minimal valid EBX with a single instance of `root_class`."""
    # Exported instance: 16B GUID + (sz - 8) = 8B body
    objs = uuid.uuid4().bytes_le + b"\x00" * 8
    return _pack_ebx_v2(
        names=[root_class],
        fields_spec=[],
        classes_spec=[(root_class, 0, 0, 4, 16)],
        inst_descs=[(0, 1)],
        objs=objs,
        imports=imports,
        exported_groups=1,
        file_guid=file_guid,
    )


def _build_synthetic_weapon_ebx(
    *,
    base_rof: float,
    base_fire_logic_type: int,
    base_bolt_delay: float = 0.0,
    base_bolt_time: float = 0.0,
    base_mag_cap: int = 30,
    sp_rof: float | None = None,
    orphan_rof: float | None = None,
    inf_ammo_rof: float | None = None,
) -> bytes:
    """Build a valid EBX with SoldierWeaponData, WeaponFiringData, FiringFunctionData, and optional SP/orphan/dummy FFDs."""
    # Field type encodings matching param_tuner._walk_instance_scalars:
    # kind = (ftype >> 4) & 31:
    #   2 = Struct, 3 = Pointer (4B), 4 = Array (4B), 13 = Int32, 19 = Float32, 21 = Guid (16B)
    FT_STRUCT = 2 << 4
    FT_PTR = 3 << 4
    FT_ARR = 4 << 4
    FT_INT32 = 13 << 4
    FT_FLOAT = 19 << 4
    FT_GUID = 21 << 4

    # Remember: top-level class instances have an implicit 8-byte header in Frostbite EBX (`fbase = pos - 8`),
    # so top-level class fields start at offset 8 and class size = 8 + payload_bytes.
    # Structs (embedded inside classes or arrays) start at offset 0.
    fields_spec = [
        # cls 0: BoltActionData (struct, sz=8)
        ("BoltActionDelay", FT_FLOAT, 0, 0),
        ("BoltActionTime", FT_FLOAT, 0, 4),
        # cls 1: FireLogicData (struct, sz=16)
        ("FireLogicType", FT_INT32, 0, 0),
        ("RateOfFire", FT_FLOAT, 0, 4),
        ("BoltAction", FT_STRUCT, 0, 8),
        # cls 2: AmmoConfigData (struct, sz=4)
        ("MagazineCapacity", FT_INT32, 0, 0),
        # cls 3: FiringFunctionData (class, sz=8+20=28)
        ("FireLogic", FT_STRUCT, 1, 8),
        ("Ammo", FT_STRUCT, 2, 24),
        # cls 4: WeaponFiringData (class, sz=8+4=12)
        ("PrimaryFire", FT_PTR, 0, 8),
        # cls 5: WeaponFiringDataModifier (class, sz=8+4=12)
        ("WeaponFiring", FT_PTR, 0, 8),
        # cls 6: PtrArrayWrapper (array elem struct, sz=4)
        ("member", FT_PTR, 0, 0),
        # cls 7: WeaponModifierDataEntry (struct, sz=20)
        ("UnlockAssetGuid", FT_GUID, 0, 0),
        ("Modifiers", FT_ARR, 6, 16),
        # cls 8: WmdArrayWrapper (array elem struct, sz=20)
        ("member", FT_STRUCT, 7, 0),
        # cls 9: SoldierWeaponData (class, sz=8+8=16)
        ("WeaponFiring", FT_PTR, 0, 8),
        ("WeaponModifierData", FT_ARR, 8, 12),
    ]
    classes_spec = [
        ("BoltActionData", 0, 2, 4, 8),
        ("FireLogicData", 2, 3, 4, 16),
        ("AmmoConfigData", 5, 1, 4, 4),
        ("FiringFunctionData", 6, 2, 4, 28),
        ("WeaponFiringData", 8, 1, 4, 12),
        ("WeaponFiringDataModifier", 9, 1, 4, 12),
        ("PtrArrayWrapper", 10, 1, 4, 4),
        ("WeaponModifierDataEntry", 11, 2, 4, 20),
        ("WmdArrayWrapper", 13, 1, 4, 20),
        ("SoldierWeaponData", 14, 2, 4, 16),
    ]
    all_names = [f[0] for f in fields_spec] + [c[0] for c in classes_spec]

    inst_descs: list[tuple[int, int]] = []
    objs = bytearray()
    arrays_meta: list[tuple[int, int, int]] = []
    arrays_data = bytearray()

    def _add_inst(cls_idx: int, payload: bytes, *, exported: bool = False) -> int:
        idx = sum(cnt for _, cnt in inst_descs)
        inst_descs.append((cls_idx, 1))
        while len(objs) % 4:
            objs.append(0)
        if exported:
            objs.extend(uuid.uuid4().bytes_le)
        objs.extend(payload)
        return idx

    def _ffd_bytes(flt: int, rof: float, bdel: float, btime: float, mag: int) -> bytes:
        return struct.pack("<ifffi", flt, rof, bdel, btime, mag)

    has_sp = sp_rof is not None
    wmd_arr_idx = 0 if has_sp else 0xFFFFFFFF

    # idx 0: SoldierWeaponData (exported) -> WeaponFiring=ptr(2), WeaponModifierData=wmd_arr_idx
    _add_inst(9, struct.pack("<II", 2, wmd_arr_idx), exported=True)
    # idx 1: base WeaponFiringData -> PrimaryFire=ptr(3)
    _add_inst(4, struct.pack("<I", 3))
    # idx 2: base FiringFunctionData
    _add_inst(3, _ffd_bytes(base_fire_logic_type, base_rof, base_bolt_delay, base_bolt_time, base_mag_cap))

    if has_sp:
        sp_mod_idx = 3
        sp_wfd_idx = 4
        sp_ffd_idx = 5
        _add_inst(5, struct.pack("<I", sp_wfd_idx + 1))  # idx 3: WeaponFiringDataModifier
        _add_inst(4, struct.pack("<I", sp_ffd_idx + 1))  # idx 4: WeaponFiringData
        _add_inst(3, _ffd_bytes(2, float(sp_rof), 0.0, 0.0, 30))  # idx 5: SP FiringFunctionData

        sp_guid = next(g for g, n in pt._GLOBAL_KNOWN_UNLOCK_GUIDS.items() if "sp_unlock" in n.lower())
        arr0_off = 0
        arrays_data.extend(uuid.UUID(sp_guid).bytes_le + struct.pack("<I", 1))
        arr1_off = len(arrays_data)
        arrays_data.extend(struct.pack("<I", sp_mod_idx + 1))
        arrays_meta.append((arr0_off, 1, 8))  # cls 8 = WmdArrayWrapper
        arrays_meta.append((arr1_off, 1, 6))  # cls 6 = PtrArrayWrapper

    if orphan_rof is not None:
        _add_inst(3, _ffd_bytes(2, float(orphan_rof), 0.0, 0.0, 20))
    if inf_ammo_rof is not None:
        _add_inst(3, _ffd_bytes(2, float(inf_ammo_rof), 0.0, 0.0, -1))

    return _pack_ebx_v2(
        names=all_names,
        fields_spec=fields_spec,
        classes_spec=classes_spec,
        inst_descs=inst_descs,
        objs=bytes(objs),
        arrays_meta=arrays_meta,
        arrays_data=bytes(arrays_data),
        exported_groups=1,
    )


class ParamTunerPipelineTests(unittest.TestCase):
    def test_sort_mods_by_fmm_order_respects_selected_pack_and_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            m_a = root / "Alpha.fbmod"
            m_b = root / "Beta.fbmod"
            m_c = root / "Gamma.fbmod"
            m_d = root / "Delta.fbmod"
            m_txt = root / "readme.txt"
            for p in (m_a, m_b, m_c, m_d, m_txt):
                p.write_bytes(b"stub")

            cfg = root / "manager_config.json"
            cfg.write_text(json.dumps({
                "Games": {
                    "bf1": {
                        "Options": {"SelectedPack": "MyPack"},
                        "Packs": {
                            "Default": "Alpha.fbmod:True|Beta.fbmod:True",
                            "MyPack": "Gamma.fbmod:True|Alpha.fbmod:True|Beta.fbmod:False",
                        },
                    }
                }
            }), encoding="utf-8")

            # Enabled in FMM order (Gamma, Alpha) -> Disabled FMM (Beta) -> Unlisted (Delta); non-fbmod ignored
            ordered = pt._sort_mods_by_fmm_order([m_d, m_b, m_a, m_txt, m_c], config_path=cfg)
            self.assertEqual([p.name for p in ordered], ["Gamma.fbmod", "Alpha.fbmod", "Beta.fbmod", "Delta.fbmod"])

            # Missing config preserves input order cleanly
            fallback = pt._sort_mods_by_fmm_order([m_d, m_a], config_path=root / "nonexistent.json")
            self.assertEqual([p.name for p in fallback], ["Delta.fbmod", "Alpha.fbmod"])

            # Corrupt JSON preserves input order cleanly
            cfg.write_text("{broken json", encoding="utf-8")
            fallback2 = pt._sort_mods_by_fmm_order([m_b, m_a], config_path=cfg)
            self.assertEqual([p.name for p in fallback2], ["Beta.fbmod", "Alpha.fbmod"])

    def test_classify_ebx_category_and_primary_class_fallback(self) -> None:
        self.assertEqual(
            pt._classify_ebx_category("gameplay/weapons/singleaction/winchesterm1895_horse/winchesterm1895_horse"),
            "weapons",
        )
        self.assertFalse(
            pt._is_experience_tunable_asset(
                "gameplay/vehicles/vehiclespawnerprefabs/spawnerprefab", "maps_vehicles", is_from_mod=True
            )
        )
        self.assertFalse(
            pt._is_experience_tunable_asset(
                "gameplay/weapons/fieldkits/antitank", "weapons", is_from_mod=True
            )
        )

        # Custom mod paths fall back to EBX root class
        w_ebx = _build_minimal_root_ebx("SoldierWeaponData")
        b_ebx = _build_minimal_root_ebx("BulletEntityData")
        v_ebx = _build_minimal_root_ebx("VehicleEntityData")
        o_ebx = _build_minimal_root_ebx("SomeRandomAsset")
        sfx_ebx = _build_minimal_root_ebx("SoundWaveAsset")
        vfx_ebx = _build_minimal_root_ebx("EffectBlueprint")
        mesh_ebx = _build_minimal_root_ebx("RigidMeshAsset")
        unlock_ebx = _build_minimal_root_ebx("UnlockAsset")
        w_unlock_ebx = _build_minimal_root_ebx("SoldierWeaponUnlockAsset")
        self.assertEqual(pt._classify_ebx_by_primary_class(w_ebx), "weapons")
        self.assertEqual(pt._classify_ebx_by_primary_class(b_ebx), "weapons")
        self.assertEqual(pt._classify_ebx_by_primary_class(v_ebx), "maps_vehicles")
        self.assertIsNone(pt._classify_ebx_by_primary_class(o_ebx))

        # Audio/VFX/mesh/unlock/non-gameplay EBX assets must be filtered out
        self.assertFalse(pt._is_non_tunable_ebx_primary_class(w_ebx))
        self.assertFalse(pt._is_non_tunable_ebx_primary_class(v_ebx))
        self.assertTrue(pt._is_non_tunable_ebx_primary_class(sfx_ebx))
        self.assertTrue(pt._is_non_tunable_ebx_primary_class(vfx_ebx))
        self.assertTrue(pt._is_non_tunable_ebx_primary_class(mesh_ebx))
        self.assertTrue(pt._is_non_tunable_ebx_primary_class(unlock_ebx))
        self.assertTrue(pt._is_non_tunable_ebx_primary_class(w_unlock_ebx))
        self.assertTrue(pt._is_non_tunable_ebx_primary_class(o_ebx))
        self.assertFalse(
            pt._is_experience_tunable_asset(
                "gameplay/vehicles/halberstadt/a10_hit_dust", "maps_vehicles", is_from_mod=True
            )
        )
        self.assertFalse(
            pt._is_experience_tunable_asset(
                "gameplay/vehicles/halberstadt/a10_jet_rpm_high", "maps_vehicles", is_from_mod=True
            )
        )
        # Non-combat preview/ghost/dummy items must be filtered out
        self.assertFalse(
            pt._is_experience_tunable_asset(
                "gameplay/gadgets/atmine/atmine_projectile_preview", "gadgets", is_from_mod=False
            )
        )
        # Carrier-qualified & ammo-type projectiles must have distinct Chinese labels and role descriptions
        lbl_inf = pt._friendly_weapon_name("gameplay/gadgets/atgrenade/atgrenade_projectile")
        lbl_put = pt._friendly_weapon_name("gameplay/gadgets/atgrenade/atgrenade_projectile_putilov")
        desc_inf = pt._describe_asset_role("gameplay/gadgets/atgrenade/atgrenade_projectile", "gadgets")
        desc_put = pt._describe_asset_role("gameplay/gadgets/atgrenade/atgrenade_projectile_putilov", "gadgets")
        self.assertNotEqual(lbl_inf, lbl_put)
        self.assertIn("普梯洛夫", lbl_put)
        self.assertNotEqual(desc_inf, desc_put)
        self.assertIn("普梯洛夫", desc_put)

        lbl_flare = pt._friendly_weapon_name("gameplay/gadgets/flaregun/flare_projectile")
        lbl_flare_sig = pt._friendly_weapon_name("gameplay/gadgets/flaregun/flare_projectile_signal")
        self.assertNotEqual(lbl_flare, lbl_flare_sig)
        self.assertIn("信号", lbl_flare_sig)

        # Gadgets & vehicles fold their projectiles/explosions/gunsway into their parent item
        fold_map = {
            "gameplay/gadgets/flaregun/flaregun": {
                "asset": "gameplay/gadgets/flaregun/flaregun", "category": "gadgets",
                "label": "信号枪", "source": "vanilla", "source_mod": "游戏本体",
            },
            "gameplay/gadgets/flaregun/flare_projectile": {
                "asset": "gameplay/gadgets/flaregun/flare_projectile", "category": "gadgets",
                "label": lbl_flare, "source": "vanilla", "source_mod": "游戏本体",
            },
            "gameplay/gadgets/flaregun/flare_projectile_signal": {
                "asset": "gameplay/gadgets/flaregun/flare_projectile_signal", "category": "gadgets",
                "label": lbl_flare_sig, "source": "vanilla", "source_mod": "游戏本体",
            },
            "gameplay/vehicles/markv/markv": {
                "asset": "gameplay/vehicles/markv/markv", "category": "maps_vehicles",
                "label": "Mark V 巡航坦克", "source": "vanilla", "source_mod": "游戏本体",
            },
            "gameplay/vehicles/markv/markv_6pounder_explosion": {
                "asset": "gameplay/vehicles/markv/markv_6pounder_explosion", "category": "maps_vehicles",
                "label": "Mark V · 爆炸参数", "source": "vanilla", "source_mod": "游戏本体",
            },
        }
        pt._fold_weapon_companions(fold_map)
        self.assertIn("gameplay/gadgets/flaregun/flaregun", fold_map)
        self.assertNotIn("gameplay/gadgets/flaregun/flare_projectile", fold_map)
        self.assertNotIn("gameplay/gadgets/flaregun/flare_projectile_signal", fold_map)
        self.assertEqual(len(fold_map["gameplay/gadgets/flaregun/flaregun"].get("companion_assets") or []), 2)
        self.assertIn("gameplay/vehicles/markv/markv", fold_map)
        self.assertNotIn("gameplay/vehicles/markv/markv_6pounder_explosion", fold_map)
        self.assertEqual(len(fold_map["gameplay/vehicles/markv/markv"].get("companion_assets") or []), 1)

    def test_fold_weapon_bullets_by_imports(self) -> None:
        bullet_guid = uuid.uuid4().bytes_le
        bullet_raw = _build_minimal_root_ebx("BulletEntityData", file_guid=bullet_guid)
        unused_bullet_raw = _build_minimal_root_ebx("BulletEntityData")
        # Weapon imports bullet_guid twice (two different instance GUIDs) to test deduplication
        imp1 = bullet_guid + uuid.uuid4().bytes_le
        imp2 = bullet_guid + uuid.uuid4().bytes_le
        weapon_raw = _build_minimal_root_ebx("SoldierWeaponData", imports=[imp1, imp2])

        b_path = "gameplay/weapons/common/bullets/mauser792x57mm"
        b_unused = "gameplay/weapons/common/bullets/unused_round"
        w_path = "gameplay/weapons/lmgs/mg0815/mg0815"

        by_asset = {
            b_path: {
                "asset": b_path, "category": "weapons", "label": "弹药 · mauser792x57mm",
                "source": "vanilla", "source_mod": "游戏本体",
            },
            b_unused: {
                "asset": b_unused, "category": "weapons", "label": "弹药 · unused_round",
                "source": "vanilla", "source_mod": "游戏本体",
            },
            w_path: {
                "asset": w_path, "category": "weapons", "label": "MG 08/15 哨兵机枪",
                "source": "vanilla", "source_mod": "游戏本体",
            },
        }
        mod_ebx_raw = {b_path: bullet_raw, b_unused: unused_bullet_raw, w_path: weapon_raw}

        pt._fold_weapon_bullets_by_imports(by_asset, mod_ebx_raw=mod_ebx_raw)

        self.assertNotIn(b_path, by_asset)
        self.assertIn(b_unused, by_asset)
        comps = by_asset[w_path].get("companion_assets") or []
        self.assertEqual(len(comps), 1)
        self.assertEqual(comps[0]["asset"], b_path)
        self.assertEqual(comps[0]["kind"], "bullet")

    def test_resolve_playable_instances_rof_and_batch_patch_filtering(self) -> None:
        # Bolt-action rifle: dummy RateOfFire=900, BoltActionDelay=0.1, BoltActionTime=1.0
        # Effective cycle = 0.1 + 1.0 + 60/900 = 1.16667s -> 51.4 RPM
        bolt_raw = _build_synthetic_weapon_ebx(
            base_rof=900.0,
            base_fire_logic_type=1,
            base_bolt_delay=0.1,
            base_bolt_time=1.0,
            base_mag_cap=5,
            sp_rof=1200.0,
            orphan_rof=777.0,
            inf_ammo_rof=1800.0,
        )
        ebx = pt.parse_ebx(bolt_raw)
        classes, insts = pt.walk_ebx_instances(ebx)
        reach = pt._resolve_playable_weapon_instances(ebx, classes, insts)
        self.assertEqual(reach["base_ffds"], {2})
        self.assertEqual(reach["playable_ffds"], {2})
        self.assertEqual(reach["bolt_action_ffds"], {2})
        # SP modifier (3), SP FFD (5), orphan FFD (6), infinite-ammo FFD (7) are all unplayable
        self.assertTrue({3, 5, 6, 7}.issubset(reach["unplayable_insts"]))

        rofs = pt.extract_weapon_rofs(bolt_raw)
        self.assertEqual(rofs, [51.4])

        # Automatic weapon: base 500 RPM + SP 1200 RPM + orphan 777 RPM
        auto_raw = _build_synthetic_weapon_ebx(
            base_rof=500.0,
            base_fire_logic_type=2,
            base_mag_cap=47,
            sp_rof=1200.0,
            orphan_rof=777.0,
        )
        self.assertEqual(pt.extract_weapon_rofs(auto_raw), [500.0])

        # Write both into a temp base_dir and verify batch_build_field_patches
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            bolt_asset = "gameplay/weapons/rifles/gewehr98/gewehr98"
            auto_asset = "gameplay/weapons/lmgs/lewismg/lewismg"
            for asset, raw in ((bolt_asset, bolt_raw), (auto_asset, auto_raw)):
                p = bdir / (asset + ".ebx")
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(raw)

            res = pt.batch_build_field_patches(
                [bolt_asset, auto_asset],
                base_dir=bdir,
                field_path="FireLogic.RateOfFire",
                op="set",
                value=650.0,
            )
            # Bolt-action rifle skipped; auto LMG patched ONLY on its 1 playable base FFD (idx 2)
            self.assertNotIn(bolt_asset, res["asset_patches"])
            self.assertIn(auto_asset, res["asset_patches"])
            self.assertEqual(len(res["asset_patches"][auto_asset]), 1)
            self.assertEqual(res["asset_patches"][auto_asset][0]["inst_idx"], 2)
            self.assertEqual(res["asset_patches"][auto_asset][0]["value"], 650.0)

    def test_replace_import_patch_and_validation(self) -> None:
        orig_imp = bytes.fromhex("11" * 32)
        second_imp = bytes.fromhex("22" * 32)
        raw = _build_minimal_root_ebx("SoldierWeaponData", imports=[orig_imp, second_imp])
        target_hex = "0c763aabaff9f045af8ca0145f05dccc2aea8516b2ef154bb191985bdd992741"

        patched, cnt, warns = pt.apply_scalar_patches_to_ebx(raw, [
            {"op": "replace_import", "import_idx": 1, "value": target_hex},
        ])
        self.assertEqual(cnt, 1)
        self.assertEqual(warns, [])
        self.assertEqual(patched[64:96], orig_imp)
        self.assertEqual(patched[96:128], bytes.fromhex(target_hex))

        # Out-of-range import_idx and bad hex produce warnings without crashing
        patched2, cnt2, warns2 = pt.apply_scalar_patches_to_ebx(raw, [
            {"op": "replace_import", "import_idx": 9, "value": target_hex},
            {"op": "replace_import", "import_idx": 0, "value": "not-hex"},
        ])
        self.assertEqual(cnt2, 0)
        self.assertEqual(len(warns2), 2)
        self.assertEqual(patched2, raw)

    def test_validate_tuner_patches_blocks_unsafe_values(self) -> None:
        bad = pt.validate_tuner_patches({
            "gameplay/weapons/smg/mp18/mp18": [
                {"field_path": "Ammo.MagazineCapacity", "value": 0},
                {"field_path": "FireLogic.RateOfFire", "value": -10},
                {"field_path": "FireLogic.FireLogicType", "value": 9},
                {"op": "replace_import", "import_idx": 0, "value": "deadbeef"},
            ]
        })
        self.assertFalse(bad["ok"])
        self.assertEqual(len(bad["errors"]), 4)

        warn_only = pt.validate_tuner_patches({
            "gameplay/weapons/smg/mp18/mp18": [
                {"field_path": "Ammo.MagazineCapacity", "value": 300},
                {"field_path": "FireLogic.RateOfFire", "value": 3600},
                {"field_path": "FireLogic.FireLogicType", "value": 2},
                {"op": "replace_import", "import_idx": 0, "value": "0c763aabaff9f045af8ca0145f05dccc2aea8516b2ef154bb191985bdd992741"},
            ]
        })
        self.assertTrue(warn_only["ok"])
        self.assertEqual(warn_only["errors"], [])
        self.assertEqual(len(warn_only["warnings"]), 2)

    def test_inspect_weapon_quick_controls_synthetic_and_real(self) -> None:
        raw = _build_synthetic_weapon_ebx(base_rof=550.0, base_fire_logic_type=2, base_mag_cap=32)
        qc = pt.inspect_weapon_quick_controls(raw)
        self.assertIsNotNone(qc)
        assert qc is not None
        self.assertEqual(qc["inst_idx"], 2)
        self.assertEqual(qc["fields"]["Ammo.MagazineCapacity"], 32)
        self.assertEqual(qc["fields"]["FireLogic.FireLogicType"], 2)
        self.assertAlmostEqual(float(qc["fields"]["FireLogic.RateOfFire"]), 550.0, places=2)

        # If local BF1Resource cache is present, verify real Shot.ProjectileData import resolution
        martini = Path(r"D:\FrostyTool\BF1Resource\gameplay\weapons\singleaction\martinihenry\martinihenry.ebx")
        if martini.is_file():
            mqc = pt.inspect_weapon_quick_controls(martini.read_bytes())
            self.assertIsNotNone(mqc)
            assert mqc is not None
            self.assertEqual(mqc["fields"].get("Ammo.MagazineCapacity"), 1)
            self.assertIsNotNone(mqc["projectile"])
            self.assertEqual(len(mqc["projectile"]["current_hex"]), 64)

    def test_fold_weapon_companions_marks_shared_by_across_weapons(self) -> None:
        bullet_guid = uuid.uuid4().bytes_le
        bullet_raw = _build_minimal_root_ebx("BulletEntityData", file_guid=bullet_guid)
        imp = bullet_guid + uuid.uuid4().bytes_le
        w1_raw = _build_minimal_root_ebx("SoldierWeaponData", imports=[imp])
        w2_raw = _build_minimal_root_ebx("SoldierWeaponData", imports=[imp])

        b_path = "gameplay/weapons/common/bullets/shared_792"
        w1_path = "gameplay/weapons/lmgs/mg0815/mg0815"
        w2_path = "gameplay/weapons/lmgs/parabellum/parabellum"
        by_asset = {
            b_path: {"asset": b_path, "category": "weapons", "label": "弹药 · 7.92mm", "source": "vanilla", "source_mod": "游戏本体"},
            w1_path: {"asset": w1_path, "category": "weapons", "label": "MG 08/15", "source": "vanilla", "source_mod": "游戏本体"},
            w2_path: {"asset": w2_path, "category": "weapons", "label": "帕拉贝伦 MG14/17", "source": "vanilla", "source_mod": "游戏本体"},
        }
        pt._fold_weapon_companions(by_asset, mod_ebx_raw={b_path: bullet_raw, w1_path: w1_raw, w2_path: w2_raw})
        self.assertNotIn(b_path, by_asset)
        for wp in (w1_path, w2_path):
            comps = by_asset[wp].get("companion_assets") or []
            self.assertEqual(len(comps), 1)
            self.assertEqual(set(comps[0].get("shared_by") or []), {"MG 08/15", "帕拉贝伦 MG14/17"})

    def test_trilingual_glossary_classes_fields_vectors_and_overlays(self) -> None:
        from split_mod_core import param_glossary as pg

        # Built-in class & field trilingual lookups
        cls_info = pg.explain_class_i18n("HealthStateData")
        self.assertTrue(cls_info["zh"])
        self.assertTrue(cls_info["zh_tw"])
        self.assertEqual(cls_info["en"], "Health State Data")
        self.assertTrue(cls_info["desc_en"])

        # Contextual vector axis (.z under InitialSpeed)
        vec_z = pg.explain_field_i18n("Shot.InitialSpeed.z")
        self.assertIn("初速", vec_z["zh"])
        self.assertIn("velocity", (vec_z["desc_en"] + " " + vec_z["en"]).lower())
        self.assertFalse(vec_z["is_boilerplate"])

        # Engine boilerplate detection
        bp = pg.explain_field_i18n("StreamRealm")
        self.assertTrue(bp["is_boilerplate"])
        self.assertTrue(bp["zh_tw"])

        # BF1 Traditional Chinese terminology conversion
        self.assertIn("後座力", pg.to_zh_tw("后坐力"))
        self.assertIn("手榴彈", pg.to_zh_tw("手雷"))

        # External *.glossary.json overlay in Mods dir
        with tempfile.TemporaryDirectory() as td:
            ov_path = Path(td) / "steelfront.glossary.json"
            ov_path.write_text(json.dumps({
                "assets": {
                    "gameplay/vehicles/sf_custom_tank": {
                        "zh": "钢铁前线重型坦克",
                        "en": "SteelFront Heavy Tank",
                        "desc_zh": "独立新增重型装甲载具",
                        "desc_en": "Standalone heavy armored vehicle."
                    }
                }
            }, ensure_ascii=False), encoding="utf-8")
            try:
                pg.set_extra_glossary_dirs([td])
                ov = pg.explain_asset_i18n("gameplay/vehicles/sf_custom_tank")
                self.assertEqual(ov["zh"], "钢铁前线重型坦克")
                self.assertEqual(ov["en"], "SteelFront Heavy Tank")
                self.assertIn("重型裝甲載具", ov["desc_tw"])
            finally:
                pg.set_extra_glossary_dirs([])

    def test_inspect_ebx_tunable_params_mod_diff_and_capability_tags(self) -> None:
        base_raw = _build_synthetic_weapon_ebx(base_rof=500.0, base_fire_logic_type=3, base_mag_cap=30)
        mod_raw = _build_synthetic_weapon_ebx(base_rof=750.0, base_fire_logic_type=3, base_mag_cap=60)
        info = pt.inspect_ebx_tunable_params(
            mod_raw,
            "gameplay/weapons/smg/custom_mod_smg/custom_mod_smg",
            base_raw_ebx=base_raw,
        )
        # Vanilla vs Mod Diff detection
        self.assertGreaterEqual(info["mod_diff_count"], 2)
        changed_paths = {
            f["field_path"]: f.get("base_value")
            for inst in info["all_instances"]
            for f in inst["fields"]
            if f.get("mod_changed")
        }
        self.assertIn("FireLogic.RateOfFire", changed_paths)
        self.assertAlmostEqual(float(changed_paths["FireLogic.RateOfFire"]), 500.0, places=1)
        self.assertEqual(changed_paths.get("Ammo.MagazineCapacity"), 30)
        # Mod-changed fields float to the top of recommended_fields
        self.assertTrue(info["recommended_fields"][0]["mod_changed"])
        self.assertFalse(info["recommended_fields"][0]["mod_added_field"])

        # Mod-added component/fields (present in Mod EBX, absent in vanilla EBX) are marked mod_added_field=True
        minimal_base = _build_minimal_root_ebx("SoldierWeaponData")
        added_info = pt.inspect_ebx_tunable_params(
            mod_raw,
            "gameplay/weapons/smg/custom_mod_smg/custom_mod_smg",
            base_raw_ebx=minimal_base,
        )
        added_fields = [
            f for inst in added_info["all_instances"]
            for f in inst["fields"]
            if f.get("mod_added_field")
        ]
        self.assertGreaterEqual(len(added_fields), 2)
        self.assertTrue(all(f.get("mod_changed") for f in added_fields))
        self.assertTrue(all("base_value" not in f for f in added_fields))
        self.assertGreaterEqual(added_info["mod_diff_count"], len(added_fields))

        # Auto-generated trilingual capability tags
        self.assertTrue(any("750 RPM" in t for t in info["capability_tags_zh"]))
        self.assertTrue(any("60 发" in t for t in info["capability_tags_zh"]))
        self.assertTrue(any("60 發" in t for t in info["capability_tags_tw"]))
        self.assertTrue(any("60 rds" in t for t in info["capability_tags_en"]))

    def test_companion_mod_promotes_parent_weapon_and_projectile_swap_counts_in_mod_diff(self) -> None:
        from split_mod_core.binary_io import encode_cas, write_fbmod_streaming

        # 1. _fold_weapon_companions promotes vanilla parent when bullet companion is Mod-modified
        bullet_guid = uuid.uuid4().bytes_le
        bullet_raw = _build_minimal_root_ebx("BulletEntityData", file_guid=bullet_guid)
        imp = bullet_guid + uuid.uuid4().bytes_le
        w_raw = _build_minimal_root_ebx("SoldierWeaponData", imports=[imp])
        b_path = "gameplay/weapons/sidearms/kolibri/kolibri_bullet"
        w_path = "gameplay/weapons/sidearms/kolibri/kolibri"
        by_asset = {
            b_path: {
                "asset": b_path,
                "category": "weapons",
                "label": "弹药 · 蜂鸟",
                "source": "mod_override",
                "source_mod": "KolibriMegaBullet.fbmod",
            },
            w_path: {
                "asset": w_path,
                "category": "weapons",
                "label": "蜂鸟手枪 (Kolibri)",
                "source": "vanilla",
                "source_mod": "游戏本体",
            },
        }
        pt._fold_weapon_companions(by_asset, mod_ebx_raw={b_path: bullet_raw, w_path: w_raw})
        self.assertNotIn(b_path, by_asset)
        self.assertEqual(by_asset[w_path]["source"], "mod_override")
        self.assertEqual(by_asset[w_path]["source_mod"], "KolibriMegaBullet.fbmod")
        self.assertTrue(by_asset[w_path].get("mod_via_companion"))

        # 2. inspect_combined_ebx_params promotes companion Mod metadata & counts Shot.ProjectileData swap in mod_diff_count
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_dir = root / "base"
            base_dir.mkdir()

            # Create vanilla weapon & companion bullet in base_dir
            base_w = _build_synthetic_weapon_ebx(base_rof=450.0, base_fire_logic_type=0, base_mag_cap=8)
            # Also build a bullet-like EBX using FiringFunctionData scalar diff (rate 450 -> 900)
            base_b = _build_synthetic_weapon_ebx(base_rof=100.0, base_fire_logic_type=0, base_mag_cap=8)
            mod_b = _build_synthetic_weapon_ebx(base_rof=999.0, base_fire_logic_type=0, base_mag_cap=8)

            w_file = base_dir / "gameplay" / "weapons" / "sidearms" / "kolibri" / "kolibri.ebx"
            b_file = base_dir / "gameplay" / "weapons" / "sidearms" / "kolibri" / "kolibri_bullet.ebx"
            w_file.parent.mkdir(parents=True, exist_ok=True)
            w_file.write_bytes(base_w)
            b_file.write_bytes(base_b)

            # Build a .fbmod that ONLY overrides the companion bullet
            mod_path = root / "KolibriMegaBullet.fbmod"
            cas_b = encode_cas(mod_b)
            write_fbmod_streaming(
                mod_path,
                profile="bf1",
                head=1,
                details=["Kolibri Mega Bullet", "Tester", "Weapons", "1.0", "Buffs Kolibri bullet.", ""],
                specs=[{
                    "kind": "ebx",
                    "name": b_path,
                    "size": len(mod_b),
                    "flags": 0,
                    "handler": 0,
                    "sha1": b"\x01" * 20,
                    "payload_bytes": cas_b,
                }],
            )

            info = pt.inspect_combined_ebx_params(
                w_path,
                base_dir=base_dir,
                mod_paths=[mod_path],
                companion_assets=[{"asset": b_path, "kind": "bullet"}],
            )
            self.assertEqual(info["source_mod"], "KolibriMegaBullet.fbmod")
            self.assertTrue(info.get("mod_via_companion"))
            self.assertIsNotNone(info.get("source_mod_meta"))
            self.assertEqual(info["source_mod_meta"]["title"], "Kolibri Mega Bullet")
            self.assertGreaterEqual(info["mod_diff_count"], 1)
            self.assertGreaterEqual(info["companion_groups"][0]["mod_diff_count"], 1)

            # 3. Verify Shot.ProjectileData import swap counts in mod_diff_count (if real Martini EBX present)
            martini = Path(r"D:\FrostyTool\BF1Resource\gameplay\weapons\singleaction\martinihenry\martinihenry.ebx")
            if martini.is_file():
                m_base = martini.read_bytes()
                mqc = pt.inspect_weapon_quick_controls(m_base)
                self.assertIsNotNone(mqc)
                assert mqc is not None and mqc.get("projectile") is not None
                imp_idx = int(mqc["projectile"]["import_idx"])
                new_hex = pt._PROJECTILE_SWAP_CATALOG[0]["id"]
                if new_hex.lower() == str(mqc["projectile"]["current_hex"]).lower():
                    new_hex = pt._PROJECTILE_SWAP_CATALOG[1]["id"]
                m_mod, cnt, _ = pt.apply_scalar_patches_to_ebx(
                    m_base, [{"op": "replace_import", "import_idx": imp_idx, "value": new_hex}]
                )
                self.assertEqual(cnt, 1)
                swap_mod_path = root / "MartiniSwap.fbmod"
                m_asset = "gameplay/weapons/singleaction/martinihenry/martinihenry"
                write_fbmod_streaming(
                    swap_mod_path,
                    profile="bf1",
                    head=1,
                    details=["Martini Swap", "Tester", "Weapons", "1.0", "Swaps projectile.", ""],
                    specs=[{
                        "kind": "ebx",
                        "name": m_asset,
                        "size": len(m_mod),
                        "flags": 0,
                        "handler": 0,
                        "sha1": b"\x02" * 20,
                        "payload_bytes": encode_cas(m_mod),
                    }],
                )
                m_info = pt.inspect_combined_ebx_params(
                    m_asset,
                    base_dir=Path(r"D:\FrostyTool\BF1Resource"),
                    mod_paths=[swap_mod_path],
                )
                self.assertTrue(m_info["quick_controls"]["projectile"].get("mod_changed"))
                self.assertGreaterEqual(m_info["mod_diff_count"], 1)

    def test_fold_vehicle_companions_and_sub_groups(self) -> None:
        ft17_bp = "gameplay/vehicles/fra_renault-ft17/fra_renault-ft17"
        ft17_gun = "gameplay/vehicles/common/weapondata/fra_ft-17_37mm_ca_firing"
        ft17_lmg = "gameplay/vehicles/common/weapondata/lmg_firing_ft-17"
        clii_bp = "gameplay/vehicles/ger_halberstadt_clii/ger_halberstadt_clii"
        clii_bomb = "gameplay/vehicles/ger_halberstadt_clii/a10_bomb"
        clii_dmg = "gameplay/vehicles/ger_halberstadt_clii/a10_damage"
        map_sw = "levels/mp/mp_amiens/mp_amiens"

        by_asset = {
            ft17_bp: {"asset": ft17_bp, "category": "maps_vehicles", "label": "FT-17 轻型坦克", "source": "vanilla", "source_mod": "游戏本体"},
            ft17_gun: {"asset": ft17_gun, "category": "maps_vehicles", "label": "FT-17 37mm", "source": "mod_override", "source_mod": "TankMod.fbmod"},
            ft17_lmg: {"asset": ft17_lmg, "category": "maps_vehicles", "label": "FT-17 机枪", "source": "vanilla", "source_mod": "游戏本体"},
            clii_bp: {"asset": clii_bp, "category": "maps_vehicles", "label": "哈尔伯施塔特 CL.II 攻击机", "source": "vanilla", "source_mod": "游戏本体"},
            clii_bomb: {"asset": clii_bomb, "category": "maps_vehicles", "label": "A10 炸弹", "source": "mod_added", "source_mod": "A10Mod.fbmod"},
            clii_dmg: {"asset": clii_dmg, "category": "maps_vehicles", "label": "A10 伤害", "source": "mod_added", "source_mod": "A10Mod.fbmod"},
            map_sw: {"asset": map_sw, "category": "maps_vehicles", "label": "亚眠", "source": "vanilla", "source_mod": "游戏本体"},
        }
        raw_map = {
            ft17_bp: _build_minimal_root_ebx("VehicleBlueprint"),
            ft17_gun: _build_minimal_root_ebx("WeaponFiringDataAsset"),
            ft17_lmg: _build_minimal_root_ebx("WeaponFiringDataAsset"),
            clii_bp: _build_minimal_root_ebx("VehicleBlueprint"),
            clii_bomb: _build_minimal_root_ebx("ProjectileBlueprint"),
            clii_dmg: _build_minimal_root_ebx("ObjectBlueprint"),
            map_sw: _build_minimal_root_ebx("SubWorldData"),
        }
        pt._fold_weapon_companions(by_asset, mod_ebx_raw=raw_map)

        # Only canonical vehicle parents + map remain at top level
        self.assertEqual(set(by_asset.keys()), {ft17_bp, clii_bp, map_sw})
        # FT-17 folded both common/weapondata firing files and was promoted to mod_override
        ft17_comps = {c["asset"]: c["kind"] for c in by_asset[ft17_bp]["companion_assets"]}
        self.assertEqual(ft17_comps, {ft17_gun: "veh_weapon", ft17_lmg: "veh_weapon"})
        self.assertEqual(by_asset[ft17_bp]["source"], "mod_override")
        self.assertEqual(by_asset[ft17_bp]["source_mod"], "TankMod.fbmod")
        self.assertEqual(by_asset[ft17_bp]["sub_group"], "land")
        # CL.II folded same-folder mod-added a10_bomb + a10_damage and was promoted
        clii_comps = {c["asset"]: c["kind"] for c in by_asset[clii_bp]["companion_assets"]}
        self.assertEqual(clii_comps, {clii_bomb: "bullet", clii_dmg: "bullet"})
        self.assertEqual(by_asset[clii_bp]["source"], "mod_override")
        self.assertEqual(by_asset[clii_bp]["source_mod"], "A10Mod.fbmod")
        self.assertEqual(by_asset[clii_bp]["sub_group"], "air")
        # Map stays untouched as sub_group="map"
        self.assertEqual(by_asset[map_sw]["sub_group"], "map")


if __name__ == "__main__":
    unittest.main()
