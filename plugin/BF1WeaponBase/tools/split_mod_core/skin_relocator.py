"""Automated conversion of BF1 weapon texture-override mods into additive selectable skins.

Converts a mod that overwrites vanilla BF1 weapon textures (e.g.
``gameplay/weapons/smg/berettam1918/t_berettam1918_cs`` + ``_nrm``) into a
self-contained, selectable weapon skin registered via:
  1. Relocated ``TextureAsset`` EBX + texture RES (new odd RID) + zero-copy Chunk
  2. Clean cloned ``ObjectVariation`` + ``MeshMaterialVariation`` EBX (1P & optional 3P)
     with battlepack camo/tint parameters cleared so the custom texture renders unmodified
  3. New ``UnlockAsset`` EBX (auto-available)
  4. Additive ``H_TABLE`` (``refs=``) mounting into all ``<wkey>_customization*.ebx`` skin slots
  5. Additive ``H_MVDB`` (``entry=``) registration into 1P & 3P ``meshvariationdb_win32``
  6. Additive ``H_TABLE`` (``item=``) into ``ui/metadata/uibattlepackskinmetadata`` + ``H_FROSTY_LOC``
  7. Binary ``WeaponModifierData`` + ``WeaponObjectVariationModifier`` append on ``<wkey>.ebx``
     (composable across multiple skins on the same weapon in Fusion or combined export)
"""
from __future__ import annotations

import collections
import fnmatch
import hashlib
import os
import re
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
from .constants import H_FROSTY_LOC, H_MVDB, H_TABLE, H_TEXT
from .ebx_codec import _djb2, _ebx_inst_guid, _find_field_offset, _get_str, find_base_ebx, parse_ebx, walk_ebx_instances
from .handlers import _mvdb_entries, build_loc_reg, merge_loc_handler_payloads
from .relocator_mounter import make_table_handler_spec, merge_table_handler_specs
from .vehicle_relocator import (
    ModRecordReader,
    RelocatedRecord,
    _deterministic_guid_bytes,
    _deterministic_res_rid,
    _encode_relocated_records_parallel,
    _fnv1_i32,
    _make_chunk_payload,
    _sanitize_slug,
)
from .weapon_relocator import CHUNKS_BUNDLE_HASH, _WEAPON_DIR_RE, _IGNORED_WEAPON_CLASSES, _IGNORED_WEAPON_KEYS, _sanitize_fbmod_title

_RES_TYPE_TEXTURE = 0x6BDE20BA
_RES_TYPE_MESH = 0x49B156D4

_NS_SKIN_FILE_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf300001")
_NS_SKIN_INST_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf300002")
_NS_SKIN_CHUNK_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf300003")

_THREE_P_MVDBS: tuple[str, ...] = (
    "gameplay/weapons/bundling/weaponsbundlecommon/meshvariationdb_win32",
    "levels/frontend/soldierpresentationsublevel/meshvariationdb_win32",
)
_THREE_P_BUNDLES: tuple[str, ...] = (
    "win32/gameplay/weapons/bundling/weaponsbundlecommon",
    "win32/levels/frontend/soldierpresentationsublevel",
)

# Weapon classes / keys that do NOT have a selectable skin (外观) menu in BF1 UI.
_SKIN_UNSUPPORTED_CLASSES: frozenset[str] = frozenset({
    "fieldkits",
    "vehiclekits",
    "melee",
    "gadgets",
    "stationary",
    "grenades",
    "explosives",
})
_SKIN_UNSUPPORTED_WEAPONS: frozenset[str] = frozenset({
    "c93carbine",
    "piepercarbine",
    "fn1903stock",
    "lugerartillery",
    "mauserc96autopistol",
})


_EBX_DIR_INDEX_CACHE: dict[str, list[str]] = {}


def _list_ebx_basenames(ebx_dir: Path) -> list[str]:
    key = str(ebx_dir.resolve())
    cached = _EBX_DIR_INDEX_CACHE.get(key)
    if cached is not None:
        return cached
    if not ebx_dir.is_dir():
        return []
    names = sorted(os.listdir(ebx_dir))
    _EBX_DIR_INDEX_CACHE[key] = names
    return names


def _glob_ebx_cached(ebx_dir: Path, pattern: str) -> list[str]:
    pat_low = pattern.lower()
    return [
        nm[:-4].replace("__", "/")
        for nm in _list_ebx_basenames(ebx_dir)
        if fnmatch.fnmatchcase(nm.lower(), pat_low)
    ]


def make_skin_slug(raw_name: str, weapon_key: str) -> str:
    """Build a deterministic Frosty-safe lowercase ASCII skin slug from a mod/file name."""
    ascii_chars = []
    for ch in (raw_name or "").lower():
        if "a" <= ch <= "z" or "0" <= ch <= "9":
            ascii_chars.append(ch)
        elif ch in ("_", "-", " "):
            ascii_chars.append("_")
    base = re.sub(r"_+", "_", "".join(ascii_chars)).strip("_")
    short_h = hashlib.blake2b(f"{raw_name}|{weapon_key}".encode("utf-8"), digest_size=3).hexdigest()
    if len(base) >= 3:
        return _sanitize_slug(f"{base[:24]}_{short_h}")
    return _sanitize_slug(f"{weapon_key}_skin_{short_h}")


def _odd_res_rid(new_name: str, old_rid: int) -> int:
    return _deterministic_res_rid(new_name, old_rid) | 1


def _pad16(n: int) -> int:
    return (n + 15) & ~15


def _append_cstring(strs: bytearray, text: str) -> int:
    raw = text.encode("utf-8") + b"\x00"
    # Reuse existing exact NUL-terminated string if present
    if strs.startswith(raw):
        return 0
    pos = strs.find(b"\x00" + raw)
    if pos >= 0:
        return pos + 1
    off = len(strs)
    strs.extend(raw)
    return off


@dataclass
class TextureOverrideItem:
    res_name: str
    res_rid: int
    chunk_guid: str | None
    chunk_offset_in_res: int
    param_name: str  # e.g. 'BaseColor', 'Normal'
    view_scope: str  # '1p' or '3p'
    stock_tex_ebx_name: str


@dataclass
class SkinWeaponCandidate:
    weapon_key: str
    weapon_class: str
    xpack_prefix: str
    textures: list[TextureOverrideItem] = field(default_factory=list)
    mesh_res_names: list[str] = field(default_factory=list)
    can_convert: bool = False
    reason: str = ""
    warnings: list[str] = field(default_factory=list)
    stock_weapon_ebx: str = ""
    stock_customizations: list[str] = field(default_factory=list)
    donor_unlock_ebx: str = ""
    donor_ov_1p_ebx: str = ""
    donor_ov_3p_ebx: str = ""
    mvdb_1p_ebxs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "weapon_key": self.weapon_key,
            "weapon_class": self.weapon_class,
            "xpack_prefix": self.xpack_prefix,
            "texture_count": len(self.textures),
            "textures": [
                {
                    "res_name": t.res_name,
                    "view_scope": t.view_scope,
                    "param_name": t.param_name,
                    "has_chunk": bool(t.chunk_guid),
                }
                for t in self.textures
            ],
            "mesh_res_count": len(self.mesh_res_names),
            "mesh_res_names": list(self.mesh_res_names),
            "has_mesh_edits": bool(self.mesh_res_names),
            "recommended_target": "weapon" if self.mesh_res_names else "skin",
            "can_convert": self.can_convert,
            "reason": self.reason,
            "warnings": list(self.warnings),
            "stock_weapon_ebx": self.stock_weapon_ebx,
            "customization_count": len(self.stock_customizations),
            "has_3p_donor": bool(self.donor_ov_3p_ebx),
        }


@dataclass
class SkinAnalysis:
    mod_title: str
    source_path: str
    candidates: list[SkinWeaponCandidate] = field(default_factory=list)
    is_pure_texture: bool = False
    total_texture_res: int = 0
    total_mesh_res: int = 0
    total_ebx: int = 0
    total_other_res: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mod_title": self.mod_title,
            "source_path": self.source_path,
            "is_pure_texture": self.is_pure_texture,
            "has_mesh_edits": self.total_mesh_res > 0,
            "recommended_target": "weapon" if self.total_mesh_res > 0 else "skin",
            "total_texture_res": self.total_texture_res,
            "total_mesh_res": self.total_mesh_res,
            "total_ebx": self.total_ebx,
            "total_other_res": self.total_other_res,
            "candidates": [c.to_dict() for c in self.candidates],
            "warnings": list(self.warnings),
        }


