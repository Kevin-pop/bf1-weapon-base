"""Additive BF1WeaponBase TableHandler (H_TABLE) mounting for relocated weapons and vehicles.

Follows the donor (original) weapon/vehicle's exact stock table placement:
- Weapons: locates the donor weapon's SoldierWeaponUnlockAsset array inside each
  selected faction+class kit EBX (``gameplay/kits/<faction><class>``) and emits
  a zero-conflict ``H_TABLE`` ``refs=`` registration.
- Vehicles: locates the donor vehicle's ``BlueprintBundleReference`` row inside
  every matching ``gameplay/blueprintbundles/vehicles_*.ebx`` collection and emits
  a zero-conflict ``H_TABLE`` ``row=`` registration cloning the donor's Settings,
  Parents, and ContainsControllable flags.
"""
from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

from .constants import H_TABLE
from .ebx_codec import (
    _ebx_inst_guid,
    _get_str,
    find_base_ebx,
    parse_ebx,
    walk_ebx_instances,
)

# Stock UI faction code -> BF1 gameplay/kits/<prefix><class> prefixes
FACTION_TO_KIT_PREFIXES: dict[str, tuple[str, ...]] = {
    "ger": ("ger",),
    "gbr": ("uk", "ukg"),
    "rm": ("ukm",),
    "fra": ("fra",),
    "ahu": ("ahu",),
    "ita": ("ita",),
    "ott": ("ott", "otm"),
    "usa": ("usa",),
    "rus": ("rus",),
    "red": ("bol",),
    "whi": ("wa",),
}

ALL_STOCK_KIT_PREFIXES: tuple[str, ...] = (
    "ger", "uk", "ukg", "ukm", "fra", "ahu", "ita", "ott", "otm", "usa", "rus", "bol", "wa",
)

STOCK_CLASSES: tuple[str, ...] = (
    "assault", "medic", "support", "scout", "pilot", "tanker", "cavalry",
)

INFANTRY_CLASSES: tuple[str, ...] = ("assault", "medic", "support", "scout")

# Canonical stock unlock per class/slot used ONLY as fallback when mounting a weapon
# onto a different class than its donor (e.g. mounting an SMG onto Medic).
_CANONICAL_PRIMARY_BY_CLASS: dict[str, str] = {
    "assault": "gameplay/weapons/smg/mp18/u_mp18_wep_trench",
    "medic": "gameplay/weapons/semiauto/ceirigottim1895/u_ceirigottim1895_wep_trench",
    "support": "gameplay/weapons/lmg/lewismg/u_lewismg_wep_range",
    "scout": "gameplay/weapons/singleaction/gewehr98/u_gewehr98_wep_longrange",
    "pilot": "gameplay/weapons/vehiclekits/mauserc96autopistol/u_mauserc96autopistol",
    "tanker": "gameplay/weapons/vehiclekits/mauserc96autopistol/u_mauserc96autopistol",
}
_CANONICAL_BY_SLOT: dict[str, str] = {
    "pistol": "gameplay/weapons/sidearms/m1911/u_m1911",
    "sidearm": "gameplay/weapons/sidearms/m1911/u_m1911",
    "melee": "gameplay/gadgets/melee/boloknife/u_boloknife",
}


def make_table_handler_spec(ebx_name: str, owner: str, ops: list[str]) -> dict[str, Any]:
    """Build an additive-only Frosty v5 H_TABLE custom-handler spec (lowercase name)."""
    payload = (f"format=1\nname={owner}\n" + "\n".join(ops) + "\n").encode("utf-8")
    return {
        "kind": "ebx",
        "name": ebx_name.lower(),
        "size": len(payload),
        "flags": 0,
        "handler": H_TABLE,
        "user_data": "",
        "bundles": (),
        "extra_bytes": b"",
        "payload_bytes": payload,
    }


