"""BF1WeaponBase custom-handler differs and payload mergers (HandlerMergerRegistry Factory)."""
from __future__ import annotations

import collections
import uuid

import zlib

import struct
from abc import ABC, abstractmethod

from .constants import (
    ANT_BASE_ID,
    ANT_DIFF_MAGIC,
    ANT_LOCAL,
    H_ANT,
    H_FROSTY_LOC,
    H_MVDB,
    H_TABLE,
    H_TEX,
    H_TEXT,
    LOC_PREFIX,
    TEX_PATCH_MAGIC,
    _MEM_POOL_FIELDS,
)
from .ebx_codec import (
    _djb2,
    _find_field_offset,
    _get_str,
    parse_ebx,
    walk_ebx_instances,
)

def diff_refs_table(v_raw: bytes, m_raw: bytes, owner: str) -> tuple[bytes | None, list[dict]]:
    """Diff external reference arrays (kits, networkregistry) into TableHandler refs= lines."""
    v = parse_ebx(v_raw)
    m = parse_ebx(m_raw)
    lines = []
    warnings = []
    limit = min(len(v["arrays"]), len(m["arrays"]))
    for ix in range(limit):
        vo, vc, _ = v["arrays"][ix]
        mo, mc, _ = m["arrays"][ix]
        v_ptrs = []
        if vo != 0 and vc > 0:
            for j in range(vc):
                p = struct.unpack_from("<I", v["body"], vo + j * 4)[0]
                if p >> 31:
                    v_ptrs.append(v["imports"][p & 0x7FFFFFFF])
        m_ptrs = []
        if mo != 0 and mc > 0:
            for j in range(mc):
                p = struct.unpack_from("<I", m["body"], mo + j * 4)[0]
                if p >> 31:
                    m_ptrs.append(m["imports"][p & 0x7FFFFFFF])
        v_set = set(v_ptrs)
        m_set = set(m_ptrs)
        added = []
        seen_add = set()
        for g in m_ptrs:
            if g not in v_set and g not in seen_add:
                seen_add.add(g)
                added.append(g)
        removed = [g for g in v_ptrs if g not in m_set]
        if removed:
            warnings.append({"array": ix, "base_count": vc, "mod_count": mc, "removed": len(removed), "added": len(added)})
        if added:
            lines.append(f"refs={ix},{vc}," + ",".join(g.hex() for g in added))
    if not lines:
        return None, warnings
    text = f"format=1\nname={owner}\n" + "\n".join(lines) + "\n"
    return text.encode("utf-8"), warnings


def diff_uiweaponmetadata(v_raw: bytes, m_raw: bytes, owner: str) -> tuple[bytes | None, dict]:
    """Diff UIWeaponMetaData rows by ID_P_WNAME multiset and remap sub-array types to base."""
    v = parse_ebx(v_raw)
    m = parse_ebx(m_raw)
    row_size = 144
    base_off = 60
    arr_idx = 1
    str_fields = (12, 20, 24, 28, 32, 36, 40, 44, 64, 68)
    sub_fields = ((0, 4), (112, 8), (116, 8))

    v_cnt = v["arrays"][arr_idx][1]
    m_cnt = m["arrays"][arr_idx][1]

    # Infer base sub-array type IDs from existing base game rows so merged EBX stays type-consistent.
    base_nonempty_type = {}
    base_empty_type = {}
    for i in range(v_cnt):
        row = v["objs"][base_off + i * row_size:base_off + (i + 1) * row_size]
        for off, _ in sub_fields:
            ai = struct.unpack_from("<I", row, off)[0]
            if ai < len(v["arrays"]):
                _, ac, at = v["arrays"][ai]
                if ac > 0 and off not in base_nonempty_type:
                    base_nonempty_type[off] = at
                elif ac == 0 and off not in base_empty_type:
                    base_empty_type[off] = at
    for off, _ in sub_fields:
        if off not in base_nonempty_type:
            base_nonempty_type[off] = base_empty_type.get(off, 0)
        if off not in base_empty_type:
            base_empty_type[off] = base_nonempty_type[off]

    def row_name(d: dict, idx: int) -> str:
        row = d["objs"][base_off + idx * row_size:base_off + (idx + 1) * row_size]
        return _get_str(d["strs"], struct.unpack_from("<I", row, 12)[0])

    v_counts = collections.Counter(row_name(v, i) for i in range(v_cnt))
    m_counts = collections.Counter(row_name(m, i) for i in range(m_cnt))
    extra_needed = m_counts - v_counts

    # Collect added rows; when a name appears more times than in base, pick the surplus rows
    # (prefer rows whose exact (k0,k1,k2,k3) signature is not present in base game).
    v_sigs = set()
    for i in range(v_cnt):
        row = v["objs"][base_off + i * row_size:base_off + (i + 1) * row_size]
        v_sigs.add(tuple(_get_str(v["strs"], struct.unpack_from("<I", row, off)[0]) for off in (12, 20, 24, 28)))

    by_name = collections.defaultdict(list)
    for i in range(m_cnt):
        by_name[row_name(m, i)].append(i)

    lines = []
    added_names = []
    for name, need in extra_needed.items():
        cands = by_name[name]
        # Sort so truly new signatures come first (taken from end if all match).
        def is_new(idx: int) -> int:
            row = m["objs"][base_off + idx * row_size:base_off + (idx + 1) * row_size]
            sig = tuple(_get_str(m["strs"], struct.unpack_from("<I", row, off)[0]) for off in (12, 20, 24, 28))
            return 0 if sig not in v_sigs else 1

        ranked = sorted(cands, key=lambda idx: (is_new(idx), -idx))
        for idx in ranked[:need]:
            row = bytearray(m["objs"][base_off + idx * row_size:base_off + (idx + 1) * row_size])
            texts = []
            for off in str_fields:
                so = struct.unpack_from("<I", row, off)[0]
                if so < len(m["strs"]):
                    texts.append(f"{off}:{_get_str(m['strs'], so)}")
                struct.pack_into("<I", row, off, 0)
            arr_specs = []
            for off, elem_size in sub_fields:
                ai = struct.unpack_from("<I", row, off)[0]
                ao, ac, _ = m["arrays"][ai]
                abytes = m["body"][ao:ao + ac * elem_size] if (ao != 0 and ac > 0) else b""
                target_type = base_nonempty_type[off] if ac > 0 else base_empty_type[off]
                arr_specs.append(f"{off}/{target_type}/{elem_size}/{abytes.hex()}")
                struct.pack_into("<I", row, off, 0)
            # Determine class index of items in root's inst list (base UIWeaponMetaData uses cls=2).
            cls_idx = v["rep"] - 1
            item_text = f"item={arr_idx},{cls_idx},{base_off},{row_size},{row.hex()}"
            if texts:
                item_text += "," + ",".join(texts)
            item_text += ";" + ";".join(arr_specs)
            lines.append(item_text)
            added_names.append(name)

    removed_names = dict(v_counts - m_counts)
    info = {"added": len(added_names), "removed": removed_names, "base_count": v_cnt, "mod_count": m_cnt}
    if not lines:
        return None, info
    payload = (f"format=1\nname={owner}\n" + "\n".join(lines) + "\n").encode("utf-8")
    return payload, info