@dataclass
class SkinRelocationResult:
    weapon_key: str
    skin_slug: str
    display_name: str
    unlock_ebx_name: str
    unlock_inst_guid: bytes
    ov_1p_namehash: int
    ov_3p_namehash: int
    stock_weapon_ebx: str
    records: list[RelocatedRecord] = field(default_factory=list)
    handler_specs: list[dict[str, Any]] = field(default_factory=list)
    weapon_ebx_patch_entry: tuple[bytes, int, int] = (b"", 0, 0)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Low-level EBX inspection & binary builders
# ---------------------------------------------------------------------------

def _extract_mesh_tex_param_map(mesh_ebx_bytes: bytes) -> dict[bytes, str]:
    """Return {texture_file_guid_16b: ShaderParameterName} from a MeshAsset EBX."""
    out: dict[bytes, str] = {}
    try:
        e = parse_ebx(mesh_ebx_bytes)
        classes, _ = walk_ebx_instances(e)
    except Exception:
        return out
    for _ai, (ao, ac, at) in enumerate(e["arrays"]):
        if ao == 0 or ac == 0 or at >= len(classes):
            continue
        fields = classes[at].get("fields") or []
        if not fields:
            continue
        ec = classes[fields[0][2]] if fields[0][2] < len(classes) else None
        if not ec or ec["name"] != "TextureShaderParameter":
            continue
        tsz = ec["sz"]
        for k in range(ac):
            name_off, val_p = struct.unpack_from("<II", e["body"], ao + k * tsz)
            if val_p >> 31:
                imp_idx = val_p & 0x7FFFFFFF
                if imp_idx < len(e["imports"]):
                    fg = e["imports"][imp_idx][:16]
                    pname = _get_str(e["strs"], name_off)
                    if pname and fg not in out:
                        out[fg] = pname
    return out


def _read_ebx_fguid(path: Path) -> bytes | None:
    try:
        with path.open("rb") as f:
            hdr = f.read(56)
        return hdr[40:56] if len(hdr) == 56 else None
    except Exception:
        return None


def _guess_param_and_scope(tex_stem: str) -> tuple[str, str]:
    low = tex_stem.lower()
    scope = "3p" if ("_3p_" in low or low.endswith("_3p")) else "1p"
    if "_nrm" in low or "_normal" in low:
        return "Normal", scope
    return "BaseColor", scope


def _rebuild_ebx(
    orig: dict[str, Any],
    *,
    file_guid: bytes | None = None,
    imports: list[bytes] | None = None,
    extra_inst_groups: list[tuple[int, int]] | None = None,
    arrays: list[tuple[int, int, int]] | None = None,
    strs: bytes | bytearray | None = None,
    objs: bytes | bytearray | None = None,
    body: bytes | bytearray | None = None,
) -> bytes:
    """Reassemble a valid Frosty EBX v2 binary from parsed sections."""
    raw = orig["raw"]
    head = bytearray(raw[:64])
    if file_guid is not None:
        head[40:56] = file_guid

    imp_list = list(orig["imports"]) if imports is None else list(imports)
    arr_list = list(orig["arrays"]) if arrays is None else list(arrays)

    # Descriptors span: [64 + 32*orig_imp_cnt : arr_at]
    d0_orig = 64 + 32 * len(orig["imports"])
    inst_end_orig = orig["inst_at"] + 4 * orig["rep"]
    des_core = bytearray(raw[d0_orig:inst_end_orig])
    rep = orig["rep"]
    if extra_inst_groups:
        for cls_idx, cnt in extra_inst_groups:
            des_core += struct.pack("<HH", cls_idx, cnt)
            rep += 1

    # Recompute header & alignment
    imp_bytes = b"".join(imp_list)
    pre_arr_len = 64 + len(imp_bytes) + len(des_core)
    des_pad = _pad16(pre_arr_len) - pre_arr_len
    arr_bytes = bytearray()
    for ao, ac, at in arr_list:
        arr_bytes += struct.pack("<III", ao, ac, at)
    hdr_total = pre_arr_len + des_pad + len(arr_bytes)
    hdr_pad = _pad16(hdr_total) - hdr_total
    start_off = hdr_total + hdr_pad

    s_bytes = bytearray(orig["strs"] if strs is None else strs)
    while len(s_bytes) % 16 != 0:
        s_bytes.append(0)
    o_bytes = bytearray(orig["objs"] if objs is None else objs)
    while len(o_bytes) % 16 != 0:
        o_bytes.append(0)
    b_bytes = bytearray(orig["body"] if body is None else body)
    while len(b_bytes) % 16 != 0:
        b_bytes.append(0)

    struct.pack_into("<I", head, 4, start_off)
    struct.pack_into("<I", head, 8, len(s_bytes) + len(o_bytes) + len(b_bytes))
    struct.pack_into("<I", head, 12, len(imp_list))
    struct.pack_into("<H", head, 16, rep)
    struct.pack_into("<I", head, 28, len(s_bytes))
    struct.pack_into("<I", head, 32, len(arr_list))
    struct.pack_into("<I", head, 36, len(o_bytes))

    out = bytes(head) + imp_bytes + bytes(des_core) + (b"\x00" * des_pad) + bytes(arr_bytes) + (b"\x00" * hdr_pad)
    out += bytes(s_bytes) + bytes(o_bytes) + bytes(b_bytes)
    # Self-validate structure
    parse_ebx(out)
    return out


def _build_texture_asset_ebx(
    stock_tex_bytes: bytes,
    *,
    new_name: str,
    new_file_guid: bytes,
    new_inst_guid: bytes,
    old_res_rid: int,
    new_res_rid: int,
) -> bytes:
    e = parse_ebx(stock_tex_bytes)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])

    # Replace exported root instance GUID
    if e["exp"] > 0 and len(objs) >= 16:
        objs[0:16] = new_inst_guid

    # Update Asset.Name offset (field offset 8 -> objs[16:20] when exp>0 with align=8? check via classes!)
    classes, insts = walk_ebx_instances(e)
    if insts:
        _idx, ci, _cn, off, _sz, _exp = insts[0]
        name_fo = _find_field_offset(e, ci, _djb2("Name"))
        if name_fo is not None:
            new_str_off = _append_cstring(strs, new_name)
            struct.pack_into("<I", objs, off + name_fo, new_str_off)

    # Replace ResourceRef RID (8-byte LE uint64)
    old_rid_b = struct.pack("<Q", old_res_rid)
    new_rid_b = struct.pack("<Q", new_res_rid)
    rid_pos = objs.find(old_rid_b)
    if rid_pos >= 0:
        objs[rid_pos : rid_pos + 8] = new_rid_b
    elif len(objs) >= 40:
        objs[32:40] = new_rid_b

    return _rebuild_ebx(e, file_guid=new_file_guid, strs=strs, objs=objs)


def _build_unlock_asset_ebx(
    donor_unlock_bytes: bytes,
    *,
    new_name: str,
    new_debug_id: str,
    new_identifier: int,
    new_file_guid: bytes,
    new_inst_guid: bytes,
) -> bytes:
    e = parse_ebx(donor_unlock_bytes)
    classes, insts = walk_ebx_instances(e)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])

    if e["exp"] > 0 and len(objs) >= 16:
        objs[0:16] = new_inst_guid

    if insts:
        _idx, ci, _cn, off, _sz, _exp = insts[0]
        for fname, val_str in (("Name", new_name), ("DebugUnlockId", new_debug_id)):
            fo = _find_field_offset(e, ci, _djb2(fname))
            if fo is not None:
                so = _append_cstring(strs, val_str)
                struct.pack_into("<I", objs, off + fo, so)
        fo_id = _find_field_offset(e, ci, _djb2("Identifier"))
        if fo_id is not None:
            struct.pack_into("<I", objs, off + fo_id, new_identifier & 0xFFFFFFFF)
        for bname, bval in (("AutoAvailable", 1), ("HiddenInProgression", 0), ("HiddenIfLocked", 0)):
            fo_b = _find_field_offset(e, ci, _djb2(bname))
            if fo_b is not None and off + fo_b < len(objs):
                objs[off + fo_b] = bval

    return _rebuild_ebx(e, file_guid=new_file_guid, strs=strs, objs=objs)