def merge_table_handler_specs(specs: list[dict[str, Any]], owner: str) -> list[dict[str, Any]]:
    """Merge duplicate H_TABLE specs targeting the same EBX name into one combined spec.

    Non-H_TABLE specs are preserved in order; duplicate (kind, lower_name) records are
    deduplicated while merging their bundle hash tuples.
    """
    non_table: list[dict[str, Any]] = []
    non_table_idx: dict[tuple[str, str], int] = {}
    table_ops_by_ebx: dict[str, list[str]] = {}
    table_order: list[str] = []

    for sp in specs:
        kind = str(sp.get("kind") or "")
        name_low = str(sp.get("name") or "").lower()
        if kind == "ebx" and sp.get("handler") == H_TABLE:
            raw = sp.get("payload_bytes") or b""
            lines = raw.decode("utf-8", errors="ignore").splitlines()
            if name_low not in table_ops_by_ebx:
                table_ops_by_ebx[name_low] = []
                table_order.append(name_low)
            bucket = table_ops_by_ebx[name_low]
            for ln in lines:
                s = ln.strip()
                if not s or s.startswith("format=") or s.startswith("name="):
                    continue
                if s not in bucket:
                    bucket.append(s)
            continue

        key = (kind, name_low)
        if key in non_table_idx:
            existing = non_table[non_table_idx[key]]
            old_b = tuple(existing.get("bundles") or ())
            new_b = tuple(sp.get("bundles") or ())
            if new_b:
                merged_b = list(old_b)
                for bh in new_b:
                    if bh not in merged_b:
                        merged_b.append(bh)
                existing["bundles"] = tuple(merged_b)
            continue
        non_table_idx[key] = len(non_table)
        non_table.append(dict(sp))

    for ebx_low in table_order:
        ops = table_ops_by_ebx[ebx_low]
        if ops:
            non_table.append(make_table_handler_spec(ebx_low, owner, ops))
    return non_table


def extract_ebx_root_ref(ebx_bytes: bytes) -> tuple[bytes, str] | None:
    """Return ``(file_guid + root_inst_guid, root_class_name)`` for an EBX payload."""
    if len(ebx_bytes) < 64:
        return None
    try:
        parsed = parse_ebx(ebx_bytes)
        classes, insts = walk_ebx_instances(parsed)
    except Exception:
        return None
    if not insts:
        return None
    file_guid = ebx_bytes[40:56]
    # First exported instance is the root object
    root_inst = next((it for it in insts if it[5]), insts[0])
    inst_guid = _ebx_inst_guid(parsed, classes, root_inst)
    if inst_guid is None or len(inst_guid) != 16:
        return None
    return file_guid + inst_guid, root_inst[2]


def _resolve_kit_prefixes(faction_mode: str, target_factions: list[str] | None) -> tuple[list[str], list[str]]:
    mode = (faction_mode or "all").strip().lower()
    if mode == "all" or not target_factions or target_factions == ["all"]:
        return list(ALL_STOCK_KIT_PREFIXES), []
    prefixes: list[str] = []
    custom: list[str] = []
    seen: set[str] = set()
    for code in target_factions:
        c = str(code).strip().lower()
        if not c or c == "all":
            return list(ALL_STOCK_KIT_PREFIXES), custom
        if c in FACTION_TO_KIT_PREFIXES:
            for p in FACTION_TO_KIT_PREFIXES[c]:
                if p not in seen:
                    seen.add(p)
                    prefixes.append(p)
        elif c in ALL_STOCK_KIT_PREFIXES:
            if c not in seen:
                seen.add(c)
                prefixes.append(c)
        else:
            if c not in custom:
                custom.append(c)
    return prefixes, custom


def _resolve_kit_classes(class_mode: str, target_classes: list[str] | None, weapon_class: str) -> tuple[list[str], list[str]]:
    mode = (class_mode or "all").strip().lower()
    if mode == "all" or not target_classes or target_classes == ["all"]:
        if str(weapon_class or "").lower() in ("pistol", "sidearm", "melee", "carbine"):
            return list(STOCK_CLASSES[:6]), []
        return list(INFANTRY_CLASSES), []
    classes_out: list[str] = []
    custom: list[str] = []
    seen: set[str] = set()
    for code in target_classes:
        c = str(code).strip().lower()
        if not c or c == "all":
            return list(INFANTRY_CLASSES), custom
        if c in STOCK_CLASSES:
            if c not in seen:
                seen.add(c)
                classes_out.append(c)
        else:
            if c not in custom:
                custom.append(c)
    return classes_out, custom