def _mvdb_entries(ebx: dict) -> list[tuple[bytes, int, list[tuple[bytes | None, bytes | None]]]]:
    root_cls = struct.unpack_from("<H", ebx["raw"], ebx["inst_at"])[0]
    entries_off = _find_field_offset(ebx, root_cls, _djb2("Entries"))
    if entries_off is None:
        raise ValueError("MeshVariationDatabase.Entries field not found")
    root_base = 8 if ebx["exp"] > 0 else 0
    arr_idx = struct.unpack_from("<I", ebx["objs"], root_base + entries_off)[0]
    ao, ac, _ = ebx["arrays"][arr_idx]
    out = []
    if ao == 0 or ac == 0:
        return out
    body = ebx["body"]
    imports = ebx["imports"]
    for i in range(ac):
        rp = ao + i * 12
        mp, vh, mi = struct.unpack_from("<III", body, rp)
        if not (mp >> 31):
            continue
        mesh = imports[mp & 0x7FFFFFFF]
        mats = []
        if mi > 0 and mi < len(ebx["arrays"]):
            mo, mc, _ = ebx["arrays"][mi]
            if mo != 0 and mc > 0:
                for j in range(mc):
                    mat_p, mvar_p = struct.unpack_from("<II", body, mo + j * 8)
                    mat = imports[mat_p & 0x7FFFFFFF] if (mat_p >> 31) else None
                    mvar = imports[mvar_p & 0x7FFFFFFF] if (mvar_p >> 31) else None
                    mats.append((mat, mvar))
        out.append((mesh, vh, mats))
    return out


def diff_mvdb(v_raw: bytes, m_raw: bytes, owner: str) -> tuple[bytes | None, dict]:
    v_entries = _mvdb_entries(parse_ebx(v_raw))
    m_entries = _mvdb_entries(parse_ebx(m_raw))
    v_keys = {(mesh, vh) for mesh, vh, _ in v_entries}
    seen = set()
    lines = []
    for mesh, vh, mats in m_entries:
        key = (mesh, vh)
        if key in v_keys or key in seen:
            continue
        seen.add(key)
        slots = [f"{mat.hex() if mat else '0'}:{mvar.hex() if mvar else '0'}" for mat, mvar in mats]
        lines.append(f"entry={mesh.hex()},{vh:08x}" + ("," + ",".join(slots) if slots else ""))
    info = {"base_entries": len(v_entries), "mod_entries": len(m_entries), "added": len(lines)}
    if not lines:
        return None, info
    return (f"format=1\nname={owner}\n" + "\n".join(lines) + "\n").encode("utf-8"), info


# ---------------------------------------------------------------------------
# Pure-Python BF1 localization chunk decoder (0x00039000 + 0x00039001)
# ---------------------------------------------------------------------------

def decode_loc_chunk(str_chunk: bytes, hist_chunk: bytes) -> dict[int, str]:
    magic, _, num_str, data_off, str_off = struct.unpack_from("<5I", str_chunk, 0)
    if magic != 0x00039000:
        raise ValueError(f"bad loc string chunk magic 0x{magic:08x}")
    h_magic = struct.unpack_from("<I", hist_chunk, 0)[0]
    if h_magic != 0x00039001:
        raise ValueError(f"bad loc histogram chunk magic 0x{h_magic:08x}")
    vals = struct.unpack_from(f"<{(len(hist_chunk) - 12) // 2}H", hist_chunk, 12)
    list_base = data_off + 8
    str_base = str_off + 8
    out: dict[int, str] = {}
    for k in range(num_str):
        sid, roff = struct.unpack_from("<II", str_chunk, list_base + k * 8)
        p = str_base + roff
        end = str_chunk.find(b"\0", p)
        if end < 0:
            end = len(str_chunk)
        raw = str_chunk[p:end]
        chars = []
        i = 0
        n = len(raw)
        while i < n:
            b = raw[i]
            i += 1
            if b < 0x80:
                chars.append(chr(b))
            else:
                v = vals[b]
                if v < 0x80:
                    if i >= n:
                        break
                    b2 = raw[i]
                    i += 1
                    idx = (v << 7) + (b2 - 0x80 if b2 >= 0x80 else b2)
                    chars.append(chr(vals[idx]))
                else:
                    chars.append(chr(v))
        out[sid] = "".join(chars)
    return out


def extract_loc_guids(loc_ebx_raw: bytes) -> tuple[str | None, str | None]:
    """Return (BinaryChunk GUID str, HistogramChunk GUID str) from a fs_*_loc EBX."""
    e = parse_ebx(loc_ebx_raw)
    root_cls = struct.unpack_from("<H", e["raw"], e["inst_at"])[0]
    bin_off = _find_field_offset(e, root_cls, _djb2("BinaryChunk"))
    hist_off = _find_field_offset(e, root_cls, _djb2("HistogramChunk"))
    root_base = 8 if e["exp"] > 0 else 0
    bin_g = str(uuid.UUID(bytes_le=e["objs"][root_base + bin_off:root_base + bin_off + 16])) if bin_off is not None else None
    hist_g = str(uuid.UUID(bytes_le=e["objs"][root_base + hist_off:root_base + hist_off + 16])) if hist_off is not None else None
    return bin_g, hist_g


def build_loc_reg(entries: list[tuple[int, str]]) -> bytes:
    out = bytearray(LOC_PREFIX)
    out += struct.pack("<HHI", 1, 0xABCD, len(entries))
    for sid, text in entries:
        out += struct.pack("<I", sid) + text.encode("utf-16-le") + b"\0\0"
    return bytes(out)


def diff_tex_chunk(
    v_bytes: bytes,
    m_bytes: bytes,
    guid_str: str,
    owner: str,
    block_size: int = 16,
) -> tuple[bytes | None, dict]:
    """Build a format=1 (BWT1) lossless block/span delta for a shared TextureAsset chunk."""
    if len(v_bytes) != len(m_bytes):
        return None, {"status": "fallback_size_mismatch", "base": len(v_bytes), "mod": len(m_bytes)}
    if v_bytes == m_bytes:
        return None, {"status": "unchanged"}

    n = len(v_bytes)
    spans: list[tuple[int, bytes]] = []
    changed_blocks = 0
    span_start: int | None = None
    off = 0
    while off < n:
        end = min(off + block_size, n)
        if v_bytes[off:end] != m_bytes[off:end]:
            changed_blocks += 1
            if span_start is None:
                span_start = off
        elif span_start is not None:
            spans.append((span_start, m_bytes[span_start:off]))
            span_start = None
        off = end
    if span_start is not None:
        spans.append((span_start, m_bytes[span_start:n]))

    body = bytearray()
    body += uuid.UUID(guid_str).bytes_le
    body += struct.pack("<II", n, len(spans))
    for so, sd in spans:
        body += struct.pack("<II", so, len(sd)) + sd

    comp = zlib.compressobj(6, zlib.DEFLATED, -15)
    zbody = comp.compress(bytes(body)) + comp.flush()
    header = f"format=1\nname={owner}\n\0".encode("utf-8")
    payload = header + struct.pack("<I", TEX_PATCH_MAGIC) + zbody
    return payload, {
        "status": "converted",
        "chunk_bytes": n,
        "changed_blocks": changed_blocks,
        "spans": len(spans),
        "patch_bytes": len(payload),
    }


def _u32be(b: bytes | bytearray, p: int) -> int:
    return struct.unpack_from(">I", b, p)[0]


def _p32be(b: bytearray, p: int, v: int) -> None:
    struct.pack_into(">I", b, p, v)


