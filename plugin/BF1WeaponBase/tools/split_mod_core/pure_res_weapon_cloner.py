"""Clone a stock BF1 weapon blueprint chain to convert 0-EBX pure-RES mesh mods into standalone weapons.

When a mod only replaces weapon MeshSet / Texture RES + Chunk records (0 EBX), there is no
weapon blueprint subgraph in the source .fbmod to relocate directly. This module dynamically
reads the stock weapon's blueprint chain from the user-configured ``base_dir`` (never hardcoded),
relocates the mod's MeshSet/Texture RES and Chunks into an isolated standalone namespace, and
wires all 7 additive BF1WeaponBase registrations so:
  1. Zero stock assets are overwritten (100% additive, coexists with stock weapon and other mods).
  2. Stock animations, sounds, optics, bayonets, and all stock weapon skins work on the new weapon.
  3. Default faction/class mounting inherits the donor stock weapon's exact kit placement.
"""
from __future__ import annotations

import collections
import struct
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .binary_io import (
    BF1_STOCK_HEAD,
    FbmodReader,
    build_derived_mod_details,
    encode_cas,
    extract_source_mod_embeds,
    write_fbmod_streaming,
)
from .constants import H_MVDB, H_TABLE, H_TEXT
from .ebx_codec import (
    _djb2,
    _ebx_inst_guid,
    _find_field_offset,
    _get_str,
    check_ebx_layout,
    find_base_ebx,
    parse_ebx,
    walk_ebx_instances,
)
from .handlers import _mvdb_entries, build_loc_reg
from .relocator_mounter import (
    ALL_STOCK_KIT_PREFIXES,
    FACTION_TO_KIT_PREFIXES,
    STOCK_CLASSES,
    build_weapon_kit_mount_specs,
    make_table_handler_spec,
    merge_table_handler_specs,
)
from .skin_relocator import (
    _THREE_P_BUNDLES,
    _THREE_P_MVDBS,
    _append_cstring,
    _build_texture_asset_ebx,
    _build_unlock_asset_ebx,
    _glob_ebx_cached,
    _merge_mvdb_and_loc_specs,
    _odd_res_rid,
    _read_ebx_fguid,
    _rebuild_ebx,
)
from .vehicle_relocator import (
    ModRecordReader,
    RelocatedRecord,
    _deterministic_guid_bytes,
    _encode_relocated_records_parallel,
    _fnv1_i32,
    _make_chunk_payload,
    _sanitize_slug,
)
from .weapon_relocator import CHUNKS_BUNDLE_HASH, _sanitize_fbmod_title

_RES_TYPE_TEXTURE = 0x6BDE20BA
_RES_TYPE_MESH = 0x49B156D4

_NS_CLONE_FILE_GUID = uuid.UUID("9c4d8a21-5b13-4f7e-9a22-0000bf400001")
_NS_CLONE_INST_GUID = uuid.UUID("9c4d8a21-5b13-4f7e-9a22-0000bf400002")
_NS_CLONE_CHUNK_GUID = uuid.UUID("9c4d8a21-5b13-4f7e-9a22-0000bf400003")

_PERSISTENCE_BUNDLES: tuple[str, ...] = (
    "win32/persistence/frontendpersistencebundle",
    "win32/persistence/mppersistencebundle",
)

_KIT_PREFIX_TO_FACTION: dict[str, str] = {}
for _fac_code, _pref_list in FACTION_TO_KIT_PREFIXES.items():
    for _p in _pref_list:
        _KIT_PREFIX_TO_FACTION[_p] = _fac_code


def _loc_hash(s: str) -> int:
    """BF1 FsUITextDatabase hash: seed=0xFFFFFFFF, additive DJB2."""
    h = 0xFFFFFFFF
    for b in s.encode("utf-8"):
        h = ((h * 33) + b) & 0xFFFFFFFF
    return h


def _get_export_ref32(ebx_bytes: bytes) -> bytes:
    e = parse_ebx(ebx_bytes)
    if e["exp"] <= 0 or len(e["objs"]) < 16:
        raise ValueError("EBX has no exported root instance")
    return bytes(ebx_bytes[40:56]) + bytes(e["objs"][0:16])


def _find_field_offset_by_name(classes: list[dict[str, Any]], ci: int, target: str) -> int | None:
    """Resolve field offset relative to instance base (do NOT add parent '$' fo)."""
    for fn, _ft, fc, fo in classes[ci].get("fields") or ():
        if fn == target:
            return fo
        if fn == "$":
            sub = _find_field_offset_by_name(classes, fc, target)
            if sub is not None:
                return sub
    return None


def _relocate_meshset_res(
    raw_res: bytes,
    extra_bytes: bytes,
    *,
    new_mesh_name: str,
    new_rid: int,
    chunk_guid_map: dict[bytes, bytes],
) -> tuple[bytes, bytes, int]:
    """Relocate MeshSet RES internal FullName/ShortName/NameHash, LOD names/hashes, and chunk GUIDs."""
    if len(extra_bytes) < 28:
        raise ValueError("MeshSet RES extra_bytes shorter than 28 bytes")
    dsz, _zero, rsz = struct.unpack_from("<III", extra_bytes, 16)
    if dsz + rsz != len(raw_res):
        raise ValueError(f"MeshSet RES size mismatch: {dsz}+{rsz} != {len(raw_res)}")

    data = bytearray(raw_res[:dsz])
    reloc = raw_res[dsz : dsz + rsz]

    for old_cg, new_cg in chunk_guid_map.items():
        pos = 0
        while True:
            hit = data.find(old_cg, pos)
            if hit < 0:
                break
            data[hit : hit + 16] = new_cg
            pos = hit + 16

    short_name = new_mesh_name.rsplit("/", 1)[-1]
    prefix_len = len(new_mesh_name) - len(short_name)
    new_name_hash = _fnv1_i32(new_mesh_name.lower())

    full_off = len(data)
    data.extend(new_mesh_name.encode("ascii") + b"\x00")
    short_off = full_off + prefix_len
    struct.pack_into("<QQi", data, 0x58, full_off, short_off, new_name_hash)

    lods = [x for x in struct.unpack_from("<6Q", data, 0x20) if x]
    for li, lp in enumerate(lods):
        lod_full = f"{new_mesh_name}_lod{li}"
        lod_debug_off = len(data)
        data.extend(f"Mesh:{lod_full}".encode("ascii") + b"\x00")
        lod_full_off = lod_debug_off + 5
        lod_short_off = lod_full_off + prefix_len
        lod_hash = _fnv1_i32(lod_full.lower())
        struct.pack_into("<QQQi", data, lp + 0x80, lod_debug_off, lod_full_off, lod_short_off, lod_hash)

    while len(data) % 16 != 0:
        data.append(0)
    new_dsz = len(data)
    new_extra = bytearray(extra_bytes)
    struct.pack_into("<Q", new_extra, 4, new_rid)
    struct.pack_into("<I", new_extra, 16, new_dsz)
    for old_cg, new_cg in chunk_guid_map.items():
        epos = 28
        while True:
            ehit = new_extra.find(old_cg, epos)
            if ehit < 0:
                break
            new_extra[ehit : ehit + 16] = new_cg
            epos = ehit + 16
    return bytes(data) + reloc, bytes(new_extra), new_name_hash