def _find_array_holding_file_guids(kit_parsed: dict[str, Any], target_fgs: set[bytes]) -> tuple[int, int] | None:
    if not target_fgs:
        return None
    imp_indices = {i for i, imp in enumerate(kit_parsed["imports"]) if imp[:16] in target_fgs}
    if not imp_indices:
        return None
    wanted_ptrs = {0x80000000 | i for i in imp_indices}
    for ai, (off, cnt, _typ) in enumerate(kit_parsed["arrays"]):
        if off == 0 or cnt == 0:
            continue
        vals = struct.unpack_from(f"<{cnt}I", kit_parsed["body"], off)
        if any(v in wanted_ptrs for v in vals):
            return ai, cnt
    return None


def _read_stock_file_guid(base_dir: Path, ebx_name: str) -> bytes | None:
    p = find_base_ebx(base_dir, ebx_name)
    if p is None:
        return None
    try:
        with open(p, "rb") as f:
            hdr = f.read(56)
        return hdr[40:56] if len(hdr) == 56 else None
    except Exception:
        return None


def build_weapon_kit_mount_specs(
    base_dir: Path | None,
    *,
    new_slug: str,
    weapon_class: str,
    relocated_records: list[Any],
    faction_mode: str = "all",
    target_factions: list[str] | None = None,
    class_mode: str = "follow_mod",
    target_classes: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build additive H_TABLE ``refs=`` specs mounting relocated SoldierWeaponUnlockAssets into kits."""
    prefixes, custom_factions = _resolve_kit_prefixes(faction_mode, target_factions)
    kit_classes, custom_classes = _resolve_kit_classes(class_mode, target_classes, weapon_class)

    report: dict[str, Any] = {
        "mounted_kits": [],
        "mounted_unlocks": [],
        "unmounted_custom_factions": custom_factions,
        "unmounted_custom_classes": custom_classes,
        "skipped_reason": "",
    }
    if base_dir is None or not Path(base_dir).is_dir():
        report["skipped_reason"] = "未配置原版资产对照缓存目录 (base_dir)"
        return [], report

    base_path = Path(base_dir)

    # 1. Collect relocated SoldierWeaponUnlockAsset records and their donor file_guids
    new_unlock_refs: list[bytes] = []
    donor_fgs: set[bytes] = set()
    for rec in relocated_records:
        if getattr(rec, "kind", "") != "ebx":
            continue
        extracted = extract_ebx_root_ref(rec.payload)
        if extracted is None:
            continue
        ref32, root_cls = extracted
        if root_cls != "SoldierWeaponUnlockAsset":
            continue
        new_unlock_refs.append(ref32)
        report["mounted_unlocks"].append(rec.new_name)
        old_name = getattr(rec, "old_name", "")
        if old_name:
            fg = _read_stock_file_guid(base_path, old_name)
            if fg:
                donor_fgs.add(fg)

    if not new_unlock_refs:
        report["skipped_reason"] = "未在重定位资产中找到 SoldierWeaponUnlockAsset"
        return [], report

    slot_fallback_fg: bytes | None = None
    slot_canon = _CANONICAL_BY_SLOT.get(str(weapon_class or "").lower())
    if slot_canon:
        slot_fallback_fg = _read_stock_file_guid(base_path, slot_canon)

    refs_hex = ",".join(r.hex() for r in new_unlock_refs)
    specs: list[dict[str, Any]] = []

    # 2. For each selected faction+class kit EBX, locate the donor's exact array and emit H_TABLE refs=
    for pref in prefixes:
        for cls in kit_classes:
            kit_ebx_name = f"gameplay/kits/{pref}{cls}"
            kit_file = find_base_ebx(base_path, kit_ebx_name)
            if kit_file is None:
                continue
            try:
                kit_parsed = parse_ebx(kit_file.read_bytes())
            except Exception:
                continue
            found = _find_array_holding_file_guids(kit_parsed, donor_fgs)
            if found is None and slot_fallback_fg:
                found = _find_array_holding_file_guids(kit_parsed, {slot_fallback_fg})
            if found is None:
                cls_canon = _CANONICAL_PRIMARY_BY_CLASS.get(cls)
                if cls_canon:
                    cls_fg = _read_stock_file_guid(base_path, cls_canon)
                    if cls_fg:
                        found = _find_array_holding_file_guids(kit_parsed, {cls_fg})
            if found is None:
                continue
            arr_idx, stock_cnt = found
            specs.append(
                make_table_handler_spec(
                    kit_ebx_name,
                    new_slug,
                    [f"refs={arr_idx},{stock_cnt},{refs_hex}"],
                )
            )
            report["mounted_kits"].append(kit_ebx_name)

    return specs, report


def build_vehicle_mount_specs(
    base_dir: Path | None,
    *,
    new_slug: str,
    stock_bundle_name: str,
    new_bundle_name: str,
    faction_mode: str = "follow_mod",
    target_factions: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build additive H_TABLE ``row=`` specs mounting a relocated vehicle into BlueprintBundleCollections.

    Follows the donor vehicle's exact BlueprintBundleCollection registrations
    (e.g. ``Vehicles_Pilot_Class``, ``Vehicles_Tank_Class``, ``Vehicles_Spawnable_All``),
    cloning the donor's 32-byte ``BlueprintBundleReference`` row (Settings, Parents,
    ContainsControllable) with ``Name`` repointed to ``new_bundle_name``.
    """
    _prefixes, custom_factions = _resolve_kit_prefixes(faction_mode, target_factions)
    report: dict[str, Any] = {
        "mounted_collections": [],
        "unmounted_custom_factions": custom_factions,
        "skipped_reason": "",
    }
    if base_dir is None or not Path(base_dir).is_dir():
        report["skipped_reason"] = "未配置原版资产对照缓存目录 (base_dir)"
        return [], report

    ebx_dir = Path(base_dir) / "ebx"
    if not ebx_dir.is_dir():
        report["skipped_reason"] = "原版资产缓存目录缺少 ebx 子目录"
        return [], report

    donor_low = stock_bundle_name.strip().lower()
    specs: list[dict[str, Any]] = []

    for fpath in sorted(ebx_dir.glob("gameplay__blueprintbundles__vehicles_*.ebx")):
        try:
            raw = fpath.read_bytes()
            parsed = parse_ebx(raw)
            classes, _insts = walk_ebx_instances(parsed)
        except Exception:
            continue

        # Locate the BlueprintBundleReference array (element class name == "BlueprintBundleReference", size 32)
        bb_ref_arr_type: int | None = None
        for ci, c in enumerate(classes):
            if c.get("name") == "array":
                flds = c.get("fields") or []
                if flds and flds[0][2] < len(classes) and classes[flds[0][2]].get("name") == "BlueprintBundleReference":
                    bb_ref_arr_type = ci
                    break
        if bb_ref_arr_type is None:
            continue

        matched_op: str | None = None
        for ai, (off, cnt, typ) in enumerate(parsed["arrays"]):
            if off == 0 or cnt == 0 or typ != bb_ref_arr_type:
                continue
            for j in range(cnt):
                row = parsed["body"][off + j * 32 : off + (j + 1) * 32]
                if len(row) != 32:
                    continue
                name_off = struct.unpack_from("<I", row, 0)[0]
                if name_off == 0xFFFFFFFF:
                    continue
                row_name = _get_str(parsed["strs"], name_off)
                if row_name.strip().lower() == donor_low:
                    text_ops = [f"0:{new_bundle_name}"]
                    grp_off = struct.unpack_from("<I", row, 20)[0]
                    if grp_off != 0xFFFFFFFF:
                        grp_str = _get_str(parsed["strs"], grp_off)
                        if grp_str:
                            text_ops.append(f"20:{grp_str}")
                    matched_op = f"row={ai},32,{row.hex()}," + ",".join(text_ops)
                    break
            if matched_op:
                break

        if matched_op:
            ebx_name = fpath.stem.replace("__", "/")
            specs.append(make_table_handler_spec(ebx_name, new_slug, [matched_op]))
            report["mounted_collections"].append(ebx_name)

    return specs, report