def parse_ant_schema(bank: bytes, rf: int) -> tuple[dict[int, dict], dict[int, dict]]:
    """Parse GD.REFLb type reflection table into (types_by_tid, types_by_off)."""
    n_types = _u32be(bank, rf + 20)
    by_tid: dict[int, dict] = {}
    by_off: dict[int, dict] = {}
    for k in range(n_types):
        rel_o = _u32be(bank, rf + 28 + 8 * k)
        o = rf + 16 + rel_o
        z = _u32be(bank, o + 16)
        st_off = o + z
        tid = _u32be(bank, o + 28)
        elem_size = _u32be(bank, o + 8)
        name_end = bank.index(0, st_off + 1)
        tname = bank[st_off + 1:name_end].decode("ascii", errors="replace")
        flist = []
        for j in range((z - 32) // 32):
            p = o + 32 + 32 * j
            vals = struct.unpack_from(">8I", bank, p)
            q = st_off + vals[3]
            fe = bank.index(0, q)
            fname = bank[q:fe].decode("ascii", errors="replace")
            flist.append((fname, vals))
        info = {"tid": tid, "name": tname, "off": rel_o, "size": elem_size, "fields": flist}
        by_tid[tid] = info
        by_off[rel_o] = info
    return by_tid, by_off


def _walk_ant_record(rec: bytes, types_by_tid: dict[int, dict], types_by_off: dict[int, dict]) -> tuple[set[int], list[tuple[int, int]]]:
    """Return (asset_ref_offsets, guid_vector_fields[(fieldOff, elemSize)])."""
    rel = _u32be(rec, 12)
    refs: set[int] = set()
    guid_vecs: list[tuple[int, int]] = []
    visited_subs: set[int] = set()

    def walk_struct(struct_off: int, tinfo: dict | None, is_root: bool, depth: int) -> None:
        if depth > 24 or tinfo is None:
            return
        for fname, vals in tinfo["fields"]:
            v0, _, foff, _, v4, _, _, v7 = vals
            at = struct_off + foff
            is_vec = (v4 & 1) != 0
            arr_cnt = max(1, v4 >> 16)
            if v0 == 0x12:  # DataRef (8-byte sub-object pointer at +4)
                if is_vec:
                    if at + 16 <= rel:
                        cnt = _u32be(rec, at)
                        ptr = 16 + _u32be(rec, at + 12)
                        if cnt > 0 and ptr + cnt * 8 <= rel:
                            for i in range(cnt):
                                sub_off = _u32be(rec, ptr + i * 8 + 4)
                                if sub_off > 0 and sub_off + 48 <= rel and sub_off not in visited_subs:
                                    visited_subs.add(sub_off)
                                    walk_struct(sub_off + 48, types_by_tid.get(_u32be(rec, sub_off + 36)), False, depth + 1)
                else:
                    for i in range(arr_cnt):
                        pos = at + i * 8
                        if pos + 8 <= rel:
                            sub_off = _u32be(rec, pos + 4)
                            if sub_off > 0 and sub_off + 48 <= rel and sub_off not in visited_subs:
                                visited_subs.add(sub_off)
                                walk_struct(sub_off + 48, types_by_tid.get(_u32be(rec, sub_off + 36)), False, depth + 1)
                continue
            if v0 == 0x10:  # Guid / AssetRef (16 bytes; uint32 BE AssetId at +0)
                if is_vec:
                    if is_root and fname != "__guid":
                        guid_vecs.append((at, 16))
                    if at + 16 <= rel:
                        cnt = _u32be(rec, at)
                        ptr = 16 + _u32be(rec, at + 12)
                        if cnt > 0 and ptr + cnt * 16 <= rel:
                            for i in range(cnt):
                                refs.add(ptr + i * 16)
                else:
                    for i in range(arr_cnt):
                        if at + i * 16 + 4 <= rel:
                            refs.add(at + i * 16)
                continue
            ft = types_by_off.get(v7)
            if ft and ft["fields"]:
                elem_sz = ft["size"]
                if is_vec:
                    if at + 16 <= rel and elem_sz > 0:
                        cnt = _u32be(rec, at)
                        ptr = 16 + _u32be(rec, at + 12)
                        if cnt > 0 and ptr + cnt * elem_sz <= rel:
                            for i in range(cnt):
                                walk_struct(ptr + i * elem_sz, ft, False, depth + 1)
                elif elem_sz > 0:
                    for i in range(arr_cnt):
                        if at + (i + 1) * elem_sz <= rel:
                            walk_struct(at + i * elem_sz, ft, False, depth + 1)

    walk_struct(48, types_by_tid.get(_u32be(rec, 36)), True, 0)
    return refs, guid_vecs


def _relocate_buf(buf: bytes, ref_offs: set[int], base_add: int, end_add: int, base_shift: int = 0) -> tuple[bytes, list[int]]:
    out = bytearray(buf)
    relocs = []
    for o in sorted(ref_offs):
        pos = o - base_shift
        if 0 <= pos <= len(out) - 4:
            v = _u32be(out, pos)
            if base_add <= v < end_add:
                _p32be(out, pos, ANT_LOCAL + (v - base_add))
                relocs.append(pos)
    return bytes(out), relocs


def _parse_ant_bank(d: bytes) -> tuple[dict[bytes, int], int, int, list[tuple[int, int]]]:
    if len(d) < 64 or _u32be(d, 0) != 3 or _u32be(d, 8) != 3:
        raise ValueError("not a BF1 level ANT bank")
    st = _u32be(d, 4) + 4
    if _u32be(d, st + 8) != len(d) - st:
        raise ValueError("ANT bank stream size mismatch")
    tab_end = 60 + _u32be(d, 56)
    exports: dict[bytes, int] = {}
    for p in range(60, tab_end, 20):
        exports[d[p:p + 16]] = struct.unpack_from("<I", d, p + 16)[0]
    rf = st + 16
    rf_sz = _u32be(d, rf + 8)
    spans: list[tuple[int, int]] = []
    p = rf + rf_sz
    end = len(d)
    while p < end:
        sz = _u32be(d, p + 8)
        spans.append((p, sz))
        p += sz
    if len(spans) + 1 != _u32be(d, 12):
        raise ValueError("ANT bank record count mismatch")
    return exports, rf, rf_sz, spans


def _detect_vector_delta(
    v_rec: bytes,
    m_rec: bytes,
    types_by_tid: dict[int, dict],
    types_by_off: dict[int, dict],
    base_add: int,
    end_add: int,
) -> dict | None:
    """Return mode=1 vector delta dict if all changes sit inside a single 16B Guid/AssetRef vector."""
    if _u32be(v_rec, 36) != _u32be(m_rec, 36):
        return None
    v_rel = _u32be(v_rec, 12)
    m_rel = _u32be(m_rec, 12)
    _, guid_vecs = _walk_ant_record(v_rec, types_by_tid, types_by_off)
    for field_off, elem_sz in guid_vecs:
        if field_off < 48 or field_off + 16 > min(v_rel, m_rel):
            continue
        vc = _u32be(v_rec, field_off)
        mc = _u32be(m_rec, field_off)
        if vc != _u32be(v_rec, field_off + 4) or _u32be(v_rec, field_off + 8) != 0:
            continue
        if mc != _u32be(m_rec, field_off + 4) or _u32be(m_rec, field_off + 8) != 0:
            continue
        if mc < vc:
            continue
        v_ptr = 16 + _u32be(v_rec, field_off + 12)
        m_ptr = 16 + _u32be(m_rec, field_off + 12)
        if vc > 0 and v_ptr + vc * elem_sz > v_rel:
            continue
        if mc > 0 and m_ptr + mc * elem_sz > m_rel:
            continue
        # Verify all bytes outside header (8..16, field_off..field_off+16), vector body, and trailing reloc table match.
        # Fast path for in-place same-length edits:
        if vc == mc and len(v_rec) == len(m_rec) and v_ptr == m_ptr:
            v_end = v_ptr + vc * elem_sz
            if (v_rec[:v_ptr] == m_rec[:v_ptr]
                    and v_rec[v_end:] == m_rec[v_end:]):
                in_place = []
                for idx in range(vc):
                    ve = v_rec[v_ptr + idx * elem_sz:v_ptr + (idx + 1) * elem_sz]
                    me = m_rec[m_ptr + idx * elem_sz:m_ptr + (idx + 1) * elem_sz]
                    if ve != me:
                        eb, erel = _relocate_buf(me, {0}, base_add, end_add)
                        in_place.append((idx, eb, erel))
                return {"field_off": field_off, "elem_size": elem_sz, "base_count": vc, "in_place": in_place, "appends": []}
        # General append/relocate path: vector must live at end of data (v_ptr+vc*sz==v_rel) or m moved to v_rel.
        prefix_ok = False
        if vc > 0 and v_ptr + vc * elem_sz == v_rel and v_ptr == m_ptr:
            prefix_ok = (v_rec[:8] == m_rec[:8]
                         and v_rec[16:field_off] == m_rec[16:field_off]
                         and v_rec[field_off + 16:v_ptr] == m_rec[field_off + 16:v_ptr])
        elif vc == 0 and m_ptr == ((v_rel + 7) & ~7):
            prefix_ok = (v_rec[:8] == m_rec[:8]
                         and v_rec[16:field_off] == m_rec[16:field_off]
                         and v_rec[field_off + 16:v_rel] == m_rec[field_off + 16:v_rel])
        else:
            # Moved vector from interior to aligned v_rel: check bytes before old vector and between old vector and v_rel.
            if m_ptr == ((v_rel + 7) & ~7) and v_ptr >= 48 and v_ptr + vc * elem_sz <= v_rel:
                prefix_ok = (v_rec[:8] == m_rec[:8]
                             and v_rec[16:field_off] == m_rec[16:field_off]
                             and v_rec[field_off + 16:v_rel] == m_rec[field_off + 16:v_rel])
        if not prefix_ok:
            continue
        # Verify relocation tables agree (allowing adding the vector pointer slot when vc==0).
        v_fix_cnt = _u32be(v_rec, v_rel)
        m_fix_cnt = _u32be(m_rec, m_rel)
        v_fix = list(struct.unpack_from(f">{v_fix_cnt}I", v_rec, v_rel + 4))
        m_fix = list(struct.unpack_from(f">{m_fix_cnt}I", m_rec, m_rel + 4))
        slot = field_off + 8 - 16
        exp_fix = sorted(v_fix + ([slot] if vc == 0 and slot not in v_fix else []))
        if m_fix != exp_fix:
            continue
        in_place = []
        for idx in range(vc):
            ve = v_rec[v_ptr + idx * elem_sz:v_ptr + (idx + 1) * elem_sz]
            me = m_rec[m_ptr + idx * elem_sz:m_ptr + (idx + 1) * elem_sz]
            if ve != me:
                eb, erel = _relocate_buf(me, {0}, base_add, end_add)
                in_place.append((idx, eb, erel))
        appends = []
        for idx in range(vc, mc):
            me = m_rec[m_ptr + idx * elem_sz:m_ptr + (idx + 1) * elem_sz]
            eb, erel = _relocate_buf(me, {0}, base_add, end_add)
            appends.append((eb, erel))
        return {"field_off": field_off, "elem_size": elem_sz, "base_count": vc, "in_place": in_place, "appends": appends}
    return None


def diff_ant_bank(base_bytes: bytes, mod_bytes: bytes, owner: str) -> tuple[bytes | None, dict]:
    """Build a format=8 (BWL8) binary three-way delta between base game and mod BF1 ANT banks."""
    v_exp, v_rf, v_rfsz, v_spans = _parse_ant_bank(base_bytes)
    m_exp, m_rf, m_rfsz, m_spans = _parse_ant_bank(mod_bytes)
    n_van = len(v_spans)
    n_mod = len(m_spans)
    if n_mod < n_van:
        raise ValueError(f"mod bank shrank: base={n_van}, mod={n_mod}")
    base_add = ANT_BASE_ID + n_van
    end_add = ANT_BASE_ID + n_mod
    v_tid, _ = parse_ant_schema(base_bytes, v_rf)
    types_by_tid, types_by_off = parse_ant_schema(mod_bytes, m_rf)
    new_refl: bytes | None = None
    refl_added_types: list[str] = []
    if v_rfsz != m_rfsz or base_bytes[v_rf:v_rf + v_rfsz] != mod_bytes[m_rf:m_rf + m_rfsz]:
        v_names = {x["name"] for x in v_tid.values()}
        m_names = {x["name"] for x in types_by_tid.values()}
        if not v_names.issubset(m_names):
            missing = sorted(v_names - m_names)
            raise ValueError(f"GD.REFLb removed base game types: {missing[:5]}")
        refl_added_types = sorted(m_names - v_names)
        new_refl = mod_bytes[m_rf:m_rf + m_rfsz]

    # Exports diff
    export_entries: list[tuple[bytes, int]] = []
    export_conflicts = 0
    for guid, target in m_exp.items():
        if guid in v_exp:
            if v_exp[guid] != target:
                export_conflicts += 1
            continue
        rel_target = ANT_LOCAL + (target - base_add) if base_add <= target < end_add else target
        export_entries.append((guid, rel_target))

    # Modified stock records
    mod_stocks: list[tuple] = []
    mode1_count = 0
    mode0_count = 0
    unmapped_refs = 0
    for idx in range(n_van):
        vp, vsz = v_spans[idx]
        mp, msz = m_spans[idx]
        if vsz == msz and base_bytes[vp:vp + vsz] == mod_bytes[mp:mp + msz]:
            continue
        v_rec = base_bytes[vp:vp + vsz]
        m_rec = mod_bytes[mp:mp + msz]
        vd = _detect_vector_delta(v_rec, m_rec, types_by_tid, types_by_off, base_add, end_add)
        if vd is not None:
            mod_stocks.append((idx, 1, vd))
            mode1_count += 1
        else:
            ref_offs, _ = _walk_ant_record(m_rec, types_by_tid, types_by_off)
            m_rel = _u32be(m_rec, 12)
            raw_hits = {o for o in range(48, m_rel - 3, 4) if base_add <= _u32be(m_rec, o) < end_add}
            unmapped_refs += len(raw_hits - ref_offs)
            rb, relocs = _relocate_buf(m_rec, ref_offs, base_add, end_add)
            mod_stocks.append((idx, 0, (rb, relocs)))
            mode0_count += 1

    # Added records
    added_recs: list[tuple[bytes, list[int]]] = []
    for idx in range(n_van, n_mod):
        mp, msz = m_spans[idx]
        m_rec = mod_bytes[mp:mp + msz]
        ref_offs, _ = _walk_ant_record(m_rec, types_by_tid, types_by_off)
        m_rel = _u32be(m_rec, 12)
        raw_hits = {o for o in range(48, m_rel - 3, 4) if base_add <= _u32be(m_rec, o) < end_add}
        unmapped_refs += len(raw_hits - ref_offs)
        rb, relocs = _relocate_buf(m_rec, ref_offs, base_add, end_add)
        added_recs.append((rb, relocs))

    stats = {
        "base_records": n_van,
        "mod_records": n_mod,
        "added": len(added_recs),
        "exports_added": len(export_entries),
        "export_conflicts": export_conflicts,
        "mod_stock_mode1": mode1_count,
        "mod_stock_mode0": mode0_count,
        "unmapped_ref_hits": unmapped_refs,
        "refl_added_types": refl_added_types,
    }
    if not added_recs and not export_entries and not mod_stocks and new_refl is None:
        return None, stats

    # Serialize BWL8 body (little-endian container matching C# BinaryReader)
    body = bytearray()
    body += struct.pack("<IIII", n_van, len(added_recs), len(export_entries), len(mod_stocks))
    for guid, target in export_entries:
        body += guid + struct.pack("<I", target)
    for stock_idx, mode, payload in mod_stocks:
        body += struct.pack("<IB", stock_idx, mode)
        if mode == 0:
            rb, relocs = payload
            body += struct.pack("<i", len(relocs))
            if relocs:
                body += struct.pack(f"<{len(relocs)}i", *relocs)
            body += struct.pack("<i", len(rb)) + rb
        else:
            body += struct.pack("<iiI", payload["field_off"], payload["elem_size"], payload["base_count"])
            ip = payload["in_place"]
            body += struct.pack("<i", len(ip))
            for slot, eb, erel in ip:
                body += struct.pack("<I", slot) + eb + struct.pack("<i", len(erel))
                if erel:
                    body += struct.pack(f"<{len(erel)}i", *erel)
            ap = payload["appends"]
            body += struct.pack("<i", len(ap))
            for eb, erel in ap:
                body += eb + struct.pack("<i", len(erel))
                if erel:
                    body += struct.pack(f"<{len(erel)}i", *erel)
    for rb, relocs in added_recs:
        body += struct.pack("<i", len(relocs))
        if relocs:
            body += struct.pack(f"<{len(relocs)}i", *relocs)
        body += struct.pack("<i", len(rb)) + rb
    if new_refl is not None:
        body += struct.pack("<i", len(new_refl)) + new_refl

    comp = zlib.compressobj(6, zlib.DEFLATED, -15)
    zbody = comp.compress(bytes(body)) + comp.flush()
    header = f"format=8\nabi=1\nname={owner}\n\0".encode("utf-8")
    out = header + struct.pack("<I", ANT_DIFF_MAGIC) + zbody
    stats["delta_bytes"] = len(out)
    return out, stats


def diff_level_ebx(v_raw: bytes, m_raw: bytes, owner: str) -> tuple[bytes | None, dict]:
    """Diff LevelDescription / LevelData into TableHandler max_i32/rowset/u32set ops.

    Falls back (returns None with status 'fallback_*') whenever structural headers change
    or non-empty diffs cannot be expressed safely, so unknown edits stay in -Features.fbmod.
    """
    if v_raw == m_raw:
        return None, {"status": "unchanged"}
    v = parse_ebx(v_raw)
    m = parse_ebx(m_raw)
    if (
        v["rep"] != m["rep"]
        or v["exp"] != m["exp"]
        or v["nc"] != m["nc"]
        or len(v["imports"]) != len(m["imports"])
        or len(v["arrays"]) != len(m["arrays"])
    ):
        return None, {"status": "fallback_structural"}

    v_classes, v_insts = walk_ebx_instances(v)
    m_classes, m_insts = walk_ebx_instances(m)
    lines: list[str] = []
    stats: dict = {"status": "converted", "max_i32": 0, "ondemand_added": 0, "unlocks_added": 0}

    def _field_off(classes: list[dict], cidx: int, name: str) -> int | None:
        h = _djb2(name)
        for fn, _, _, fdo in classes[cidx]["fields"]:
            if _djb2(fn) == h:
                return fdo
        return None

    # 1. MemoryLevelDescriptionComponent PlatformScalableInt pools (max merge across 9 int32 slots)
    v_mem = [x for x in v_insts if x[2] == "MemoryLevelDescriptionComponent"]
    m_mem = [x for x in m_insts if x[2] == "MemoryLevelDescriptionComponent"]
    if len(v_mem) == len(m_mem) == 1:
        _, vc_idx, _, v_base, _, _ = v_mem[0]
        _, mc_idx, _, m_base, _, _ = m_mem[0]
        for fname in _MEM_POOL_FIELDS:
            v_fo = _field_off(v_classes, vc_idx, fname)
            m_fo = _field_off(m_classes, mc_idx, fname)
            if v_fo is None or m_fo is None:
                continue
            v_vals = struct.unpack_from("<9i", v["objs"], v_base + v_fo)
            m_vals = struct.unpack_from("<9i", m["objs"], m_base + m_fo)
            for slot in range(9):
                if m_vals[slot] > v_vals[slot]:
                    lines.append(f"max_i32=MemoryLevelDescriptionComponent.{fname}+{slot * 4},{m_vals[slot]}")
                    stats["max_i32"] += 1

    # 2. LevelDescriptionAsset.OnDemandBundles (rowset keyed by 4-byte BundleHash)
    v_lda = [x for x in v_insts if x[2] == "LevelDescriptionAsset"]
    m_lda = [x for x in m_insts if x[2] == "LevelDescriptionAsset"]
    if len(v_lda) == len(m_lda) == 1:
        _, vc_idx, _, v_base, _, _ = v_lda[0]
        _, mc_idx, _, m_base, _, _ = m_lda[0]
        v_fo = _field_off(v_classes, vc_idx, "OnDemandBundles")
        m_fo = _field_off(m_classes, mc_idx, "OnDemandBundles")
        if v_fo is not None and m_fo is not None:
            vai = struct.unpack_from("<I", v["objs"], v_base + v_fo)[0]
            mai = struct.unpack_from("<I", m["objs"], m_base + m_fo)[0]
            vo, vc_, _ = v["arrays"][vai]
            mo, mc_, _ = m["arrays"][mai]
            v_hashes = set()
            if vo and vc_:
                for k in range(vc_):
                    v_hashes.add(struct.unpack_from("<I", v["body"], vo + k * 12)[0])
            seen_h = set(v_hashes)
            if mo and mc_:
                for k in range(mc_):
                    bh, bp_off, sb_off = struct.unpack_from("<III", m["body"], mo + k * 12)
                    if bh in seen_h:
                        continue
                    seen_h.add(bh)
                    bp = _get_str(m["strs"], bp_off)
                    sb = _get_str(m["strs"], sb_off)
                    tmpl = struct.pack("<III", bh, 0, 0).hex()
                    lines.append(f"rowset=LevelDescriptionAsset.OnDemandBundles,12,4,{tmpl},4:{bp},8:{sb}")
                    stats["ondemand_added"] += 1

    # 3. LevelData.UnlockIdTable (u32set deduplicated union)
    v_ld = [x for x in v_insts if x[2] == "LevelData"]
    m_ld = [x for x in m_insts if x[2] == "LevelData"]
    if len(v_ld) == len(m_ld) == 1:
        _, vc_idx, _, v_base, _, _ = v_ld[0]
        _, mc_idx, _, m_base, _, _ = m_ld[0]
        v_fo = _field_off(v_classes, vc_idx, "UnlockIdTable")
        m_fo = _field_off(m_classes, mc_idx, "UnlockIdTable")
        if v_fo is not None and m_fo is not None:
            vai = struct.unpack_from("<I", v["objs"], v_base + v_fo)[0]
            mai = struct.unpack_from("<I", m["objs"], m_base + m_fo)[0]
            vo, vc_, _ = v["arrays"][vai]
            mo, mc_, _ = m["arrays"][mai]
            v_ids = set(struct.unpack_from(f"<{vc_}I", v["body"], vo)) if (vo and vc_) else set()
            m_ids = list(struct.unpack_from(f"<{mc_}I", m["body"], mo)) if (mo and mc_) else []
            added: list[str] = []
            seen_ids = set(v_ids)
            for u in m_ids:
                if u not in seen_ids:
                    seen_ids.add(u)
                    added.append(f"{u:08x}")
            for i in range(0, len(added), 64):
                lines.append("u32set=LevelData.UnlockIdTable," + ",".join(added[i:i + 64]))
            stats["unlocks_added"] = len(added)

    if not lines:
        return None, {"status": "fallback_other_edits"}
    payload = (f"format=1\nname={owner}\n" + "\n".join(lines) + "\n").encode("utf-8")
    return payload, stats


def diff_refs_table_grouped(
    v_raw: bytes,
    m_raw: bytes,
    owner: str,
    guid_to_bucket: dict[bytes, str],
    default_bucket: str,
) -> tuple[dict[str, bytes], list[dict]]:
    """Diff external reference arrays grouped by target output bucket."""
    v = parse_ebx(v_raw)
    m = parse_ebx(m_raw)
    lines_by_bucket: dict[str, list[str]] = collections.defaultdict(list)
    warnings = []
    limit = min(len(v["arrays"]), len(m["arrays"]))
    for ix in range(limit):
        vo, vc, _ = v["arrays"][ix]
        mo, mc, _ = m["arrays"][ix]
        v_ptrs = []
        if vo != 0 and vc > 0:
            for j in range(vc):
                p = struct.unpack_from("<I", v["body"], vo + j * 4)[0]
                if p >> 31:
                    v_ptrs.append(v["imports"][p & 0x7FFFFFFF])
        m_ptrs = []
        if mo != 0 and mc > 0:
            for j in range(mc):
                p = struct.unpack_from("<I", m["body"], mo + j * 4)[0]
                if p >> 31:
                    m_ptrs.append(m["imports"][p & 0x7FFFFFFF])
        v_set = set(v_ptrs)
        m_set = set(m_ptrs)
        added_by_bucket: dict[str, list[bytes]] = collections.defaultdict(list)
        seen_add = set()
        for g in m_ptrs:
            if g not in v_set and g not in seen_add:
                seen_add.add(g)
                bkt = guid_to_bucket.get(g[:16], default_bucket)
                added_by_bucket[bkt].append(g)
        removed = [g for g in v_ptrs if g not in m_set]
        if removed:
            warnings.append({"array": ix, "base_count": vc, "mod_count": mc, "removed": len(removed), "added": len(seen_add)})
        for bkt, glist in added_by_bucket.items():
            lines_by_bucket[bkt].append(f"refs={ix},{vc}," + ",".join(g.hex() for g in glist))
    out: dict[str, bytes] = {}
    for bkt, lines in lines_by_bucket.items():
        text = f"format=1\nname={owner}_{bkt}\n" + "\n".join(lines) + "\n"
        out[bkt] = text.encode("utf-8")
    return out, warnings


def diff_mvdb_grouped(
    v_raw: bytes,
    m_raw: bytes,
    owner: str,
    guid_to_bucket: dict[bytes, str],
    default_bucket: str,
) -> tuple[dict[str, bytes], dict]:
    """Diff MeshVariationDatabase entries grouped by target output bucket."""
    v_entries = _mvdb_entries(parse_ebx(v_raw))
    m_entries = _mvdb_entries(parse_ebx(m_raw))
    v_keys = {(mesh, vh) for mesh, vh, _ in v_entries}
    seen = set()
    lines_by_bucket: dict[str, list[str]] = collections.defaultdict(list)
    added_total = 0
    for mesh, vh, mats in m_entries:
        key = (mesh, vh)
        if key in v_keys or key in seen:
            continue
        seen.add(key)
        slots = [f"{mat.hex() if mat else '0'}:{mvar.hex() if mvar else '0'}" for mat, mvar in mats]
        bkt = guid_to_bucket.get(mesh[:16], default_bucket)
        lines_by_bucket[bkt].append(f"entry={mesh.hex()},{vh:08x}" + ("," + ",".join(slots) if slots else ""))
        added_total += 1
    out: dict[str, bytes] = {}
    for bkt, lines in lines_by_bucket.items():
        out[bkt] = (f"format=1\nname={owner}_{bkt}\n" + "\n".join(lines) + "\n").encode("utf-8")
    info = {"base_entries": len(v_entries), "mod_entries": len(m_entries), "added": added_total, "buckets": sorted(out.keys())}
    return out, info


def _extract_max_i32_lines(payload: bytes) -> list[str]:
    return [line.strip() for line in payload.decode("utf-8", errors="ignore").splitlines() if line.startswith("max_i32=")]


def merge_text_handler_payloads(handler: int, payloads: list[bytes], owner: str) -> bytes:
    """Losslessly merge multiple UTF-8 format=1 handler payloads (H_TABLE / H_MVDB)."""
    seen_lines: set[str] = set()
    body_lines: list[str] = []
    max_i32_vals: dict[str, int] = {}
    max_i32_order: list[str] = []

    for raw in payloads:
        text = raw.decode("utf-8", errors="replace")
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("format=") or s.startswith("name="):
                continue
            if handler == H_TABLE and s.startswith("max_i32=") and "," in s:
                key_part, val_part = s.rsplit(",", 1)
                try:
                    val = int(val_part.strip())
                except ValueError:
                    if s not in seen_lines:
                        seen_lines.add(s)
                        body_lines.append(s)
                    continue
                if key_part not in max_i32_vals:
                    max_i32_vals[key_part] = val
                    max_i32_order.append(key_part)
                elif val > max_i32_vals[key_part]:
                    max_i32_vals[key_part] = val
                continue
            if s not in seen_lines:
                seen_lines.add(s)
                body_lines.append(s)

    for k in max_i32_order:
        body_lines.append(f"{k},{max_i32_vals[k]}")
    out = f"format=1\nname={owner}\n" + "\n".join(body_lines) + "\n"
    return out.encode("utf-8")


def merge_loc_handler_payloads(payloads: list[bytes]) -> bytes | None:
    """Losslessly merge multiple binary H_TEXT / H_FROSTY_LOC payloads."""
    merged: dict[int, str] = {}
    for raw in payloads:
        if not raw.startswith(LOC_PREFIX):
            return None
        pos = len(LOC_PREFIX)
        if pos + 8 > len(raw):
            return None
        _ver, marker, count = struct.unpack_from("<HHI", raw, pos)
        if marker != 0xABCD:
            return None
        pos += 8
        for _ in range(count):
            if pos + 4 > len(raw):
                return None
            sid = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
            end = pos
            while True:
                if end + 2 > len(raw):
                    return None
                if raw[end] == 0 and raw[end + 1] == 0:
                    break
                end += 2
            text = raw[pos:end].decode("utf-16-le", errors="replace")
            pos = end + 2
            merged[sid] = text
    return build_loc_reg(list(merged.items()))


def _parse_tex_patch_payload(raw: bytes) -> tuple[bytes, int, list[tuple[int, bytes]]] | None:
    nul = raw.find(b"\0")
    if nul < 0 or nul + 5 > len(raw):
        return None
    magic = struct.unpack_from("<I", raw, nul + 1)[0]
    if magic != TEX_PATCH_MAGIC:
        return None
    try:
        body = zlib.decompress(raw[nul + 5:], -15)
    except zlib.error:
        return None
    if len(body) < 24:
        return None
    guid_le = body[:16]
    chunk_size, span_count = struct.unpack_from("<II", body, 16)
    pos = 24
    spans: list[tuple[int, bytes]] = []
    for _ in range(span_count):
        if pos + 8 > len(body):
            return None
        off, length = struct.unpack_from("<II", body, pos)
        pos += 8
        if pos + length > len(body) or off + length > chunk_size:
            return None
        spans.append((off, body[pos:pos + length]))
        pos += length
    return guid_le, chunk_size, spans


def merge_tex_patch_payloads(payloads: list[bytes], owner: str) -> tuple[bytes | None, int]:
    """Merge multiple format=1 (BWT1) TextureAsset chunk patches in load order."""
    parsed = [_parse_tex_patch_payload(p) for p in payloads]
    if any(x is None for x in parsed):
        return None, 0
    guid_le, chunk_size, _ = parsed[0]  # type: ignore[misc]
    for g, sz, _ in parsed[1:]:  # type: ignore[misc]
        if g != guid_le or sz != chunk_size:
            return None, 0

    overlaps = 0
    intervals: list[tuple[int, bytearray]] = []
    for _, _, spans in parsed:  # type: ignore[misc]
        for off, data in spans:
            if not data:
                continue
            new_start = off
            new_end = off + len(data)
            next_intervals: list[tuple[int, bytearray]] = []
            inserted = False
            for s_off, s_buf in intervals:
                s_end = s_off + len(s_buf)
                if s_end <= new_start:
                    next_intervals.append((s_off, s_buf))
                elif s_off >= new_end:
                    if not inserted:
                        next_intervals.append((new_start, bytearray(data)))
                        inserted = True
                    next_intervals.append((s_off, s_buf))
                else:
                    ov_start = max(s_off, new_start)
                    ov_end = min(s_end, new_end)
                    overlaps += ov_end - ov_start
                    if s_off < new_start:
                        next_intervals.append((s_off, bytearray(s_buf[:new_start - s_off])))
                    if not inserted:
                        next_intervals.append((new_start, bytearray(data)))
                        inserted = True
                    if s_end > new_end:
                        next_intervals.append((new_end, bytearray(s_buf[new_end - s_off:])))
            if not inserted:
                next_intervals.append((new_start, bytearray(data)))

            # Coalesce adjacent spans
            coalesced: list[tuple[int, bytearray]] = []
            for c_off, c_buf in next_intervals:
                if coalesced and coalesced[-1][0] + len(coalesced[-1][1]) == c_off:
                    coalesced[-1][1].extend(c_buf)
                else:
                    coalesced.append((c_off, c_buf))
            intervals = coalesced

    body = bytearray()
    body += guid_le
    body += struct.pack("<II", chunk_size, len(intervals))
    for s_off, s_buf in intervals:
        body += struct.pack("<II", s_off, len(s_buf)) + s_buf

    comp = zlib.compressobj(6, zlib.DEFLATED, -15)
    zbody = comp.compress(bytes(body)) + comp.flush()
    header = f"format=1\nname={owner}\n\0".encode("utf-8")
    return header + struct.pack("<I", TEX_PATCH_MAGIC) + zbody, overlaps


def _parse_ant_diff_payload(raw: bytes) -> dict | None:
    nul = raw.find(b"\0")
    if nul < 0 or nul + 5 > len(raw):
        return None
    magic = struct.unpack_from("<I", raw, nul + 1)[0]
    if magic != ANT_DIFF_MAGIC:
        return None
    try:
        body = zlib.decompress(raw[nul + 5:], -15)
    except zlib.error:
        return None
    if len(body) < 16:
        return None
    pos = 0
    n_van, n_added, n_exports, n_mod_stocks = struct.unpack_from("<IIII", body, pos)
    pos += 16

    exports: list[tuple[bytes, int]] = []
    for _ in range(n_exports):
        if pos + 20 > len(body):
            return None
        guid = body[pos:pos + 16]
        target = struct.unpack_from("<I", body, pos + 16)[0]
        pos += 20
        exports.append((guid, target))

    mod_stocks: list[tuple[int, int, object]] = []
    for _ in range(n_mod_stocks):
        if pos + 5 > len(body):
            return None
        stock_idx, mode = struct.unpack_from("<IB", body, pos)
        pos += 5
        if mode == 0:
            if pos + 4 > len(body):
                return None
            n_rel = struct.unpack_from("<i", body, pos)[0]
            pos += 4
            if n_rel < 0 or pos + 4 * n_rel + 4 > len(body):
                return None
            relocs = list(struct.unpack_from(f"<{n_rel}i", body, pos)) if n_rel else []
            pos += 4 * n_rel
            rb_len = struct.unpack_from("<i", body, pos)[0]
            pos += 4
            if rb_len < 0 or pos + rb_len > len(body):
                return None
            rb = body[pos:pos + rb_len]
            pos += rb_len
            mod_stocks.append((stock_idx, 0, (rb, relocs)))
        elif mode == 1:
            if pos + 16 > len(body):
                return None
            field_off, elem_size, base_count = struct.unpack_from("<iiI", body, pos)
            pos += 12
            if elem_size < 0:
                return None
            n_ip = struct.unpack_from("<i", body, pos)[0]
            pos += 4
            if n_ip < 0:
                return None
            ip: list[tuple[int, bytes, list[int]]] = []
            for _ in range(n_ip):
                if pos + 4 + elem_size + 4 > len(body):
                    return None
                slot = struct.unpack_from("<I", body, pos)[0]
                pos += 4
                eb = body[pos:pos + elem_size]
                pos += elem_size
                n_erel = struct.unpack_from("<i", body, pos)[0]
                pos += 4
                if n_erel < 0 or pos + 4 * n_erel > len(body):
                    return None
                erel = list(struct.unpack_from(f"<{n_erel}i", body, pos)) if n_erel else []
                pos += 4 * n_erel
                ip.append((slot, eb, erel))
            if pos + 4 > len(body):
                return None
            n_ap = struct.unpack_from("<i", body, pos)[0]
            pos += 4
            if n_ap < 0:
                return None
            ap: list[tuple[bytes, list[int]]] = []
            for _ in range(n_ap):
                if pos + elem_size + 4 > len(body):
                    return None
                eb = body[pos:pos + elem_size]
                pos += elem_size
                n_erel = struct.unpack_from("<i", body, pos)[0]
                pos += 4
                if n_erel < 0 or pos + 4 * n_erel > len(body):
                    return None
                erel = list(struct.unpack_from(f"<{n_erel}i", body, pos)) if n_erel else []
                pos += 4 * n_erel
                ap.append((eb, erel))
            mod_stocks.append((stock_idx, 1, {
                "field_off": field_off,
                "elem_size": elem_size,
                "base_count": base_count,
                "in_place": ip,
                "appends": ap,
            }))
        else:
            return None

    added_recs: list[tuple[bytes, list[int]]] = []
    for _ in range(n_added):
        if pos + 4 > len(body):
            return None
        n_rel = struct.unpack_from("<i", body, pos)[0]
        pos += 4
        if n_rel < 0 or pos + 4 * n_rel + 4 > len(body):
            return None
        relocs = list(struct.unpack_from(f"<{n_rel}i", body, pos)) if n_rel else []
        pos += 4 * n_rel
        rb_len = struct.unpack_from("<i", body, pos)[0]
        pos += 4
        if rb_len < 0 or pos + rb_len > len(body):
            return None
        rb = body[pos:pos + rb_len]
        pos += rb_len
        added_recs.append((rb, relocs))

    new_refl: bytes | None = None
    if pos < len(body):
        if pos + 4 > len(body):
            return None
        refl_len = struct.unpack_from("<i", body, pos)[0]
        pos += 4
        if refl_len < 0 or pos + refl_len > len(body):
            return None
        new_refl = body[pos:pos + refl_len]

    return {
        "n_van": n_van,
        "exports": exports,
        "mod_stocks": mod_stocks,
        "added_recs": added_recs,
        "new_refl": new_refl,
    }


def _rebase_ant_buf(buf: bytes, relocs: list[int], offset: int) -> bytes:
    if offset == 0 or not relocs:
        return buf
    out = bytearray(buf)
    for r in relocs:
        if 0 <= r <= len(out) - 4:
            v = _u32be(out, r)
            if v >= ANT_LOCAL:
                _p32be(out, r, v + offset)
    return bytes(out)


def merge_ant_diff_payloads(payloads: list[bytes], owner: str) -> tuple[bytes | None, dict]:
    """Merge multiple format=8 (BWL8) ANT bank delta payloads, rebasing ANT_LOCAL IDs."""
    parsed = [_parse_ant_diff_payload(p) for p in payloads]
    if any(x is None for x in parsed):
        return None, {"status": "invalid_payload"}
    n_van = parsed[0]["n_van"]  # type: ignore[index]
    if any(x["n_van"] != n_van for x in parsed[1:]):  # type: ignore[index]
        return None, {"status": "n_van_mismatch"}

    merged_exports: dict[bytes, int] = {}
    merged_stocks: dict[int, tuple[int, object]] = {}
    merged_added: list[tuple[bytes, list[int]]] = []
    merged_refl: bytes | None = None
    export_conflicts = 0
    stock_conflicts = 0

    for item in parsed:
        assert item is not None
        added_off = len(merged_added)

        for guid, target in item["exports"]:
            rebased = target + added_off if target >= ANT_LOCAL else target
            if guid in merged_exports and merged_exports[guid] != rebased:
                export_conflicts += 1
            merged_exports[guid] = rebased

        for stock_idx, mode, payload in item["mod_stocks"]:
            if mode == 0:
                rb, relocs = payload  # type: ignore[misc]
                rb_rebased = _rebase_ant_buf(rb, relocs, added_off)
                if stock_idx in merged_stocks:
                    em, ep = merged_stocks[stock_idx]
                    if em == 0 and ep == (rb_rebased, relocs):  # type: ignore[comparison-overlap]
                        continue
                    stock_conflicts += 1
                    return None, {"status": "stock_conflict", "stock_idx": stock_idx, "stock_conflicts": stock_conflicts}
                merged_stocks[stock_idx] = (0, (rb_rebased, relocs))
            else:
                pd = payload  # type: ignore[assignment]
                ip_new = [(slot, _rebase_ant_buf(eb, erel, added_off), list(erel)) for slot, eb, erel in pd["in_place"]]
                ap_new = [(_rebase_ant_buf(eb, erel, added_off), list(erel)) for eb, erel in pd["appends"]]
                if stock_idx in merged_stocks:
                    em, ep = merged_stocks[stock_idx]
                    if (
                        em == 1
                        and ep["field_off"] == pd["field_off"]  # type: ignore[index]
                        and ep["elem_size"] == pd["elem_size"]  # type: ignore[index]
                        and ep["base_count"] == pd["base_count"]  # type: ignore[index]
                    ):
                        ip_map = {slot: (eb, erel) for slot, eb, erel in ep["in_place"]}  # type: ignore[index]
                        for slot, eb, erel in ip_new:
                            ip_map[slot] = (eb, erel)
                        ep["in_place"] = [(s, eb, erel) for s, (eb, erel) in ip_map.items()]  # type: ignore[index]
                        ep["appends"].extend(ap_new)  # type: ignore[index]
                        continue
                    stock_conflicts += 1
                    return None, {"status": "stock_conflict", "stock_idx": stock_idx, "stock_conflicts": stock_conflicts}
                merged_stocks[stock_idx] = (1, {
                    "field_off": pd["field_off"],
                    "elem_size": pd["elem_size"],
                    "base_count": pd["base_count"],
                    "in_place": ip_new,
                    "appends": ap_new,
                })

        for rb, relocs in item["added_recs"]:
            merged_added.append((_rebase_ant_buf(rb, relocs, added_off), list(relocs)))

        if item["new_refl"] is not None:
            if merged_refl is not None and merged_refl != item["new_refl"]:
                return None, {"status": "refl_conflict"}
            merged_refl = item["new_refl"]

    body = bytearray()
    body += struct.pack("<IIII", n_van, len(merged_added), len(merged_exports), len(merged_stocks))
    for guid, target in merged_exports.items():
        body += guid + struct.pack("<I", target)
    for stock_idx in sorted(merged_stocks.keys()):
        mode, payload = merged_stocks[stock_idx]
        body += struct.pack("<IB", stock_idx, mode)
        if mode == 0:
            rb, relocs = payload  # type: ignore[misc]
            body += struct.pack("<i", len(relocs))
            if relocs:
                body += struct.pack(f"<{len(relocs)}i", *relocs)
            body += struct.pack("<i", len(rb)) + rb
        else:
            pd = payload  # type: ignore[assignment]
            body += struct.pack("<iiI", pd["field_off"], pd["elem_size"], pd["base_count"])
            ip = pd["in_place"]
            body += struct.pack("<i", len(ip))
            for slot, eb, erel in ip:
                body += struct.pack("<I", slot) + eb + struct.pack("<i", len(erel))
                if erel:
                    body += struct.pack(f"<{len(erel)}i", *erel)
            ap = pd["appends"]
            body += struct.pack("<i", len(ap))
            for eb, erel in ap:
                body += eb + struct.pack("<i", len(erel))
                if erel:
                    body += struct.pack(f"<{len(erel)}i", *erel)
    for rb, relocs in merged_added:
        body += struct.pack("<i", len(relocs))
        if relocs:
            body += struct.pack(f"<{len(relocs)}i", *relocs)
        body += struct.pack("<i", len(rb)) + rb
    if merged_refl is not None:
        body += struct.pack("<i", len(merged_refl)) + merged_refl

    comp = zlib.compressobj(6, zlib.DEFLATED, -15)
    zbody = comp.compress(bytes(body)) + comp.flush()
    header = f"format=8\nabi=1\nname={owner}\n\0".encode("utf-8")
    out = header + struct.pack("<I", ANT_DIFF_MAGIC) + zbody
    return out, {
        "status": "merged",
        "base_records": n_van,
        "added": len(merged_added),
        "exports": len(merged_exports),
        "mod_stocks": len(merged_stocks),
        "export_conflicts": export_conflicts,
        "stock_conflicts": stock_conflicts,
    }




class HandlerMerger(ABC):
    """Abstract payload merger for a BF1WeaponBase custom handler hash."""

    handler_hashes: tuple[int, ...] = ()

    @abstractmethod
    def merge(
        self,
        payloads: list[bytes],
        *,
        handler_id: int,
        owner: str,
    ) -> tuple[bytes | None, dict]:
        ...


class TextTableHandlerMerger(HandlerMerger):
    handler_hashes = (H_TABLE, H_MVDB)

    def merge(self, payloads, *, handler_id, owner):
        return merge_text_handler_payloads(handler_id, payloads, owner), {"status": "merged_text"}


class LocHandlerMerger(HandlerMerger):
    handler_hashes = (H_TEXT, H_FROSTY_LOC)

    def merge(self, payloads, *, handler_id, owner):
        merged = merge_loc_handler_payloads(payloads)
        return merged, {"status": "merged_loc" if merged is not None else "loc_incompatible"}


class TexPatchHandlerMerger(HandlerMerger):
    handler_hashes = (H_TEX,)

    def merge(self, payloads, *, handler_id, owner):
        merged, overlaps = merge_tex_patch_payloads(payloads, owner)
        return merged, {"status": "merged_tex" if merged is not None else "tex_incompatible", "overlaps": overlaps}


class AntDiffHandlerMerger(HandlerMerger):
    handler_hashes = (H_ANT,)

    def merge(self, payloads, *, handler_id, owner):
        return merge_ant_diff_payloads(payloads, owner)


class HandlerMergerRegistry:
    """Factory/Registry dispatching custom-handler payload merges by Frosty handler hash."""

    def __init__(self) -> None:
        self._by_hash: dict[int, HandlerMerger] = {}

    def register(self, merger: HandlerMerger) -> HandlerMerger:
        for h in merger.handler_hashes:
            self._by_hash[h] = merger
        return merger

    def get(self, handler_hash: int) -> HandlerMerger | None:
        return self._by_hash.get(handler_hash)

    def merge_group(
        self,
        handler_id: int,
        payloads: list[bytes],
        owner: str,
    ) -> tuple[bytes | None, dict]:
        if not payloads:
            return None, {"status": "empty"}
        if len(payloads) == 1:
            return payloads[0], {"status": "single"}
        if all(p == payloads[0] for p in payloads[1:]):
            return payloads[0], {"status": "identical"}
        merger = self.get(handler_id)
        if merger is None:
            return None, {"status": "unknown_handler"}
        return merger.merge(payloads, handler_id=handler_id, owner=owner)


HANDLER_MERGER_REGISTRY = HandlerMergerRegistry()
HANDLER_MERGER_REGISTRY.register(TextTableHandlerMerger())
HANDLER_MERGER_REGISTRY.register(LocHandlerMerger())
HANDLER_MERGER_REGISTRY.register(TexPatchHandlerMerger())
HANDLER_MERGER_REGISTRY.register(AntDiffHandlerMerger())


def _try_merge_handler_group(
    handler_id: int,
    payloads: list[bytes],
    owner: str,
) -> tuple[bytes | None, dict]:
    """Attempt lossless merge for multiple payloads sharing the same non-zero handler ID."""
    return HANDLER_MERGER_REGISTRY.merge_group(handler_id, payloads, owner)