def _build_cloned_mesh_ebx(
    stock_mesh_ebx: bytes,
    *,
    new_name: str,
    new_file_guid: bytes,
    slug: str,
    scope: str,
    old_rid: int,
    new_rid: int,
    tex_fg_to_ref32: dict[bytes, bytes],
) -> tuple[bytes, bytes, dict[bytes, bytes]]:
    """Clone stock SkinnedMeshAsset EBX with new GUIDs, Name, MeshSetResource RID, and texture imports.

    Returns ``(new_ebx_bytes, new_root_ref32, old_export_ig -> new_export_ref32)``.
    """
    e = parse_ebx(stock_mesh_ebx)
    classes, insts = walk_ebx_instances(e)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])
    imports = list(e["imports"])

    ig_map: dict[bytes, bytes] = {}
    root_new_ig = b""
    for i, it in enumerate(insts):
        _idx, _ci, _cn, _off, _sz, exp = it
        if exp:
            old_ig = _ebx_inst_guid(e, classes, it)
            if old_ig is not None:
                new_ig = _deterministic_guid_bytes(_NS_CLONE_INST_GUID, f"{slug}:mesh_{scope}:inst:{i}")
                pos = objs.find(old_ig)
                if pos >= 0:
                    objs[pos : pos + 16] = new_ig
                ig_map[old_ig] = new_file_guid + new_ig
                if i == 0:
                    root_new_ig = new_ig

    r_ci, r_off = insts[0][1], insts[0][3]
    name_fo = _find_field_offset_by_name(classes, r_ci, "Name")
    if name_fo is not None:
        struct.pack_into("<I", objs, r_off + name_fo, _append_cstring(strs, new_name))
    nh_fo = _find_field_offset_by_name(classes, r_ci, "NameHash")
    if nh_fo is not None and r_off + nh_fo + 4 <= len(objs):
        struct.pack_into("<i", objs, r_off + nh_fo, _fnv1_i32(new_name.lower()))
    msr_fo = _find_field_offset_by_name(classes, r_ci, "MeshSetResource")
    if msr_fo is not None:
        got_rid = struct.unpack_from("<Q", objs, r_off + msr_fo)[0]
        if old_rid and got_rid != old_rid:
            # Fallback: scan for exact old_rid if field offset shifted
            rid_pos = objs.find(struct.pack("<Q", old_rid))
            if rid_pos >= 0:
                struct.pack_into("<Q", objs, rid_pos, new_rid)
            else:
                struct.pack_into("<Q", objs, r_off + msr_fo, new_rid)
        else:
            struct.pack_into("<Q", objs, r_off + msr_fo, new_rid)

    for idx, imp in enumerate(imports):
        repl = tex_fg_to_ref32.get(imp[:16])
        if repl is not None:
            imports[idx] = repl

    out = _rebuild_ebx(e, file_guid=new_file_guid, imports=imports, strs=strs, objs=objs)
    return out, new_file_guid + root_new_ig, ig_map


def _build_cloned_mesh3p_object_blueprint_ebx(
    stock_obj_bp_bytes: bytes,
    *,
    new_name: str,
    new_file_guid: bytes,
    slug: str,
    stock_mesh3p_fg: bytes,
    new_mesh3p_ref32: bytes,
    mesh3p_ig_map: dict[bytes, bytes],
) -> tuple[bytes, bytes]:
    """Clone stock <wkey>_mesh3p.ebx (ObjectBlueprint -> MeshProxyEntityData) to point at the cloned 3P mesh."""
    e = parse_ebx(stock_obj_bp_bytes)
    classes, insts = walk_ebx_instances(e)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])
    imports = list(e["imports"])

    root_new_ig = b""
    for i, it in enumerate(insts):
        _idx, _ci, _cn, _off, _sz, exp = it
        if exp:
            old_ig = _ebx_inst_guid(e, classes, it)
            if old_ig is not None:
                new_ig = _deterministic_guid_bytes(_NS_CLONE_INST_GUID, f"{slug}:mesh3p_bp:inst:{i}")
                pos = objs.find(old_ig)
                if pos >= 0:
                    objs[pos : pos + 16] = new_ig
                if i == 0:
                    root_new_ig = new_ig

    r_ci, r_off = insts[0][1], insts[0][3]
    name_fo = _find_field_offset_by_name(classes, r_ci, "Name")
    if name_fo is not None:
        struct.pack_into("<I", objs, r_off + name_fo, _append_cstring(strs, new_name))

    for idx, imp in enumerate(imports):
        if imp[:16] == stock_mesh3p_fg:
            old_ig = imp[16:32]
            imports[idx] = mesh3p_ig_map.get(old_ig, new_mesh3p_ref32)

    out = _rebuild_ebx(e, file_guid=new_file_guid, imports=imports, strs=strs, objs=objs)
    return out, new_file_guid + root_new_ig


def _build_cloned_weapon_blueprint_ebx(
    stock_bp_bytes: bytes,
    *,
    new_name: str,
    new_file_guid: bytes,
    slug: str,
    stock_mesh3p_fg: bytes | None,
    new_mesh3p_ref32: bytes | None,
    mesh3p_ig_map: dict[bytes, bytes],
    stock_mesh3p_bp_fg: bytes | None = None,
    new_mesh3p_bp_ref32: bytes | None = None,
) -> tuple[bytes, bytes]:
    """Clone stock SoldierWeaponBlueprint EBX, repointing the 3P mesh and 3P ObjectBlueprint imports."""
    e = parse_ebx(stock_bp_bytes)
    classes, insts = walk_ebx_instances(e)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])
    imports = list(e["imports"])

    root_new_ig = b""
    for i, it in enumerate(insts):
        _idx, _ci, _cn, _off, _sz, exp = it
        if exp:
            old_ig = _ebx_inst_guid(e, classes, it)
            if old_ig is not None:
                new_ig = _deterministic_guid_bytes(_NS_CLONE_INST_GUID, f"{slug}:bp:inst:{i}")
                pos = objs.find(old_ig)
                if pos >= 0:
                    objs[pos : pos + 16] = new_ig
                if i == 0:
                    root_new_ig = new_ig

    r_ci, r_off = insts[0][1], insts[0][3]
    name_fo = _find_field_offset_by_name(classes, r_ci, "Name")
    if name_fo is not None:
        struct.pack_into("<I", objs, r_off + name_fo, _append_cstring(strs, new_name))

    if stock_mesh3p_fg and new_mesh3p_ref32:
        for idx, imp in enumerate(imports):
            if imp[:16] == stock_mesh3p_fg:
                old_ig = imp[16:32]
                imports[idx] = mesh3p_ig_map.get(old_ig, new_mesh3p_ref32)
    if stock_mesh3p_bp_fg and new_mesh3p_bp_ref32:
        for idx, imp in enumerate(imports):
            if imp[:16] == stock_mesh3p_bp_fg:
                imports[idx] = new_mesh3p_bp_ref32

    out = _rebuild_ebx(e, file_guid=new_file_guid, imports=imports, strs=strs, objs=objs)
    return out, new_file_guid + root_new_ig


def _build_cloned_weapon_unlock_ebx(
    donor_unlock_bytes: bytes,
    *,
    new_name: str,
    new_debug_id: str,
    new_identifier: int,
    new_file_guid: bytes,
    new_inst_guid: bytes,
    stock_bp_fg: bytes,
    new_bp_ref32: bytes,
    old_1p_bpb_str: str | None,
    new_1p_bpb_str: str | None,
) -> bytes:
    """Clone stock SoldierWeaponUnlockAsset EBX, repointing Blueprint & main 1P BPB while keeping Customization."""
    e = parse_ebx(donor_unlock_bytes)
    classes, insts = walk_ebx_instances(e)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])
    body = bytearray(e["body"])
    imports = list(e["imports"])

    if e["exp"] > 0 and len(objs) >= 16:
        objs[0:16] = new_inst_guid

    if insts:
        _idx, ci, _cn, off, _sz, _exp = insts[0]
        for fname, val_str in (("Name", new_name), ("DebugUnlockId", new_debug_id)):
            fo = _find_field_offset(e, ci, _djb2(fname))
            if fo is not None:
                struct.pack_into("<I", objs, off + fo, _append_cstring(strs, val_str))
        fo_id = _find_field_offset(e, ci, _djb2("Identifier"))
        if fo_id is not None:
            struct.pack_into("<I", objs, off + fo_id, new_identifier & 0xFFFFFFFF)
        fo_wid = _find_field_offset_by_name(classes, ci, "WeaponIdentifier")
        if fo_wid is not None and off + fo_wid + 4 <= len(objs):
            struct.pack_into("<I", objs, off + fo_wid, new_identifier & 0xFFFFFFFF)
        for bname, bval in (("AutoAvailable", 1), ("HiddenInProgression", 0), ("HiddenIfLocked", 0)):
            fo_b = _find_field_offset(e, ci, _djb2(bname))
            if fo_b is not None and off + fo_b < len(objs):
                objs[off + fo_b] = bval

    for idx, imp in enumerate(imports):
        if imp[:16] == stock_bp_fg:
            imports[idx] = new_bp_ref32

    if old_1p_bpb_str and new_1p_bpb_str:
        old_off = _find_cstring_offset_ci(bytes(strs), old_1p_bpb_str)
        if old_off is not None:
            new_off = _append_cstring(strs, new_1p_bpb_str)
            old_pat = struct.pack("<I", old_off)
            new_pat = struct.pack("<I", new_off)
            for buf in (objs, body):
                for pos in range(0, len(buf) - 3, 4):
                    if buf[pos : pos + 4] == old_pat:
                        buf[pos : pos + 4] = new_pat
    # Replace Name=-1 in SharedBundleReference parent arrays with a real empty CString ""
    # so BF1 does not dereference a sentinel value at bf1_no_drm.exe+0xccb84e.
    empty_str_off: int | None = None
    for aoff, acnt, _acid in e["arrays"]:
        if acnt == 1 and aoff + 16 <= len(body):
            cur_name = struct.unpack_from("<I", body, aoff)[0]
            if cur_name == 0xFFFFFFFF and struct.unpack_from("<III", body, aoff + 4) == (3, 0, 1):
                if empty_str_off is None:
                    empty_str_off = _append_cstring(strs, "")
                struct.pack_into("<I", body, aoff, empty_str_off)

    return _rebuild_ebx(e, file_guid=new_file_guid, imports=imports, strs=strs, objs=objs, body=body)