def _build_clean_object_variation_ebx(
    donor_ov_bytes: bytes,
    *,
    new_name: str,
    new_name_hash: int,
    new_file_guid: bytes,
    skin_slug: str,
    view_scope: str,
    tex_param_refs: dict[str, bytes],
) -> tuple[bytes, dict[bytes, bytes]]:
    """Clone donor ObjectVariation + MeshMaterialVariation, strip camo params, wire custom textures.

    Returns ``(new_ov_ebx_bytes, old_mmv_inst_guid -> new_mmv_inst_guid)``.
    """
    e = parse_ebx(donor_ov_bytes)
    classes, insts = walk_ebx_instances(e)
    strs = bytearray(e["strs"])
    objs = bytearray(e["objs"])
    imports = list(e["imports"])
    arrays = list(e["arrays"])
    body = bytearray(e["body"])

    # Ensure imports for our custom TextureAssets exist
    imp_idx_by_ref: dict[bytes, int] = {imp: i for i, imp in enumerate(imports)}
    param_to_imp_ptr: dict[str, int] = {}
    for pname, ref32 in tex_param_refs.items():
        if ref32 not in imp_idx_by_ref:
            imp_idx_by_ref[ref32] = len(imports)
            imports.append(ref32)
        param_to_imp_ptr[pname] = 0x80000000 | imp_idx_by_ref[ref32]

    # Find an empty array index (off=0, cnt=0) or use 0
    empty_arr_idx = 0
    for ai, (ao, ac, _at) in enumerate(arrays):
        if ao == 0 and ac == 0:
            empty_arr_idx = ai
            break

    # Find SurfaceShaderInstanceDataStruct field offsets
    ss_cls_idx = next((i for i, c in enumerate(classes) if c["name"] == "SurfaceShaderInstanceDataStruct"), -1)
    fo_bool = _find_field_offset(e, ss_cls_idx, _djb2("BoolParameters")) if ss_cls_idx >= 0 else 4
    fo_vec = _find_field_offset(e, ss_cls_idx, _djb2("VectorParameters")) if ss_cls_idx >= 0 else 8
    fo_varr = _find_field_offset(e, ss_cls_idx, _djb2("VectorArrayParameters")) if ss_cls_idx >= 0 else 12
    fo_tex = _find_field_offset(e, ss_cls_idx, _djb2("TextureParameters")) if ss_cls_idx >= 0 else 16

    old_to_new_mmv: dict[bytes, bytes] = {}

    for it in insts:
        idx, ci, cn, off, sz, exp = it
        old_ig = _ebx_inst_guid(e, classes, it)
        if exp and old_ig is not None:
            new_ig = _deterministic_guid_bytes(_NS_SKIN_INST_GUID, f"{skin_slug}:{view_scope}:ov_inst:{idx}")
            # Exported instance GUID sits right before object header; find exact offset via walk rule
            ig_pos = objs.find(old_ig)
            if ig_pos >= 0:
                objs[ig_pos : ig_pos + 16] = new_ig
            if cn == "MeshMaterialVariation":
                old_to_new_mmv[old_ig] = new_ig

        if cn == "ObjectVariation":
            fo_n = _find_field_offset(e, ci, _djb2("Name"))
            if fo_n is not None:
                so = _append_cstring(strs, new_name)
                struct.pack_into("<I", objs, off + fo_n, so)
            fo_nh = _find_field_offset(e, ci, _djb2("NameHash"))
            if fo_nh is not None:
                struct.pack_into("<I", objs, off + fo_nh, new_name_hash & 0xFFFFFFFF)

        elif cn == "MeshMaterialVariation":
            fo_sh = _find_field_offset(e, ci, _djb2("Shader"))
            if fo_sh is None:
                continue
            ss_base = off + fo_sh
            # Clear BoolParameters, VectorParameters, VectorArrayParameters so battlepack camo tints don't apply!
            for sub_fo in (fo_bool, fo_vec, fo_varr):
                if sub_fo is not None and ss_base + sub_fo + 4 <= len(objs):
                    struct.pack_into("<I", objs, ss_base + sub_fo, empty_arr_idx)
            # Rewrite TextureParameters array to ONLY override our custom textures (strip Camo/Engravings)
            if fo_tex is not None and ss_base + fo_tex + 4 <= len(objs):
                tp_arr_idx = struct.unpack_from("<I", objs, ss_base + fo_tex)[0]
                if 0 < tp_arr_idx < len(arrays):
                    ao, ac, at = arrays[tp_arr_idx]
                    # Build clean TextureShaderParameter list
                    new_entries = bytearray()
                    for pname, ptr_val in param_to_imp_ptr.items():
                        pname_off = _append_cstring(strs, pname)
                        new_entries += struct.pack("<II", pname_off, ptr_val)
                    # Append as a brand new array at end of body so we never corrupt adjacent arrays
                    while len(body) % 16 != 0:
                        body.append(0)
                    write_at = len(body)
                    body += struct.pack("<I", len(param_to_imp_ptr))
                    body += new_entries
                    while len(body) % 16 != 0:
                        body.append(0)
                    new_arr_idx = len(arrays)
                    arrays.append((write_at + 4, len(param_to_imp_ptr), at))
                    struct.pack_into("<I", objs, ss_base + fo_tex, new_arr_idx)

    out = _rebuild_ebx(
        e,
        file_guid=new_file_guid,
        imports=imports,
        arrays=arrays,
        strs=strs,
        objs=objs,
        body=body,
    )
    return out, old_to_new_mmv


def patch_weapon_ebx_add_skins(
    weapon_ebx_bytes: bytes,
    skin_entries: list[tuple[bytes, int, int]],
) -> bytes:
    """Append N ``(unlock_inst_guid_16b, ov1p_namehash, ov3p_namehash)`` skin modifiers to a weapon EBX.

    Appends a new ``WeaponObjectVariationModifier`` instance group at the end of the instance table
    so zero existing internal instance indices shift. Idempotent for already-present unlock GUIDs.
    """
    if not skin_entries:
        return weapon_ebx_bytes

    e = parse_ebx(weapon_ebx_bytes)
    classes, insts = walk_ebx_instances(e)

    # 1. Locate WeaponObjectVariationModifier class and template raw bytes
    wovm_inst = next((it for it in insts if it[2] == "WeaponObjectVariationModifier"), None)
    if wovm_inst is None:
        raise ValueError("WeaponObjectVariationModifier not found in weapon EBX")
    _idx0, wovm_ci, _cn0, wovm_off, wovm_sz, _exp0 = wovm_inst
    wovm_cls = classes[wovm_ci]
    fo_1p = _find_field_offset(e, wovm_ci, _djb2("ObjectVariation1pNameHash"))
    fo_3p = _find_field_offset(e, wovm_ci, _djb2("ObjectVariation3pNameHash"))
    if fo_1p is None or fo_3p is None:
        raise ValueError("ObjectVariation NameHash fields not found on WeaponObjectVariationModifier")

    # Non-exported align=4 class: actual stored size in objs is sz - 8, starting at wovm_off + 8
    stored_sz = wovm_sz - 8
    tmpl_bytes = bytearray(e["objs"][wovm_off + 8 : wovm_off + 8 + stored_sz])

    # 2. Locate WeaponModifierData array
    wmd_arr_idx = -1
    wmd_elem_sz = 20
    mod_arr_type = 0
    for ai, (ao, ac, at) in enumerate(e["arrays"]):
        if ao == 0 or ac == 0 or at >= len(classes):
            continue
        af = classes[at].get("fields") or []
        if not af:
            continue
        ec = classes[af[0][2]] if af[0][2] < len(classes) else None
        if ec and ec["name"] == "WeaponModifierData":
            wmd_arr_idx = ai
            wmd_elem_sz = ec["sz"]
            # Read Modifiers sub-array type from first row
            first_mod_ai = struct.unpack_from("<I", e["body"], ao + 16)[0]
            if first_mod_ai < len(e["arrays"]):
                mod_arr_type = e["arrays"][first_mod_ai][2]
            break
    if wmd_arr_idx < 0:
        raise ValueError("WeaponModifierData array not found in weapon EBX")

    # 3. Filter out already-registered unlock GUIDs
    wmd_ao, wmd_ac, wmd_at = e["arrays"][wmd_arr_idx]
    existing_unlocks: set[bytes] = set()
    for j in range(wmd_ac):
        existing_unlocks.add(e["body"][wmd_ao + j * wmd_elem_sz : wmd_ao + j * wmd_elem_sz + 16])

    to_add = [entry for entry in skin_entries if entry[0] not in existing_unlocks]
    if not to_add:
        return weapon_ebx_bytes

    # 4. Append new WeaponObjectVariationModifier instances at end of objs (aligned to wovm_cls['align'])
    objs = bytearray(e["objs"])
    # Strip trailing 16-byte padding only up to true end of last instance
    last_it = insts[-1]
    last_end = last_it[3] + last_it[4]
    if last_end < len(objs) and all(b == 0 for b in objs[last_end:]):
        del objs[last_end:]
    align = max(int(wovm_cls.get("align") or 4), 1)
    next_inst_id = len(insts) + 1
    added_inst_ids: list[int] = []
    for _ug, nh1p, nh3p in to_add:
        while len(objs) % align != 0:
            objs.append(0)
        if align != 4:
            objs += b"\x00" * 8
        row = bytearray(tmpl_bytes)
        struct.pack_into("<I", row, fo_1p - 8, nh1p & 0xFFFFFFFF)
        struct.pack_into("<I", row, fo_3p - 8, nh3p & 0xFFFFFFFF)
        objs.extend(row)
        added_inst_ids.append(next_inst_id)
        next_inst_id += 1

    # 5. Append 1-element Modifiers arrays & relocate WeaponModifierData array at end of body
    arrays = list(e["arrays"])
    body = bytearray(e["body"])
    new_wmd_rows = bytearray(body[wmd_ao : wmd_ao + wmd_ac * wmd_elem_sz])

    for (ug, _nh1p, _nh3p), inst_id in zip(to_add, added_inst_ids):
        while len(body) % 16 != 0:
            body.append(0)
        mod_write = len(body)
        body += struct.pack("<II", 1, inst_id)
        while len(body) % 16 != 0:
            body.append(0)
        mod_ai = len(arrays)
        arrays.append((mod_write + 4, 1, mod_arr_type))
        new_row = bytearray(wmd_elem_sz)
        new_row[0:16] = ug
        struct.pack_into("<I", new_row, 16, mod_ai)
        new_wmd_rows.extend(new_row)

    # Write expanded WeaponModifierData array at end of body & update arrays[wmd_arr_idx]
    while len(body) % 16 != 0:
        body.append(0)
    wmd_new_write = len(body)
    new_wmd_cnt = wmd_ac + len(to_add)
    body += struct.pack("<I", new_wmd_cnt)
    body += new_wmd_rows
    while len(body) % 16 != 0:
        body.append(0)
    arrays[wmd_arr_idx] = (wmd_new_write + 4, new_wmd_cnt, wmd_at)

    out = _rebuild_ebx(
        e,
        extra_inst_groups=[(wovm_ci, len(to_add))],
        arrays=arrays,
        objs=objs,
        body=body,
    )
    # Verify walk_ebx_instances succeeds on rebuilt EBX
    walk_ebx_instances(parse_ebx(out))
    return out


