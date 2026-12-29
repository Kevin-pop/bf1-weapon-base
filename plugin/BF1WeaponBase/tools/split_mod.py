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

try:
    import lz4.block as _lz4_block
except ImportError:
    _lz4_block = None

H_TABLE = 0x6CB624BF      # InventoryData -> TableHandler
H_TEXT = 0x9478D67A       # UIItemDescriptionAsset -> TextHandler
H_FROSTY_LOC = 0xDECFF314 # Stock FsLocalizationPlugin handler -> retag to H_TEXT
H_MVDB = 0x96DCF822       # MeshVariationDatabase -> MvdbHandler
H_ANT = 0x51A3C853        # AntState -> AntHandler (format=8 binary diff)
H_TEX = 0x6BDE20BA        # TextureAsset -> TexPatchHandler (format=1 BWT1 block patch)

ANT_BASE_ID = 0x80002
ANT_LOCAL = 0xED000000
ANT_DIFF_MAGIC = 0x384C5742  # "BWL8"
TEX_PATCH_MAGIC = 0x31545742 # "BWT1"

WEAPON_RES_TYPES = {
    0x6BDE20BA,  # TextureAsset
    0x49B156D4,  # MeshSet
    0x51A3C853,  # AntState (level animation bank)
    0x91043F65,  # Havok hknp physics
    0xC611F34A,  # MeshEmitterAsset
    0x957C32B1,  # AtlasTexture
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
            if _lz4_block is not None:
                out.extend(_lz4_block.decompress(chunk, uncompressed_size=unc))
            else:
                out.extend(_lz4_decompress(chunk, unc))
            p += comp
        elif kind == 15:
            # Zstd or Oodle not expected in BF1; fail explicitly.
            raise ValueError(f"unsupported CAS codec {kind}")
        else:
            raise ValueError(f"unsupported CAS codec {kind}")
    if expected_size and len(out) != expected_size:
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
        # Some packers leave stale OriginalSize on chunk headers (each CAS block still validates its own length).
        expected = None if rec["kind"] == "chunk" else rec["size"]
        return decode_cas(self.read_stored(rec), expected)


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


def find_vanilla_tex_chunk(vanilla_dir: Path, guid_str: str) -> tuple[Path, Path] | None:
    gc = guid_str.casefold()
    cp = vanilla_dir / "tex" / f"{gc}.chunk"
    mp = vanilla_dir / "tex" / f"{gc}.json"
    if cp.exists() and mp.exists():
        return cp, mp
    return None


def diff_tex_chunk(
    v_bytes: bytes,
    m_bytes: bytes,
    guid_str: str,
    owner: str,
    block_size: int = 16,
) -> tuple[bytes | None, dict]:
    """Build a format=1 (BWT1) lossless block/span delta for a shared TextureAsset chunk."""
    if len(v_bytes) != len(m_bytes):
        return None, {"status": "fallback_size_mismatch", "vanilla": len(v_bytes), "mod": len(m_bytes)}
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


def find_vanilla_ant(vanilla_dir: Path, name: str) -> Path | None:
    nc = name.casefold()
    base = nc.rsplit("/", 1)[-1]
    level = base[:-len("_win32_antstate")] if base.endswith("_win32_antstate") else base
    candidates = [
        vanilla_dir / "ant" / f"{base}.bin",
        vanilla_dir / "ant" / level / "main.bin",
        vanilla_dir / "ant" / f"{nc.replace('/', '__')}.bin",
        vanilla_dir / "vanilla_banks" / level / "main.bin",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


# ---------------------------------------------------------------------------
# Generic BF1 level ANT bank three-way binary diff (format=8, abi=1, BWL8)
# ---------------------------------------------------------------------------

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


def diff_ant_bank(vanilla_bytes: bytes, mod_bytes: bytes, owner: str) -> tuple[bytes | None, dict]:
    """Build a format=8 (BWL8) binary three-way delta between vanilla and mod BF1 ANT banks."""
    v_exp, v_rf, v_rfsz, v_spans = _parse_ant_bank(vanilla_bytes)
    m_exp, m_rf, m_rfsz, m_spans = _parse_ant_bank(mod_bytes)
    n_van = len(v_spans)
    n_mod = len(m_spans)
    if n_mod < n_van:
        raise ValueError(f"mod bank shrank: vanilla={n_van}, mod={n_mod}")
    base_add = ANT_BASE_ID + n_van
    end_add = ANT_BASE_ID + n_mod
    v_tid, _ = parse_ant_schema(vanilla_bytes, v_rf)
    types_by_tid, types_by_off = parse_ant_schema(mod_bytes, m_rf)
    new_refl: bytes | None = None
    refl_added_types: list[str] = []
    if v_rfsz != m_rfsz or vanilla_bytes[v_rf:v_rf + v_rfsz] != mod_bytes[m_rf:m_rf + m_rfsz]:
        v_names = {x["name"] for x in v_tid.values()}
        m_names = {x["name"] for x in types_by_tid.values()}
        if not v_names.issubset(m_names):
            missing = sorted(v_names - m_names)
            raise ValueError(f"GD.REFLb removed vanilla types: {missing[:5]}")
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
        if vsz == msz and vanilla_bytes[vp:vp + vsz] == mod_bytes[mp:mp + msz]:
            continue
        v_rec = vanilla_bytes[vp:vp + vsz]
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
        "vanilla_records": n_van,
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


def is_kit_or_netreg(name_cf: str) -> bool:
    return (
        name_cf.startswith("gameplay/kits/")
        or "/kits/" in name_cf
        or name_cf.endswith("_networkregistry_win32")
        or name_cf.startswith("gameplay/teams/bfteamdata_")
    )


def check_ebx_layout(data: bytes) -> list[str]:
    """Detect shuffled EBX field-table order (ported from SteelFront fw/pack/Layout.cs, GPL-3.0).

    BF1 reads compiled EBX fields at fixed offsets while Frosty's writer can randomly shuffle
    non-enum type descriptor field tables, causing silent corruption or crashes in-game.
    """
    shuffled: list[str] = []
    if len(data) < 64 or struct.unpack_from("<I", data, 0)[0] != 0x0FB2D1CE:
        return shuffled
    gc = struct.unpack_from("<I", data, 12)[0]
    tc, fc, nl = struct.unpack_from("<HHH", data, 22)
    p = 64 + gc * 32
    names: dict[int, str] = {}
    s = p
    for i in range(p, p + nl):
        if data[i] == 0:
            nm = data[s:i].decode("ascii", errors="replace")
            names[_djb2(nm)] = nm
            s = i + 1
    f_base = p + nl
    t_base = f_base + 16 * fc
    for i in range(tc):
        o = t_base + 16 * i
        if o + 16 > len(data):
            break
        key_h, first = struct.unpack_from("<II", data, o)
        cnt = data[o + 8]
        kind = (struct.unpack_from("<H", data, o + 10)[0] >> 4) & 31
        if kind == 8:  # enums
            continue
        last = 0
        for k in range(cnt):
            fo = f_base + 16 * (first + k) + 8
            if fo + 4 > len(data):
                break
            at = struct.unpack_from("<I", data, fo)[0]
            if k > 0 and at < last:
                shuffled.append(names.get(key_h, f"0x{key_h:08x}"))
                break
            last = at
    return shuffled


def audit_overlaps(mod_paths: list[Path]) -> dict:
    """Header-only streaming overlap audit across multiple .fbmod archives."""
    seen: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)
    for mp in mod_paths:
        rdr = FbmodReader(mp)
        label = mp.name
        for rec in rdr.records:
            if rec["index"] < 0 or rec["kind"] == "embed":
                continue
            key = (rec["kind"], rec["name"].casefold())
            seen[key].append({"mod": label, "handler": rec["handler"], "flags": rec["flags"]})

    handler_overlaps = []
    non_handler_overlaps = []
    for (kind, name), entries in sorted(seen.items()):
        mods = {e["mod"] for e in entries}
        if len(mods) < 2:
            continue
        item = {
            "kind": kind,
            "name": name,
            "mods": [{"mod": e["mod"], "handler": f"0x{e['handler']:08x}" if e["handler"] else "0x0"} for e in entries],
        }
        if all(e["handler"] != 0 for e in entries):
            handler_overlaps.append(item)
        else:
            non_handler_overlaps.append(item)
    return {
        "mods": [str(p) for p in mod_paths],
        "handler_overlap_count": len(handler_overlaps),
        "non_handler_overlap_count": len(non_handler_overlaps),
        "handler_overlaps": handler_overlaps,
        "non_handler_overlaps": non_handler_overlaps,
    }


def is_mvdb(name_cf: str) -> bool:
    return name_cf.endswith("/meshvariationdb_win32")


def is_loc_ebx(name_cf: str) -> bool:
    return name_cf.startswith("localization/fs_") and name_cf.endswith("_loc")


def is_level_description(name_cf: str) -> bool:
    return "/levels/" in ("/" + name_cf) and name_cf.endswith("/description")


def is_level_data(name_cf: str) -> bool:
    if "/levels/" not in ("/" + name_cf) or name_cf.endswith("/description"):
        return False
    parts = name_cf.split("/")
    return len(parts) >= 2 and parts[-1] == parts[-2]


_MEM_POOL_FIELDS = (
    "TextureStreamingPoolSize",
    "MeshStreamingPoolSize",
    "EmitterBaseAtlasWidth",
    "EmitterBaseAtlasHeight",
    "EmitterBaseAtlasMipmapCount",
    "EmitterNormalAtlasWidth",
    "EmitterNormalAtlasHeight",
    "EmitterNormalAtlasMipmapCount",
)


def walk_ebx_instances(ebx: dict) -> tuple[list[dict], list[tuple[int, int, str, int, int, bool]]]:
    """Walk compiled EBX instances using Frosty v2 layout rules (expCount = exported group count)."""
    raw = ebx["raw"]
    d0 = 64 + 32 * len(ebx["imports"])
    ns = ebx["field_at"] - d0
    s = d0
    names: dict[int, str] = {}
    for i in range(d0, d0 + ns):
        if raw[i] == 0:
            nm = raw[s:i].decode("ascii", errors="replace")
            names[_djb2(nm)] = nm
            s = i + 1
    classes: list[dict] = []
    for i in range(ebx["nc"]):
        co = ebx["class_at"] + i * 16
        ch, fs = struct.unpack_from("<II", raw, co)
        fc, align = raw[co + 8], raw[co + 9]
        typ, sz = struct.unpack_from("<HH", raw, co + 10)
        flist = []
        for k in range(fc):
            fo = ebx["field_at"] + (fs + k) * 16
            fh, ft, fcls, fdo = struct.unpack_from("<IHHI", raw, fo)
            flist.append((names.get(fh, f"0x{fh:x}"), ft, fcls, fdo))
        classes.append({"name": names.get(ch, f"0x{ch:x}"), "sz": sz, "align": align, "typ": typ, "fields": flist})

    pos = 0
    insts: list[tuple[int, int, str, int, int, bool]] = []
    idx = 0
    for r in range(ebx["rep"]):
        cidx, cnt = struct.unpack_from("<HH", raw, ebx["inst_at"] + r * 4)
        c = classes[cidx]
        align = max(c["align"], 1)
        is_exp = r < ebx["exp"]
        for _ in range(cnt):
            if pos % align:
                pos += align - (pos % align)
            if is_exp:
                pos += 16
            if align != 4:
                pos += 8
            fbase = pos - 8
            insts.append((idx, cidx, c["name"], fbase, c["sz"], is_exp))
            pos += c["sz"] - 8
            idx += 1
    return classes, insts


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
    uppercase_no_bundle: list[str] = []
    shuffled_ebx: list[dict] = []

    for r in reader.records:
        if r["kind"] != "embed" and not r["bundles"] and r["name"] != r["name"].lower():
            uppercase_no_bundle.append(f"{r['kind']}:{r['name']}")
        if r["kind"] != "ebx" or r["index"] < 0 or (r["flags"] & 0x08):
            continue
        if r["handler"] != 0:
            continue
        nc = r["name"].casefold()
        if not is_loc_ebx(nc):
            continue
        ve = find_vanilla_ebx(vanilla_dir, nc)
        if ve is None:
            missing_vanilla.append(r["name"])
            continue
        v_bin_g, v_hist_g = extract_loc_guids(ve.read_bytes())
        m_loc_raw = reader.read_unpacked(r)
        shuf = check_ebx_layout(m_loc_raw)
        if shuf:
            shuffled_ebx.append({"name": r["name"], "types": shuf})
        m_bin_g, m_hist_g = extract_loc_guids(m_loc_raw)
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
    converted = {"refs": 0, "refs_dropped": 0, "ui": 0, "mvdb": 0, "level": 0, "level_dropped": 0, "loc": 0, "loc_dropped": 0, "dropped_chunks": 0, "ant": 0, "ant_dropped": 0, "tex": 0, "tex_dropped": 0}
    ui_report = None
    mvdb_reports: dict[str, dict] = {}
    level_reports: dict[str, dict] = {}
    ant_reports: dict[str, dict] = {}
    tex_reports: dict[str, dict] = {}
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
        # Frosty silently skips no-bundle entries containing uppercase characters (SteelFront pitfall #2).
        return {
            "kind": "ebx",
            "name": name.lower(),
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
            vt = find_vanilla_tex_chunk(vanilla_dir, nc)
            if vt is not None and r["index"] >= 0 and r["handler"] == 0:
                v_chunk_p, v_meta_p = vt
                meta = json.loads(v_meta_p.read_text(encoding="utf-8"))
                patch, t_info = diff_tex_chunk(v_chunk_p.read_bytes(), reader.read_unpacked(r), nc, owner)
                tex_reports[r["name"]] = t_info
                if patch is not None:
                    res_meta = bytes.fromhex(meta.get("res_meta_hex", ""))
                    extra = struct.pack("<IQI", int(meta["res_type"]), int(meta["res_rid"]), len(res_meta)) + res_meta
                    weapons_specs.append({
                        "kind": "res",
                        "name": meta["res_name"].lower(),
                        "size": len(patch),
                        "flags": 0,
                        "handler": H_TEX,
                        "user_data": "",
                        "bundles": (),
                        "extra_bytes": extra,
                        "payload_bytes": patch,
                    })
                    converted["tex"] += 1
                    continue
                if t_info.get("status") == "unchanged":
                    converted["tex_dropped"] += 1
                    continue
            weapons_specs.append(slice_spec(r))
            continue

        if kind == "res":
            if r["index"] < 0 or r.get("res_type") in WEAPON_RES_TYPES:
                if r.get("res_type") == H_ANT and r["index"] >= 0 and r["handler"] == 0:
                    va = find_vanilla_ant(vanilla_dir, nc)
                    if va is not None:
                        delta, a_stats = diff_ant_bank(va.read_bytes(), reader.read_unpacked(r), owner)
                        ant_reports[r["name"]] = a_stats
                        if delta is not None:
                            spec = {
                                "kind": "res",
                                "name": r["name"].lower(),
                                "size": len(delta),
                                "flags": 0,
                                "handler": H_ANT,
                                "user_data": "",
                                "bundles": (),
                                "extra_bytes": r["extra_bytes"],
                                "payload_bytes": delta,
                            }
                            weapons_specs.append(spec)
                            converted["ant"] += 1
                        else:
                            converted["ant_dropped"] += 1
                        continue
                    has_antstate = True
                weapons_specs.append(slice_spec(r))
            else:
                features_specs.append(slice_spec(r))
            continue

        # EBX
        if r["index"] < 0 or (r["flags"] & 0x08):
            weapons_specs.append(slice_spec(r))
            continue

        # Preserve pre-existing custom handlers verbatim (retag stock FsLocalizationPlugin to H_TEXT).
        if r["handler"] != 0:
            if is_loc_ebx(nc) and r["handler"] in (H_FROSTY_LOC, H_TEXT):
                raw_payload = reader.read_stored(r)
                weapons_specs.append(handler_spec(r["name"], H_TEXT, raw_payload))
                loc_report[r["name"]] = {"status": "retagged_handler", "bytes": len(raw_payload)}
                converted["loc"] += 1
            else:
                weapons_specs.append(slice_spec(r))
            continue

        # Modified vanilla EBX (flags & 0x08 == 0, handler == 0, and index >= 0)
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
            m_raw = reader.read_unpacked(r)
            shuf = check_ebx_layout(m_raw)
            if shuf:
                shuffled_ebx.append({"name": r["name"], "types": shuf})
            reg, warns = diff_refs_table(ve.read_bytes(), m_raw, owner)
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
            m_raw = reader.read_unpacked(r)
            shuf = check_ebx_layout(m_raw)
            if shuf:
                shuffled_ebx.append({"name": r["name"], "types": shuf})
            reg, ui_report = diff_uiweaponmetadata(ve.read_bytes(), m_raw, owner)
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
            m_raw = reader.read_unpacked(r)
            shuf = check_ebx_layout(m_raw)
            if shuf:
                shuffled_ebx.append({"name": r["name"], "types": shuf})
            reg, m_info = diff_mvdb(ve.read_bytes(), m_raw, owner)
            mvdb_reports[r["name"]] = m_info
            if reg is not None:
                weapons_specs.append(handler_spec(r["name"], H_MVDB, reg))
                converted["mvdb"] += 1
            continue

        if is_level_description(nc) or is_level_data(nc):
            ve = find_vanilla_ebx(vanilla_dir, nc)
            if ve is None:
                missing_vanilla.append(r["name"])
                features_specs.append(slice_spec(r))
                continue
            m_raw = reader.read_unpacked(r)
            shuf = check_ebx_layout(m_raw)
            if shuf:
                shuffled_ebx.append({"name": r["name"], "types": shuf})
            reg, l_info = diff_level_ebx(ve.read_bytes(), m_raw, owner)
            level_reports[r["name"]] = l_info
            if reg is not None:
                weapons_specs.append(handler_spec(r["name"], H_TABLE, reg))
                converted["level"] += 1
            elif l_info.get("status") == "unchanged":
                converted["level_dropped"] += 1
            else:
                features_specs.append(slice_spec(r))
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
        "levels": level_reports,
        "ant": ant_reports,
        "tex_patches": tex_reports,
        "localization": loc_report,
        "non_additive_arrays": non_additive_arrays,
        "missing_vanilla": missing_vanilla,
        "uppercase_no_bundle": uppercase_no_bundle,
        "shuffled_ebx": shuffled_ebx,
        "load_order_note": (
            "Load all BF1WeaponBase handler weapon packs BEFORE any remaining non-handler *_win32_antstate mod."
            if has_antstate
            else "No *_win32_antstate override in Weapons output; freely composable with any other weapon packs."
        ),
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--audit-overlap", nargs="+", type=Path, help="Header-only overlap audit across multiple .fbmod files")
    parser.add_argument("--input", type=Path, help="Input full-replacement .fbmod")
    parser.add_argument("--vanilla-dir", type=Path, help="Directory with vanilla EBX and loc chunks")
    parser.add_argument("--out-dir", type=Path, help="Output directory")
    parser.add_argument("--owner", help="Sort/owner key written into handler registrations")
    parser.add_argument("--weapons-name", help="Custom filename for the Weapons .fbmod")
    parser.add_argument("--features-name", help="Custom filename for the Features .fbmod")
    parser.add_argument("--report", type=Path, help="Write JSON report to this path")
    parser.add_argument("--dry-run", action="store_true", help="Analyze without writing output .fbmod files")
    args = parser.parse_args()

    if args.audit_overlap:
        res = audit_overlaps(args.audit_overlap)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "mods": len(res["mods"]),
            "handler_overlap_count": res["handler_overlap_count"],
            "non_handler_overlap_count": res["non_handler_overlap_count"],
            "non_handler_overlaps": res["non_handler_overlaps"][:30],
        }, ensure_ascii=False, indent=2))
        return 0

    if not args.input or not args.vanilla_dir or not args.out_dir:
        parser.error("--input, --vanilla-dir, and --out-dir are required unless --audit-overlap is used")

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
        "uppercase_no_bundle": len(report["uppercase_no_bundle"]),
        "shuffled_ebx": len(report["shuffled_ebx"]),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