def _find_cstring_offset_ci(strs_blob: bytes, target: str) -> int | None:
    """Locate the byte offset of a NUL-terminated ASCII string in EBX strs (case-insensitive)."""
    target_low = target.lower().encode("ascii")
    pos = 0
    n = len(strs_blob)
    while pos < n:
        end = strs_blob.find(b"\x00", pos)
        if end < 0:
            end = n
        if strs_blob[pos:end].lower() == target_low:
            return pos
        pos = end + 1
    return None


def _build_cloned_1p_bpb_ebx(
    stock_bpb_bytes: bytes,
    *,
    new_bpb_name: str,
    new_file_guid: bytes,
    slug: str,
    stock_mesh1p_fg: bytes | None,
    new_mesh1p_ref32: bytes | None,
    mesh1p_ig_map: dict[bytes, bytes],
) -> bytes:
    """Clone stock win32/weapons/<wkey>_1p_bpb.ebx, repointing only the 1P mesh import."""
    e = parse_ebx(stock_bpb_bytes)
    classes, insts = walk_ebx_instances(e)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])
    imports = list(e["imports"])

    for i, it in enumerate(insts):
        _idx, ci, _cn, off, _sz, exp = it
        if exp:
            old_ig = _ebx_inst_guid(e, classes, it)
            if old_ig is not None:
                new_ig = _deterministic_guid_bytes(_NS_CLONE_INST_GUID, f"{slug}:1p_bpb:inst:{i}")
                pos = objs.find(old_ig)
                if pos >= 0:
                    objs[pos : pos + 16] = new_ig
            fo_n = _find_field_offset(e, ci, _djb2("Name"))
            if fo_n is not None:
                inst_name = new_bpb_name if i == 0 else f"{new_bpb_name}_dccb"
                struct.pack_into("<I", objs, off + fo_n, _append_cstring(strs, inst_name))

    if stock_mesh1p_fg and new_mesh1p_ref32:
        for idx, imp in enumerate(imports):
            if imp[:16] == stock_mesh1p_fg:
                old_ig = imp[16:32]
                imports[idx] = mesh1p_ig_map.get(old_ig, new_mesh1p_ref32)

    return _rebuild_ebx(e, file_guid=new_file_guid, imports=imports, strs=strs, objs=objs)


def _build_cloned_1p_mvdb_ebx(
    stock_mvdb_bytes: bytes,
    *,
    new_mvdb_name: str,
    new_file_guid: bytes,
    slug: str,
    stock_mesh1p_fg: bytes | None,
    new_mesh1p_ref32: bytes | None,
    mesh1p_ig_map: dict[bytes, bytes],
) -> bytes:
    """Clone stock 1P MVDB, remapping stock 1P mesh+material imports while keeping all stock 1P skins."""
    e = parse_ebx(stock_mvdb_bytes)
    classes, insts = walk_ebx_instances(e)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])
    imports = list(e["imports"])

    if e["exp"] > 0 and len(objs) >= 16:
        new_ig = _deterministic_guid_bytes(_NS_CLONE_INST_GUID, f"{slug}:1p_mvdb:root")
        objs[0:16] = new_ig
    if insts:
        fo_n = _find_field_offset(e, insts[0][1], _djb2("Name"))
        if fo_n is not None:
            struct.pack_into("<I", objs, insts[0][3] + fo_n, _append_cstring(strs, new_mvdb_name))

    if stock_mesh1p_fg and new_mesh1p_ref32:
        for idx, imp in enumerate(imports):
            if imp[:16] == stock_mesh1p_fg:
                old_ig = imp[16:32]
                imports[idx] = mesh1p_ig_map.get(old_ig, new_mesh1p_ref32)

    return _rebuild_ebx(e, file_guid=new_file_guid, imports=imports, strs=strs, objs=objs)


def _build_uiweaponmetadata_item_spec(
    base_dir: Path,
    *,
    owner: str,
    donor_unlock_identifier: int,
    new_unlock_identifier: int,
    name_sid: str,
    desc_sid: str,
) -> dict[str, Any] | None:
    """Clone the donor weapon's UIWeaponDescription row in ui/metadata/uiweaponmetadata via H_TABLE item=."""
    meta_path = find_base_ebx(base_dir, "ui/metadata/uiweaponmetadata")
    if meta_path is None:
        return None
    e = parse_ebx(meta_path.read_bytes())
    classes, insts = walk_ebx_instances(e)
    if len(insts) < 3:
        return None

    # Locate root Items array index
    fo_items = _find_field_offset(e, insts[0][1], _djb2("Items"))
    if fo_items is None:
        return None
    items_arr_idx = struct.unpack_from("<I", e["objs"], insts[0][3] + fo_items)[0]

    # Locate first UIWeaponDescription for base_off and the donor's matching row
    first_wep_it = None
    donor_it = None
    item_ids_arr_type = 6
    for it in insts:
        if it[2] != "UIWeaponDescription":
            continue
        if first_wep_it is None:
            first_wep_it = it
        fo_ids = _find_field_offset(e, it[1], _djb2("ItemIds"))
        if fo_ids is None:
            continue
        ai = struct.unpack_from("<I", e["objs"], it[3] + fo_ids)[0]
        if ai < len(e["arrays"]):
            ao, ac, at = e["arrays"][ai]
            if ac > 0:
                item_ids_arr_type = at
                ids = [struct.unpack_from("<I", e["body"], ao + 4 * k)[0] for k in range(ac)]
                if (donor_unlock_identifier & 0xFFFFFFFF) in ids:
                    donor_it = it
                    break

    if first_wep_it is None:
        return None
    if donor_it is None:
        donor_it = first_wep_it

    row_sz = donor_it[4] - 8
    phys_off = donor_it[3] + 8
    row = bytearray(e["objs"][phys_off : phys_off + row_sz])

    # Overwrite display name / description string fields (physical offset = logical - 8)
    texts: list[str] = []
    for fname, val in (
        ("Name", name_sid),
        ("BaseName", ""),
        ("Description", desc_sid),
        ("UnlockName", name_sid),
        ("UnlockDescription", desc_sid),
    ):
        fo = _find_field_offset(e, donor_it[1], _djb2(fname))
        if fo is not None and fo >= 8:
            po = fo - 8
            texts.append(f"{po}:{val}")
            struct.pack_into("<I", row, po, 0)

    # Ensure IsDeepCustomizable=1 and HiddenInProgression=0
    for bname, bval in (("IsDeepCustomizable", 1), ("HiddenInProgression", 0)):
        fo = _find_field_offset(e, donor_it[1], _djb2(bname))
        if fo is not None and fo >= 8 and (fo - 8) < len(row):
            row[fo - 8] = bval

    # Replace ONLY ItemIds sub-array with our new unlock identifier
    fo_ids = _find_field_offset(e, donor_it[1], _djb2("ItemIds"))
    ids_po = (fo_ids - 8) if (fo_ids is not None and fo_ids >= 8) else 0
    struct.pack_into("<I", row, ids_po, 0)
    id_hex = struct.pack("<I", new_unlock_identifier & 0xFFFFFFFF).hex()
    arr_specs = [f"{ids_po}/{item_ids_arr_type}/4/{id_hex}"]

    cls_idx = e["rep"] - 1
    base_off = first_wep_it[3] + 8
    item_op = f"item={items_arr_idx},{cls_idx},{base_off},{row_sz},{row.hex()}," + ",".join(texts) + ";" + ";".join(arr_specs)
    return make_table_handler_spec("ui/metadata/uiweaponmetadata", owner, [item_op])