def _find_skin_slot_array_in_customization(cust_bytes: bytes) -> tuple[int, int] | None:
    """Find (array_idx, stock_count) for ID_P_CAT_SKIN CustomizationUnlockParts in a customization EBX."""
    e = parse_ebx(cust_bytes)
    classes, insts = walk_ebx_instances(e)
    for it in insts:
        _idx, ci, cn, off, _sz, _exp = it
        if cn != "CustomizationUnlockParts":
            continue
        fo_cat = _find_field_offset(e, ci, _djb2("UICategorySid"))
        fo_sel = _find_field_offset(e, ci, _djb2("SelectableUnlocks"))
        if fo_cat is None or fo_sel is None:
            continue
        cat_off = struct.unpack_from("<I", e["objs"], off + fo_cat)[0]
        cat_str = _get_str(e["strs"], cat_off)
        if cat_str == "ID_P_CAT_SKIN":
            arr_idx = struct.unpack_from("<I", e["objs"], off + fo_sel)[0]
            if arr_idx < len(e["arrays"]):
                return arr_idx, e["arrays"][arr_idx][1]
    return None


def _build_uibattlepackskinmetadata_item_spec(
    base_dir: Path,
    *,
    owner: str,
    unlock_identifier: int,
    name_sid: str,
    desc_sid: str,
    rarity: int = 3,
) -> dict[str, Any] | None:
    """Register the custom skin in ui/metadata/uiweaponaccessorymetadata (Battlepack=False, ID_P_CAT_SKIN).

    Stock battlepack skins live in uibattlepackskinmetadata with Battlepack=True and require a server-side
    license; non-battlepack skins (like ID_P_SKIN_NAME_DEFAULT) and custom unlocks (like ZK383 reflex)
    live in uiweaponaccessorymetadata with Battlepack=False so the BF1 UI always displays them.
    """
    meta_path = find_base_ebx(base_dir, "ui/metadata/uiweaponaccessorymetadata")
    if meta_path is None:
        return None
    raw = meta_path.read_bytes()
    e = parse_ebx(raw)
    classes, insts = walk_ebx_instances(e)
    if len(insts) < 2:
        return None
    # Clone last UIWeaponAccessoryDescription physical row (DataContainer 8-byte header is omitted in EBX stream:
    # logical sz=80 -> physical row_sz=72, physical base_off = insts[1][3] + 8 = 28, field offsets = logical - 8).
    last_it = insts[-1]
    idx, ci, cn, off, sz, _exp = last_it
    if cn != "UIWeaponAccessoryDescription" or sz != 80:
        return None
    row_sz = sz - 8
    phys_off = off + 8
    row = bytearray(e["objs"][phys_off : phys_off + row_sz])
    # Collect string fields to rewrite (physical offsets = logical - 8)
    icon_path = "UI/Textures/Icons/HudIcons/Customize/NoSelection"
    str_fields = {
        12: name_sid,
        16: "",
        20: desc_sid,
        24: "ID_P_CAT_SKIN",
        28: icon_path,
        32: icon_path,
        36: icon_path,
    }
    texts = []
    for foff, val in str_fields.items():
        texts.append(f"{foff}:{val}")
        struct.pack_into("<I", row, foff, 0)
    # Rarity & flags (logical 68/72/73/74/75/76 -> physical 60/64/65/66/67/68)
    struct.pack_into("<I", row, 60, max(0, min(4, int(rarity))))
    row[64] = 1  # HasComparableStats = True
    row[65] = 0  # CoreAccessory = False
    row[66] = 0  # HiddenInProgression = False
    row[67] = 0  # Battlepack = False (must be False for non-battlepack custom skins!)
    row[68] = 0  # IsVehicleAccessory = False
    # ItemIds sub-array at physical offset 0 (logical 8, type=5, elem_size=4, 1 uint32 = unlock_identifier)
    struct.pack_into("<I", row, 0, 0)
    struct.pack_into("<I", row, 4, 0)
    item_id_hex = struct.pack("<I", unlock_identifier & 0xFFFFFFFF).hex()
    arr_specs = [f"0/5/4/{item_id_hex}"]
    cls_idx = e["rep"] - 1
    base_off = insts[1][3] + 8
    item_op = f"item=1,{cls_idx},{base_off},{row_sz},{row.hex()}," + ",".join(texts) + ";" + ";".join(arr_specs)
    return make_table_handler_spec("ui/metadata/uiweaponaccessorymetadata", owner, [item_op])


# ---------------------------------------------------------------------------
# High-level SkinRelocator
# ---------------------------------------------------------------------------

