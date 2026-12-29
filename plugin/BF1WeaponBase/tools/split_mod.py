"""Split a full-replacement BF1 Frosty v5 .fbmod into modular Weapons + Features packages.

Usage:
  python split_mod.py --input <mod.fbmod> --vanilla-dir <dir> --out-dir <dir>
                      [--owner <name>] [--weapons-name <file>] [--features-name <file>]
                      [--report <report.json>] [--dry-run]

The vanilla directory must contain:
  ebx/<path_with___>.ebx   (or ebx/<path>.ebx) for shared vanilla EBX tables:
      gameplay/kits/*, *_networkregistry_win32, ui/metadata/uiweaponmetadata,
      */meshvariationdb_win32, localization/fs_*_loc
  loc/<guid>.chunk         vanilla BinaryChunk and HistogramChunk files referenced by fs_*_loc

Outputs (streamed with 4 MB buffers; safe for 10+ GB archives):
  <stem>-Weapons.fbmod     Converted BF1WeaponBase handlers (Table/Mvdb/Text) plus all added
                           weapon EBX/RES/chunks/bundles and *_win32_antstate banks.
  <stem>-Features.fbmod    Remaining non-weapon vanilla overrides (vehicles, characters, gadgets,
                           vanilla weapon tweaks, UI widgets/logic, shaders, fonts, etc.).
                           Omitted if the mod has no non-weapon feature overrides.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import struct
import sys
import tempfile
import uuid
import zlib
from pathlib import Path

H_TABLE = 0x6CB624BF  # InventoryData -> TableHandler
H_TEXT = 0x9478D67A   # UIItemDescriptionAsset -> TextHandler
H_MVDB = 0x96DCF822   # MeshVariationDatabase -> MvdbHandler

WEAPON_RES_TYPES = {
    0x6BDE20BA,  # TextureAsset
    0x49B156D4,  # MeshSet
    0x51A3C853,  # AntState (level animation bank)
}

KIND_NAMES = ("embed", "ebx", "res", "chunk", "bundle")
KIND_CODE = {k: i for i, k in enumerate(KIND_NAMES)}

LOC_PREFIX = (
    b"FsLocalizationPlugin.ModifiedFsLocalizationAsset, FsLocalizationPlugin, "
    b"Version=1.0.0.0, Culture=neutral, PublicKeyToken=null\0"
)

STREAM_CHUNK = 4 * 1024 * 1024


# ---------------------------------------------------------------------------
# Pure-Python CAS decompression (raw / zlib / LZ4 block)
# ---------------------------------------------------------------------------

def _lz4_decompress(src: bytes, expected_len: int) -> bytes:
    """Pure-Python LZ4 raw block decoder (handles overlapping matches)."""
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while i < n:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        out.extend(src[i:i + lit_len])
        i += lit_len
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            raise ValueError(f"invalid LZ4 match offset {offset} at out={len(out)}")
        match_len = (token & 0x0F) + 4
        if match_len == 19:
            while i < n:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        if offset >= match_len:
            out.extend(out[start:start + match_len])
        else:
            for k in range(match_len):
                out.append(out[start + k])
    if len(out) != expected_len:
        raise ValueError(f"LZ4 size mismatch: got {len(out)}, expected {expected_len}")
    return bytes(out)


def decode_cas(raw: bytes, expected_size: int | None = None) -> bytes:
    out = bytearray()
    p = 0
    total = len(raw)
    while p < total:
        if p + 8 > total:
            raise ValueError("truncated CAS block header")
        unc = struct.unpack_from(">I", raw, p)[0]
        kind = raw[p + 4] & 0x0F
        comp = ((raw[p + 5] & 0x0F) << 16) | (raw[p + 6] << 8) | raw[p + 7]
        p += 8
        if kind == 0:
            chunk = raw[p:p + unc]
            if len(chunk) != unc:
                raise ValueError("truncated raw CAS block")
            out.extend(chunk)
            p += unc
        elif kind == 2:
            chunk = raw[p:p + comp]
            dec = zlib.decompress(chunk)
            if len(dec) != unc:
                raise ValueError(f"zlib CAS block size mismatch: {len(dec)} != {unc}")
            out.extend(dec)
            p += comp
        elif kind == 9:
            chunk = raw[p:p + comp]
            out.extend(_lz4_decompress(chunk, unc))
            p += comp
        elif kind == 15:
            # Zstd or Oodle not expected in BF1; fail explicitly.
            raise ValueError(f"unsupported CAS codec {kind}")
        else:
            raise ValueError(f"unsupported CAS codec {kind}")
    if expected_size is not None and len(out) != expected_size:
        raise ValueError(f"CAS unpacked size mismatch: {len(out)} != {expected_size}")
    return bytes(out)


# ---------------------------------------------------------------------------
# Streaming Frosty v5 .fbmod reader & writer
# ---------------------------------------------------------------------------

class FbmodReader:
    def __init__(self, path: Path):
        self.path = Path(path)
        with self.path.open("rb") as f:
            magic = f.read(8)
            if magic != b"FROSTY\0\1":
                raise ValueError(f"not a Frosty archive: {self.path}")
            version, data_off, table_count = struct.unpack("<IQI", f.read(16))
            if version != 5:
                raise ValueError(f"expected Frosty v5 archive, got v{version}: {self.path}")
            meta = f.read(data_off - 24)
            table = struct.unpack(f"<{table_count * 2}Q", f.read(table_count * 16))
            self.payload_base = data_off + table_count * 16

        pos = 0

        def u8():
            nonlocal pos
            v = meta[pos]
            pos += 1
            return v

        def u32():
            nonlocal pos
            v = struct.unpack_from("<I", meta, pos)[0]
            pos += 4
            return v

        def i32():
            nonlocal pos
            v = struct.unpack_from("<i", meta, pos)[0]
            pos += 4
            return v

        def u64():
            nonlocal pos
            v = struct.unpack_from("<Q", meta, pos)[0]
            pos += 8
            return v

        def nul():
            nonlocal pos
            end = meta.index(0, pos)
            s = meta[pos:end].decode("utf-8", errors="replace")
            pos = end + 1
            return s

        plen = u8()
        self.profile = meta[pos:pos + plen].decode("ascii")
        pos += plen
        self.head = u32()
        self.details = [nul() for _ in range(6)]
        rec_count = u32()
        self.records = []
        for _ in range(rec_count):
            code = u8()
            if code >= len(KIND_NAMES):
                raise ValueError(f"unknown record kind code {code}")
            kind = KIND_NAMES[code]
            idx = i32()
            name = nul()
            rec = {
                "kind": kind,
                "index": idx,
                "name": name,
                "sha1": b"",
                "size": 0,
                "flags": 0,
                "handler": 0,
                "user_data": "",
                "file_offset": 0,
                "stored_size": 0,
            }
            if idx >= 0:
                rec["sha1"] = meta[pos:pos + 20]
                pos += 20
                rec["size"] = u64()
                rec["flags"] = u8()
                rec["handler"] = u32()
                rec["user_data"] = nul()
                rec["file_offset"] = self.payload_base + table[idx * 2]
                rec["stored_size"] = table[idx * 2 + 1]
            bcnt = u32()
            rec["bundles"] = struct.unpack_from(f"<{bcnt}i", meta, pos) if bcnt else ()
            pos += 4 * bcnt
            extra_start = pos
            if kind == "res":
                res_type = u32()
                res_rid = u64()
                mlen = u32()
                pos += mlen
                rec["res_type"] = res_type
                rec["res_rid"] = res_rid
            elif kind == "chunk":
                pos += 24
            elif kind == "bundle":
                nul()
                u32()
            rec["extra_bytes"] = meta[extra_start:pos]
            self.records.append(rec)

    def read_stored(self, rec: dict) -> bytes:
        with self.path.open("rb") as f:
            f.seek(rec["file_offset"])
            data = f.read(rec["stored_size"])
        if len(data) != rec["stored_size"]:
            raise IOError(f"truncated payload for {rec['name']}")
        return data

    def read_unpacked(self, rec: dict) -> bytes:
        return decode_cas(self.read_stored(rec), rec["size"])


def write_fbmod_streaming(dest: Path, profile: str, head: int, details: list[str], specs: list[dict]) -> tuple[int, int]:
    """Write a Frosty v5 .fbmod streaming slice payloads in 4 MB chunks.

    Each spec with a payload must provide either:
      - payload_bytes: bytes (small generated handler payload)
      - payload_slice: (src_path, file_offset, stored_size, sha1_bytes)
    """
    prof_b = profile.encode("ascii")
    header = bytearray(b"FROSTY\0\1")
    header += struct.pack("<IQI", 5, 0, 0)
    header += struct.pack("<B", len(prof_b)) + prof_b
    header += struct.pack("<I", head)
    for s in details:
        header += s.encode("utf-8") + b"\0"
    header += struct.pack("<I", len(specs))

    # Deduplicate payload slots by SHA-1.
    slots: list[tuple] = []
    sha_to_idx: dict[bytes, int] = {}

    for rec in specs:
        k = KIND_CODE[rec["kind"]]
        idx = -1
        sha = b""
        if "payload_bytes" in rec and rec["payload_bytes"] is not None:
            pb = rec["payload_bytes"]
            sha = hashlib.sha1(pb).digest()
            if sha not in sha_to_idx:
                sha_to_idx[sha] = len(slots)
                slots.append(("bytes", pb))
            idx = sha_to_idx[sha]
        elif "payload_slice" in rec and rec["payload_slice"] is not None:
            src_path, off, sz, sha = rec["payload_slice"]
            if sha not in sha_to_idx:
                sha_to_idx[sha] = len(slots)
                slots.append(("slice", src_path, off, sz))
            idx = sha_to_idx[sha]

        header += struct.pack("<Bi", k, idx) + rec["name"].encode("utf-8") + b"\0"
        if idx >= 0:
            header += sha + struct.pack("<QBI", rec["size"], rec["flags"], rec["handler"])
            header += rec.get("user_data", "").encode("utf-8") + b"\0"
        bundles = rec.get("bundles", ())
        header += struct.pack("<I", len(bundles))
        if bundles:
            header += struct.pack(f"<{len(bundles)}i", *bundles)
        header += rec.get("extra_bytes", b"")

    struct.pack_into("<QI", header, 12, len(header), len(slots))

    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as td:
        tp = Path(td) / dest.name
        table = bytearray()
        at = 0
        # Keep one open handle per source path when streaming many slices.
        src_handles = {}
        try:
            with tp.open("wb") as out:
                out.write(header)
                out.write(bytes(16 * len(slots)))
                for slot in slots:
                    if slot[0] == "bytes":
                        pb = slot[1]
                        out.write(pb)
                        table += struct.pack("<QQ", at, len(pb))
                        at += len(pb)
                    else:
                        _, src_path, off, sz = slot
                        sf = src_handles.get(src_path)
                        if sf is None:
                            sf = open(src_path, "rb")
                            src_handles[src_path] = sf
                        sf.seek(off)
                        rem = sz
                        while rem > 0:
                            buf = sf.read(min(STREAM_CHUNK, rem))
                            if not buf:
                                raise IOError(f"unexpected EOF while streaming {src_path}")
                            out.write(buf)
                            rem -= len(buf)
                        table += struct.pack("<QQ", at, sz)
                        at += sz
                out.seek(len(header))
                out.write(table)
        finally:
            for sf in src_handles.values():
                sf.close()
        os.replace(tp, dest)
    return len(slots), dest.stat().st_size


# ---------------------------------------------------------------------------
# Pure-Python EBX parser & shared-table differs
# ---------------------------------------------------------------------------

def parse_ebx(data: bytes) -> dict:
    magic, start, size, imp, rep, exp, unk, nc, nf, ns, nst, na, nb = (
        *struct.unpack_from("<4I", data, 0),
        *struct.unpack_from("<6H", data, 16),
        *struct.unpack_from("<3I", data, 28),
    )
    if magic != 0x0FB2D1CE or start + size != len(data):
        raise ValueError("invalid EBX header or size")
    imports = [data[64 + 32 * i:96 + 32 * i] for i in range(imp)]
    d0 = 64 + 32 * imp
    field_at = d0 + ns
    class_at = field_at + 16 * nf
    inst_at = class_at + 16 * nc
    arr_at = (inst_at + 4 * rep + 15) & ~15
    arrays = [struct.unpack_from("<III", data, arr_at + 12 * i) for i in range(na)]
    strs = data[start:start + nst]
    objs = data[start + nst:start + nst + nb]
    body = data[start + nst + nb:]
    return {
        "raw": data,
        "imports": imports,
        "arrays": arrays,
        "strs": strs,
        "objs": objs,
        "body": body,
        "rep": rep,
        "exp": exp,
        "nc": nc,
        "nf": nf,
        "field_at": field_at,
        "class_at": class_at,
        "inst_at": inst_at,
    }


def _djb2(name: str) -> int:
    h = 5381
    for b in name.encode("utf-8"):
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    return h


def _find_field_offset(ebx: dict, class_idx: int, field_hash: int, depth: int = 0) -> int | None:
    if depth > 32 or class_idx < 0 or class_idx >= ebx["nc"]:
        return None
    raw = ebx["raw"]
    c_off = ebx["class_at"] + class_idx * 16
    field_start = struct.unpack_from("<I", raw, c_off + 4)[0]
    field_count = raw[c_off + 8]
    dollar = _djb2("$")
    for i in range(field_count):
        fi = field_start + i
        if fi >= ebx["nf"]:
            break
        f_off = ebx["field_at"] + fi * 16
        fh, ft, f_cls, f_data_off = struct.unpack_from("<IHHI", raw, f_off)
        if fh == field_hash:
            return f_data_off
        if fh == dollar:
            sub = _find_field_offset(ebx, f_cls, field_hash, depth + 1)
            if sub is not None:
                return sub
    return None


def _get_str(strs: bytes, off: int) -> str:
    if off >= len(strs):
        return ""
    end = strs.find(b"\0", off)
    if end < 0:
        end = len(strs)
    return strs[off:end].decode("utf-8", errors="replace")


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
            warnings.append({"array": ix, "vanilla_count": vc, "mod_count": mc, "removed": len(removed), "added": len(added)})
        if added:
            lines.append(f"refs={ix},{vc}," + ",".join(g.hex() for g in added))
    if not lines:
        return None, warnings
    text = f"format=1\nname={owner}\n" + "\n".join(lines) + "\n"
    return text.encode("utf-8"), warnings


def diff_uiweaponmetadata(v_raw: bytes, m_raw: bytes, owner: str) -> tuple[bytes | None, dict]:
    """Diff UIWeaponMetaData rows by ID_P_WNAME multiset and remap sub-array types to vanilla."""
    v = parse_ebx(v_raw)
    m = parse_ebx(m_raw)
    row_size = 144
    base_off = 60
    arr_idx = 1
    str_fields = (12, 20, 24, 28, 32, 36, 40, 44, 64, 68)
    sub_fields = ((0, 4), (112, 8), (116, 8))

    v_cnt = v["arrays"][arr_idx][1]
    m_cnt = m["arrays"][arr_idx][1]

    # Infer vanilla sub-array type IDs from existing vanilla rows so merged EBX stays type-consistent.
    vanilla_nonempty_type = {}
    vanilla_empty_type = {}
    for i in range(v_cnt):
        row = v["objs"][base_off + i * row_size:base_off + (i + 1) * row_size]
        for off, _ in sub_fields:
            ai = struct.unpack_from("<I", row, off)[0]
            if ai < len(v["arrays"]):
                _, ac, at = v["arrays"][ai]
                if ac > 0 and off not in vanilla_nonempty_type:
                    vanilla_nonempty_type[off] = at
                elif ac == 0 and off not in vanilla_empty_type:
                    vanilla_empty_type[off] = at
    for off, _ in sub_fields:
        if off not in vanilla_nonempty_type:
            vanilla_nonempty_type[off] = vanilla_empty_type.get(off, 0)
        if off not in vanilla_empty_type:
            vanilla_empty_type[off] = vanilla_nonempty_type[off]

    def row_name(d: dict, idx: int) -> str:
        row = d["objs"][base_off + idx * row_size:base_off + (idx + 1) * row_size]
        return _get_str(d["strs"], struct.unpack_from("<I", row, 12)[0])

    v_counts = collections.Counter(row_name(v, i) for i in range(v_cnt))
    m_counts = collections.Counter(row_name(m, i) for i in range(m_cnt))
    extra_needed = m_counts - v_counts

    # Collect added rows; when a name appears more times than in vanilla, pick the surplus rows
    # (prefer rows whose exact (k0,k1,k2,k3) signature is not present in vanilla).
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
                target_type = vanilla_nonempty_type[off] if ac > 0 else vanilla_empty_type[off]
                arr_specs.append(f"{off}/{target_type}/{elem_size}/{abytes.hex()}")
                struct.pack_into("<I", row, off, 0)
            # Determine class index of items in root's inst list (vanilla UIWeaponMetaData uses cls=2).
            cls_idx = v["rep"] - 1
            item_text = f"item={arr_idx},{cls_idx},{base_off},{row_size},{row.hex()}"
            if texts:
                item_text += "," + ",".join(texts)
            item_text += ";" + ";".join(arr_specs)
            lines.append(item_text)
            added_names.append(name)

    removed_names = dict(v_counts - m_counts)
    info = {"added": len(added_names), "removed": removed_names, "vanilla_count": v_cnt, "mod_count": m_cnt}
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
    info = {"vanilla_entries": len(v_entries), "mod_entries": len(m_entries), "added": len(lines)}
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


# ---------------------------------------------------------------------------
# Vanilla asset resolver
# ---------------------------------------------------------------------------

def find_vanilla_ebx(vanilla_dir: Path, name: str) -> Path | None:
    nc = name.casefold()
    candidates = [
        vanilla_dir / "ebx" / (nc.replace("/", "__") + ".ebx"),
        vanilla_dir / "ebx" / Path(nc + ".ebx"),
        vanilla_dir / (nc.replace("/", "__") + ".ebx"),
        vanilla_dir / Path(nc + ".ebx"),
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def find_vanilla_chunk(vanilla_dir: Path, guid_str: str) -> Path | None:
    gc = guid_str.casefold()
    for sub in ("loc", "chunks", ""):
        p = vanilla_dir / sub / f"{gc}.chunk" if sub else vanilla_dir / f"{gc}.chunk"
        if p.exists():
            return p
    return None


def is_kit_or_netreg(name_cf: str) -> bool:
    return (
        name_cf.startswith("gameplay/kits/")
        or "/kits/" in name_cf
        or name_cf.endswith("_networkregistry_win32")
    )


def is_mvdb(name_cf: str) -> bool:
    return name_cf.endswith("/meshvariationdb_win32")


def is_loc_ebx(name_cf: str) -> bool:
    return name_cf.startswith("localization/fs_") and name_cf.endswith("_loc")


# ---------------------------------------------------------------------------
# Main splitter
# ---------------------------------------------------------------------------

def split_mod(
    input_path: Path,
    vanilla_dir: Path,
    out_dir: Path,
    owner: str | None = None,
    weapons_name: str | None = None,
    features_name: str | None = None,
    dry_run: bool = False,
) -> dict:
    reader = FbmodReader(input_path)
    stem = input_path.stem
    owner = owner or "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in (reader.details[0] or stem))
    weapons_path = out_dir / (weapons_name or f"{stem}-Weapons.fbmod")
    features_path = out_dir / (features_name or f"{stem}-Features.fbmod")

    chunks_by_guid = {
        r["name"].casefold(): r for r in reader.records if r["kind"] == "chunk" and r["index"] >= 0
    }

    # Pre-scan localization EBX files to identify replacement loc/histogram chunk GUIDs to drop.
    dropped_chunks: set[str] = set()
    loc_handlers: dict[str, bytes] = {}
    loc_report: dict[str, dict] = {}
    missing_vanilla: list[str] = []

    for r in reader.records:
        if r["kind"] != "ebx" or r["index"] < 0 or (r["flags"] & 0x08):
            continue
        nc = r["name"].casefold()
        if not is_loc_ebx(nc):
            continue
        ve = find_vanilla_ebx(vanilla_dir, nc)
        if ve is None:
            missing_vanilla.append(r["name"])
            continue
        v_bin_g, v_hist_g = extract_loc_guids(ve.read_bytes())
        m_bin_g, m_hist_g = extract_loc_guids(reader.read_unpacked(r))
        bin_g = m_bin_g or v_bin_g
        hist_g = m_hist_g or v_hist_g
        for g in (v_bin_g, v_hist_g, m_bin_g, m_hist_g):
            if g:
                dropped_chunks.add(g.casefold())

        m_bin_rec = chunks_by_guid.get(bin_g.casefold()) if bin_g else None
        m_hist_rec = chunks_by_guid.get(hist_g.casefold()) if hist_g else None
        if m_bin_rec is None and m_hist_rec is None:
            loc_report[r["name"]] = {"status": "dropped_unchanged"}
            continue
        v_bin_p = find_vanilla_chunk(vanilla_dir, v_bin_g) if v_bin_g else None
        v_hist_p = find_vanilla_chunk(vanilla_dir, v_hist_g) if v_hist_g else None
        if v_bin_p is None or v_hist_p is None:
            missing_vanilla.append(f"{r['name']} (chunks {v_bin_g}, {v_hist_g})")
            continue
        v_str_raw = v_bin_p.read_bytes()
        v_hist_raw = v_hist_p.read_bytes()
        m_str_raw = reader.read_unpacked(m_bin_rec) if m_bin_rec else v_str_raw
        m_hist_raw = reader.read_unpacked(m_hist_rec) if m_hist_rec else v_hist_raw
        v_map = decode_loc_chunk(v_str_raw, v_hist_raw)
        m_map = decode_loc_chunk(m_str_raw, m_hist_raw)
        diff_entries = [(sid, txt) for sid, txt in m_map.items() if v_map.get(sid) != txt]
        loc_report[r["name"]] = {"vanilla_strings": len(v_map), "mod_strings": len(m_map), "changed_or_added": len(diff_entries)}
        if diff_entries:
            loc_handlers[nc] = build_loc_reg(diff_entries)

    weapons_specs: list[dict] = []
    features_specs: list[dict] = []
    non_additive_arrays: list[dict] = []
    converted = {"refs": 0, "refs_dropped": 0, "ui": 0, "mvdb": 0, "loc": 0, "loc_dropped": 0, "dropped_chunks": 0}
    ui_report = None
    mvdb_reports: dict[str, dict] = {}
    has_antstate = False

    def slice_spec(rec: dict) -> dict:
        return {
            "kind": rec["kind"],
            "name": rec["name"],
            "size": rec["size"],
            "flags": rec["flags"],
            "handler": rec["handler"],
            "user_data": rec["user_data"],
            "bundles": rec["bundles"],
            "extra_bytes": rec["extra_bytes"],
            "payload_slice": (str(reader.path), rec["file_offset"], rec["stored_size"], rec["sha1"]) if rec["index"] >= 0 else None,
        }

    def handler_spec(name: str, handler_id: int, payload: bytes) -> dict:
        return {
            "kind": "ebx",
            "name": name,
            "size": len(payload),
            "flags": 0,
            "handler": handler_id,
            "user_data": "",
            "bundles": (),
            "extra_bytes": b"",
            "payload_bytes": payload,
        }

    for r in reader.records:
        kind = r["kind"]
        nc = r["name"].casefold()

        if kind == "embed":
            weapons_specs.append(slice_spec(r))
            features_specs.append(slice_spec(r))
            continue

        if kind == "bundle":
            weapons_specs.append(slice_spec(r))
            continue

        if kind == "chunk":
            if nc in dropped_chunks:
                converted["dropped_chunks"] += 1
                continue
            weapons_specs.append(slice_spec(r))
            continue

        if kind == "res":
            if r["index"] < 0 or r.get("res_type") in WEAPON_RES_TYPES:
                if r.get("res_type") == 0x51A3C853:
                    has_antstate = True
                weapons_specs.append(slice_spec(r))
            else:
                features_specs.append(slice_spec(r))
            continue

        # EBX
        if r["index"] < 0 or (r["flags"] & 0x08):
            weapons_specs.append(slice_spec(r))
            continue

        # Modified vanilla EBX (flags & 0x08 == 0 and index >= 0)
        if is_loc_ebx(nc):
            if nc in loc_handlers:
                weapons_specs.append(handler_spec(r["name"], H_TEXT, loc_handlers[nc]))
                converted["loc"] += 1
            else:
                converted["loc_dropped"] += 1
            continue

        if is_kit_or_netreg(nc):
            ve = find_vanilla_ebx(vanilla_dir, nc)
            if ve is None:
                missing_vanilla.append(r["name"])
                features_specs.append(slice_spec(r))
                continue
            reg, warns = diff_refs_table(ve.read_bytes(), reader.read_unpacked(r), owner)
            if warns:
                non_additive_arrays.append({"table": r["name"], "arrays": warns})
            if reg is not None:
                weapons_specs.append(handler_spec(r["name"], H_TABLE, reg))
                converted["refs"] += 1
            else:
                converted["refs_dropped"] += 1
            continue

        if nc == "ui/metadata/uiweaponmetadata":
            ve = find_vanilla_ebx(vanilla_dir, nc)
            if ve is None:
                missing_vanilla.append(r["name"])
                features_specs.append(slice_spec(r))
                continue
            reg, ui_report = diff_uiweaponmetadata(ve.read_bytes(), reader.read_unpacked(r), owner)
            if reg is not None:
                weapons_specs.append(handler_spec(r["name"], H_TABLE, reg))
                converted["ui"] += 1
            continue

        if is_mvdb(nc):
            ve = find_vanilla_ebx(vanilla_dir, nc)
            if ve is None:
                missing_vanilla.append(r["name"])
                features_specs.append(slice_spec(r))
                continue
            reg, m_info = diff_mvdb(ve.read_bytes(), reader.read_unpacked(r), owner)
            mvdb_reports[r["name"]] = m_info
            if reg is not None:
                weapons_specs.append(handler_spec(r["name"], H_MVDB, reg))
                converted["mvdb"] += 1
            continue

        # Everything else modifying a vanilla EBX belongs in the Features package.
        features_specs.append(slice_spec(r))

    non_embed_features = sum(1 for s in features_specs if s["kind"] != "embed")
    w_meta = list(reader.details)
    w_meta[0] = f"{reader.details[0] or stem} (Weapons)"
    f_meta = list(reader.details)
    f_meta[0] = f"{reader.details[0] or stem} (Features)"

    w_slots = w_size = f_slots = f_size = 0
    if not dry_run:
        w_slots, w_size = write_fbmod_streaming(weapons_path, reader.profile, reader.head, w_meta, weapons_specs)
        if non_embed_features > 0:
            f_slots, f_size = write_fbmod_streaming(features_path, reader.profile, reader.head, f_meta, features_specs)

    report = {
        "input": str(input_path),
        "owner": owner,
        "title": reader.details[0],
        "version": reader.details[3],
        "head": reader.head,
        "dry_run": dry_run,
        "weapons_output": str(weapons_path) if not dry_run else None,
        "weapons_records": len(weapons_specs),
        "weapons_slots": w_slots,
        "weapons_bytes": w_size,
        "features_output": str(features_path) if (not dry_run and non_embed_features > 0) else None,
        "features_records": len(features_specs) if non_embed_features > 0 else 0,
        "features_non_embed": non_embed_features,
        "features_slots": f_slots,
        "features_bytes": f_size,
        "converted": converted,
        "has_antstate": has_antstate,
        "ui_weapon_metadata": ui_report,
        "mvdb": mvdb_reports,
        "localization": loc_report,
        "non_additive_arrays": non_additive_arrays,
        "missing_vanilla": missing_vanilla,
        "load_order_note": (
            "Load all BF1WeaponBase handler weapon packs BEFORE any remaining non-handler *_win32_antstate mod."
            if has_antstate
            else "No *_win32_antstate override in Weapons output; freely composable with any other weapon packs."
        ),
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", required=True, type=Path, help="Input full-replacement .fbmod")
    parser.add_argument("--vanilla-dir", required=True, type=Path, help="Directory with vanilla EBX and loc chunks")
    parser.add_argument("--out-dir", required=True, type=Path, help="Output directory")
    parser.add_argument("--owner", help="Sort/owner key written into handler registrations")
    parser.add_argument("--weapons-name", help="Custom filename for the Weapons .fbmod")
    parser.add_argument("--features-name", help="Custom filename for the Features .fbmod")
    parser.add_argument("--report", type=Path, help="Write JSON report to this path")
    parser.add_argument("--dry-run", action="store_true", help="Analyze without writing output .fbmod files")
    args = parser.parse_args()

    report = split_mod(
        input_path=args.input,
        vanilla_dir=args.vanilla_dir,
        out_dir=args.out_dir,
        owner=args.owner,
        weapons_name=args.weapons_name,
        features_name=args.features_name,
        dry_run=args.dry_run,
    )
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "input": report["input"],
        "weapons_records": report["weapons_records"],
        "weapons_bytes": report["weapons_bytes"],
        "features_non_embed": report["features_non_embed"],
        "features_bytes": report["features_bytes"],
        "converted": report["converted"],
        "has_antstate": report["has_antstate"],
        "missing_vanilla": len(report["missing_vanilla"]),
        "non_additive_arrays": len(report["non_additive_arrays"]),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