def list_donor_weapon_variants(base_dir: Path, root_prefix: str, weapon_key: str) -> list[dict[str, Any]]:
    """List selectable stock SoldierWeaponUnlockAsset variants for a weapon in base_dir."""
    base_dir = Path(base_dir)
    ebx_root = base_dir / "ebx"
    if not ebx_root.is_dir():
        return []
    pref_glob = root_prefix.strip().lower().rstrip("/").replace("/", "__")
    wk = weapon_key.lower()
    variants: list[dict[str, Any]] = []
    for nm in _glob_ebx_cached(ebx_root, f"{pref_glob}__u_{wk}*.ebx"):
        stem = nm.rsplit("/", 1)[-1].lower()
        if any(tok in stem for tok in ("battlepack", "_skin_", "skin", "camo", "dogtag", "codex", "ribbon")):
            continue
        p = find_base_ebx(base_dir, nm)
        if p is None:
            continue
        try:
            e = parse_ebx(p.read_bytes())
            _cls, insts = walk_ebx_instances(e)
            if not insts or insts[0][2] != "SoldierWeaponUnlockAsset":
                continue
            fo_id = _find_field_offset(e, insts[0][1], _djb2("Identifier"))
            fo_did = _find_field_offset(e, insts[0][1], _djb2("DebugUnlockId"))
            uid = struct.unpack_from("<I", e["objs"], insts[0][3] + fo_id)[0] if fo_id is not None else 0
            did = _get_str(e["strs"], struct.unpack_from("<I", e["objs"], insts[0][3] + fo_did)[0]) if fo_did is not None else stem
            suffix = stem[len(f"u_{wk}"):].lstrip("_")
            if suffix.startswith("wep_"):
                suffix = suffix[4:]
            label = suffix.upper() if suffix else "DEFAULT"
            variants.append({
                "unlock_ebx": nm.lower(),
                "debug_id": did,
                "identifier": int(uid),
                "label": label,
            })
        except Exception:
            continue
    # Prefer non-default variant (e.g. choke/trench/factory) or base if only 1 exists
    return variants


def detect_donor_weapon_kits(
    base_dir: Path,
    donor_unlock_ebx: str,
) -> tuple[list[str], list[str]]:
    """Inspect stock gameplay/kits/<faction><class>.ebx to find the donor weapon's exact factions & classes."""
    base_dir = Path(base_dir)
    donor_fg = _read_ebx_fguid(find_base_ebx(base_dir, donor_unlock_ebx)) if find_base_ebx(base_dir, donor_unlock_ebx) else None
    if donor_fg is None:
        return [], []
    found_factions: list[str] = []
    found_classes: list[str] = []
    seen_f: set[str] = set()
    seen_c: set[str] = set()
    for pref in ALL_STOCK_KIT_PREFIXES:
        for cls in STOCK_CLASSES:
            kp = find_base_ebx(base_dir, f"gameplay/kits/{pref}{cls}")
            if kp is None:
                continue
            try:
                raw = kp.read_bytes()
            except Exception:
                continue
            if donor_fg in raw:
                fac = _KIT_PREFIX_TO_FACTION.get(pref, pref)
                if fac not in seen_f:
                    seen_f.add(fac)
                    found_factions.append(fac)
                if cls not in seen_c:
                    seen_c.add(cls)
                    found_classes.append(cls)
    return found_factions, found_classes