class SkinRelocator:
    """Analyze & convert weapon texture-override mods into additive selectable skins."""

    @staticmethod
    def analyze(reader: ModRecordReader | FbmodReader, base_dir: Path) -> SkinAnalysis:
        base_dir = Path(base_dir)
        title = ""
        src_path = ""
        if hasattr(reader, "details") and reader.details:
            title = str(reader.details[0] or "")
        if hasattr(reader, "path"):
            src_path = str(reader.path)
            if not title:
                title = Path(src_path).stem

        chunks_by_name: dict[str, dict[str, Any]] = {}
        tex_res_recs: list[dict[str, Any]] = []
        mesh_res_recs: list[dict[str, Any]] = []
        ebx_recs: list[dict[str, Any]] = []
        other_res_recs: list[dict[str, Any]] = []

        for r in reader.records:
            kind = r.get("kind")
            if kind == "chunk":
                chunks_by_name[r["name"].lower()] = r
            elif kind == "res":
                rt = int(r.get("res_type") or 0)
                if rt == _RES_TYPE_TEXTURE:
                    tex_res_recs.append(r)
                elif rt == _RES_TYPE_MESH:
                    mesh_res_recs.append(r)
                else:
                    other_res_recs.append(r)
            elif kind == "ebx":
                ebx_recs.append(r)

        grouped_tex: dict[tuple[str, str, str], list[dict[str, Any]]] = collections.defaultdict(list)
        grouped_mesh: dict[tuple[str, str, str], list[str]] = collections.defaultdict(list)

        for r in tex_res_recs:
            m = _WEAPON_DIR_RE.match(r["name"])
            if not m:
                continue
            xp = (m.group("xpack") or "").lower()
            wc = m.group("wclass").lower()
            wk = m.group("wkey").lower()
            if wc in _IGNORED_WEAPON_CLASSES or wk in _IGNORED_WEAPON_KEYS:
                continue
            grouped_tex[(xp, wc, wk)].append(r)

        for r in mesh_res_recs:
            m = _WEAPON_DIR_RE.match(r["name"])
            if not m:
                continue
            xp = (m.group("xpack") or "").lower()
            wc = m.group("wclass").lower()
            wk = m.group("wkey").lower()
            grouped_mesh[(xp, wc, wk)].append(r["name"])

        ebx_dir = base_dir / "ebx"
        candidates: list[SkinWeaponCandidate] = []

        for (xp, wc, wk), trecs in sorted(grouped_tex.items()):
            cand = SkinWeaponCandidate(
                weapon_key=wk,
                weapon_class=wc,
                xpack_prefix=xp,
                mesh_res_names=list(grouped_mesh.get((xp, wc, wk), [])),
            )
            # Load mesh1p & mesh3p texture param maps from base_dir
            prefix = f"{xp}gameplay/weapons/{wc}/{wk}"
            m1p_path = find_base_ebx(base_dir, f"{prefix}/{wk}_mesh1p_mesh")
            m3p_path = find_base_ebx(base_dir, f"{prefix}/{wk}_mesh3p_mesh")
            m1p_map = _extract_mesh_tex_param_map(m1p_path.read_bytes()) if m1p_path else {}
            m3p_map = _extract_mesh_tex_param_map(m3p_path.read_bytes()) if m3p_path else {}

            for r in trecs:
                rname = r["name"]
                payload = reader.read_unpacked(r) if hasattr(reader, "read_unpacked") else b""
                cguid: str | None = None
                coff = -1
                if len(payload) >= 44:
                    cand_guid = str(uuid.UUID(bytes_le=payload[28:44])).lower()
                    if cand_guid in chunks_by_name:
                        cguid = cand_guid
                        coff = 28
                # Determine param_name and view_scope
                stock_tex_path = find_base_ebx(base_dir, rname)
                fg = _read_ebx_fguid(stock_tex_path) if stock_tex_path else None
                if fg and fg in m1p_map:
                    pname, scope = m1p_map[fg], "1p"
                elif fg and fg in m3p_map:
                    pname, scope = m3p_map[fg], "3p"
                else:
                    pname, scope = _guess_param_and_scope(rname.rsplit("/", 1)[-1])
                cand.textures.append(
                    TextureOverrideItem(
                        res_name=rname,
                        res_rid=int(r.get("res_rid") or 0),
                        chunk_guid=cguid,
                        chunk_offset_in_res=coff,
                        param_name=pname,
                        view_scope=scope,
                        stock_tex_ebx_name=rname if stock_tex_path else "",
                    )
                )

            # Check if this weapon class/key actually supports skin selection in BF1 UI
            if wc in _SKIN_UNSUPPORTED_CLASSES or wk in _SKIN_UNSUPPORTED_WEAPONS:
                cand.can_convert = False
                cand.reason = "该武器在游戏内不支持选择皮肤（无外观选项）"
                candidates.append(cand)
                continue

            # Check stock weapon prerequisites
            w_ebx = find_base_ebx(base_dir, f"{prefix}/{wk}")
            if w_ebx:
                cand.stock_weapon_ebx = f"{prefix}/{wk}"

            # Find customization EBXs that ACTUALLY have a selectable ID_P_CAT_SKIN slot (>= 2 entries:
            # default + at least 1 selectable skin; weapons with <= 1 entry have no skin menu in BF1 UI).
            pfx_flat = prefix.replace("/", "__")
            raw_custs = _glob_ebx_cached(ebx_dir, f"{pfx_flat}__{wk}_customization*.ebx")
            selectable_custs: list[str] = []
            for cname in raw_custs:
                cp = find_base_ebx(base_dir, cname)
                if cp is None:
                    continue
                try:
                    slot_info = _find_skin_slot_array_in_customization(cp.read_bytes())
                except Exception:
                    slot_info = None
                if slot_info is not None and slot_info[1] >= 2:
                    selectable_custs.append(cname)
            cand.stock_customizations = selectable_custs

            # Find donor battlepack UnlockAsset & ObjectVariation 1P/3P
            u_matches = _glob_ebx_cached(ebx_dir, f"{pfx_flat}__u_{wk}_battlepacks_*.ebx")
            ov1_matches = _glob_ebx_cached(ebx_dir, f"{pfx_flat}__{wk}_battlepacks_*_1p.ebx")
            ov3_matches = _glob_ebx_cached(ebx_dir, f"{pfx_flat}__{wk}_battlepacks_*_3p.ebx")
            if u_matches:
                cand.donor_unlock_ebx = u_matches[0]
            if ov1_matches:
                cand.donor_ov_1p_ebx = ov1_matches[0]
            if ov3_matches:
                cand.donor_ov_3p_ebx = ov3_matches[0]

            # Find 1P MVDBs for this weapon
            cand.mvdb_1p_ebxs = _glob_ebx_cached(ebx_dir, f"win32__weapons__{wk}*_1p_bpb__meshvariationdb_win32.ebx")

            missing = []
            if not cand.stock_weapon_ebx:
                missing.append("原版武器蓝图 EBX")
            if not cand.stock_customizations:
                missing.append("游戏内可选皮肤槽位（该武器无外观选项）")
            if not cand.donor_unlock_ebx:
                missing.append("原版皮肤 UnlockAsset 模板")
            if not cand.donor_ov_1p_ebx:
                missing.append("原版 1P ObjectVariation 模板")
            if not cand.mvdb_1p_ebxs:
                missing.append("1P MeshVariationDatabase")
            if not any(t.stock_tex_ebx_name for t in cand.textures):
                missing.append("原版 TextureAsset EBX")

            if missing:
                cand.can_convert = False
                cand.reason = "缺少原版基准资源：" + "、".join(missing)
            else:
                cand.can_convert = True
                cand.reason = "可转为独立新增皮肤"

            if cand.mesh_res_names:
                cand.warnings.append(
                    f"该 Mod 同时修改了 {len(cand.mesh_res_names)} 个模型 Mesh（如 {cand.mesh_res_names[0].rsplit('/', 1)[-1]}），"
                    "BF1 皮肤系统仅支持替换贴图/材质，无法在皮肤槽单独替换 3D 模型。"
                    "建议改走「新增武器 Mod」（既保留原枪又可继续配合原版外观皮肤使用）；"
                    "若仅提取贴图且贴图依赖自定义模型 UV，进游戏可能错位。"
                )

            candidates.append(cand)

        is_pure = (
            len(tex_res_recs) > 0
            and len(mesh_res_recs) == 0
            and len(ebx_recs) == 0
            and len(other_res_recs) == 0
            and any(c.can_convert for c in candidates)
        )
        analysis = SkinAnalysis(
            mod_title=title,
            source_path=src_path,
            candidates=candidates,
            is_pure_texture=is_pure,
            total_texture_res=len(tex_res_recs),
            total_mesh_res=len(mesh_res_recs),
            total_ebx=len(ebx_recs),
            total_other_res=len(other_res_recs),
        )
        if not candidates:
            analysis.warnings.append("未检测到可识别的武器贴图覆盖资源（gameplay/weapons/<分类>/<武器>/t_*）。")
        return analysis

    @staticmethod
    def relocate(
        reader: ModRecordReader | FbmodReader,
        base_dir: Path,
        *,
        candidate: SkinWeaponCandidate,
        skin_slug: str,
        display_name: str,
        rarity: int = 3,
    ) -> SkinRelocationResult:
        base_dir = Path(base_dir)
        if not candidate.can_convert:
            raise ValueError(f"无法转换 {candidate.weapon_key}：{candidate.reason}")

        slug = _sanitize_slug(skin_slug or f"{candidate.weapon_key}_skin")
        wk = candidate.weapon_key
        wc = candidate.weapon_class
        xp = candidate.xpack_prefix
        prefix = f"{xp}gameplay/weapons/{wc}/{wk}"
        skin_dir = f"{prefix}/skins/{slug}"
        owner = f"skin_{wk}_{slug}"

        # Compute 1P and 3P bundle hash sets
        b_1p_hashes = tuple(
            _fnv1_i32(m.rsplit("/", 1)[0].lower())
            for m in candidate.mvdb_1p_ebxs
        )
        b_3p_hashes = tuple(_fnv1_i32(b) for b in _THREE_P_BUNDLES)
        chunk_1p_bundles = tuple(dict.fromkeys((CHUNKS_BUNDLE_HASH,) + b_1p_hashes))
        chunk_3p_bundles = tuple(dict.fromkeys((CHUNKS_BUNDLE_HASH,) + b_3p_hashes))

        recs_by_res: dict[str, dict[str, Any]] = {
            r["name"].lower(): r for r in reader.records if r.get("kind") == "res"
        }
        chunks_by_name: dict[str, dict[str, Any]] = {
            r["name"].lower(): r for r in reader.records if r.get("kind") == "chunk"
        }

        relocated: list[RelocatedRecord] = []
        handler_specs: list[dict[str, Any]] = []
        warnings = list(candidate.warnings)

        tex_refs_1p: dict[str, bytes] = {}
        tex_refs_3p: dict[str, bytes] = {}

        # 1. Relocate each texture (TextureAsset EBX + RES + zero-copy Chunk)
        for item in candidate.textures:
            if not item.stock_tex_ebx_name:
                continue
            stock_tex_path = find_base_ebx(base_dir, item.stock_tex_ebx_name)
            res_rec = recs_by_res.get(item.res_name.lower())
            if stock_tex_path is None or res_rec is None:
                continue

            tex_stem = item.res_name.rsplit("/", 1)[-1]
            new_tex_name = f"{skin_dir}/{tex_stem}"
            new_tex_fg = _deterministic_guid_bytes(_NS_SKIN_FILE_GUID, f"{slug}:tex:{new_tex_name}")
            new_tex_ig = _deterministic_guid_bytes(_NS_SKIN_INST_GUID, f"{slug}:tex:{new_tex_name}")
            new_rid = _odd_res_rid(new_tex_name, item.res_rid)

            # Rewrite RES payload (chunk GUID at offset 28)
            raw_res = bytearray(reader.read_unpacked(res_rec))
            bundles = b_3p_hashes if item.view_scope == "3p" else b_1p_hashes
            c_bundles = chunk_3p_bundles if item.view_scope == "3p" else chunk_1p_bundles

            if item.chunk_guid and item.chunk_offset_in_res >= 0:
                chunk_rec = chunks_by_name.get(item.chunk_guid.lower())
                if chunk_rec is not None:
                    new_cguid_bytes = _deterministic_guid_bytes(
                        _NS_SKIN_CHUNK_GUID, f"{slug}:chunk:{new_tex_name}"
                    )
                    new_cguid_str = str(uuid.UUID(bytes_le=new_cguid_bytes)).lower()
                    raw_res[item.chunk_offset_in_res : item.chunk_offset_in_res + 16] = new_cguid_bytes
                    # Zero-copy passthrough for chunk payload!
                    c_payload, c_orig_size, c_slice = _make_chunk_payload(reader, chunk_rec)
                    relocated.append(
                        RelocatedRecord(
                            kind="chunk",
                            old_name=item.chunk_guid,
                            new_name=new_cguid_str,
                            payload=c_payload,
                            flags=int(chunk_rec.get("flags") or 0) | 0x08,
                            bundles=c_bundles,
                            extra_bytes=bytes(chunk_rec.get("extra_bytes") or b"\x00" * 24),
                            payload_slice=c_slice,
                            orig_size=c_orig_size,
                        )
                    )

            # Rewrite RES extra_bytes with new odd RID
            extra = bytearray(res_rec.get("extra_bytes") or b"")
            if len(extra) >= 12:
                struct.pack_into("<Q", extra, 4, new_rid)

            relocated.append(
                RelocatedRecord(
                    kind="res",
                    old_name=item.res_name,
                    new_name=new_tex_name.lower(),
                    payload=bytes(raw_res),
                    flags=0x08,
                    res_type=int(res_rec.get("res_type") or _RES_TYPE_TEXTURE),
                    res_rid=new_rid,
                    bundles=bundles,
                    extra_bytes=bytes(extra),
                )
            )

            # Build new TextureAsset EBX
            tex_ebx_bytes = _build_texture_asset_ebx(
                stock_tex_path.read_bytes(),
                new_name=new_tex_name,
                new_file_guid=new_tex_fg,
                new_inst_guid=new_tex_ig,
                old_res_rid=item.res_rid,
                new_res_rid=new_rid,
            )
            relocated.append(
                RelocatedRecord(
                    kind="ebx",
                    old_name=item.stock_tex_ebx_name,
                    new_name=new_tex_name.lower(),
                    payload=tex_ebx_bytes,
                    flags=0x08,
                    bundles=bundles,
                )
            )
            ref32 = new_tex_fg + new_tex_ig
            if item.view_scope == "3p":
                tex_refs_3p[item.param_name] = ref32
            else:
                tex_refs_1p[item.param_name] = ref32

        if not tex_refs_1p and not tex_refs_3p:
            raise ValueError("没有成功提取任何可重定位的武器贴图")

        # 2. Build 1P ObjectVariation EBX & 1P H_MVDB registrations
        ov1p_name = f"{skin_dir}/{wk}_skin_{slug}_1p"
        ov1p_hash = _djb2(ov1p_name.lower())
        ov1p_fg = _deterministic_guid_bytes(_NS_SKIN_FILE_GUID, f"{slug}:ov1p:{ov1p_name}")
        donor_ov1p_path = find_base_ebx(base_dir, candidate.donor_ov_1p_ebx)
        if donor_ov1p_path is None:
            raise ValueError(f"找不到 1P ObjectVariation 模板：{candidate.donor_ov_1p_ebx}")
        donor_ov1p_raw = donor_ov1p_path.read_bytes()
        donor_ov1p_parsed = parse_ebx(donor_ov1p_raw)
        donor_ov1p_classes, donor_ov1p_insts = walk_ebx_instances(donor_ov1p_parsed)
        donor_ov1p_nh = 0
        for it in donor_ov1p_insts:
            if it[2] == "ObjectVariation":
                fo = _find_field_offset(donor_ov1p_parsed, it[1], _djb2("NameHash"))
                if fo is not None:
                    donor_ov1p_nh = struct.unpack_from("<I", donor_ov1p_parsed["objs"], it[3] + fo)[0]
                break

        ov1p_bytes, mmv1p_map = _build_clean_object_variation_ebx(
            donor_ov1p_raw,
            new_name=ov1p_name,
            new_name_hash=ov1p_hash,
            new_file_guid=ov1p_fg,
            skin_slug=slug,
            view_scope="1p",
            tex_param_refs=tex_refs_1p or tex_refs_3p,
        )
        relocated.append(
            RelocatedRecord(
                kind="ebx",
                old_name=candidate.donor_ov_1p_ebx,
                new_name=ov1p_name.lower(),
                payload=ov1p_bytes,
                flags=0x08,
                bundles=b_1p_hashes,
            )
        )

        # Register in every 1P MVDB that holds the donor variation
        first_new_mmv1p = next(iter(mmv1p_map.values()), b"")
        for mvdb_name in candidate.mvdb_1p_ebxs:
            mp = find_base_ebx(base_dir, mvdb_name)
            if mp is None:
                continue
            entries = _mvdb_entries(parse_ebx(mp.read_bytes()))
            # Match entries with donor_ov1p_nh (or fallback to vh==0 default mesh entry)
            matched = [row for row in entries if row[1] == donor_ov1p_nh]
            if not matched:
                matched = [row for row in entries if row[1] == 0]
            mvdb_lines = []
            for mesh_ref, _vh, mats in matched:
                slots = []
                for mat_ref, old_mvar_ref in mats:
                    old_ig = old_mvar_ref[16:32] if old_mvar_ref else b""
                    new_ig = mmv1p_map.get(old_ig, first_new_mmv1p)
                    new_mvar_ref = (ov1p_fg + new_ig) if new_ig else None
                    slots.append(
                        f"{mat_ref.hex() if mat_ref else '0'}:{new_mvar_ref.hex() if new_mvar_ref else '0'}"
                    )
                mvdb_lines.append(
                    f"entry={mesh_ref.hex()},{ov1p_hash:08x}" + ("," + ",".join(slots) if slots else "")
                )
            if mvdb_lines:
                payload = (f"format=1\nname={owner}\n" + "\n".join(mvdb_lines) + "\n").encode("utf-8")
                handler_specs.append(
                    {
                        "kind": "ebx",
                        "name": mvdb_name.lower(),
                        "size": len(payload),
                        "flags": 0,
                        "handler": H_MVDB,
                        "user_data": "",
                        "bundles": (),
                        "extra_bytes": b"",
                        "payload_bytes": payload,
                    }
                )

        # 3. Build 3P ObjectVariation EBX & 3P H_MVDB registrations (when 3P textures exist)
        ov3p_hash = 0
        if tex_refs_3p and candidate.donor_ov_3p_ebx:
            donor_ov3p_path = find_base_ebx(base_dir, candidate.donor_ov_3p_ebx)
            if donor_ov3p_path is not None:
                ov3p_name = f"{skin_dir}/{wk}_skin_{slug}_3p"
                ov3p_hash = _djb2(ov3p_name.lower())
                ov3p_fg = _deterministic_guid_bytes(_NS_SKIN_FILE_GUID, f"{slug}:ov3p:{ov3p_name}")
                donor_ov3p_raw = donor_ov3p_path.read_bytes()
                donor_ov3p_parsed = parse_ebx(donor_ov3p_raw)
                _, donor_ov3p_insts = walk_ebx_instances(donor_ov3p_parsed)
                donor_ov3p_nh = 0
                for it in donor_ov3p_insts:
                    if it[2] == "ObjectVariation":
                        fo = _find_field_offset(donor_ov3p_parsed, it[1], _djb2("NameHash"))
                        if fo is not None:
                            donor_ov3p_nh = struct.unpack_from("<I", donor_ov3p_parsed["objs"], it[3] + fo)[0]
                        break
                ov3p_bytes, mmv3p_map = _build_clean_object_variation_ebx(
                    donor_ov3p_raw,
                    new_name=ov3p_name,
                    new_name_hash=ov3p_hash,
                    new_file_guid=ov3p_fg,
                    skin_slug=slug,
                    view_scope="3p",
                    tex_param_refs=tex_refs_3p,
                )
                relocated.append(
                    RelocatedRecord(
                        kind="ebx",
                        old_name=candidate.donor_ov_3p_ebx,
                        new_name=ov3p_name.lower(),
                        payload=ov3p_bytes,
                        flags=0x08,
                        bundles=b_3p_hashes,
                    )
                )
                first_new_mmv3p = next(iter(mmv3p_map.values()), b"")
                m3p_path = find_base_ebx(base_dir, f"{prefix}/{wk}_mesh3p_mesh")
                m3p_fg = _read_ebx_fguid(m3p_path) if m3p_path else None
                for mvdb3_name in _THREE_P_MVDBS:
                    mp3 = find_base_ebx(base_dir, mvdb3_name)
                    if mp3 is None or m3p_fg is None:
                        continue
                    entries3 = _mvdb_entries(parse_ebx(mp3.read_bytes()))
                    matched3 = [
                        row for row in entries3
                        if row[0][:16] == m3p_fg and (row[1] == donor_ov3p_nh or row[1] == 0)
                    ]
                    # Prefer donor match over vh==0
                    donor_m3 = [r for r in matched3 if r[1] == donor_ov3p_nh]
                    use_m3 = donor_m3 or matched3[:1]
                    lines3 = []
                    for mesh_ref, _vh, mats in use_m3:
                        slots = []
                        for mat_ref, old_mvar_ref in mats:
                            old_ig = old_mvar_ref[16:32] if old_mvar_ref else b""
                            new_ig = mmv3p_map.get(old_ig, first_new_mmv3p)
                            new_mvar_ref = (ov3p_fg + new_ig) if new_ig else None
                            slots.append(
                                f"{mat_ref.hex() if mat_ref else '0'}:{new_mvar_ref.hex() if new_mvar_ref else '0'}"
                            )
                        lines3.append(
                            f"entry={mesh_ref.hex()},{ov3p_hash:08x}" + ("," + ",".join(slots) if slots else "")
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

        # 4. Build UnlockAsset EBX
        unlock_name = f"{skin_dir}/u_{wk}_skin_{slug}"
        debug_id = f"U_{wk.upper()}_SKIN_{slug.upper()}"
        unlock_identifier = _djb2(debug_id)
        unlock_fg = _deterministic_guid_bytes(_NS_SKIN_FILE_GUID, f"{slug}:unlock:{unlock_name}")
        unlock_ig = _deterministic_guid_bytes(_NS_SKIN_INST_GUID, f"{slug}:unlock:{unlock_name}")
        donor_u_path = find_base_ebx(base_dir, candidate.donor_unlock_ebx)
        if donor_u_path is None:
            raise ValueError(f"找不到 UnlockAsset 模板：{candidate.donor_unlock_ebx}")
        unlock_bytes = _build_unlock_asset_ebx(
            donor_u_path.read_bytes(),
            new_name=unlock_name,
            new_debug_id=debug_id,
            new_identifier=unlock_identifier,
            new_file_guid=unlock_fg,
            new_inst_guid=unlock_ig,
        )
        unlock_bundles = tuple(dict.fromkeys(b_3p_hashes + b_1p_hashes))
        relocated.append(
            RelocatedRecord(
                kind="ebx",
                old_name=candidate.donor_unlock_ebx,
                new_name=unlock_name.lower(),
                payload=unlock_bytes,
                flags=0x08,
                bundles=unlock_bundles,
            )
        )
        unlock_ref_hex = (unlock_fg + unlock_ig).hex()

        # 5. Mount UnlockAsset into all <wkey>_customization*.ebx via H_TABLE refs=
        for cust_name in candidate.stock_customizations:
            cp = find_base_ebx(base_dir, cust_name)
            if cp is None:
                continue
            slot_info = _find_skin_slot_array_in_customization(cp.read_bytes())
            if slot_info is not None:
                arr_idx, stock_cnt = slot_info
                handler_specs.append(
                    make_table_handler_spec(
                        cust_name,
                        owner,
                        [f"refs={arr_idx},{stock_cnt},{unlock_ref_hex}"],
                    )
                )

        # 5b. Register UnlockAsset in both Weapon & Frontend NetworkRegistries
        # Without NetworkRegistry entries, BF1 CustomizationUI / game runtime skips the new UnlockAsset.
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
                    make_table_handler_spec(
                        nr_name,
                        owner,
                        [f"refs=1,{nr_cnt},{unlock_ref_hex}"],
                    )
                )

        # 5c. Register UnlockAsset in MP/SP PlayerTypeProfile.UnlockInfos & InventoryData.DefaultUnlockInfos (BasicUnlockInfo)
        # BF1's persistence/UI layer filters unlocks by PlayerTypeProfile.UnlockInfos AND InventoryData.DefaultUnlockInfos
        # (custom skins have no server-side battlepack license, so DefaultUnlockInfos is required for the UI to show them).
        unlock_info_row = bytearray(52)
        unlock_info_row[0:16] = unlock_ig
        struct.pack_into("<I", unlock_info_row, 16, unlock_identifier & 0xFFFFFFFF)
        struct.pack_into("<I", unlock_info_row, 28, 0xFFFFFFFF)  # KitRankAwardCode = empty
        struct.pack_into("<i", unlock_info_row, 36, -1)  # PurchasePrice = -1
        unlock_info_op = f"rowset=PlayerTypeProfile.UnlockInfos,52,16,{unlock_info_row.hex()},44:{debug_id}"
        for prof_name in (
            "persistence/playertypeprofiles/mpprofile",
            "persistence/playertypeprofiles/spprofile",
        ):
            if find_base_ebx(base_dir, prof_name) is not None:
                handler_specs.append(make_table_handler_spec(prof_name, owner, [unlock_info_op]))
        if find_base_ebx(base_dir, "persistence/inventory/inventory") is not None:
            inv_op = f"rowset=InventoryData.DefaultUnlockInfos,52,16,{unlock_info_row.hex()},44:{debug_id}"
            handler_specs.append(make_table_handler_spec("persistence/inventory/inventory", owner, [inv_op]))

        # 5d. Register UnlockIdentifier in frontend & MP LevelData.UnlockIdTable (u32set)
        # BF1's customization UI and level runtime filter unlocks against LevelData.UnlockIdTable.
        uid_op = f"u32set=LevelData.UnlockIdTable,{unlock_identifier & 0xFFFFFFFF:08x}"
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

        # 6. Register UI metadata & localization
        name_sid = f"ID_P_SKIN_NAME_{debug_id}"
        desc_sid = f"ID_P_SKIN_DESC_{debug_id}"
        ui_spec = _build_uibattlepackskinmetadata_item_spec(
            base_dir,
            owner=owner,
            unlock_identifier=unlock_identifier,
            name_sid=name_sid,
            desc_sid=desc_sid,
            rarity=rarity,
        )
        if ui_spec is not None:
            handler_specs.append(ui_spec)
            # BF1 FsUITextDatabase hashes SIDs with seed=0xFFFFFFFF and additive djb2 (h * 33 + b).
            def _loc_hash(s: str) -> int:
                h = 0xFFFFFFFF
                for b in s.encode("utf-8"):
                    h = ((h * 33) + b) & 0xFFFFFFFF
                return h

            loc_payload = build_loc_reg(
                [
                    (_loc_hash(name_sid), display_name or slug),
                    (_loc_hash(desc_sid), display_name or slug),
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

        return SkinRelocationResult(
            weapon_key=wk,
            skin_slug=slug,
            display_name=display_name or slug,
            unlock_ebx_name=unlock_name.lower(),
            unlock_inst_guid=unlock_ig,
            ov_1p_namehash=ov1p_hash,
            ov_3p_namehash=ov3p_hash,
            stock_weapon_ebx=candidate.stock_weapon_ebx.lower(),
            records=relocated,
            handler_specs=handler_specs,
            weapon_ebx_patch_entry=(unlock_ig, ov1p_hash, ov3p_hash),
            warnings=warnings,
        )


def write_standalone_skin_fbmod(
    results: list[SkinRelocationResult],
    base_dir: Path,
    dest_path: Path,
    *,
    title: str = "",
    author: str = "",
    version: str = "",
    include_weapon_ebx: bool = True,
    source_reader: FbmodReader | None = None,
    title_suffix: str = "",
) -> dict[str, Any]:
    """Write one or more SkinRelocationResults into a single Frosty v5 .fbmod."""
    if not results:
        raise ValueError("results must not be empty")
    base_dir = Path(base_dir)
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Group weapon EBX patches by stock_weapon_ebx so multiple skins on the same gun merge cleanly!
    patches_by_weapon: dict[str, list[tuple[bytes, int, int]]] = collections.defaultdict(list)
    all_relocated: list[RelocatedRecord] = []
    all_handlers: list[dict[str, Any]] = []
    for res in results:
        patches_by_weapon[res.stock_weapon_ebx].append(res.weapon_ebx_patch_entry)
        all_relocated.extend(res.records)
        all_handlers.extend(res.handler_specs)

    if include_weapon_ebx:
        for w_ebx_name, entries in patches_by_weapon.items():
            wp = find_base_ebx(base_dir, w_ebx_name)
            if wp is None:
                raise ValueError(f"找不到原版武器 EBX：{w_ebx_name}")
            patched = patch_weapon_ebx_add_skins(wp.read_bytes(), entries)
            all_relocated.append(
                RelocatedRecord(
                    kind="ebx",
                    old_name=w_ebx_name.lower(),
                    new_name=w_ebx_name.lower(),
                    payload=patched,
                    flags=0,
                    bundles=(),
                )
            )

    encoded_cas_list = _encode_relocated_records_parallel(all_relocated, encode_cas)
    encoded_specs: list[dict[str, Any]] = []
    for rec, cas_b in zip(all_relocated, encoded_cas_list):
        if rec.payload_slice is not None:
            encoded_specs.append(
                {
                    "kind": rec.kind,
                    "name": rec.new_name,
                    "size": rec.orig_size,
                    "flags": rec.flags,
                    "handler": 0,
                    "user_data": "",
                    "bundles": rec.bundles,
                    "extra_bytes": rec.extra_bytes,
                    "payload_slice": rec.payload_slice,
                }
            )
        else:
            encoded_specs.append(
                {
                    "kind": rec.kind,
                    "name": rec.new_name,
                    "size": len(rec.payload),
                    "flags": rec.flags,
                    "handler": 0,
                    "user_data": "",
                    "bundles": rec.bundles,
                    "extra_bytes": rec.extra_bytes,
                    "payload_bytes": cas_b if cas_b is not None else encode_cas(rec.payload),
                }
            )
    merged_handlers = merge_table_handler_specs(all_handlers, owner="skin_pack")
    embed_specs = extract_source_mod_embeds(source_reader)
    # Also merge duplicate H_MVDB specs targeting the same MVDB EBX
    final_specs = embed_specs + _merge_mvdb_and_loc_specs(encoded_specs + merged_handlers)

    auto_suffix = title_suffix or ("(Skin)" if len(results) == 1 else "(Skins)")
    details = build_derived_mod_details(
        source_reader,
        title=title,
        title_suffix=auto_suffix,
        fallback_title=_sanitize_fbmod_title(
            title or (f"Skin - {results[0].skin_slug}" if len(results) == 1 else f"Combined Skins ({len(results)})"),
            results[0].skin_slug,
        ),
        default_author="BF1WeaponBase Skin Relocator",
        default_category="Skins",
        default_version="1.0",
        extra_description="Converted to additive selectable weapon skin(s).",
        author=author,
        version=version,
    )
    safe_title = details[0]
    rec_cnt, payload_cnt = write_fbmod_streaming(dest_path, "bf1", BF1_STOCK_HEAD, details, final_specs)
    return {
        "output": str(dest_path),
        "title": safe_title,
        "skins": len(results),
        "records": rec_cnt,
        "payloads": payload_cnt,
        "size_bytes": dest_path.stat().st_size if dest_path.exists() else 0,
    }


def _merge_mvdb_and_loc_specs(specs: list[dict[str, Any]], *, owner: str = "skin_pack") -> list[dict[str, Any]]:
    """Deduplicate/merge H_MVDB specs targeting the same MVDB EBX and H_FROSTY_LOC specs."""
    out: list[dict[str, Any]] = []
    mvdb_lines: dict[str, list[str]] = collections.defaultdict(list)
    mvdb_order: list[str] = []
    loc_specs: list[dict[str, Any]] = []

    for sp in specs:
        if sp.get("kind") == "ebx" and sp.get("handler") == H_MVDB:
            nm = str(sp["name"]).lower()
            if nm not in mvdb_lines:
                mvdb_order.append(nm)
            for ln in (sp.get("payload_bytes") or b"").decode("utf-8", errors="ignore").splitlines():
                s = ln.strip()
                if s.startswith("entry=") and s not in mvdb_lines[nm]:
                    mvdb_lines[nm].append(s)
        elif sp.get("kind") == "ebx" and sp.get("handler") in (H_FROSTY_LOC, H_TEXT):
            loc_specs.append(sp)
        else:
            out.append(sp)

    for nm in mvdb_order:
        lines = mvdb_lines[nm]
        if lines:
            payload = (f"format=1\nname={owner}\n" + "\n".join(lines) + "\n").encode("utf-8")
            out.append(
                {
                    "kind": "ebx",
                    "name": nm,
                    "size": len(payload),
                    "flags": 0,
                    "handler": H_MVDB,
                    "user_data": "",
                    "bundles": (),
                    "extra_bytes": b"",
                    "payload_bytes": payload,
                }
            )

    # Merge H_FROSTY_LOC payloads per target localization EBX (e.g. fs_zh_loc / fs_wc_loc / fs_us_loc)
    loc_by_name: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    loc_order: list[str] = []
    for lsp in loc_specs:
        nm = str(lsp["name"]).lower()
        if nm not in loc_by_name:
            loc_order.append(nm)
        loc_by_name[nm].append(lsp)
    for nm in loc_order:
        group = loc_by_name[nm]
        if len(group) == 1:
            out.append(group[0])
        else:
            merged = merge_loc_handler_payloads([g.get("payload_bytes") or b"" for g in group])
            if merged:
                out.append(
                    {
                        "kind": "ebx",
                        "name": nm,
                        "size": len(merged),
                        "flags": 0,
                        "handler": group[0].get("handler", H_TEXT),
                        "user_data": "",
                        "bundles": (),
                        "extra_bytes": b"",
                        "payload_bytes": merged,
                    }
                )
    return out