@dataclass
class PureResCloneResult:
    weapon_key: str
    weapon_class: str
    root_prefix: str
    new_slug: str
    display_name: str
    donor_unlock_ebx: str
    new_1p_bpb_name: str
    new_1p_bpb_hash: int
    records: list[RelocatedRecord] = field(default_factory=list)
    handler_specs: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def clone_pure_res_weapon(
    reader: ModRecordReader | FbmodReader,
    base_dir: Path,
    *,
    weapon_key: str,
    weapon_class: str,
    root_prefix: str,
    new_slug: str,
    display_name: str = "",
    donor_unlock_ebx: str = "",
    namespace: str = "gameplay/weapons/standalone",
) -> PureResCloneResult:
    """Build a 100% additive standalone weapon by cloning stock blueprints and relocating pure-RES mesh/textures."""
    base_dir = Path(base_dir)
    if not base_dir.is_dir():
        raise ValueError(f"原版资产对照缓存目录不存在：{base_dir}")

    wk = weapon_key.strip().lower()
    wc = weapon_class.strip().lower()
    rpref = root_prefix.strip().lower().rstrip("/")
    slug = _sanitize_slug(new_slug or f"{wk}_standalone")
    dname = (display_name or slug).strip()
    ns = (namespace or "gameplay/weapons/standalone").strip().strip("/").lower()
    target_root = f"{ns}/{slug}"
    owner = f"wep_{slug}"

    # 1. Resolve donor stock unlock variant + stock blueprint + stock meshes
    variants = list_donor_weapon_variants(base_dir, rpref, wk)
    if donor_unlock_ebx:
        chosen_variant = next((v for v in variants if v["unlock_ebx"] == donor_unlock_ebx.lower()), None)
    else:
        chosen_variant = None
    if chosen_variant is None:
        # Prefer a playable variant (non-empty suffix like choke/trench/factory) if present, else first
        chosen_variant = next((v for v in variants if v["label"] != "DEFAULT"), None) or (variants[0] if variants else None)
    if chosen_variant is None:
        raise ValueError(f"在原版资产目录中未找到武器 {wk} 的 SoldierWeaponUnlockAsset（路径前缀：{rpref}）")

    donor_u_name = chosen_variant["unlock_ebx"]
    donor_u_path = find_base_ebx(base_dir, donor_u_name)
    if donor_u_path is None:
        raise ValueError(f"缺少原版解锁资产：{donor_u_name}")
    donor_u_bytes = donor_u_path.read_bytes()
    donor_u_id = int(chosen_variant["identifier"])

    stock_bp_name = f"{rpref}/{wk}"
    stock_bp_path = find_base_ebx(base_dir, stock_bp_name)
    if stock_bp_path is None:
        raise ValueError(f"缺少原版武器蓝图：{stock_bp_name}")
    stock_bp_bytes = stock_bp_path.read_bytes()
    stock_bp_fg = stock_bp_bytes[40:56]

    stock_m1p_name = f"{rpref}/{wk}_mesh1p_mesh"
    stock_m3p_name = f"{rpref}/{wk}_mesh3p_mesh"
    stock_m1p_path = find_base_ebx(base_dir, stock_m1p_name)
    stock_m3p_path = find_base_ebx(base_dir, stock_m3p_name)
    stock_bpb_name = f"win32/weapons/{wk}_1p_bpb"
    stock_bpb_path = find_base_ebx(base_dir, stock_bpb_name)
    stock_mvdb1p_name = f"{stock_bpb_name}/meshvariationdb_win32"
    stock_mvdb1p_path = find_base_ebx(base_dir, stock_mvdb1p_name)

    new_1p_bpb_name = f"win32/weapons/{slug}_1p_bpb"
    new_1p_bpb_ref_str = f"weapons/{slug}_1p_bpb"
    new_1p_bpb_hash = _fnv1_i32(new_1p_bpb_name.lower())
    b_3p_hashes = tuple(_fnv1_i32(b.lower()) for b in _THREE_P_BUNDLES)
    b_pers_hashes = tuple(_fnv1_i32(b.lower()) for b in _PERSISTENCE_BUNDLES)

    # 2. Index source mod's RES and Chunks under root_prefix
    chunks_by_guid: dict[bytes, dict[str, Any]] = {}
    tex_res_recs: list[dict[str, Any]] = []
    mesh_res_1p: dict[str, Any] | None = None
    mesh_res_3p: dict[str, Any] | None = None
    for rec in reader.records:
        kind = rec.get("kind")
        if kind == "chunk":
            try:
                cg = uuid.UUID(str(rec["name"]).strip()).bytes_le
                chunks_by_guid[cg] = rec
            except Exception:
                pass
        elif kind == "res":
            nl = str(rec.get("name") or "").lower()
            if not nl.startswith(rpref + "/"):
                continue
            rt = int(rec.get("res_type", 0))
            if not rt and len(rec.get("extra_bytes", b"")) >= 4:
                rt = struct.unpack_from("<I", rec["extra_bytes"], 0)[0]
            if rt == _RES_TYPE_TEXTURE:
                tex_res_recs.append(rec)
            elif rt == _RES_TYPE_MESH:
                if "mesh3p" in nl or "_3p" in nl:
                    mesh_res_3p = rec
                elif "mesh1p" in nl or "_1p" in nl:
                    mesh_res_1p = rec
                elif mesh_res_1p is None:
                    mesh_res_1p = rec

    if mesh_res_1p is None and mesh_res_3p is None:
        raise ValueError(f"源包中未找到 {wk} 的 MeshSet RES 资源")

    relocated: list[RelocatedRecord] = []
    handler_specs: list[dict[str, Any]] = []
    warnings: list[str] = []
    stats: dict[str, int] = {
        "ebx_cloned": 0,
        "mesh_res_relocated": 0,
        "tex_res_relocated": 0,
        "chunks_relocated": 0,
        "mvdb_3p_entries": 0,
    }

    # 3. Relocate custom Textures (RES + Chunk + cloned TextureAsset EBX)
    tex_fg_to_ref32: dict[bytes, bytes] = {}
    fallback_tex_ebx: bytes | None = None
    for tr in tex_res_recs:
        p = find_base_ebx(base_dir, tr["name"])
        if p is not None:
            fallback_tex_ebx = p.read_bytes()
            break

    for tr in tex_res_recs:
        old_tex_name = str(tr["name"]).lower()
        stem = old_tex_name.rsplit("/", 1)[-1]
        is_3p_tex = ("_3p_" in stem) or stem.endswith("_3p")
        new_tex_name = f"{target_root}/{stem}"
        tex_bundles = b_3p_hashes if is_3p_tex else (new_1p_bpb_hash,)
        chunk_bundles = (b_3p_hashes + (CHUNKS_BUNDLE_HASH,)) if is_3p_tex else (new_1p_bpb_hash, CHUNKS_BUNDLE_HASH)

        raw_res = bytearray(reader.read_unpacked(tr))
        old_rid = int(tr.get("res_rid", 0))
        if not old_rid and len(tr.get("extra_bytes", b"")) >= 12:
            old_rid = struct.unpack_from("<Q", tr["extra_bytes"], 4)[0]
        new_rid = _odd_res_rid(new_tex_name, old_rid)
        new_name_hash = _fnv1_i32(new_tex_name.lower())

        # Remap chunk referenced by texture RES (at offset 28..44 in 128B Texture RES)
        if len(raw_res) >= 112:
            old_cg = bytes(raw_res[28:44])
            crec = chunks_by_guid.get(old_cg)
            if crec is not None:
                new_cg = _deterministic_guid_bytes(_NS_CLONE_CHUNK_GUID, f"{slug}:tex_chunk:{new_tex_name}")
                new_cg_str = str(uuid.UUID(bytes_le=new_cg)).lower()
                raw_res[28:44] = new_cg
                struct.pack_into("<i", raw_res, 108, new_name_hash)
                c_extra = bytearray(crec.get("extra_bytes", b""))
                if len(c_extra) != 24:
                    c_extra = bytearray(24)
                struct.pack_into("<i", c_extra, 16, new_name_hash)
                c_payload, c_orig_sz, c_slice = _make_chunk_payload(reader, crec)
                relocated.append(
                    RelocatedRecord(
                        kind="chunk",
                        old_name=str(crec["name"]).lower(),
                        new_name=new_cg_str,
                        payload=c_payload,
                        flags=0x08 | 0x02,
                        bundles=chunk_bundles,
                        extra_bytes=bytes(c_extra),
                        payload_slice=c_slice,
                        orig_size=c_orig_sz,
                    )
                )
                stats["chunks_relocated"] += 1

        new_extra = bytearray(tr.get("extra_bytes", b""))
        if len(new_extra) >= 12:
            struct.pack_into("<Q", new_extra, 4, new_rid)
        else:
            new_extra = bytearray(struct.pack("<IQI", _RES_TYPE_TEXTURE, new_rid, 16) + bytes(16))

        relocated.append(
            RelocatedRecord(
                kind="res",
                old_name=old_tex_name,
                new_name=new_tex_name.lower(),
                payload=bytes(raw_res),
                flags=0x08 | 0x01,
                bundles=tex_bundles,
                res_type=_RES_TYPE_TEXTURE,
                res_rid=new_rid,
                extra_bytes=bytes(new_extra),
            )
        )
        stats["tex_res_relocated"] += 1

        stock_tex_p = find_base_ebx(base_dir, old_tex_name)
        stock_tex_bytes = stock_tex_p.read_bytes() if stock_tex_p is not None else fallback_tex_ebx
        if stock_tex_bytes is not None:
            stock_tex_fg = stock_tex_bytes[40:56] if stock_tex_p is not None else None
            new_tex_fg = _deterministic_guid_bytes(_NS_CLONE_FILE_GUID, f"{slug}:tex:{new_tex_name}")
            new_tex_ig = _deterministic_guid_bytes(_NS_CLONE_INST_GUID, f"{slug}:tex:{new_tex_name}")
            tex_ebx = _build_texture_asset_ebx(
                stock_tex_bytes,
                new_name=new_tex_name,
                new_file_guid=new_tex_fg,
                new_inst_guid=new_tex_ig,
                old_res_rid=old_rid,
                new_res_rid=new_rid,
            )
            relocated.append(
                RelocatedRecord(
                    kind="ebx",
                    old_name=old_tex_name,
                    new_name=new_tex_name.lower(),
                    payload=tex_ebx,
                    flags=0x08,
                    bundles=tex_bundles,
                )
            )
            stats["ebx_cloned"] += 1
            if stock_tex_fg is not None:
                tex_fg_to_ref32[stock_tex_fg] = new_tex_fg + new_tex_ig

    # 4. Relocate 1P & 3P MeshSets (RES + Chunks + cloned SkinnedMeshAsset EBX)
    def _relocate_one_mesh(
        mesh_rec: dict[str, Any],
        stock_mesh_path: Path | None,
        scope: str,
        mesh_bundles: tuple[int, ...],
        chunk_bundles: tuple[int, ...],
    ) -> tuple[bytes, bytes, dict[bytes, bytes]]:
        if stock_mesh_path is None:
            raise ValueError(f"原版资产目录缺少 {scope.upper()} 网格 EBX（{wk}_mesh{scope}_mesh）")
        stock_mesh_bytes = stock_mesh_path.read_bytes()
        stock_mesh_fg = stock_mesh_bytes[40:56]
        old_mesh_name = str(mesh_rec["name"]).lower()
        new_mesh_name = f"{target_root}/{slug}_mesh{scope}_mesh"
        old_rid = int(mesh_rec.get("res_rid", 0))
        if not old_rid and len(mesh_rec.get("extra_bytes", b"")) >= 12:
            old_rid = struct.unpack_from("<Q", mesh_rec["extra_bytes"], 4)[0]
        new_rid = _odd_res_rid(new_mesh_name, old_rid)
        raw_res = reader.read_unpacked(mesh_rec)

        # Map chunk GUID -> LOD streaming flag (0x40=streamed, 0x41=resident) at lp+0x50
        # so streamed LODs live ONLY in CHUNKS_BUNDLE_HASH with flags=0x02 (prevents B10).
        chunk_lod_flag_map: dict[bytes, int] = {}
        if len(raw_res) >= 0x50:
            for lp in struct.unpack_from("<6Q", raw_res, 0x20):
                if lp and lp + 0x74 <= len(raw_res):
                    lod_flag = struct.unpack_from("<I", raw_res, lp + 0x50)[0]
                    chunk_lod_flag_map[bytes(raw_res[lp + 0x64 : lp + 0x74])] = lod_flag

        cguid_map: dict[bytes, bytes] = {}
        matched_crecs: list[tuple[bytes, bytes, dict[str, Any]]] = []
        for idx_c, (old_cg, crec) in enumerate(chunks_by_guid.items()):
            if old_cg in raw_res:
                new_cg = _deterministic_guid_bytes(_NS_CLONE_CHUNK_GUID, f"{slug}:mesh_{scope}:chunk:{idx_c}:{crec['name']}")
                cguid_map[old_cg] = new_cg
                matched_crecs.append((old_cg, new_cg, crec))

        reloc_res, reloc_extra, new_mesh_hash = _relocate_meshset_res(
            raw_res,
            mesh_rec.get("extra_bytes", b""),
            new_mesh_name=new_mesh_name,
            new_rid=new_rid,
            chunk_guid_map=cguid_map,
        )
        for old_cg, new_cg, crec in matched_crecs:
            new_cg_str = str(uuid.UUID(bytes_le=new_cg)).lower()
            c_extra = bytearray(crec.get("extra_bytes", b""))
            if len(c_extra) != 24:
                c_extra = bytearray(24)
            struct.pack_into("<i", c_extra, 16, new_mesh_hash)
            c_payload, c_orig_sz, c_slice = _make_chunk_payload(reader, crec)
            if chunk_lod_flag_map.get(old_cg) == 0x40:
                rec_chunk_bundles = (CHUNKS_BUNDLE_HASH,)
                rec_chunk_flags = 0x02
            else:
                rec_chunk_bundles = chunk_bundles
                rec_chunk_flags = 0x08 | 0x02
            relocated.append(
                RelocatedRecord(
                    kind="chunk",
                    old_name=str(crec["name"]).lower(),
                    new_name=new_cg_str,
                    payload=c_payload,
                    flags=rec_chunk_flags,
                    bundles=rec_chunk_bundles,
                    extra_bytes=bytes(c_extra),
                    payload_slice=c_slice,
                    orig_size=c_orig_sz,
                )
            )
            stats["chunks_relocated"] += 1

        relocated.append(
            RelocatedRecord(
                kind="res",
                old_name=old_mesh_name,
                new_name=new_mesh_name.lower(),
                payload=reloc_res,
                flags=0x08,
                bundles=mesh_bundles,
                res_type=_RES_TYPE_MESH,
                res_rid=new_rid,
                extra_bytes=reloc_extra,
            )
        )
        stats["mesh_res_relocated"] += 1

        new_mesh_fg = _deterministic_guid_bytes(_NS_CLONE_FILE_GUID, f"{slug}:mesh_{scope}:{new_mesh_name}")
        mesh_ebx, new_root_ref32, ig_map = _build_cloned_mesh_ebx(
            stock_mesh_bytes,
            new_name=new_mesh_name,
            new_file_guid=new_mesh_fg,
            slug=slug,
            scope=scope,
            old_rid=old_rid,
            new_rid=new_rid,
            tex_fg_to_ref32=tex_fg_to_ref32,
        )
        relocated.append(
            RelocatedRecord(
                kind="ebx",
                old_name=old_mesh_name,
                new_name=new_mesh_name.lower(),
                payload=mesh_ebx,
                flags=0x08,
                bundles=mesh_bundles,
            )
        )
        stats["ebx_cloned"] += 1
        return stock_mesh_fg, new_root_ref32, ig_map

    stock_m1p_fg: bytes | None = None
    new_m1p_ref32: bytes | None = None
    m1p_ig_map: dict[bytes, bytes] = {}
    if mesh_res_1p is not None:
        stock_m1p_fg, new_m1p_ref32, m1p_ig_map = _relocate_one_mesh(
            mesh_res_1p,
            stock_m1p_path,
            "1p",
            (new_1p_bpb_hash,),
            (new_1p_bpb_hash, CHUNKS_BUNDLE_HASH),
        )
    else:
        warnings.append("源包仅包含第三人称模型，第一人称将沿用原版网格。")

    stock_m3p_fg: bytes | None = None
    new_m3p_ref32: bytes | None = None
    m3p_ig_map: dict[bytes, bytes] = {}
    if mesh_res_3p is not None:
        stock_m3p_fg, new_m3p_ref32, m3p_ig_map = _relocate_one_mesh(
            mesh_res_3p,
            stock_m3p_path,
            "3p",
            b_3p_hashes,
            b_3p_hashes + (CHUNKS_BUNDLE_HASH,),
        )
    else:
        warnings.append("源包仅包含第一人称模型，第三人称及预览界面将沿用原版网格。")

    # 4b. Clone stock <wkey>_mesh3p.ebx (ObjectBlueprint -> MeshProxyEntityData) if present
    stock_m3p_bp_fg: bytes | None = None
    new_m3p_bp_ref32: bytes | None = None
    if stock_m3p_fg and new_m3p_ref32:
        stock_m3p_bp_name = f"{rpref}/{wk}_mesh3p"
        stock_m3p_bp_path = find_base_ebx(base_dir, stock_m3p_bp_name)
        if stock_m3p_bp_path is not None:
            stock_m3p_bp_bytes = stock_m3p_bp_path.read_bytes()
            stock_m3p_bp_fg = stock_m3p_bp_bytes[40:56]
            new_m3p_bp_name = f"{target_root}/{slug}_mesh3p"
            new_m3p_bp_fg = _deterministic_guid_bytes(_NS_CLONE_FILE_GUID, f"{slug}:mesh3p_bp:{new_m3p_bp_name}")
            new_m3p_bp_bytes, new_m3p_bp_ref32 = _build_cloned_mesh3p_object_blueprint_ebx(
                stock_m3p_bp_bytes,
                new_name=new_m3p_bp_name,
                new_file_guid=new_m3p_bp_fg,
                slug=slug,
                stock_mesh3p_fg=stock_m3p_fg,
                new_mesh3p_ref32=new_m3p_ref32,
                mesh3p_ig_map=m3p_ig_map,
            )
            relocated.append(
                RelocatedRecord(
                    kind="ebx",
                    old_name=stock_m3p_bp_name.lower(),
                    new_name=new_m3p_bp_name.lower(),
                    payload=new_m3p_bp_bytes,
                    flags=0x08,
                    bundles=b_3p_hashes,
                )
            )
            stats["ebx_cloned"] += 1

    # 5. Clone SoldierWeaponBlueprint EBX
    new_bp_name = f"{target_root}/{slug}"
    new_bp_fg = _deterministic_guid_bytes(_NS_CLONE_FILE_GUID, f"{slug}:bp:{new_bp_name}")
    new_bp_bytes, new_bp_ref32 = _build_cloned_weapon_blueprint_ebx(
        stock_bp_bytes,
        new_name=new_bp_name,
        new_file_guid=new_bp_fg,
        slug=slug,
        stock_mesh3p_fg=stock_m3p_fg,
        new_mesh3p_ref32=new_m3p_ref32,
        mesh3p_ig_map=m3p_ig_map,
        stock_mesh3p_bp_fg=stock_m3p_bp_fg,
        new_mesh3p_bp_ref32=new_m3p_bp_ref32,
    )
    relocated.append(
        RelocatedRecord(
            kind="ebx",
            old_name=stock_bp_name.lower(),
            new_name=new_bp_name.lower(),
            payload=new_bp_bytes,
            flags=0x08,
            bundles=b_3p_hashes,
        )
    )
    stats["ebx_cloned"] += 1

    # 6. Clone 1P BlueprintBundle + 1P MVDB (preserving ALL stock 1P skin MMV entries!)
    use_new_1p_bpb = (mesh_res_1p is not None) and (stock_bpb_path is not None)
    if use_new_1p_bpb and stock_bpb_path is not None:
        new_bpb_fg = _deterministic_guid_bytes(_NS_CLONE_FILE_GUID, f"{slug}:1p_bpb:{new_1p_bpb_name}")
        new_bpb_bytes = _build_cloned_1p_bpb_ebx(
            stock_bpb_path.read_bytes(),
            new_bpb_name=f"Win32/weapons/{slug}_1p_bpb",
            new_file_guid=new_bpb_fg,
            slug=slug,
            stock_mesh1p_fg=stock_m1p_fg,
            new_mesh1p_ref32=new_m1p_ref32,
            mesh1p_ig_map=m1p_ig_map,
        )
        relocated.append(
            RelocatedRecord(
                kind="ebx",
                old_name=stock_bpb_name.lower(),
                new_name=new_1p_bpb_name.lower(),
                payload=new_bpb_bytes,
                flags=0x08,
                bundles=(new_1p_bpb_hash,),
            )
        )
        stats["ebx_cloned"] += 1

        if stock_mvdb1p_path is not None:
            new_mvdb1p_name = f"{new_1p_bpb_name}/meshvariationdb_win32"
            new_mvdb1p_fg = _deterministic_guid_bytes(_NS_CLONE_FILE_GUID, f"{slug}:1p_mvdb:{new_mvdb1p_name}")
            new_mvdb1p_bytes = _build_cloned_1p_mvdb_ebx(
                stock_mvdb1p_path.read_bytes(),
                new_mvdb_name=f"Win32/weapons/{slug}_1p_bpb/meshvariationdb_win32",
                new_file_guid=new_mvdb1p_fg,
                slug=slug,
                stock_mesh1p_fg=stock_m1p_fg,
                new_mesh1p_ref32=new_m1p_ref32,
                mesh1p_ig_map=m1p_ig_map,
            )
            relocated.append(
                RelocatedRecord(
                    kind="ebx",
                    old_name=stock_mvdb1p_name.lower(),
                    new_name=new_mvdb1p_name.lower(),
                    payload=new_mvdb1p_bytes,
                    flags=0x08,
                    bundles=(new_1p_bpb_hash,),
                )
            )
            stats["ebx_cloned"] += 1

    # 7. Clone SoldierWeaponUnlockAsset EBX
    new_u_name = f"{target_root}/u_{slug}"
    new_debug_id = f"U_{slug.upper()}"
    new_u_id = _djb2(new_debug_id)
    new_u_fg = _deterministic_guid_bytes(_NS_CLONE_FILE_GUID, f"{slug}:unlock:{new_u_name}")
    new_u_ig = _deterministic_guid_bytes(_NS_CLONE_INST_GUID, f"{slug}:unlock:{new_u_name}")
    new_u_bytes = _build_cloned_weapon_unlock_ebx(
        donor_u_bytes,
        new_name=new_u_name,
        new_debug_id=new_debug_id,
        new_identifier=new_u_id,
        new_file_guid=new_u_fg,
        new_inst_guid=new_u_ig,
        stock_bp_fg=stock_bp_fg,
        new_bp_ref32=new_bp_ref32,
        old_1p_bpb_str=f"weapons/{wk}_1p_bpb" if use_new_1p_bpb else None,
        new_1p_bpb_str=new_1p_bpb_ref_str if use_new_1p_bpb else None,
    )
    # Keep UnlockAsset only in 3P/weapon bundles (weaponsbundlecommon & soldierpresentationsublevel),
    # NOT in persistence bundles where NonStreamedBlueprint/Customization/Extra are absent and resolve to NULL.
    unlock_bundles = tuple(dict.fromkeys(b_3p_hashes))
    relocated.append(
        RelocatedRecord(
            kind="ebx",
            old_name=donor_u_name.lower(),
            new_name=new_u_name.lower(),
            payload=new_u_bytes,
            flags=0x08,
            bundles=unlock_bundles,
        )
    )
    stats["ebx_cloned"] += 1
    new_u_ref32 = new_u_fg + new_u_ig
    new_u_ref_hex = new_u_ref32.hex()

    # 8. Register 3P Mesh in both 3P MVDBs for vh=0 AND ALL stock 3P skins!
    if stock_m3p_fg and new_m3p_ref32:
        for mvdb3_name in _THREE_P_MVDBS:
            mp3 = find_base_ebx(base_dir, mvdb3_name)
            if mp3 is None:
                continue
            entries3 = _mvdb_entries(parse_ebx(mp3.read_bytes()))
            matched3 = [row for row in entries3 if row[0][:16] == stock_m3p_fg]
            lines3: list[str] = []
            for _mesh_ref, vh, mats in matched3:
                slots: list[str] = []
                for mat_ref, mvar_ref in mats:
                    if mat_ref and mat_ref[:16] == stock_m3p_fg:
                        new_mat_ref = m3p_ig_map.get(mat_ref[16:32], mat_ref)
                    else:
                        new_mat_ref = mat_ref
                    slots.append(
                        f"{new_mat_ref.hex() if new_mat_ref else '0'}:{mvar_ref.hex() if mvar_ref else '0'}"
                    )
                lines3.append(
                    f"entry={new_m3p_ref32.hex()},{vh:08x}" + ("," + ",".join(slots) if slots else "")
                )
            if lines3:
                payload3 = (f"format=1\nname={owner}\n" + "\n".join(lines3) + "\n").encode("utf-8")
                handler_specs.append(
                    {
                        "kind": "ebx",
                        "name": mvdb3_name.lower(),
                        "size": len(payload3),
                        "flags": 0,
                        "handler": H_MVDB,
                        "user_data": "",
                        "bundles": (),
                        "extra_bytes": b"",
                        "payload_bytes": payload3,
                    }
                )
                stats["mvdb_3p_entries"] += len(lines3)

    # 9. Register UnlockAsset in Weapon & Frontend NetworkRegistries
    for nr_name in (
        "gameplay/weapons/bundling/weaponsbundlecommon_networkregistry_win32",
        "levels/frontend/soldierpresentationsublevel_networkregistry_win32",
    ):
        nr_path = find_base_ebx(base_dir, nr_name)
        if nr_path is None:
            continue
        nr_e = parse_ebx(nr_path.read_bytes())
        if len(nr_e["arrays"]) > 1:
            nr_cnt = nr_e["arrays"][1][1]
            handler_specs.append(
                make_table_handler_spec(nr_name, owner, [f"refs=1,{nr_cnt},{new_u_ref_hex}"])
            )

    # 10. Register UnlockAsset in MP/SP PlayerTypeProfile.UnlockInfos & InventoryData.DefaultUnlockInfos
    unlock_info_row = bytearray(52)
    unlock_info_row[0:16] = new_u_ig
    struct.pack_into("<I", unlock_info_row, 16, new_u_id & 0xFFFFFFFF)
    struct.pack_into("<I", unlock_info_row, 28, 0xFFFFFFFF)
    struct.pack_into("<i", unlock_info_row, 36, -1)
    unlock_info_op = f"rowset=PlayerTypeProfile.UnlockInfos,52,16,{unlock_info_row.hex()},44:{new_debug_id}"
    for prof_name in (
        "persistence/playertypeprofiles/mpprofile",
        "persistence/playertypeprofiles/spprofile",
    ):
        if find_base_ebx(base_dir, prof_name) is not None:
            handler_specs.append(make_table_handler_spec(prof_name, owner, [unlock_info_op]))
    if find_base_ebx(base_dir, "persistence/inventory/inventory") is not None:
        inv_op = f"rowset=InventoryData.DefaultUnlockInfos,52,16,{unlock_info_row.hex()},44:{new_debug_id}"
        handler_specs.append(make_table_handler_spec("persistence/inventory/inventory", owner, [inv_op]))

    # 11. Register UnlockIdentifier in frontend & all MP/DLC LevelData.UnlockIdTable
    uid_op = f"u32set=LevelData.UnlockIdTable,{new_u_id & 0xFFFFFFFF:08x}"
    level_targets: list[str] = ["levels/frontend/frontend"]
    ebx_root = base_dir / "ebx"
    if ebx_root.is_dir():
        for p_name in sorted(
            _glob_ebx_cached(ebx_root, "levels__mp__mp_*__mp_*.ebx")
            + _glob_ebx_cached(ebx_root, "xpack*__levels__mp*__mp_*.ebx")
        ):
            parts = p_name.split("/")
            if len(parts) >= 2 and parts[-1] == parts[-2]:
                level_targets.append(p_name)
    seen_levels: set[str] = set()
    for lvl_name in level_targets:
        lvl_key = lvl_name.lower()
        if lvl_key in seen_levels:
            continue
        seen_levels.add(lvl_key)
        lvl_path = find_base_ebx(base_dir, lvl_name)
        if lvl_path is None:
            continue
        try:
            le = parse_ebx(lvl_path.read_bytes())
            l_cls, _l_insts = walk_ebx_instances(le)
            has_table = any(
                c["name"] == "LevelData" and any(f[0] == "UnlockIdTable" for f in (c.get("fields") or []))
                for c in l_cls
            )
        except Exception:
            has_table = False
        if has_table:
            handler_specs.append(make_table_handler_spec(lvl_name, owner, [uid_op]))

    # 12. Register UIWeaponMetaData (cloned from donor variant) + H_TEXT trilingual localization
    name_sid = f"ID_P_WNAME_{new_debug_id}"
    desc_sid = f"ID_P_WDESC_{new_debug_id}"
    ui_spec = _build_uiweaponmetadata_item_spec(
        base_dir,
        owner=owner,
        donor_unlock_identifier=donor_u_id,
        new_unlock_identifier=new_u_id,
        name_sid=name_sid,
        desc_sid=desc_sid,
    )
    if ui_spec is not None:
        handler_specs.append(ui_spec)
        loc_payload = build_loc_reg(
            [
                (_loc_hash(name_sid), dname),
                (_loc_hash(desc_sid), dname),
            ]
        )
        for loc_ebx in (
            "localization/fs_zh_loc",
            "localization/fs_wc_loc",
            "localization/fs_us_loc",
        ):
            handler_specs.append(
                {
                    "kind": "ebx",
                    "name": loc_ebx,
                    "size": len(loc_payload),
                    "flags": 0,
                    "handler": H_TEXT,
                    "user_data": "",
                    "bundles": (),
                    "extra_bytes": b"",
                    "payload_bytes": loc_payload,
                }
            )

    return PureResCloneResult(
        weapon_key=wk,
        weapon_class=wc,
        root_prefix=rpref,
        new_slug=slug,
        display_name=dname,
        donor_unlock_ebx=donor_u_name,
        new_1p_bpb_name=new_1p_bpb_name,
        new_1p_bpb_hash=new_1p_bpb_hash,
        records=relocated,
        handler_specs=handler_specs,
        warnings=warnings,
        stats=stats,
    )


def write_pure_res_standalone_fbmod(
    items: list[dict[str, Any]],
    dest_path: str | Path,
    *,
    base_dir: str | Path,
    title: str = "",
    author: str = "",
    version: str = "",
    superbundle: str = "",
    bundle_type: int = 0x1173736B,
    source_reader: FbmodReader | None = None,
    title_suffix: str = "",
) -> dict[str, Any]:
    """Write one or more PureResCloneResult items into a single additive Frosty v5 .fbmod.

    Each entry in ``items`` must contain ``result: PureResCloneResult`` plus optional
    ``faction_mode``, ``target_factions``, ``class_mode``, ``target_classes``.
    """
    if not items:
        raise ValueError("items must not be empty")
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    base_p = Path(base_dir)

    bundle_specs: list[dict[str, Any]] = []
    all_recs: list[RelocatedRecord] = []
    all_handlers: list[dict[str, Any]] = []
    mounted_kits_all: list[str] = []
    mounted_unlocks_all: list[str] = []
    unm_fac_all: list[str] = []
    unm_cls_all: list[str] = []
    skipped_reason = ""

    for it in items:
        res: PureResCloneResult = it["result"]
        b_name = res.new_1p_bpb_name.lower()
        b_sb = (superbundle or b_name).encode("ascii")
        b_extra = b_sb + b"\x00" + struct.pack("<I", int(bundle_type))
        bundle_specs.append(
            {
                "kind": "bundle",
                "name": b_name,
                "size": 0,
                "flags": 0x08,
                "handler": 0,
                "user_data": "",
                "bundles": (),
                "extra_bytes": b_extra,
                "payload_slice": None,
            }
        )
        all_recs.extend(res.records)
        all_handlers.extend(res.handler_specs)

        # Default to donor weapon's exact stock factions & classes when follow_mod
        fac_mode = str(it.get("faction_mode") or "follow_mod")
        fac_targets = it.get("target_factions")
        cls_mode = str(it.get("class_mode") or "follow_mod")
        cls_targets = it.get("target_classes")
        if (fac_mode == "follow_mod" and not fac_targets) or (cls_mode == "follow_mod" and not cls_targets):
            d_facs, d_clss = detect_donor_weapon_kits(base_p, res.donor_unlock_ebx)
            if fac_mode == "follow_mod" and not fac_targets and d_facs:
                fac_mode = "custom"
                fac_targets = d_facs
            if cls_mode == "follow_mod" and not cls_targets and d_clss:
                cls_mode = "custom"
                cls_targets = d_clss

        mount_specs, mount_report = build_weapon_kit_mount_specs(
            base_p,
            new_slug=res.new_slug,
            weapon_class=res.weapon_class,
            relocated_records=res.records,
            faction_mode=fac_mode,
            target_factions=fac_targets,
            class_mode=cls_mode,
            target_classes=cls_targets,
        )
        all_handlers.extend(mount_specs)
        for k in mount_report["mounted_kits"]:
            if k not in mounted_kits_all:
                mounted_kits_all.append(k)
        for u in mount_report["mounted_unlocks"]:
            if u not in mounted_unlocks_all:
                mounted_unlocks_all.append(u)
        for f in mount_report["unmounted_custom_factions"]:
            if f not in unm_fac_all:
                unm_fac_all.append(f)
        for c in mount_report["unmounted_custom_classes"]:
            if c not in unm_cls_all:
                unm_cls_all.append(c)
        if mount_report["skipped_reason"] and not skipped_reason:
            skipped_reason = mount_report["skipped_reason"]

    shuffled_ebx: list[str] = []
    encoded_blobs = _encode_relocated_records_parallel(all_recs, encode_cas)
    asset_specs: list[dict[str, Any]] = []
    for rec, stored in zip(all_recs, encoded_blobs):
        if rec.kind == "ebx" and len(rec.payload) >= 64:
            if check_ebx_layout(rec.payload):
                shuffled_ebx.append(rec.new_name)
        rec_flags = rec.flags if (rec.kind == "chunk" and set(rec.bundles) == {CHUNKS_BUNDLE_HASH}) else (rec.flags | 0x08)
        spec: dict[str, Any] = {
            "kind": rec.kind,
            "name": rec.new_name.lower(),
            "size": rec.orig_size if rec.payload_slice is not None else len(rec.payload),
            "flags": rec_flags,
            "handler": 0,
            "user_data": "",
            "bundles": rec.bundles,
            "extra_bytes": rec.extra_bytes,
        }
        if rec.payload_slice is not None:
            spec["payload_slice"] = rec.payload_slice
        else:
            spec["payload_bytes"] = stored
        asset_specs.append(spec)

    first_res: PureResCloneResult = items[0]["result"]
    owner_tag = first_res.new_slug if len(items) == 1 else f"pure_res_pack_{len(items)}"
    merged_handlers = merge_table_handler_specs(all_handlers, owner=owner_tag)
    embed_specs = extract_source_mod_embeds(source_reader)
    final_specs = embed_specs + bundle_specs + _merge_mvdb_and_loc_specs(asset_specs + merged_handlers, owner=owner_tag)

    auto_suffix = title_suffix or ("(Standalone)" if len(items) == 1 else f"(Standalone Pack x{len(items)})")
    extra_desc = (
        f"Standalone weapon(s) cloned from stock blueprint(s) with custom RES mesh/textures. "
        f"Additive-only: {len(all_recs)} assets, {len(mounted_kits_all)} kit table mount(s)."
    )
    details = build_derived_mod_details(
        source_reader,
        title=title,
        title_suffix=auto_suffix,
        fallback_title=(first_res.new_slug if len(items) == 1 else f"Standalone Weapons Pack x{len(items)}"),
        default_author="BF1WeaponBase PureResCloner",
        default_category="Weapons",
        default_version="1.0",
        author=author,
        version=version,
        extra_description=extra_desc,
    )
    mod_title = details[0]
    slots, nbytes = write_fbmod_streaming(dest, "bf1", BF1_STOCK_HEAD, details, final_specs)

    verify_reader = FbmodReader(dest)
    rid_odd_ok = all(
        (r.res_rid & 1) == 1
        for r in all_recs
        if r.kind == "res" and r.res_rid
    )
    # Additive audit: zero non-handler records may collide with stock root_prefixes
    stock_prefixes = tuple(it["result"].root_prefix.lower() + "/" for it in items)
    audit_violations = [
        r.new_name
        for r in all_recs
        if r.kind in ("ebx", "res") and any(r.new_name.lower().startswith(sp) for sp in stock_prefixes)
    ]
    return {
        "output": str(dest),
        "mod_title": mod_title,
        "records": len(verify_reader.records),
        "slots": slots,
        "bytes": nbytes,
        "bundle_name": first_res.new_1p_bpb_name.lower(),
        "bundle_hash": first_res.new_1p_bpb_hash,
        "audit_passed": len(audit_violations) == 0,
        "audit_violations": audit_violations,
        "rid_odd_ok": rid_odd_ok,
        "audio_chunks_registered": 0,
        "streaming_chunks_preserved": sum(1 for r in all_recs if r.kind == "chunk" and CHUNKS_BUNDLE_HASH in r.bundles),
        "shuffled_ebx": shuffled_ebx,
        "mounted_kits": mounted_kits_all,
        "mounted_unlocks": mounted_unlocks_all,
        "unmounted_custom_factions": unm_fac_all,
        "unmounted_custom_classes": unm_cls_all,
        "mount_skipped_reason": skipped_reason,
    }
