"""Split a full-replacement BF1 Frosty v5 .fbmod into modular Weapons + Features packages.

Usage:
  python split_mod.py --input <mod.fbmod> --base-dir <dir> --out-dir <dir>
                      [--owner <name>] [--weapons-name <file>] [--features-name <file>]
                      [--report <report.json>] [--dry-run]

The base asset directory must contain:
  ebx/<path_with___>.ebx   (or ebx/<path>.ebx) for shared base game EBX tables:
      gameplay/kits/*, *_networkregistry_win32, ui/metadata/uiweaponmetadata,
      */meshvariationdb_win32, localization/fs_*_loc
  loc/<guid>.chunk         base game BinaryChunk and HistogramChunk files referenced by fs_*_loc

Outputs (streamed with 4 MB buffers; safe for 10+ GB archives):
  <stem>-Weapons.fbmod     Converted BF1WeaponBase handlers (Table/Mvdb/Text) plus all added
                           weapon EBX/RES/chunks/bundles and *_win32_antstate banks.
  <stem>-Features.fbmod    Remaining non-weapon base game overrides (vehicles, characters, gadgets,
                           existing weapon tweaks, UI widgets/logic, shaders, fonts, etc.).
                           Omitted if the mod has no non-weapon feature overrides.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import subprocess
import struct
import sys
import tempfile
import uuid
import zlib
from pathlib import Path
import re
import shutil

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


def encode_cas(data: bytes) -> bytes:
    """Pack raw bytes into Frostbite CAS blocks (zlib kind=2 / uncompressed kind=0)."""
    if not data:
        return b""
    out = bytearray()
    block_size = 0x10000
    for pos in range(0, len(data), block_size):
        chunk = data[pos:pos + block_size]
        unc = len(chunk)
        z = zlib.compress(chunk, 6)
        if len(z) < unc and len(z) <= 0xFFFFF:
            out += struct.pack(">IBBH", unc, 2, 0x70 | (len(z) >> 16), len(z) & 0xFFFF)
            out += z
        else:
            out += struct.pack(">IBBH", unc, 0, 0x70, 0)
            out += chunk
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

        def nul_detail():
            nonlocal pos
            end = meta.index(0, pos)
            raw = meta[pos:end]
            pos = end + 1
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    return raw.decode("gb18030")
                except UnicodeDecodeError:
                    return raw.decode("utf-8", errors="replace")

        plen = u8()
        self.profile = meta[pos:pos + plen].decode("ascii")
        pos += plen
        self.head = u32()
        self.details = [nul_detail() for _ in range(6)]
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


# ---------------------------------------------------------------------------
# Base game asset resolver
# ---------------------------------------------------------------------------

def find_base_ebx(base_dir: Path, name: str) -> Path | None:
    nc = name.casefold()
    candidates = [
        base_dir / "ebx" / (nc.replace("/", "__") + ".ebx"),
        base_dir / "ebx" / Path(nc + ".ebx"),
        base_dir / (nc.replace("/", "__") + ".ebx"),
        base_dir / Path(nc + ".ebx"),
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def find_base_chunk(base_dir: Path, guid_str: str) -> Path | None:
    gc = guid_str.casefold()
    for sub in ("loc", "chunks", ""):
        p = base_dir / sub / f"{gc}.chunk" if sub else base_dir / f"{gc}.chunk"
        if p.exists():
            return p
    return None


def find_base_tex_chunk(base_dir: Path, guid_str: str) -> tuple[Path, Path] | None:
    gc = guid_str.casefold()
    cp = base_dir / "tex" / f"{gc}.chunk"
    mp = base_dir / "tex" / f"{gc}.json"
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


def find_base_ant(base_dir: Path, name: str) -> Path | None:
    nc = name.casefold()
    base = nc.rsplit("/", 1)[-1]
    level = base[:-len("_win32_antstate")] if base.endswith("_win32_antstate") else base
    candidates = [
        base_dir / "ant" / f"{base}.bin",
        base_dir / "ant" / level / "main.bin",
        base_dir / "ant" / f"{nc.replace('/', '__')}.bin",
        base_dir / "base_banks" / level / "main.bin",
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

# ---------------------------------------------------------------------------
# Multi-module taxonomy, classifier, dependency graph & Mod Manager pre-check
# ---------------------------------------------------------------------------

MODULE_DEFS: dict[str, dict] = {
    "weapons": {
        "num": "1",
        "label": "武器与配备相关",
        "suffix": "1_Weapons",
        "subtags": ("weapons.new", "weapons.modified"),
        "desc": "新增武器、配备、配件、槽位、皮肤及对已有武器与配备模型/逻辑的改造",
    },
    "maps": {
        "num": "2",
        "label": "地图资源相关",
        "suffix": "2_Maps",
        "subtags": ("maps.assets", "maps.config"),
        "desc": "地图场景资源、地形光照及关卡加载配置",
    },
    "characters": {
        "num": "3",
        "label": "兵种与角色相关",
        "suffix": "3_Characters",
        "subtags": ("characters.new", "characters.modified"),
        "desc": "士兵逻辑与预制体、角色模型、新建兵种槽位与共享装备、兵种天赋/专长、已有角色/兵种改造（强绑定的新增语音会自动带入）",
    },
    "voices": {
        "num": "4",
        "label": "角色语音相关",
        "suffix": "4_Voices",
        "subtags": ("voices",),
        "desc": "士兵喊话、角色台词与播报员语音",
    },
    "vehicles": {
        "num": "5",
        "label": "载具与重装备相关",
        "suffix": "5_Vehicles",
        "subtags": ("vehicles.new", "vehicles.modified"),
        "desc": "新增载具、重装备及对已有载具的改造",
    },
    "audio_ui": {
        "num": "6",
        "label": "背景音与图标/UI",
        "suffix": "6_AudioUI",
        "subtags": ("audio.bgm", "ui.icons"),
        "desc": "背景音乐、全局音效、图标与界面贴图",
    },
    "features": {
        "num": "7",
        "label": "其它功能",
        "suffix": "7_Features",
        "subtags": ("features",),
        "desc": "未选中的其它模块及全局规则、平衡与杂项",
    },
}

MODULE_ORDER = ("weapons", "maps", "characters", "voices", "vehicles", "audio_ui", "features")
SELECTABLE_MODULES = ("weapons", "maps", "characters", "voices", "vehicles", "audio_ui")

SUBTAG_DEFS: dict[str, dict] = {
    "weapons.new": {"parent": "weapons", "label": "新增武器", "suffix": "1a_WeaponsNew"},
    "weapons.modified": {"parent": "weapons", "label": "已有武器改造", "suffix": "1b_WeaponsModified"},
    "maps.assets": {"parent": "maps", "label": "地图场景资源", "suffix": "2a_MapsAssets"},
    "maps.config": {"parent": "maps", "label": "关卡加载配置", "suffix": "2b_MapsConfig"},
    "characters.new": {"parent": "characters", "label": "新增角色/兵种/逻辑", "suffix": "3a_CharactersNew"},
    "characters.modified": {"parent": "characters", "label": "已有角色/兵种改造", "suffix": "3b_CharactersModified"},
    "voices": {"parent": "voices", "label": "角色语音", "suffix": "4_Voices"},
    "vehicles.new": {"parent": "vehicles", "label": "新增载具", "suffix": "5a_VehiclesNew"},
    "vehicles.modified": {"parent": "vehicles", "label": "已有载具改造", "suffix": "5b_VehiclesModified"},
    "audio.bgm": {"parent": "audio_ui", "label": "背景音与全局音效", "suffix": "6a_AudioBGM"},
    "ui.icons": {"parent": "audio_ui", "label": "图标与界面贴图", "suffix": "6b_UIIcons"},
    "features": {"parent": "features", "label": "其它功能", "suffix": "7_Features"},
}

NUM_TO_MODULE = {v["num"]: k for k, v in MODULE_DEFS.items()}
CODE_TO_SUBTAG = {v["suffix"].split("_", 1)[0].casefold(): k for k, v in SUBTAG_DEFS.items() if k != "features"}
DUP_SIZE_WARN_BYTES = 100 * 1024 * 1024


def _bucket_suffix(bucket: str) -> str:
    if bucket == "shared":
        return "0_Shared"
    if bucket in MODULE_DEFS:
        return MODULE_DEFS[bucket]["suffix"]
    if bucket in SUBTAG_DEFS:
        return SUBTAG_DEFS[bucket]["suffix"]
    return bucket


def _bucket_label(bucket: str) -> str:
    if bucket == "shared":
        return "共享依赖底座"
    if bucket in MODULE_DEFS:
        return MODULE_DEFS[bucket]["label"]
    if bucket in SUBTAG_DEFS:
        return SUBTAG_DEFS[bucket]["label"]
    return bucket


def parse_module_selection(spec: str | list[str]) -> list[str]:
    """Parse user module selection into canonical deduplicated module/sub-tag tokens."""
    if isinstance(spec, str):
        raw_tokens = [t.strip().casefold() for t in re.split(r"[,;\s]+", spec.strip()) if t.strip()]
    else:
        raw_tokens = [str(t).strip().casefold() for t in spec if str(t).strip()]
    if not raw_tokens:
        raise ValueError("empty module selection")
    if "all" in raw_tokens:
        if len(raw_tokens) > 1:
            raise ValueError("'all' cannot be combined with specific modules")
        return list(SELECTABLE_MODULES)

    selected: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if tok in NUM_TO_MODULE:
            canon = NUM_TO_MODULE[tok]
        elif tok in CODE_TO_SUBTAG:
            canon = CODE_TO_SUBTAG[tok]
        elif tok in MODULE_DEFS:
            canon = tok
        elif tok in SUBTAG_DEFS:
            canon = tok
        else:
            raise ValueError(f"unknown module or sub-tag: {tok}")
        if canon == "features":
            continue
        if canon not in seen:
            seen.add(canon)
            selected.append(canon)

    # Reject overlapping parent + child selections (e.g. weapons + weapons.new)
    for tok in selected:
        if tok in SUBTAG_DEFS:
            parent = SUBTAG_DEFS[tok]["parent"]
            if parent != tok and parent in seen:
                raise ValueError(f"cannot select both '{parent}' and sub-tag '{tok}'; pick one level")

    # Canonical order
    order_keys = list(SELECTABLE_MODULES) + list(SUBTAG_DEFS.keys())
    order_map = {k: i for i, k in enumerate(order_keys)}
    selected.sort(key=lambda t: order_map.get(t, 999))
    return selected


def _tag_to_parent(tag: str) -> str:
    if tag in SUBTAG_DEFS:
        return SUBTAG_DEFS[tag]["parent"]
    return "features"


def _tag_to_bucket(tag: str, selected_buckets: list[str]) -> str:
    sel_set = set(selected_buckets)
    if tag in sel_set:
        return tag
    parent = _tag_to_parent(tag)
    if parent in sel_set:
        return parent
    return "features"


def _collect_added_ebx_names(records: list[dict]) -> set[str]:
    """Return casefolded names of EBX assets flagged as Added (0x08); companion RES share their new-asset status."""
    return {
        r["name"].casefold()
        for r in records
        if r["kind"] == "ebx" and r.get("index", 0) >= 0 and (r["flags"] & 0x08)
    }


def _is_added_record(rec: dict, added_ebx_names: set[str] | None = None) -> bool:
    """True for Added (0x08) EBX assets and companion RES payloads sharing the same asset path."""
    if rec["flags"] & 0x08:
        return True
    return bool(added_ebx_names and rec["kind"] == "res" and rec["name"].casefold() in added_ebx_names)


def classify_record_tag(rec: dict, added_ebx_names: set[str] | None = None) -> str:
    """Classify a non-embed, non-bundle, non-shared-table record into a fine-grained tag."""
    kind = rec["kind"]
    if kind == "chunk":
        return "unassigned"
    nc = rec["name"].casefold()
    is_new = _is_added_record(rec, added_ebx_names)

    # 1. Voices (kept separately selectable by design)
    if any(p in nc for p in ("sound/vo/", "/vo/", "audio/vo/", "voiceover", "/dialogue/", "/chatter/", "/announcer/", "sound/core/soldier/emotes/", "sound/core/soldier/events/")):
        return "voices"

    # 2. Weapons (including weapon/optics/accessory audio, gadgets & UI icons)
    # Guard against vehicle-scoped paths (e.g. gameplay/vehicles/.../arcreticle) matching generic optics keywords.
    is_vehicle_path = (
        nc.startswith(("vehicles/", "gameplay/vehicles/", "stationary/", "emplacements/", "sound/vehicles/", "gameplay/vehiclespawnerprefabs/"))
        or "/vehicles/" in nc
    )
    if not is_vehicle_path and (
        nc.startswith(("weapons/", "gameplay/weapons/", "sound/weapons/", "animations/weapons/", "gameplay/gadgets/", "gadgets/", "sound/gadgets/", "animations/gadgets/"))
        or any(
            p in nc
            for p in (
                "/weapons/",
                "/accessories/",
                "/attachments/",
                "/optics/",
                "/gadgets/",
                "/fieldkits/",
                "/melee/",
                "sound/weapon",
                "medicalcrate",
                "ammocrate",
                "ammobag",
                "medbag",
                "weaponunlock",
                "weaponblueprint",
                "weaponcustomization",
                "weaponmodifier",
                "weaponskin",
                "weaponsocketsconfiguration",
                "uiweaponaccessorymetadata",
                "uibattlepackskinmetadata",
                "soldierweapon",
                "magnification",
                "reticle",
                "reflex",
                "ironsight",
            )
        )
    ):
        return "weapons.new" if is_new else "weapons.modified"

    # 3. Vehicles & heavy emplacements (including vehicle audio, spawners, HUD & UI icons)
    if (
        nc.startswith(("vehicles/", "gameplay/vehicles/", "stationary/", "emplacements/", "sound/vehicles/", "gameplay/vehiclespawnerprefabs/"))
        or any(
            p in nc
            for p in (
                "/vehicles/",
                "/stationary/",
                "/emplacements/",
                "vehiclespawnerprefabs",
                "vehicles_spawnable",
                "vehiclehud",
                "vhud",
                "uivehicleicons",
                "vehiclepackages",
                "vehicledeploy",
                "vehicleinventoryloadout",
                "uivehiclemetadata",
                "uivehicleaccessorymetadata",
                "vehicle_custom_",
                "vehiclecategories",
                "inputconcepts_tank",
                "gameplay/blueprintbundles/vehicle_",
                "gameplay/blueprintbundles/vehicles_",
                "/vehicle_",
                "vehiclepresentationprefab",
                "behemothstexturemapping",
            )
        )
    ):
        return "vehicles.new" if is_new else "vehicles.modified"

    # 4. Characters, soldier models, teams, specializations & new kit/hero slots (including character/kit UI icons)
    if (
        nc.startswith(("characters/", "gameplay/characters/", "soldiers/", "gameplay/soldiers/", "gameplay/teams/", "gameplay/gamemodes/teams/", "gameplay/specializations/", "gameplay/perks/", "gameplay/traits/", "fx/soldier/", "bf1bot/elitedeploy/"))
        or nc.startswith("gameplay/kits/")
        or (is_new and "/kits/" in nc)
        or (nc.startswith("ui/") and "/kits/" in nc)
        or any(p in nc for p in ("/characters/", "/soldiers/", "/specializations/", "/perks/", "specialization", "mpsoldier", "kitpickup", "kitcategories"))
    ):
        return "characters.new" if is_new else "characters.modified"

    # 5. Maps (including map loading art / environment audio under levels/)
    if is_level_description(nc) or is_level_data(nc):
        return "maps.config"
    if (
        nc.startswith(("levels/", "terrain/", "props/", "architecture/", "environments/", "sky/", "lighting/", "artassets/", "lodgroups/vegetation_"))
        or "/levels/" in nc
        or "/artassets/" in nc
    ):
        return "maps.assets"

    # 6. Global background audio & generic UI icons/textures (not owned by a subject above)
    if any(p in nc for p in ("sound/music/", "sound/ui/", "sound/menu/", "sound/ambient/", "/music/", "sound/global/")):
        return "audio.bgm"
    if nc != "ui/metadata/uiweaponmetadata" and (
        any(
            p in nc
            for p in (
                "ui/static/",
                "ui/textures/",
                "ui/icons/",
                "ui/art/",
                "ui/hud/",
                "ui/ingame/hud/",
                "ui/shared/texturemappings/",
                "ui/fonts/",
                "ui/loading/",
                "ui/frontend/",
                "ui/images/",
                "ui/ingame/customization/lightrigs/",
                "ui/ingame/deploy/",
                "ui/ingame/eor/",
                "ui/shared/logic/uioperationfactionstrings_",
                "/loadinghints_",
                "webbrowser/fonts/",
                "gameplay/emblems/",
            )
        )
        or (kind == "res" and rec.get("res_type") == 0x957C32B1 and nc.startswith("ui/"))
    ):
        return "ui.icons"

    # 7. Fallback
    return "features"


def _fb_hash_string(s: str) -> int:
    """Frostbite localization StringId hash (DJB2 seeded with 0xFFFFFFFF)."""
    h = 0xFFFFFFFF
    for b in s.encode("utf-8"):
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    return h


def _extract_id_tokens(ebx_strs: bytes) -> set[str]:
    out: set[str] = set()
    pos = 0
    n = len(ebx_strs)
    while pos < n:
        end = ebx_strs.find(b"\0", pos)
        if end < 0:
            end = n
        if end > pos + 3:
            raw = ebx_strs[pos:end]
            if raw.startswith(b"ID_"):
                out.add(raw.decode("utf-8", errors="ignore"))
        pos = end + 1
    return out


def _scan_bytes_for_guids(blob: bytes, prefix_index: dict[bytes, list[tuple[bytes, int]]]) -> set[int]:
    hits: set[int] = set()
    if not prefix_index or len(blob) < 16:
        return hits
    limit = len(blob) - 16
    p = 0
    while p <= limit:
        cands = prefix_index.get(blob[p:p + 4])
        if cands:
            slice16 = blob[p:p + 16]
            for g16, idx in cands:
                if slice16 == g16:
                    hits.add(idx)
        p += 4
    return hits


def _is_shared_table_ebx(nc: str) -> bool:
    return (
        is_loc_ebx(nc)
        or is_kit_or_netreg(nc)
        or nc == "ui/metadata/uiweaponmetadata"
        or is_mvdb(nc)
        or is_level_description(nc)
        or is_level_data(nc)
    )


def _is_pure_max_i32_table_payload(payload: bytes) -> bool:
    """Return True if an H_TABLE payload only contains format=/name=/max_i32= lines (at least one max_i32=)."""
    try:
        text = payload.decode("utf-8", errors="strict")
    except Exception:
        return False
    has_max = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("max_i32="):
            has_max = True
        elif not (line.startswith("format=") or line.startswith("name=")):
            return False
    return has_max


def analyze_dependencies(
    reader: FbmodReader,
    dropped_chunks: set[str] | None = None,
    max_res_scan_bytes: int = 16 * 1024 * 1024,
) -> dict:
    """Build lightweight static dependency graph across EBX imports and chunk GUIDs."""
    dropped = dropped_chunks or set()
    ebx_fileguid_to_idx: dict[bytes, int] = {}
    chunk_prefix_index: dict[bytes, list[tuple[bytes, int]]] = collections.defaultdict(list)
    chunk_guid_to_idx: dict[bytes, int] = {}
    edges: dict[int, set[int]] = collections.defaultdict(set)
    ebx_cache_imports: dict[int, list[bytes]] = {}
    ebx_cache_scan_bytes: dict[int, bytes] = {}
    ebx_id_tokens: dict[int, set[str]] = {}
    zero_guid = b"\0" * 16

    # Index active chunk records
    for i, r in enumerate(reader.records):
        if r["kind"] == "chunk" and r["index"] >= 0 and r["handler"] == 0:
            nc = r["name"].casefold()
            if nc in dropped:
                continue
            try:
                g16 = uuid.UUID(nc).bytes_le
            except ValueError:
                continue
            chunk_guid_to_idx[g16] = i
            chunk_prefix_index[g16[:4]].append((g16, i))

    # Read EBX headers, imports, strings, and scan body for chunks
    for i, r in enumerate(reader.records):
        if r["kind"] != "ebx" or r["index"] < 0 or r["handler"] != 0:
            continue
        if not (r["flags"] & 0x08) and _is_shared_table_ebx(r["name"].casefold()):
            continue
        try:
            raw = reader.read_unpacked(r)
        except Exception:
            continue
        if len(raw) < 64 or struct.unpack_from("<I", raw, 0)[0] != 0x0FB2D1CE:
            continue
        fg = raw[40:56]
        if fg != zero_guid:
            ebx_fileguid_to_idx[fg] = i
        try:
            parsed = parse_ebx(raw)
        except Exception:
            continue
        ebx_cache_imports[i] = parsed["imports"]
        tokens = _extract_id_tokens(parsed["strs"])
        if tokens:
            ebx_id_tokens[i] = tokens
        if chunk_prefix_index:
            ebx_cache_scan_bytes[i] = parsed["objs"] + parsed["body"]

    # Build EBX -> EBX edges
    for i, imps in ebx_cache_imports.items():
        for imp in imps:
            tgt = ebx_fileguid_to_idx.get(imp[:16])
            if tgt is not None and tgt != i:
                edges[i].add(tgt)

    # Build EBX -> chunk edges
    if chunk_prefix_index:
        for i, blob in ebx_cache_scan_bytes.items():
            hits = _scan_bytes_for_guids(blob, chunk_prefix_index)
            if hits:
                edges[i].update(hits)

        # Build RES -> chunk edges (capped to avoid decoding huge raw textures)
        for i, r in enumerate(reader.records):
            if r["kind"] != "res" or r["index"] < 0 or r["handler"] != 0:
                continue
            if r["size"] <= 0 or r["size"] > max_res_scan_bytes:
                continue
            try:
                raw = reader.read_unpacked(r)
            except Exception:
                continue
            hits = _scan_bytes_for_guids(raw, chunk_prefix_index)
            if hits:
                edges[i].update(hits)

    return {
        "ebx_fileguid_to_idx": ebx_fileguid_to_idx,
        "chunk_guid_to_idx": chunk_guid_to_idx,
        "edges": edges,
        "ebx_id_tokens": ebx_id_tokens,
    }


def _find_hard_coupled_deps(
    reader: FbmodReader,
    tags: dict[int, str],
    edges: dict[int, set[int]],
    added_ebx_names: set[str] | None = None,
) -> list[dict]:
    """Identify cross-category hard references from a source record to a new asset in another category."""
    pairs: dict[tuple[str, str], int] = collections.Counter()
    samples: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    for src_idx, targets in edges.items():
        src_tag = tags.get(src_idx, "unassigned")
        if src_tag in ("unassigned", "features"):
            continue
        src_parent = _tag_to_parent(src_tag)
        for tgt_idx in targets:
            tgt_rec = reader.records[tgt_idx]
            if tgt_rec["kind"] == "chunk":
                continue
            if not _is_added_record(tgt_rec, added_ebx_names):
                continue
            tgt_tag = tags.get(tgt_idx, "unassigned")
            if tgt_tag in ("unassigned", "features"):
                continue
            tgt_parent = _tag_to_parent(tgt_tag)
            if tgt_parent == src_parent:
                continue
            key = (src_parent, tgt_parent)
            pairs[key] += 1
            if len(samples[key]) < 5:
                samples[key].append(f"{reader.records[src_idx]['name']} -> {tgt_rec['name']}")
    out = []
    for (src_p, tgt_p), count in sorted(pairs.items()):
        out.append({
            "from_module": src_p,
            "from_label": _bucket_label(src_p),
            "to_module": tgt_p,
            "to_label": _bucket_label(tgt_p),
            "count": count,
            "samples": samples[(src_p, tgt_p)],
        })
    return out


_ABSORBABLE_TAGS = frozenset({"ui.icons", "audio.bgm", "features"})
_PRIMARY_SUBJECT_PARENTS = frozenset({"weapons", "vehicles", "characters", "maps"})


def _absorb_exclusive_deps(
    reader: FbmodReader,
    tags: dict[int, str],
    edges: dict[int, set[int]],
    added_ebx_names: set[str] | None = None,
) -> None:
    """Re-home new generic-path assets (ui.icons/audio.bgm/features) exclusively referenced by one subject."""
    incoming: dict[int, set[int]] = collections.defaultdict(set)
    for src_idx, targets in edges.items():
        for tgt_idx in targets:
            incoming[tgt_idx].add(src_idx)

    # Weapon/accessory UI metadata names its icons by path string (often inside a table-handler
    # text payload), which the binary dependency graph cannot see: re-home those new icons to weapons.
    meta_blobs: list[bytes] = []
    for rec in reader.records:
        if rec["kind"] != "ebx" or rec.get("index", -1) < 0:
            continue
        if not rec["name"].casefold().endswith(("uiweaponmetadata", "uiweaponaccessorymetadata")):
            continue
        try:
            raw = reader.read_stored(rec) if rec["handler"] != 0 else reader.read_unpacked(rec)
        except Exception:
            continue
        meta_blobs.append(raw.lower())
    if meta_blobs:
        for idx, tag in list(tags.items()):
            if tag != "ui.icons":
                continue
            rec = reader.records[idx]
            if rec["kind"] == "chunk" or not _is_added_record(rec, added_ebx_names):
                continue
            needle = rec["name"].casefold().encode("utf-8")
            if any(needle in b for b in meta_blobs):
                tags[idx] = "weapons.new"

    for _ in range(8):
        changed = False
        for idx, tag in list(tags.items()):
            if tag not in _ABSORBABLE_TAGS:
                continue
            rec = reader.records[idx]
            if rec["kind"] == "chunk" or not _is_added_record(rec, added_ebx_names):
                continue
            src_tags = {
                tags[s]
                for s in incoming.get(idx, ())
                if tags.get(s) not in (None, "unassigned", "shared_table")
            }
            if not src_tags:
                continue
            parents = {_tag_to_parent(t) for t in src_tags}
            if len(parents) != 1:
                continue
            parent = next(iter(parents))
            if parent not in _PRIMARY_SUBJECT_PARENTS:
                continue
            new_tag = next(iter(src_tags)) if len(src_tags) == 1 else ("maps.assets" if parent == "maps" else f"{parent}.new")
            if new_tag != tag:
                tags[idx] = new_tag
                changed = True
        if not changed:
            break


def _resolve_chunk_tags_via_graph(reader: FbmodReader, tags: dict[int, str], edges: dict[int, set[int]]) -> None:
    """Assign unassigned chunk records based on which categories reference them."""
    reverse: dict[int, set[str]] = collections.defaultdict(set)
    for src_idx, targets in edges.items():
        src_tag = tags.get(src_idx, "unassigned")
        if src_tag == "unassigned":
            continue
        for tgt_idx in targets:
            if reader.records[tgt_idx]["kind"] == "chunk":
                reverse[tgt_idx].add(src_tag)
    for i, r in enumerate(reader.records):
        if r["kind"] != "chunk" or tags.get(i) != "unassigned":
            continue
        refs = reverse.get(i)
        if not refs:
            tags[i] = "features"
        elif len(refs) == 1:
            tags[i] = next(iter(refs))
        else:
            # Prefer a non-features owner if one exists, else pick deterministically.
            non_feat = sorted(t for t in refs if t != "features")
            tags[i] = non_feat[0] if non_feat else "features"


# ---------------------------------------------------------------------------
# Lightweight Frosty .fbproject reader, folder scanner & project auto-exporter
# ---------------------------------------------------------------------------

_FBPROJECT_MAGIC = b"FROSTY\0\0"
_FBPROJECT_PATH_RE = re.compile(
    rb"(?:gameplay|weapons|vehicles|characters|soldiers|sound|ui|levels|terrain|props|architecture|"
    rb"environments|sky|lighting|animations|localization|stationary|emplacements|shared|fx)/"
    rb"[A-Za-z0-9_/\-.]{2,180}"
)


class FbprojectReader:
    """Best-effort pure-Python reader for Frosty Editor .fbproject metadata & asset paths."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.file_type = "fbproject"
        self.version = 0
        self.profile = ""
        self.head = 0
        self.details = ["", "", "", "", "", ""]
        self.records: list[dict] = []
        self.parse_warning: str | None = None

        raw = self.path.read_bytes()
        if len(raw) < 16 or raw[:8] != _FBPROJECT_MAGIC:
            raise ValueError(f"not a Frosty project file: {self.path}")

        pos = 8

        def u32() -> int:
            nonlocal pos
            v = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
            return v

        def i32() -> int:
            nonlocal pos
            v = struct.unpack_from("<i", raw, pos)[0]
            pos += 4
            return v

        def i64() -> int:
            nonlocal pos
            v = struct.unpack_from("<q", raw, pos)[0]
            pos += 8
            return v

        def nul() -> str:
            nonlocal pos
            end = raw.find(b"\0", pos)
            if end < 0:
                end = len(raw)
            s = raw[pos:end].decode("utf-8", errors="replace")
            pos = end + 1
            return s

        self.version = u32()
        self.profile = nul()
        if pos + 20 <= len(raw):
            _creation = i64()
            _modified = i64()
            self.head = u32()

        # ModSettings: title, author, category, version, description
        settings: list[str] = []
        for _ in range(5):
            if pos >= len(raw):
                settings.append("")
                continue
            settings.append(nul())
        self.details = settings + [""]

        # Skip optional icon + 4 screenshot blobs when formatted as Frosty v14+
        body_start = pos
        try:
            cur = pos
            for _ in range(5):
                if cur + 4 > len(raw):
                    raise ValueError("short blob length")
                blen = struct.unpack_from("<i", raw, cur)[0]
                if blen < 0 or cur + 4 + blen > len(raw):
                    raise ValueError("bad blob length")
                cur += 4 + blen
            body_start = cur
        except Exception:
            body_start = pos

        # Parse structured Frosty project EBX/RES/chunk entries if they match cleanly;
        # fall back to scanning Frosty asset paths so unknown project versions never crash.
        parsed_any = False
        try:
            cur = body_start
            # Read custom bundle count if present
            if cur + 4 <= len(raw):
                bcnt = struct.unpack_from("<i", raw, cur)[0]
                if 0 <= bcnt <= 10000:
                    cur += 4
                    for _ in range(bcnt):
                        end = raw.find(b"\0", cur)
                        if end < 0:
                            raise ValueError("bad bundle")
                        cur = end + 1
                        if cur + 4 > len(raw):
                            raise ValueError("bad bundle type")
                        cur += 4
            # Read EBX entries: count + (name\0, flag_bytes...)
            if cur + 4 <= len(raw):
                ecnt = struct.unpack_from("<i", raw, cur)[0]
                if 0 <= ecnt <= 200000:
                    seen: set[str] = set()
                    cur += 4
                    for _ in range(ecnt):
                        end = raw.find(b"\0", cur)
                        if end < 0 or end - cur > 260:
                            raise ValueError("bad ebx name")
                        name = raw[cur:end].decode("utf-8", errors="replace")
                        if not name or "/" not in name or any(ord(c) < 32 for c in name):
                            raise ValueError("unlikely ebx name")
                        cur = end + 1
                        # Linked assets list + flags (at least 1 byte is_added)
                        if cur + 1 > len(raw):
                            raise ValueError("short ebx flag")
                        is_added = raw[cur] != 0
                        cur += 1
                        nc = name.casefold()
                        if nc not in seen:
                            seen.add(nc)
                            self.records.append({
                                "kind": "ebx",
                                "index": len(self.records),
                                "name": name,
                                "sha1": hashlib.sha1(f"fbproject:{name}".encode("utf-8")).digest(),
                                "size": 0,
                                "flags": 0x08 if is_added else 0,
                                "handler": 0,
                                "user_data": "",
                                "file_offset": 0,
                                "stored_size": 0,
                                "bundles": (),
                                "extra_bytes": b"",
                            })
                    parsed_any = len(self.records) > 0
        except Exception:
            self.records = []
            parsed_any = False

        if not parsed_any:
            seen_fb: set[str] = set()
            for m in _FBPROJECT_PATH_RE.finditer(raw[body_start:]):
                name = m.group(0).decode("ascii", errors="ignore").rstrip("/")
                nc = name.casefold()
                if nc in seen_fb or len(name) < 6:
                    continue
                seen_fb.add(nc)
                self.records.append({
                    "kind": "ebx",
                    "index": len(self.records),
                    "name": name,
                    "sha1": hashlib.sha1(f"fbproject:{name}".encode("utf-8")).digest(),
                    "size": 0,
                    "flags": 0,
                    "handler": 0,
                    "user_data": "",
                    "file_offset": 0,
                    "stored_size": 0,
                    "bundles": (),
                    "extra_bytes": b"",
                })
            if self.records:
                self.parse_warning = "已使用兼容模式扫描工程资产路径（精确冲突与完整拆包请配置 Frosty Editor 目录自动导出为 .fbmod）。"


def _open_input_reader(path: Path):
    if Path(path).suffix.casefold() == ".fbproject":
        return FbprojectReader(path)
    return FbmodReader(path)


def list_input_files(folder: Path, recursive: bool = False) -> list[dict]:
    """List .fbmod and .fbproject files inside folder with title and file type metadata."""
    root = Path(folder)
    if not root.exists():
        return []
    it = root.rglob("*") if recursive else root.glob("*")
    matches = [p for p in it if p.is_file() and p.suffix.casefold() in (".fbmod", ".fbproject")]
    matches.sort(key=lambda p: str(p.relative_to(root)).casefold())
    out: list[dict] = []
    for p in matches:
        ext = p.suffix.casefold()
        ftype = "fbproject" if ext == ".fbproject" else "fbmod"
        rel = str(p.relative_to(root))
        title = ""
        version = ""
        size = 0
        try:
            size = p.stat().st_size
            rdr = _open_input_reader(p)
            title = (rdr.details[0] or "").strip()
            version = (rdr.details[3] or "").strip()
        except Exception:
            pass
        display = f"{rel} ({title})" if title else rel
        out.append({
            "filename": p.name,
            "rel_path": rel,
            "path": str(p),
            "file_type": ftype,
            "title": title,
            "version": version,
            "display": display,
            "bytes": size,
        })
    return out


def export_fbproject_to_fbmod(
    project_path: Path,
    out_fbmod: Path,
    frosty_dir: Path,
    game_dir: Path,
) -> Path:
    """Compile and export a Frosty .fbproject to a .fbmod using ProjectExport.cs + Frosty Editor DLLs."""
    proj = Path(project_path)
    out_p = Path(out_fbmod)
    f_dir = Path(frosty_dir)
    g_dir = Path(game_dir)
    if not proj.exists():
        raise FileNotFoundError(f"工程文件不存在：{proj}")
    if not (f_dir / "FrostyCore.dll").exists() or not (f_dir / "FrostySdk.dll").exists():
        raise FileNotFoundError(f"Frosty Editor 目录缺少 FrostyCore.dll 或 FrostySdk.dll：{f_dir}")
    if not g_dir.exists():
        raise FileNotFoundError(f"游戏目录不存在：{g_dir}")

    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    csc = windir / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    if not csc.exists():
        raise FileNotFoundError(f"未找到 .NET Framework 4 编译器：{csc}")

    cs_src = Path(__file__).resolve().parent / "ProjectExport.cs"
    if not cs_src.exists():
        raise FileNotFoundError(f"未找到 ProjectExport.cs：{cs_src}")

    src_hash = hashlib.sha256(cs_src.read_bytes()).hexdigest()[:8]
    cache_dir = Path(tempfile.gettempdir()) / "bf1_weapon_base_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    exe = cache_dir / f"ProjectExport_{src_hash}.exe"
    if not exe.exists():
        comp = subprocess.run(
            [
                str(csc), "/nologo", "/target:exe", f"/out:{exe}",
                f"/r:{f_dir / 'FrostySdk.dll'}",
                f"/r:{f_dir / 'FrostyCore.dll'}",
                str(cs_src),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if comp.returncode != 0:
            raise RuntimeError(f"编译 ProjectExport.cs 失败：\n{comp.stdout}\n{comp.stderr}")

    out_p.parent.mkdir(parents=True, exist_ok=True)
    run = subprocess.run(
        [str(exe), str(f_dir), str(g_dir), str(proj), str(out_p)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if run.returncode != 0 or not out_p.exists():
        raise RuntimeError(f"导出 .fbproject 为 .fbmod 失败：\n{run.stdout}\n{run.stderr}")
    return out_p


def inspect_mod(input_path: Path, scan_deps: bool = True) -> dict:
    """Read-only inspection of a Frosty .fbmod or .fbproject into 1~7 module categories & coupling info."""
    input_path = Path(input_path)
    reader = _open_input_reader(input_path)
    is_project = input_path.suffix.casefold() == ".fbproject"
    if is_project:
        scan_deps = False
    added_ebx_names = _collect_added_ebx_names(reader.records)
    dropped_loc_chunks: set[str] = set()
    tags: dict[int, str] = {}
    convertible = {"kits_netreg": 0, "uiweaponmetadata": 0, "mvdb": 0, "level": 0, "loc": 0, "ant": 0, "tex_candidates": 0}
    total_bytes = input_path.stat().st_size

    for i, r in enumerate(reader.records):
        kind = r["kind"]
        if kind in ("embed", "bundle") or r["index"] < 0:
            continue
        nc = r["name"].casefold()
        if kind == "ebx" and not (r["flags"] & 0x08) and r["handler"] == 0 and _is_shared_table_ebx(nc):
            if is_loc_ebx(nc):
                convertible["loc"] += 1
                if not is_project and hasattr(reader, "read_unpacked"):
                    try:
                        bin_g, hist_g = extract_loc_guids(reader.read_unpacked(r))
                        for lg in (bin_g, hist_g):
                            if lg:
                                dropped_loc_chunks.add(lg.casefold())
                    except Exception:
                        pass
            elif is_kit_or_netreg(nc):
                convertible["kits_netreg"] += 1
            elif nc == "ui/metadata/uiweaponmetadata":
                convertible["uiweaponmetadata"] += 1
            elif is_mvdb(nc):
                convertible["mvdb"] += 1
            elif is_level_description(nc) or is_level_data(nc):
                convertible["level"] += 1
            tags[i] = "maps.config" if (is_level_description(nc) or is_level_data(nc)) else "shared_table"
            continue
        if kind == "ebx" and r["handler"] != 0 and (_is_shared_table_ebx(nc) or nc == "persistence/inventory/inventory"):
            if is_level_description(nc) or is_level_data(nc):
                is_pool_only = (
                    r["handler"] == H_TABLE
                    and not is_project
                    and hasattr(reader, "read_stored")
                    and _is_pure_max_i32_table_payload(reader.read_stored(r))
                )
                tags[i] = "shared_table" if is_pool_only else "maps.config"
            else:
                tags[i] = "shared_table"
            continue
        if kind == "res" and r.get("res_type") == H_ANT and r["handler"] == 0:
            convertible["ant"] += 1
        elif kind == "res" and r.get("res_type") == H_ANT and r["handler"] != 0:
            tags[i] = "shared_table"
            continue
        if kind == "res" and r.get("res_type") == H_TEX and r["handler"] == 0 and "ui/" in nc:
            convertible["tex_candidates"] += 1
        tags[i] = classify_record_tag(r, added_ebx_names=added_ebx_names)

    if dropped_loc_chunks:
        for i, r in enumerate(reader.records):
            if r["kind"] == "chunk" and r["name"].casefold() in dropped_loc_chunks:
                tags[i] = "shared_table"

    hard_coupled: list[dict] = []
    if scan_deps:
        graph = analyze_dependencies(reader, dropped_chunks=dropped_loc_chunks)
        _absorb_exclusive_deps(reader, tags, graph["edges"], added_ebx_names=added_ebx_names)
        _resolve_chunk_tags_via_graph(reader, tags, graph["edges"])
        hard_coupled = _find_hard_coupled_deps(reader, tags, graph["edges"], added_ebx_names=added_ebx_names)
    else:
        for i, r in enumerate(reader.records):
            if r["kind"] == "chunk" and tags.get(i) == "unassigned":
                tags[i] = "features"

    by_module: dict[str, dict] = {}
    for mk in MODULE_ORDER:
        mdef = MODULE_DEFS[mk]
        by_module[mk] = {
            "num": mdef["num"],
            "key": mk,
            "label": mdef["label"],
            "suffix": mdef["suffix"],
            "desc": mdef["desc"],
            "count": 0,
            "stored_bytes": 0,
            "new_count": 0,
            "modified_count": 0,
            "subtags": {
                st: {"key": st, "label": SUBTAG_DEFS[st]["label"], "suffix": SUBTAG_DEFS[st]["suffix"], "count": 0, "stored_bytes": 0}
                for st in mdef["subtags"]
            },
        }

    for i, r in enumerate(reader.records):
        tag = tags.get(i)
        if not tag or tag in ("shared_table", "unassigned"):
            continue
        parent = _tag_to_parent(tag)
        entry = by_module[parent]
        entry["count"] += 1
        entry["stored_bytes"] += r["stored_size"]
        if tag.endswith(".new"):
            entry["new_count"] += 1
        elif tag.endswith(".modified"):
            entry["modified_count"] += 1
        elif r["kind"] in ("ebx", "res"):
            if _is_added_record(r, added_ebx_names):
                entry["new_count"] += 1
            else:
                entry["modified_count"] += 1
        if tag in entry["subtags"]:
            entry["subtags"][tag]["count"] += 1
            entry["subtags"][tag]["stored_bytes"] += r["stored_size"]

    return {
        "input": str(input_path),
        "filename": input_path.name,
        "file_type": "fbproject" if is_project else "fbmod",
        "parse_warning": getattr(reader, "parse_warning", None),
        "title": reader.details[0],
        "version": reader.details[3],
        "head": reader.head,
        "total_bytes": total_bytes,
        "total_records": len(reader.records),
        "modules": [by_module[mk] for mk in MODULE_ORDER],
        "convertible_tables": convertible,
        "hard_coupled_dependencies": hard_coupled,
    }


def format_inspect_summary(info: dict) -> str:
    title = info.get("title") or info["filename"]
    lines = [
        f"Mod: {info['filename']} ({title})  版本: {info.get('version', '')}  总记录: {info['total_records']}  体积: {info['total_bytes'] / (1024 * 1024):.2f} MB",
        "可拆分的模块清单：",
    ]
    for m in info["modules"]:
        mb = m["stored_bytes"] / (1024 * 1024)
        extra = ""
        if m["key"] in ("weapons", "characters", "vehicles"):
            extra = f"  [新增 {m['new_count']} / 已有改造 {m['modified_count']}]"
        lines.append(f"  [{m['num']}] {m['key']:<10} {m['label']:<10} {m['count']:>6} 条  ({mb:>8.2f} MB){extra}")
    ct = info["convertible_tables"]
    lines.append(
        f"可转为增量合并的共享表：兵种/网表/队伍={ct['kits_netreg']}，菜单元数据={ct['uiweaponmetadata']}，"
        f"材质变体={ct['mvdb']}，关卡配置={ct['level']}，本地化={ct['loc']}，动画库={ct['ant']}"
    )
    if info["hard_coupled_dependencies"]:
        lines.append("检测到跨模块硬耦合新增依赖（单选源模块时会自动保留以防报错）：")
        for hc in info["hard_coupled_dependencies"]:
            lines.append(f"  - {hc['from_label']} -> {hc['to_label']} ({hc['count']} 条)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Mod Manager listing & pre-check conflict detection
# ---------------------------------------------------------------------------

def _parse_pack_entries(pack_list) -> set[str]:
    enabled: set[str] = set()
    if not isinstance(pack_list, list):
        return enabled
    for item in pack_list:
        if isinstance(item, str):
            name, sep, flag = item.rpartition(":")
            if sep:
                if flag.strip().casefold() in ("true", "1", "yes"):
                    enabled.add(Path(name.strip()).name.casefold())
            else:
                enabled.add(Path(item.strip()).name.casefold())
        elif isinstance(item, dict):
            name = item.get("Name") or item.get("name") or item.get("FileName") or ""
            is_en = item.get("IsEnabled")
            if is_en is None:
                is_en = item.get("enabled")
            if name and is_en is True:
                enabled.add(Path(str(name)).name.casefold())
    return enabled


def load_frosty_enabled_mods(
    manager_dir: Path | None = None,
    pack: str = "Default",
    profile: str = "bf1",
) -> tuple[set[str], Path | None]:
    """Read enabled .fbmod filenames for the given pack from Frosty Mod Manager config."""
    candidates: list[Path] = []
    if manager_dir is not None:
        md = Path(manager_dir)
        candidates.append(md / "ModManagerConfig.json")
        candidates.append(md / "FrostyModManager.json")
        candidates.append(md / "manager_config.json")
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Frosty" / "manager_config.json")

    for cfg in candidates:
        if not cfg.exists():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        games = data.get("Games") or data.get("games")
        if not isinstance(games, dict):
            continue
        game_entry = None
        for gk, gv in games.items():
            if gk.casefold() == profile.casefold():
                game_entry = gv
                break
        if not isinstance(game_entry, dict):
            continue
        packs = game_entry.get("Packs") or game_entry.get("packs")
        if not isinstance(packs, dict):
            continue
        for pk, pv in packs.items():
            if pk.casefold() == pack.casefold():
                return _parse_pack_entries(pv), cfg
    return set(), None


def list_frosty_packs(
    manager_dir: Path | None = None,
    moddata_dir: Path | None = None,
    profile: str = "bf1",
) -> list[str]:
    """List Frosty preset/pack names discovered from Mod Manager config and ModData subdirectories."""
    names: dict[str, str] = {}
    candidates: list[Path] = []
    if manager_dir is not None:
        md = Path(manager_dir)
        candidates.extend([md / "ModManagerConfig.json", md / "FrostyModManager.json", md / "manager_config.json"])
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Frosty" / "manager_config.json")
    for cfg in candidates:
        if not cfg.exists():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8-sig"))
            games = data.get("Games") or data.get("games")
            if isinstance(games, dict):
                for gk, gv in games.items():
                    if gk.casefold() == profile.casefold() and isinstance(gv, dict):
                        packs = gv.get("Packs") or gv.get("packs")
                        if isinstance(packs, dict):
                            for pk in packs.keys():
                                names.setdefault(pk.casefold(), pk)
        except Exception:
            pass
    if moddata_dir is not None:
        mdd = Path(moddata_dir)
        if mdd.exists():
            for child in mdd.iterdir():
                if child.is_dir():
                    names.setdefault(child.name.casefold(), child.name)
    out = sorted(names.values(), key=lambda x: (0 if x.casefold() == "default" else 1, x.casefold()))
    return out


def list_manager_mods(
    mods_dir: Path,
    manager_dir: Path | None = None,
    pack: str = "Default",
    profile: str = "bf1",
) -> list[dict]:
    """Header-only listing of all .fbmod files in mods_dir with title and Default enabled state."""
    mods_path = Path(mods_dir)
    if not mods_path.exists():
        return []
    enabled_set, cfg_path = load_frosty_enabled_mods(manager_dir=manager_dir, pack=pack, profile=profile)
    out: list[dict] = []
    for p in sorted(mods_path.glob("*.fbmod"), key=lambda x: x.name.casefold()):
        title = ""
        version = ""
        size = 0
        try:
            size = p.stat().st_size
            rdr = FbmodReader(p)
            title = (rdr.details[0] or "").strip()
            version = (rdr.details[3] or "").strip()
        except Exception:
            pass
        display = f"{p.name} ({title})" if title else p.name
        out.append({
            "filename": p.name,
            "path": str(p),
            "title": title,
            "display": display,
            "version": version,
            "bytes": size,
            "enabled_default": p.name.casefold() in enabled_set,
            "enabled_pack": p.name.casefold() in enabled_set,
            "pack": pack,
            "config_source": str(cfg_path) if cfg_path else None,
        })
    return out


def resolve_compare_targets(
    compare_mode: str,
    mods_dir: Path | None = None,
    manager_dir: Path | None = None,
    compare_dir: Path | None = None,
    compare_files: list[str] | None = None,
    moddata_dir: Path | None = None,
    pack: str = "Default",
    profile: str = "bf1",
) -> list[Path]:
    """Resolve the list of existing .fbmod paths to compare against."""
    mode = compare_mode.casefold()
    effective_mods_dir = Path(mods_dir) if mods_dir else (Path(manager_dir) / "Mods" / profile if manager_dir else None)
    if mode == "custom":
        if not compare_dir:
            raise ValueError("compare_mode='custom' requires compare_dir")
        cd = Path(compare_dir)
        if not cd.is_absolute() and moddata_dir is not None:
            cd = Path(moddata_dir) / cd
        direct_fbmods = sorted(cd.glob("*.fbmod"), key=lambda x: x.name.casefold()) if cd.exists() else []
        if direct_fbmods:
            return direct_fbmods
        # No .fbmod directly inside: treat directory name as a Frosty ModData\<PackName> preset
        pack_name = cd.name
        if effective_mods_dir and effective_mods_dir.exists() and pack_name:
            enabled_set, _ = load_frosty_enabled_mods(manager_dir=manager_dir, pack=pack_name, profile=profile)
            return [
                p for p in sorted(effective_mods_dir.glob("*.fbmod"), key=lambda x: x.name.casefold())
                if p.name.casefold() in enabled_set
            ]
        return []
    if mode == "selected":
        if not compare_files:
            return []
        targets: list[Path] = []
        for f in compare_files:
            p = Path(f)
            if not p.is_absolute() and effective_mods_dir is not None:
                p = effective_mods_dir / p
            if p.exists():
                targets.append(p)
        return targets
    if not effective_mods_dir:
        raise ValueError(f"compare_mode='{mode}' requires mods_dir or manager_dir")
    if not effective_mods_dir.exists():
        return []
    all_mods = sorted(effective_mods_dir.glob("*.fbmod"), key=lambda x: x.name.casefold())
    if mode == "all":
        return all_mods
    if mode == "default":
        enabled_set, _ = load_frosty_enabled_mods(manager_dir=manager_dir, pack=pack, profile=profile)
        return [p for p in all_mods if p.name.casefold() in enabled_set]
    raise ValueError(f"unknown compare_mode: {compare_mode}")


def _is_convertible_record(rec: dict) -> bool:
    nc = rec["name"].casefold()
    if rec["kind"] == "ebx":
        return (not (rec.get("flags", 0) & 0x08)) and (
            _is_shared_table_ebx(nc)
            or nc == "persistence/inventory/inventory"
            or nc == "ui/metadata/uiweaponaccessorymetadata"
            or rec.get("handler", 0) == H_TABLE
        )
    if rec["kind"] == "res":
        return rec.get("res_type") == H_ANT
    return False


_MOD_BRACKET_VER_RE = re.compile(
    r"[\[\(（【]\s*(?:v|ver|version|rev|r|u|update|build)?\d+(?:[._-]\d+)*[a-z0-9._-]*\s*[\]\)）】]",
    re.IGNORECASE,
)
_MOD_TRAILING_VER_RE = re.compile(
    r"[-_.\s]+(?:v|ver|version|rev|r|u|update|build)?\d+(?:[._-]\d+)*[a-z]?$",
    re.IGNORECASE,
)
_MOD_TRAILING_TAG_RE = re.compile(
    r"[-_.\s]+(?:u\d+|prototype|beta|alpha|test|final|full|lite|fix|hotfix|4k|2k|1k|hd|sd|repack|new|old)$",
    re.IGNORECASE,
)


def _normalize_mod_family_key(filename: str) -> str:
    """Normalize a mod filename by removing extension and trailing version/release tokens."""
    stem = re.sub(r"\.(?:fbmod|fbproject)$", "", (filename or "").strip(), flags=re.IGNORECASE)
    stem = _MOD_BRACKET_VER_RE.sub(" ", stem).strip()
    for _ in range(6):
        nxt = _MOD_TRAILING_VER_RE.sub("", stem)
        nxt = _MOD_TRAILING_TAG_RE.sub("", nxt)
        nxt = nxt.strip(" -_.")
        if nxt == stem:
            break
        stem = nxt
    key = re.sub(r"[\s\-_.]+", "_", stem).strip("_").casefold()
    return key if len(key) >= 3 else ""


def _normalize_mod_title_key(title: str) -> str:
    """Normalize a mod display title by stripping bracketed and trailing version tokens."""
    txt = _MOD_BRACKET_VER_RE.sub(" ", (title or "").strip()).strip()
    for _ in range(6):
        nxt = _MOD_TRAILING_VER_RE.sub("", txt)
        nxt = _MOD_TRAILING_TAG_RE.sub("", nxt)
        nxt = nxt.strip(" -_./|")
        if nxt == txt:
            break
        txt = nxt
    key = re.sub(r"[\s\-_./|]+", "_", txt).strip("_").casefold()
    return key if len(key) >= 4 else ""


def detect_mod_version_duplicates(pending_items: list[dict], existing_items: list[dict]) -> list[dict]:
    """Detect multiple versions of the same mod inside pending, inside existing, or across both lists."""
    combined: list[dict] = []
    seen_paths: set[str] = set()
    for default_src, src_list in (("pending", pending_items), ("existing", existing_items)):
        for raw in (src_list or ()):
            path_str = str(raw.get("path", "") or "").strip()
            filename = str(raw.get("filename", "") or "").strip() or (Path(path_str).name if path_str else "")
            if not filename:
                continue
            title = str(raw.get("title", "") or "").strip()
            source = str(raw.get("source", default_src) or default_src)
            if path_str:
                try:
                    norm_p = str(Path(path_str).resolve()).casefold()
                except OSError:
                    norm_p = path_str.replace("/", "\\").casefold()
                if norm_p in seen_paths:
                    continue
                seen_paths.add(norm_p)
            display = f"{filename} ({title})" if title else filename
            combined.append({
                "path": path_str,
                "filename": filename,
                "title": title,
                "display": display,
                "source": source,
                "source_label": "待处理" if source == "pending" else "已启用",
                "family_key": _normalize_mod_family_key(filename),
                "title_key": _normalize_mod_title_key(title),
            })

    n = len(combined)
    if n < 2:
        return []

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by_key: dict[tuple[str, str], int] = {}
    for i, item in enumerate(combined):
        for ktype, kval in (("fn", item["family_key"]), ("tt", item["title_key"])):
            if not kval:
                continue
            k = (ktype, kval)
            if k in by_key:
                union(i, by_key[k])
            else:
                by_key[k] = i

    groups_map: dict[int, list[dict]] = collections.defaultdict(list)
    for i, item in enumerate(combined):
        groups_map[find(i)].append(item)

    scope_labels = {
        "cross": "待处理 ↔ 已启用",
        "pending_only": "待处理内部",
        "existing_only": "已启用内部",
    }
    out: list[dict] = []
    for members in groups_map.values():
        if len(members) < 2:
            continue
        sources = {m["source"] for m in members}
        if sources == {"pending", "existing"}:
            scope = "cross"
        elif sources == {"pending"}:
            scope = "pending_only"
        else:
            scope = "existing_only"
        family = next((m["family_key"] for m in members if m["family_key"]), "") or members[0]["filename"]
        out.append({
            "family": family,
            "scope": scope,
            "scope_label": scope_labels[scope],
            "items": [
                {
                    "filename": m["filename"],
                    "title": m["title"],
                    "display": m["display"],
                    "path": m["path"],
                    "source": m["source"],
                    "source_label": m["source_label"],
                }
                for m in members
            ],
        })
    scope_rank = {"cross": 0, "pending_only": 1, "existing_only": 2}
    out.sort(key=lambda g: (scope_rank.get(g["scope"], 9), g["family"]))
    return out


def check_mod_conflicts(input_path: Path, target_mod_paths: list[Path], base_dir: Path | None = None) -> dict:
    """Conflict check of input_path (.fbmod or .fbproject) against target_mod_paths."""
    in_path = Path(input_path)
    in_resolved = in_path.resolve()
    in_reader = _open_input_reader(in_path)
    in_title = (in_reader.details[0] or "").strip()
    is_project = in_path.suffix.casefold() == ".fbproject"
    resolved_base = Path(base_dir) if base_dir else None
    stock_ebx_cache: dict[str, bytes | None] = {}
    in_ebx_cache: dict[str, bytes] = {}

    in_index: dict[tuple[str, str], dict] = {}
    for rec in in_reader.records:
        if rec["index"] < 0 or rec["kind"] == "embed":
            continue
        key = (rec["kind"], rec["name"].casefold())
        in_index[key] = rec

    handler_overlaps: list[dict] = []
    identical_overlaps: list[dict] = []
    convertible_overlaps: list[dict] = []
    direct_overlaps: list[dict] = []
    ebx_mergeable_count = 0
    ebx_needs_base_count = 0
    direct_by_module: collections.Counter[str] = collections.Counter()
    convertible_by_module: collections.Counter[str] = collections.Counter()
    per_mod_stats: dict[str, dict] = {}
    checked_mods: list[dict] = []

    for tp in target_mod_paths:
        tp = Path(tp)
        try:
            if tp.resolve() == in_resolved:
                continue
        except Exception:
            pass
        if not tp.exists():
            continue
        try:
            tr = FbmodReader(tp)
        except Exception:
            continue
        t_title = (tr.details[0] or "").strip()
        t_display = f"{tp.name} ({t_title})" if t_title else tp.name
        checked_mods.append({"filename": tp.name, "title": t_title, "display": t_display, "path": str(tp)})
        stat = per_mod_stats.setdefault(tp.name, {
            "filename": tp.name,
            "title": t_title,
            "display": t_display,
            "handler_count": 0,
            "identical_count": 0,
            "convertible_count": 0,
            "direct_count": 0,
        })
        seen_in_mod: set[tuple[str, str]] = set()
        for rec in tr.records:
            if rec["index"] < 0 or rec["kind"] == "embed":
                continue
            key = (rec["kind"], rec["name"].casefold())
            if key not in in_index or key in seen_in_mod:
                continue
            seen_in_mod.add(key)
            in_rec = in_index[key]
            mod_key = _tag_to_parent(classify_record_tag(in_rec))
            mod_label = MODULE_DEFS.get(mod_key, MODULE_DEFS["features"])["label"]
            item = {
                "kind": key[0],
                "name": key[1],
                "other_mod": tp.name,
                "other_display": t_display,
                "input_handler": f"0x{in_rec['handler']:08x}" if in_rec["handler"] else "0x0",
                "other_handler": f"0x{rec['handler']:08x}" if rec["handler"] else "0x0",
                "module_key": mod_key,
                "module_label": mod_label,
            }
            if in_rec["handler"] != 0 and rec["handler"] != 0:
                handler_overlaps.append(item)
                stat["handler_count"] += 1
            elif in_rec["handler"] == 0 and rec["handler"] == 0 and in_rec["sha1"] == rec["sha1"]:
                identical_overlaps.append(item)
                stat["identical_count"] += 1
            elif _is_convertible_record(in_rec) or _is_convertible_record(rec):
                convertible_overlaps.append(item)
                convertible_by_module[mod_label] += 1
                stat["convertible_count"] += 1
            elif (
                key[0] == "ebx"
                and in_rec["handler"] == 0
                and rec["handler"] == 0
                and not (in_rec["flags"] & 0x08)
                and not (rec["flags"] & 0x08)
            ):
                stock_raw: bytes | None = None
                if resolved_base is not None:
                    if key[1] not in stock_ebx_cache:
                        sp = find_base_ebx(resolved_base, in_rec["name"])
                        if sp is not None:
                            try:
                                stock_ebx_cache[key[1]] = sp.read_bytes()
                            except OSError:
                                stock_ebx_cache[key[1]] = None
                        else:
                            stock_ebx_cache[key[1]] = None
                    stock_raw = stock_ebx_cache[key[1]]
                if stock_raw is not None:
                    try:
                        if key[1] not in in_ebx_cache:
                            in_ebx_cache[key[1]] = in_reader.read_unpacked(in_rec)
                        other_raw = tr.read_unpacked(rec)
                        merged_raw, mstats = try_three_way_merge_ebx(stock_raw, [in_ebx_cache[key[1]], other_raw])
                    except Exception:
                        merged_raw, mstats = None, {"status": "ebx_merge_error"}
                    if merged_raw is not None:
                        item["merge_kind"] = "ebx_3way"
                        item["merge_note"] = f"EBX 三方合并（{mstats.get('edits', 0)} 处字段修改）"
                        convertible_overlaps.append(item)
                        convertible_by_module[mod_label] += 1
                        stat["convertible_count"] += 1
                        stat["ebx_mergeable_count"] = stat.get("ebx_mergeable_count", 0) + 1
                        ebx_mergeable_count += 1
                    else:
                        reason = mstats.get("status", "direct_override")
                        item["conflict_reason"] = reason
                        item["conflict_reason_label"] = _fuse_reason_label(reason)
                        direct_overlaps.append(item)
                        direct_by_module[mod_label] += 1
                        stat["direct_count"] += 1
                else:
                    item["conflict_reason"] = "ebx_base_missing"
                    item["conflict_reason_label"] = "缺少原版 EBX 基准（导出原版并融合时可尝试合并）"
                    direct_overlaps.append(item)
                    direct_by_module[mod_label] += 1
                    stat["direct_count"] += 1
                    stat["ebx_needs_base_count"] = stat.get("ebx_needs_base_count", 0) + 1
                    ebx_needs_base_count += 1
            else:
                direct_overlaps.append(item)
                direct_by_module[mod_label] += 1
                stat["direct_count"] += 1

    conflicting_mods = [
        s for s in per_mod_stats.values()
        if s["convertible_count"] > 0 or s["direct_count"] > 0
    ]
    conflicting_mods.sort(key=lambda s: (-(s["direct_count"] + s["convertible_count"]), s["filename"].casefold()))
    is_clean = len(convertible_overlaps) == 0 and len(direct_overlaps) == 0
    auto_resolvable = len(direct_overlaps) == 0 and len(convertible_overlaps) > 0
    return {
        "input": str(in_path),
        "input_filename": in_path.name,
        "file_type": "fbproject" if is_project else "fbmod",
        "parse_warning": getattr(in_reader, "parse_warning", None),
        "input_title": in_title,
        "input_display": f"{in_path.name} ({in_title})" if in_title else in_path.name,
        "checked_mod_count": len(checked_mods),
        "checked_mods": checked_mods,
        "is_clean": is_clean,
        "auto_resolvable": auto_resolvable,
        "handler_overlap_count": len(handler_overlaps),
        "identical_overlap_count": len(identical_overlaps),
        "convertible_overlap_count": len(convertible_overlaps),
        "direct_overlap_count": len(direct_overlaps),
        "ebx_mergeable_count": ebx_mergeable_count,
        "ebx_needs_base_count": ebx_needs_base_count,
        "direct_by_module": dict(direct_by_module.most_common()),
        "convertible_by_module": dict(convertible_by_module.most_common()),
        "conflicting_mods": conflicting_mods,
        "convertible_overlaps": convertible_overlaps[:200],
        "direct_overlaps": direct_overlaps[:200],
        "handler_overlaps": handler_overlaps[:100],
    }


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


_HANDLER_LABELS = {
    H_TABLE: "TableHandler（共享表/关卡配置合并）",
    H_MVDB: "MvdbHandler（材质变体合并）",
    H_TEXT: "TextHandler（本地化词条合并）",
    H_TEX: "TexPatchHandler（共享贴图块级合并）",
    H_ANT: "AntHandler（动画银行差量合并）",
}

_HANDLER_ASCII_LABELS = {
    H_TABLE: "TableHandler",
    H_MVDB: "MvdbHandler",
    H_TEXT: "TextHandler",
    H_TEX: "TexPatchHandler",
    H_ANT: "AntHandler",
}

_FROSTY_PUNCT_MAP = str.maketrans({
    "「": "[", "」": "]", "『": "[", "』": "]",
    "【": "[", "】": "]", "（": "(", "）": ")",
    "：": ": ", "；": "; ", "，": ", ", "、": ", ",
    "。": ".", "·": " - ", "—": "-", "–": "-",
    "×": "x", "“": '"', "”": '"', "‘": "'", "’": "'",
})


def _to_frosty_ascii(text: str | None, fallback: str = "") -> str:
    """Normalize .fbmod header metadata to pure ASCII (Frosty Mod Manager reads details as 1-byte Latin-1)."""
    if not text:
        return fallback
    cleaned_lines: list[str] = []
    for raw_line in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = raw_line.translate(_FROSTY_PUNCT_MAP)
        s = "".join(ch for ch in s if ch == "\t" or (32 <= ord(ch) < 127))
        s = re.sub(r"[ \t]{2,}", " ", s).strip()
        s = re.sub(r"\[\s*\]|\(\s*\)", "", s).strip(" \t|,:;-")
        if s and re.search(r"[A-Za-z0-9]", s):
            cleaned_lines.append(s)
    joined = "\n".join(cleaned_lines).strip()
    return joined or fallback


def _describe_specs(specs: list[dict]) -> dict:
    n_new = 0
    n_mod = 0
    n_chunk = 0
    n_bundle = 0
    added_names = {
        s["name"].casefold()
        for s in specs
        if s["kind"] == "ebx" and (s.get("flags", 0) & 0x08)
    }
    handlers: collections.Counter[int] = collections.Counter()
    for s in specs:
        k = s["kind"]
        if k == "embed":
            continue
        if k == "bundle":
            n_bundle += 1
        elif k == "chunk":
            n_chunk += 1
        elif s.get("handler", 0) != 0:
            handlers[s["handler"]] += 1
        elif _is_added_record(s, added_names):
            n_new += 1
        else:
            n_mod += 1
    return {
        "new_count": n_new,
        "modified_count": n_mod,
        "chunk_count": n_chunk,
        "bundle_count": n_bundle,
        "handlers": {f"0x{h:08x}": c for h, c in sorted(handlers.items())},
        "handler_labels": [f"{_HANDLER_LABELS.get(h, f'0x{h:08x}')}×{c}" for h, c in sorted(handlers.items())],
        "handler_ascii_labels": [f"{_HANDLER_ASCII_LABELS.get(h, f'0x{h:08x}')} x{c}" for h, c in sorted(handlers.items())],
    }


def _describe_bucket_output_ascii(
    bkt: str,
    fb_orig_title: str,
    stats: dict,
    shared_policy: str,
    hard_coupled: list[dict] | None = None,
) -> str:
    """Build ASCII description for Frosty Mod Manager's 1-byte Latin-1 ModDetails viewer."""
    suffix = _bucket_suffix(bkt)
    parts: list[str] = [f"[BF1WeaponBase Split] Source: {fb_orig_title} | Module: {suffix}"]
    counts: list[str] = []
    if stats.get("new_count"):
        counts.append(f"New {stats['new_count']}")
    if stats.get("modified_count"):
        counts.append(f"Modified {stats['modified_count']}")
    if stats.get("chunk_count"):
        counts.append(f"Chunks {stats['chunk_count']}")
    if counts:
        parts.append(", ".join(counts))
    if stats.get("handler_ascii_labels"):
        parts.append("Handlers: " + ", ".join(stats["handler_ascii_labels"]))
    if bkt == "shared":
        parts.append("Shared base pack (required when enabling split packs)")
    elif shared_policy == "shared":
        parts.append("Requires matching 0_Shared base pack")
    else:
        parts.append("Standalone in Frosty Mod Manager")
    if hard_coupled:
        coupled_from = [h for h in hard_coupled if _tag_to_parent(bkt) == h["from_module"]]
        if coupled_from:
            targets = ", ".join(sorted({_bucket_suffix(h["to_module"]) for h in coupled_from}))
            parts.append(f"Includes hard-coupled deps ({targets})")
    return " | ".join(parts) + "."


def _describe_bucket_output(
    bkt: str,
    orig_display: str,
    specs: list[dict],
    shared_policy: str,
    hard_coupled: list[dict] | None = None,
) -> tuple[str, dict]:
    """Generate a clear human-readable Chinese description for one exported module package."""
    stats = _describe_specs(specs)
    label = _bucket_label(bkt)
    parts: list[str] = [f"源自「{orig_display}」的「{label}」拆分包"]

    counts: list[str] = []
    if stats["new_count"]:
        counts.append(f"新增资产 {stats['new_count']} 条")
    if stats["modified_count"]:
        counts.append(f"已有资产改动 {stats['modified_count']} 条")
    if stats["chunk_count"]:
        counts.append(f"数据块 {stats['chunk_count']} 个")
    if counts:
        parts.append("，".join(counts))

    if stats["handler_labels"]:
        parts.append("内置自动合并处理器：" + "、".join(stats["handler_labels"]))

    if bkt == "shared":
        parts.append("此为多模块共享依赖底座，启用其它拆分包时请一并勾选")
    elif shared_policy == "shared":
        parts.append("需配合同批次导出的 0_Shared 共享底座包一起启用")
    else:
        parts.append("支持在 Frosty Mod Manager 中独立启用，未勾选项不会生效")

    if hard_coupled:
        coupled_from = [h for h in hard_coupled if _tag_to_parent(bkt) == h["from_module"]]
        if coupled_from:
            targets = "、".join(sorted({h["to_label"] for h in coupled_from}))
            parts.append(f"已自动保留硬耦合新增依赖（{targets}）以防报错")

    return "；".join(parts) + "。", stats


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


def _try_merge_handler_group(
    handler_id: int,
    payloads: list[bytes],
    owner: str,
) -> tuple[bytes | None, dict]:
    """Attempt lossless merge for multiple payloads sharing the same non-zero handler ID."""
    if not payloads:
        return None, {"status": "empty"}
    if len(payloads) == 1:
        return payloads[0], {"status": "single"}
    if all(p == payloads[0] for p in payloads[1:]):
        return payloads[0], {"status": "identical"}
    if handler_id in (H_TABLE, H_MVDB):
        return merge_text_handler_payloads(handler_id, payloads, owner), {"status": "merged_text"}
    if handler_id in (H_TEXT, H_FROSTY_LOC):
        merged = merge_loc_handler_payloads(payloads)
        return merged, {"status": "merged_loc" if merged is not None else "loc_incompatible"}
    if handler_id == H_TEX:
        merged, overlaps = merge_tex_patch_payloads(payloads, owner)
        return merged, {"status": "merged_tex" if merged is not None else "tex_incompatible", "overlaps": overlaps}
    if handler_id == H_ANT:
        return merge_ant_diff_payloads(payloads, owner)
    return None, {"status": "unknown_handler"}


def _shard_bucket_specs(
    embed_specs: list[dict],
    bundle_specs: list[dict],
    regular_specs: list[dict],
    handler_specs: list[dict],
    max_bytes: int,
) -> list[list[dict]]:
    """Split a fused bucket into shards <= max_bytes (bundles + merged handlers stay in part 1)."""
    def _spec_bytes(s: dict) -> int:
        if "payload_bytes" in s and s["payload_bytes"] is not None:
            return len(s["payload_bytes"])
        if s.get("payload_slice") is not None:
            return int(s["payload_slice"][2])
        return 0

    total = sum(_spec_bytes(s) for s in regular_specs) + sum(_spec_bytes(s) for s in handler_specs)
    if max_bytes <= 0 or total <= max_bytes:
        all_non_embed = handler_specs + regular_specs
        out = list(embed_specs)
        if bundle_specs and any(bool(s.get("bundles")) for s in all_non_embed):
            out.extend(bundle_specs)
        out.extend(all_non_embed)
        return [out]

    parts: list[list[dict]] = []
    cur_body: list[dict] = list(handler_specs)
    cur_bytes = sum(_spec_bytes(s) for s in cur_body)

    for s in regular_specs:
        sz = _spec_bytes(s)
        if cur_body and cur_bytes + sz > max_bytes:
            parts.append(cur_body)
            cur_body = [s]
            cur_bytes = sz
        else:
            cur_body.append(s)
            cur_bytes += sz
    if cur_body:
        parts.append(cur_body)

    final_parts: list[list[dict]] = []
    for body in parts:
        out = list(embed_specs)
        if bundle_specs and any(bool(s.get("bundles")) for s in body):
            out.extend(bundle_specs)
        out.extend(body)
        final_parts.append(out)
    return final_parts


_EBX_SAFE_VALUE_WIDTHS: dict[int, int] = {
    6: 32,   # Fixed String
    8: 4,    # Enum
    10: 1,   # Boolean
    11: 1,   # Int8
    12: 1,   # UInt8
    13: 2,   # Int16
    14: 2,   # UInt16
    15: 4,   # Int32
    16: 4,   # UInt32
    17: 8,   # Int64
    18: 8,   # UInt64
    19: 4,   # Float32
    20: 8,   # Float64
    21: 16,  # Guid
    22: 20,  # Sha1
    23: 8,   # ResourceRef
}

_EBX_ELEM_WIDTH: dict[int, int] = {
    **_EBX_SAFE_VALUE_WIDTHS,
    3: 4,    # Pointer
    4: 4,    # Array
    7: 4,    # CString
    9: 8,    # FileRef
}


def _ebx_inst_guid(ebx: dict, classes: list[dict], inst: tuple[int, int, str, int, int, bool]) -> bytes | None:
    _, cidx, _, fbase, _, is_exp = inst
    if not is_exp:
        return None
    align = max(classes[cidx]["align"], 1)
    guid_off = fbase - (16 if align != 4 else 8)
    if guid_off < 0 or guid_off + 16 > len(ebx["objs"]):
        return None
    return ebx["objs"][guid_off:guid_off + 16]


def _ebx_is_inplace_variant(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    s_guids: list[bytes | None],
    mod: dict,
    m_classes: list[dict],
    m_insts: list[tuple[int, int, str, int, int, bool]],
) -> bool:
    if (
        mod["rep"] != stock["rep"]
        or mod["exp"] != stock["exp"]
        or len(mod["objs"]) != len(stock["objs"])
        or len(mod["body"]) != len(stock["body"])
        or mod["arrays"] != stock["arrays"]
        or mod["imports"] != stock["imports"]
        or mod["strs"] != stock["strs"]
        or m_insts != s_insts
    ):
        return False
    for idx, inst in enumerate(m_insts):
        if inst[5] and _ebx_inst_guid(mod, m_classes, inst) != s_guids[idx]:
            return False
    return True


def _ebx_map_stock_to_base(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    s_guids: list[bytes | None],
    base: dict,
    b_insts: list[tuple[int, int, str, int, int, bool]],
) -> dict[int, int]:
    """Map stock instance indices to base instance indices via GUIDs, pointer propagation, and 1-to-1 class counts."""
    if base is stock:
        return {i: i for i in range(len(s_insts))}

    s_to_b: dict[int, int] = {}
    claimed_b: set[int] = set()

    # 1. Exact exported instance matching by (class_idx, 16-byte GUID)
    b_exp_by_key: dict[tuple[int, bytes], int | None] = {}
    for b_idx, inst in enumerate(b_insts):
        if not inst[5]:
            continue
        g = _ebx_inst_guid(base, s_classes, inst)
        if g is None:
            continue
        key = (inst[1], g)
        if key in b_exp_by_key:
            b_exp_by_key[key] = None  # ambiguous duplicate
        else:
            b_exp_by_key[key] = b_idx

    queue: collections.deque[tuple[int, int]] = collections.deque()
    for s_idx, inst in enumerate(s_insts):
        if not inst[5]:
            continue
        g = s_guids[s_idx]
        if g is None:
            continue
        b_idx = b_exp_by_key.get((inst[1], g))
        if b_idx is not None and b_idx not in claimed_b:
            s_to_b[s_idx] = b_idx
            claimed_b.add(b_idx)
            queue.append((s_idx, b_idx))

    # 2. Propagate matches along internal pointer fields & pointer arrays
    def _propagate_fields(cidx: int, s_buf: bytes, b_buf: bytes, s_base: int, b_base: int, depth: int = 0) -> None:
        if depth > 32 or cidx < 0 or cidx >= len(s_classes):
            return
        for fname, ft, fcls, fdo in s_classes[cidx]["fields"]:
            ftype = (ft >> 4) & 31
            if fname == "$":
                _propagate_fields(fcls, s_buf, b_buf, s_base, b_base, depth + 1)
            elif ftype == 2:
                _propagate_fields(fcls, s_buf, b_buf, s_base + fdo, b_base + fdo, depth + 1)
            elif ftype == 3:
                so = s_base + fdo
                bo = b_base + fdo
                if 0 <= so <= len(s_buf) - 4 and 0 <= bo <= len(b_buf) - 4:
                    sp = struct.unpack_from("<I", s_buf, so)[0]
                    bp = struct.unpack_from("<I", b_buf, bo)[0]
                    if 1 <= sp <= len(s_insts) and 1 <= bp <= len(b_insts):
                        st = sp - 1
                        bt = bp - 1
                        if s_insts[st][1] == b_insts[bt][1] and st not in s_to_b and bt not in claimed_b:
                            s_to_b[st] = bt
                            claimed_b.add(bt)
                            queue.append((st, bt))
            elif ftype == 4:
                so = s_base + fdo
                bo = b_base + fdo
                if 0 <= so <= len(s_buf) - 4 and 0 <= bo <= len(b_buf) - 4:
                    sai = struct.unpack_from("<I", s_buf, so)[0]
                    bai = struct.unpack_from("<I", b_buf, bo)[0]
                    if 0 < sai < len(stock["arrays"]) and 0 < bai < len(base["arrays"]):
                        sao, sac, sacls = stock["arrays"][sai]
                        bao, bac, bacls = base["arrays"][bai]
                        if sao and bao and sac > 0 and bac >= sac and sacls == bacls and sacls < len(s_classes):
                            af = s_classes[sacls]["fields"]
                            if len(af) == 1:
                                _, eft, efcls, _ = af[0]
                                etype = (eft >> 4) & 31
                                if etype == 3:
                                    for k in range(sac):
                                        p_s = sao + k * 4
                                        p_b = bao + k * 4
                                        if p_s + 4 <= len(stock["body"]) and p_b + 4 <= len(base["body"]):
                                            sp = struct.unpack_from("<I", stock["body"], p_s)[0]
                                            bp = struct.unpack_from("<I", base["body"], p_b)[0]
                                            if 1 <= sp <= len(s_insts) and 1 <= bp <= len(b_insts):
                                                st = sp - 1
                                                bt = bp - 1
                                                if s_insts[st][1] == b_insts[bt][1] and st not in s_to_b and bt not in claimed_b:
                                                    s_to_b[st] = bt
                                                    claimed_b.add(bt)
                                                    queue.append((st, bt))
                                elif etype == 2 and efcls < len(s_classes):
                                    step = s_classes[efcls]["sz"]
                                    if step > 0 and sao + sac * step <= len(stock["body"]) and bao + sac * step <= len(base["body"]):
                                        for k in range(sac):
                                            _propagate_fields(efcls, stock["body"], base["body"], sao + k * step, bao + k * step, depth + 1)

    while queue:
        s_idx, b_idx = queue.popleft()
        _, cidx, _, s_fbase, _, _ = s_insts[s_idx]
        _, _, _, b_fbase, _, _ = b_insts[b_idx]
        _propagate_fields(cidx, stock["objs"], base["objs"], s_fbase, b_fbase, 0)

    # 3. Fallback 1-to-1 matching for remaining internal instances whose class count matches exactly
    s_rem: dict[int, list[int]] = collections.defaultdict(list)
    b_rem: dict[int, list[int]] = collections.defaultdict(list)
    for s_idx, inst in enumerate(s_insts):
        if not inst[5] and s_idx not in s_to_b:
            s_rem[inst[1]].append(s_idx)
    for b_idx, inst in enumerate(b_insts):
        if not inst[5] and b_idx not in claimed_b:
            b_rem[inst[1]].append(b_idx)
    for cidx, s_list in s_rem.items():
        b_list = b_rem.get(cidx, [])
        if len(s_list) == len(b_list):
            for si, bi in zip(s_list, b_list):
                s_to_b[si] = bi
                claimed_b.add(bi)

    return s_to_b


def _ebx_map_by_name(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    s_guids: list[bytes | None],
    target: dict,
    t_classes: list[dict],
    t_insts: list[tuple[int, int, str, int, int, bool]],
    t_guids: list[bytes | None],
) -> dict[int, int]:
    """Map stock instance indices to target instance indices using class/field names.

    Resilient to Frosty Editor reordering class descriptor indices, omitting
    unused fields, or re-aligning object/body buffers.
    """
    s_to_t: dict[int, int] = {}
    claimed: set[int] = set()
    t_exp: dict[tuple[str, bytes], int | None] = {}
    for idx, ins in enumerate(t_insts):
        if ins[5] and t_guids[idx] is not None:
            key = (t_classes[ins[1]]["name"], t_guids[idx])  # type: ignore[index]
            t_exp[key] = None if key in t_exp else idx

    q: collections.deque[tuple[int, int]] = collections.deque()
    for idx, ins in enumerate(s_insts):
        if ins[5] and s_guids[idx] is not None:
            key = (s_classes[ins[1]]["name"], s_guids[idx])  # type: ignore[index]
            tgt = t_exp.get(key)
            if tgt is not None and tgt not in claimed:
                s_to_t[idx] = tgt
                claimed.add(tgt)
                q.append((idx, tgt))

    def _prop(sc_idx: int, tc_idx: int, sb: bytes, tb: bytes, s_base: int, t_base: int, depth: int = 0) -> None:
        if depth > 24 or sc_idx < 0 or sc_idx >= len(s_classes) or tc_idx < 0 or tc_idx >= len(t_classes):
            return
        tf_map = {f[0]: f for f in t_classes[tc_idx]["fields"]}
        for fname, sft, sfcls, sfdo in s_classes[sc_idx]["fields"]:
            tf = tf_map.get(fname)
            if tf is None:
                continue
            _, tft, tfcls, tfdo = tf
            st = (sft >> 4) & 31
            tt = (tft >> 4) & 31
            if st != tt:
                continue
            if fname == "$":
                _prop(sfcls, tfcls, sb, tb, s_base, t_base, depth + 1)
            elif st == 2:
                _prop(sfcls, tfcls, sb, tb, s_base + sfdo, t_base + tfdo, depth + 1)
            elif st == 3:
                so, to = s_base + sfdo, t_base + tfdo
                if 0 <= so <= len(sb) - 4 and 0 <= to <= len(tb) - 4:
                    sp = struct.unpack_from("<I", sb, so)[0]
                    tp = struct.unpack_from("<I", tb, to)[0]
                    if 1 <= sp <= len(s_insts) and 1 <= tp <= len(t_insts):
                        s_t, t_t = sp - 1, tp - 1
                        if (
                            s_classes[s_insts[s_t][1]]["name"] == t_classes[t_insts[t_t][1]]["name"]
                            and s_t not in s_to_t
                            and t_t not in claimed
                        ):
                            s_to_t[s_t] = t_t
                            claimed.add(t_t)
                            q.append((s_t, t_t))
            elif st == 4:
                so, to = s_base + sfdo, t_base + tfdo
                if 0 <= so <= len(sb) - 4 and 0 <= to <= len(tb) - 4:
                    sai = struct.unpack_from("<I", sb, so)[0]
                    tai = struct.unpack_from("<I", tb, to)[0]
                    if 0 < sai < len(stock["arrays"]) and 0 < tai < len(target["arrays"]):
                        sao, sac, sacls = stock["arrays"][sai]
                        tao, tac, tacls = target["arrays"][tai]
                        if sao and tao and sac > 0 and tac >= sac and sacls < len(s_classes) and tacls < len(t_classes):
                            saf = s_classes[sacls]["fields"]
                            taf = t_classes[tacls]["fields"]
                            if len(saf) == 1 and len(taf) == 1:
                                _, sft2, sfcls2, _ = saf[0]
                                _, tft2, tfcls2, _ = taf[0]
                                et = (sft2 >> 4) & 31
                                if et != ((tft2 >> 4) & 31):
                                    continue
                                if et == 3:
                                    for k in range(sac):
                                        ps, pt = sao + k * 4, tao + k * 4
                                        if ps + 4 <= len(stock["body"]) and pt + 4 <= len(target["body"]):
                                            sp = struct.unpack_from("<I", stock["body"], ps)[0]
                                            tp = struct.unpack_from("<I", target["body"], pt)[0]
                                            if 1 <= sp <= len(s_insts) and 1 <= tp <= len(t_insts):
                                                s_t, t_t = sp - 1, tp - 1
                                                if (
                                                    s_classes[s_insts[s_t][1]]["name"] == t_classes[t_insts[t_t][1]]["name"]
                                                    and s_t not in s_to_t
                                                    and t_t not in claimed
                                                ):
                                                    s_to_t[s_t] = t_t
                                                    claimed.add(t_t)
                                                    q.append((s_t, t_t))
                                elif et == 2 and sfcls2 < len(s_classes) and tfcls2 < len(t_classes):
                                    sstep, tstep = s_classes[sfcls2]["sz"], t_classes[tfcls2]["sz"]
                                    if sstep > 0 and tstep > 0:
                                        for k in range(sac):
                                            _prop(sfcls2, tfcls2, stock["body"], target["body"], sao + k * sstep, tao + k * tstep, depth + 1)

    while q:
        sx, tx = q.popleft()
        _prop(s_insts[sx][1], t_insts[tx][1], stock["objs"], target["objs"], s_insts[sx][3], t_insts[tx][3], 0)

    s_rem: dict[str, list[int]] = collections.defaultdict(list)
    t_rem: dict[str, list[int]] = collections.defaultdict(list)
    for idx, ins in enumerate(s_insts):
        if not ins[5] and idx not in s_to_t:
            s_rem[s_classes[ins[1]]["name"]].append(idx)
    for idx, ins in enumerate(t_insts):
        if not ins[5] and idx not in claimed:
            t_rem[t_classes[ins[1]]["name"]].append(idx)
    for cname, sl in s_rem.items():
        tl = t_rem.get(cname, [])
        if len(sl) == len(tl):
            for sx, tx in zip(sl, tl):
                s_to_t[sx] = tx
                claimed.add(tx)
    return s_to_t


def _ebx_try_semantic_three_way_merge(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    s_guids: list[bytes | None],
    uniq_raws: list[bytes],
) -> tuple[bytes | None, dict]:
    """Semantic (name-based) 3-way EBX merge for Frosty-resaved assets.

    Handles class descriptor reordering, omitted unused fields, and
    object/body re-alignment as long as at most one mod expands the
    exported/instance/array skeleton while the others keep stock counts.
    """
    parsed_mods: list[tuple[dict, list[dict], list[tuple[int, int, str, int, int, bool]], list[bytes | None]]] = []
    try:
        for raw in uniq_raws:
            m = parse_ebx(raw)
            m_classes, m_insts = walk_ebx_instances(m)
            m_guids = [_ebx_inst_guid(m, m_classes, ins) for ins in m_insts]
            parsed_mods.append((m, m_classes, m_insts, m_guids))
    except Exception:
        return None, {"status": "ebx_merge_error"}

    def _is_expanded(item: tuple[dict, list[dict], list[tuple[int, int, str, int, int, bool]], list[bytes | None]]) -> bool:
        m, _, m_insts, _ = item
        return m["exp"] != stock["exp"] or len(m_insts) != len(s_insts) or len(m["arrays"]) != len(stock["arrays"])

    expanded = [i for i, it in enumerate(parsed_mods) if _is_expanded(it)]
    if len(expanded) > 1:
        return None, {"status": "ebx_structural_conflict"}

    if len(expanded) == 1:
        base_idx = expanded[0]
        base, b_classes, b_insts, b_guids = parsed_mods[base_idx]
        other_indices = [i for i in range(len(parsed_mods)) if i != base_idx]
        merge_mode = "semantic:additive+inplace"
    else:
        base_idx = 0
        base, b_classes, b_insts, b_guids = parsed_mods[0]
        other_indices = list(range(1, len(parsed_mods)))
        merge_mode = "semantic:inplace+inplace"

    s_to_b = _ebx_map_by_name(stock, s_classes, s_insts, s_guids, base, b_classes, b_insts, b_guids)
    base_import_idx: dict[bytes, int] = {imp: i for i, imp in enumerate(base["imports"])}
    extra_imports: list[bytes] = []
    byte_edits: dict[tuple[str, int], int] = {}
    field_edit_count = 0

    for o_idx in other_indices:
        m, m_classes, m_insts, m_guids = parsed_mods[o_idx]
        s_to_m = _ebx_map_by_name(stock, s_classes, s_insts, s_guids, m, m_classes, m_insts, m_guids)
        abort_reason: str | None = None
        mod_edits: list[tuple[str, int, bytes]] = []

        def _walk(
            sec: str,
            sc_idx: int,
            mc_idx: int,
            bc_idx: int,
            s_base: int,
            m_base: int,
            b_base: int,
            depth: int = 0,
        ) -> None:
            nonlocal abort_reason
            if abort_reason is not None or depth > 24:
                return
            if sc_idx < 0 or sc_idx >= len(s_classes) or mc_idx < 0 or mc_idx >= len(m_classes) or bc_idx < 0 or bc_idx >= len(b_classes):
                return
            s_buf = stock["objs"] if sec == "objs" else stock["body"]
            m_buf = m["objs"] if sec == "objs" else m["body"]
            b_buf = base["objs"] if sec == "objs" else base["body"]
            mf_map = {f[0]: f for f in m_classes[mc_idx]["fields"]}
            bf_map = {f[0]: f for f in b_classes[bc_idx]["fields"]}

            for fname, sft, sfcls, sfdo in s_classes[sc_idx]["fields"]:
                if abort_reason is not None:
                    return
                mf = mf_map.get(fname)
                bf = bf_map.get(fname)
                if mf is None or bf is None:
                    continue
                _, mft, mfcls, mfdo = mf
                _, bft, bfcls, bfdo = bf
                st, mt, bt = (sft >> 4) & 31, (mft >> 4) & 31, (bft >> 4) & 31
                if st != mt or st != bt:
                    continue
                if fname == "$":
                    _walk(sec, sfcls, mfcls, bfcls, s_base, m_base, b_base, depth + 1)
                    continue
                so, mo, bo = s_base + sfdo, m_base + mfdo, b_base + bfdo
                if st == 2:
                    _walk(sec, sfcls, mfcls, bfcls, so, mo, bo, depth + 1)
                elif st in _EBX_SAFE_VALUE_WIDTHS:
                    w = _EBX_SAFE_VALUE_WIDTHS[st]
                    if 0 <= so <= len(s_buf) - w and 0 <= mo <= len(m_buf) - w and 0 <= bo <= len(b_buf) - w:
                        sv = s_buf[so:so + w]
                        mv = m_buf[mo:mo + w]
                        bv = b_buf[bo:bo + w]
                        if mv != sv:
                            if bv != sv and bv != mv:
                                abort_reason = "ebx_field_conflict"
                                return
                            mod_edits.append((sec, bo, mv))
                elif st == 3:
                    if 0 <= so <= len(s_buf) - 4 and 0 <= mo <= len(m_buf) - 4 and 0 <= bo <= len(b_buf) - 4:
                        sp = struct.unpack_from("<I", s_buf, so)[0]
                        mp = struct.unpack_from("<I", m_buf, mo)[0]
                        bp = struct.unpack_from("<I", b_buf, bo)[0]
                        # Normalize import pointers by 32-byte import hash
                        def _norm_imp(ptr: int, imps: list[bytes]) -> bytes | None:
                            if ptr == 0:
                                return b""
                            if ptr & 0x80000000:
                                idx_i = ptr & 0x7FFFFFFF
                                return imps[idx_i] if idx_i < len(imps) else None
                            return None

                        s_imp = _norm_imp(sp, stock["imports"])
                        m_imp = _norm_imp(mp, m["imports"])
                        b_imp = _norm_imp(bp, base["imports"])
                        if s_imp is not None and m_imp is not None and m_imp != s_imp:
                            if b_imp != s_imp and b_imp != m_imp:
                                abort_reason = "ebx_field_conflict"
                                return
                            if m_imp == b"":
                                new_bp = 0
                            else:
                                bi_t = base_import_idx.get(m_imp)
                                if bi_t is None:
                                    if len(m_imp) != 32:
                                        abort_reason = "ebx_structural_conflict"
                                        return
                                    bi_t = len(base["imports"]) + len(extra_imports)
                                    extra_imports.append(m_imp)
                                    base_import_idx[m_imp] = bi_t
                                new_bp = 0x80000000 | bi_t
                            mod_edits.append((sec, bo, struct.pack("<I", new_bp)))
                elif st == 4:
                    if 0 <= so <= len(s_buf) - 4 and 0 <= mo <= len(m_buf) - 4 and 0 <= bo <= len(b_buf) - 4:
                        sai = struct.unpack_from("<I", s_buf, so)[0]
                        mai = struct.unpack_from("<I", m_buf, mo)[0]
                        bai = struct.unpack_from("<I", b_buf, bo)[0]
                        if 0 < sai < len(stock["arrays"]) and 0 < mai < len(m["arrays"]) and 0 < bai < len(base["arrays"]):
                            sao, sac, sacls = stock["arrays"][sai]
                            mao, mac, macls = m["arrays"][mai]
                            bao, bac, bacls = base["arrays"][bai]
                            if sao and mao and bao and sac == mac and bac >= sac:
                                if sacls < len(s_classes) and macls < len(m_classes) and bacls < len(b_classes):
                                    saf = s_classes[sacls]["fields"]
                                    maf = m_classes[macls]["fields"]
                                    baf = b_classes[bacls]["fields"]
                                    if len(saf) == 1 and len(maf) == 1 and len(baf) == 1:
                                        _, sft2, sfcls2, _ = saf[0]
                                        _, mft2, mfcls2, _ = maf[0]
                                        _, bft2, bfcls2, _ = baf[0]
                                        et = (sft2 >> 4) & 31
                                        if et == ((mft2 >> 4) & 31) == ((bft2 >> 4) & 31):
                                            if et == 2 and sfcls2 < len(s_classes) and mfcls2 < len(m_classes) and bfcls2 < len(b_classes):
                                                ss = s_classes[sfcls2]["sz"]
                                                ms = m_classes[mfcls2]["sz"]
                                                bs = b_classes[bfcls2]["sz"]
                                                if ss > 0 and ms > 0 and bs > 0:
                                                    for k in range(sac):
                                                        _walk("body", sfcls2, mfcls2, bfcls2, sao + k * ss, mao + k * ms, bao + k * bs, depth + 1)
                                            elif et in _EBX_SAFE_VALUE_WIDTHS:
                                                w = _EBX_SAFE_VALUE_WIDTHS[et]
                                                for k in range(sac):
                                                    so_k, mo_k, bo_k = sao + k * w, mao + k * w, bao + k * w
                                                    if so_k + w <= len(stock["body"]) and mo_k + w <= len(m["body"]) and bo_k + w <= len(base["body"]):
                                                        sv = stock["body"][so_k:so_k + w]
                                                        mv = m["body"][mo_k:mo_k + w]
                                                        bv = base["body"][bo_k:bo_k + w]
                                                        if mv != sv:
                                                            if bv != sv and bv != mv:
                                                                abort_reason = "ebx_field_conflict"
                                                                return
                                                            mod_edits.append(("body", bo_k, mv))

        for sx, ins in enumerate(s_insts):
            mx = s_to_m.get(sx)
            bx = s_to_b.get(sx)
            if mx is not None and bx is not None:
                _walk("objs", ins[1], m_insts[mx][1], b_insts[bx][1], ins[3], m_insts[mx][3], b_insts[bx][3], 0)
                if abort_reason is not None:
                    return None, {"status": abort_reason}

        for sec, b_off, new_bytes in mod_edits:
            field_edit_count += 1
            for i, bv in enumerate(new_bytes):
                key = (sec, b_off + i)
                prev = byte_edits.get(key)
                if prev is not None and prev != bv:
                    return None, {"status": "ebx_field_conflict"}
                byte_edits[key] = bv

    merged_objs = bytearray(base["objs"])
    merged_body = bytearray(base["body"])
    for (sec, pos), bv in byte_edits.items():
        if sec == "objs":
            merged_objs[pos] = bv
        else:
            merged_body[pos] = bv

    start = struct.unpack_from("<I", base["raw"], 4)[0]
    objs_start = start + len(base["strs"])
    if extra_imports:
        hdr = bytearray(base["raw"][:64])
        imp_cnt = struct.unpack_from("<I", hdr, 12)[0]
        struct.pack_into("<I", hdr, 4, start + 32 * len(extra_imports))
        struct.pack_into("<I", hdr, 12, imp_cnt + len(extra_imports))
        imp_end = 64 + 32 * imp_cnt
        prefix = (
            bytes(hdr)
            + base["raw"][64:imp_end]
            + b"".join(extra_imports)
            + base["raw"][imp_end:objs_start]
        )
    else:
        prefix = base["raw"][:objs_start]
    merged_raw = prefix + bytes(merged_objs) + bytes(merged_body)
    try:
        parse_ebx(merged_raw)
    except Exception:
        return None, {"status": "ebx_merge_error"}

    stats = {
        "status": "merged",
        "mode": merge_mode,
        "edits": field_edit_count,
        "bytes_patched": len(byte_edits),
    }
    if extra_imports:
        stats["imports_added"] = len(extra_imports)
    return merged_raw, stats


def try_three_way_merge_ebx(stock_raw: bytes, mod_raws: list[bytes]) -> tuple[bytes | None, dict]:
    """3-way merge 2+ modified EBX payloads against a stock EBX reference.

    Supports:
      - N in-place field-edit mods on the same stock EBX skeleton.
      - 1 structurally-additive mod (e.g., adding new sight instances/imports/arrays)
        plus N in-place field-edit mods (e.g., weapon stats/mag/damage/recoil).
      - Semantic name-based fallback for Frosty-resaved assets whose class
        descriptor table was reordered or buffer alignment changed.

    Returns (merged_raw, stats) on success, or (None, {"status": reason}) on any
    true field collision or unsafe structural conflict.
    """
    if not mod_raws:
        return None, {"status": "ebx_merge_error"}
    uniq_raws: list[bytes] = []
    seen_raw: set[bytes] = set()
    for r in mod_raws:
        if r not in seen_raw:
            seen_raw.add(r)
            uniq_raws.append(r)
    if len(uniq_raws) == 1:
        return uniq_raws[0], {"status": "identical", "edits": 0}

    try:
        stock = parse_ebx(stock_raw)
        s_classes, s_insts = walk_ebx_instances(stock)
        s_guids = [_ebx_inst_guid(stock, s_classes, inst) for inst in s_insts]
        parsed_mods: list[tuple[dict, list[dict], list[tuple[int, int, str, int, int, bool]]]] = []
        for raw in uniq_raws:
            m = parse_ebx(raw)
            if m["nc"] != stock["nc"] or m["nf"] != stock["nf"]:
                return _ebx_try_semantic_three_way_merge(stock, s_classes, s_insts, s_guids, uniq_raws)
            m_classes, m_insts = walk_ebx_instances(m)
            if m_classes != s_classes:
                return _ebx_try_semantic_three_way_merge(stock, s_classes, s_insts, s_guids, uniq_raws)
            parsed_mods.append((m, m_classes, m_insts))
    except Exception:
        return None, {"status": "ebx_merge_error"}

    structural_indices: list[int] = []
    inplace_indices: list[int] = []
    for idx, (m, m_classes, m_insts) in enumerate(parsed_mods):
        if _ebx_is_inplace_variant(stock, s_classes, s_insts, s_guids, m, m_classes, m_insts):
            inplace_indices.append(idx)
        else:
            structural_indices.append(idx)

    if len(structural_indices) > 1:
        return _ebx_try_semantic_three_way_merge(stock, s_classes, s_insts, s_guids, uniq_raws)

    if len(structural_indices) == 1:
        base, _, b_insts = parsed_mods[structural_indices[0]]
        merge_mode = "additive+inplace"
    else:
        base, b_insts = stock, s_insts
        merge_mode = "inplace+inplace"

    s_to_b = _ebx_map_stock_to_base(stock, s_classes, s_insts, s_guids, base, b_insts)
    base_import_idx: dict[bytes, int] = {imp: i for i, imp in enumerate(base["imports"])}
    same_strs = (base["strs"] == stock["strs"])

    # Collected merged byte edits on base["objs"] and base["body"]
    byte_edits: dict[tuple[str, int], int] = {}
    field_edit_count = 0

    for m_idx in inplace_indices:
        m = parsed_mods[m_idx][0]
        if m["raw"] == stock["raw"]:
            continue

        s_objs, m_objs, b_objs = stock["objs"], m["objs"], base["objs"]
        s_body, m_body, b_body = stock["body"], m["body"], base["body"]
        diff_objs = {i for i in range(len(s_objs)) if m_objs[i] != s_objs[i]}
        diff_body = {i for i in range(len(s_body)) if m_body[i] != s_body[i]}
        if not diff_objs and not diff_body:
            continue

        explained_objs: set[int] = set()
        explained_body: set[int] = set()
        mod_edits: list[tuple[str, int, bytes]] = []
        abort_reason: str | None = None

        def _record_edit(sec: str, s_off: int, b_off: int, new_bytes: bytes) -> None:
            w = len(new_bytes)
            if sec == "objs":
                explained_objs.update(range(s_off, s_off + w))
            else:
                explained_body.update(range(s_off, s_off + w))
            mod_edits.append((sec, b_off, new_bytes))

        def _walk_field(
            sec: str,
            fname: str,
            ft: int,
            fcls: int,
            s_off: int,
            b_off: int | None,
            depth: int,
        ) -> None:
            nonlocal abort_reason
            if abort_reason is not None or depth > 32:
                return
            s_buf = s_objs if sec == "objs" else s_body
            m_buf = m_objs if sec == "objs" else m_body
            b_buf = b_objs if sec == "objs" else b_body
            ftype = (ft >> 4) & 31

            if fname == "$":
                _walk_struct(sec, fcls, s_off, b_off, depth + 1)
                return
            if ftype == 2:
                _walk_struct(sec, fcls, s_off, b_off, depth + 1)
                return

            if ftype in _EBX_SAFE_VALUE_WIDTHS:
                w = _EBX_SAFE_VALUE_WIDTHS[ftype]
                if s_off < 0 or s_off + w > len(s_buf):
                    return
                sv = s_buf[s_off:s_off + w]
                mv = m_buf[s_off:s_off + w]
                if mv == sv:
                    return
                if b_off is None or b_off < 0 or b_off + w > len(b_buf):
                    abort_reason = "ebx_structural_conflict"
                    return
                bv = b_buf[b_off:b_off + w]
                if bv != sv and bv != mv:
                    abort_reason = "ebx_field_conflict"
                    return
                _record_edit(sec, s_off, b_off, mv)
                return

            if ftype == 3:  # Pointer (4B)
                if s_off < 0 or s_off + 4 > len(s_buf):
                    return
                sp = struct.unpack_from("<I", s_buf, s_off)[0]
                mp = struct.unpack_from("<I", m_buf, s_off)[0]
                if mp == sp:
                    return
                if b_off is None or b_off < 0 or b_off + 4 > len(b_buf):
                    abort_reason = "ebx_structural_conflict"
                    return
                # Only allow null or external-import pointer edits from in-place mods
                if mp != 0 and not (mp & 0x80000000):
                    abort_reason = "ebx_structural_conflict"
                    return
                bp = struct.unpack_from("<I", b_buf, b_off)[0]

                def _same_ptr_s_b() -> bool:
                    if sp == 0 and bp == 0:
                        return True
                    if (sp & 0x80000000) and (bp & 0x80000000):
                        si = sp & 0x7FFFFFFF
                        bi = bp & 0x7FFFFFFF
                        return si < len(stock["imports"]) and bi < len(base["imports"]) and stock["imports"][si] == base["imports"][bi]
                    if 1 <= sp <= len(s_insts) and 1 <= bp <= len(b_insts):
                        return s_to_b.get(sp - 1) == (bp - 1)
                    return False

                if mp == 0:
                    new_bp = 0
                    b_matches_m = (bp == 0)
                else:
                    mi = mp & 0x7FFFFFFF
                    if mi >= len(stock["imports"]):
                        abort_reason = "ebx_structural_conflict"
                        return
                    imp32 = stock["imports"][mi]
                    bi_target = base_import_idx.get(imp32)
                    if bi_target is None:
                        abort_reason = "ebx_structural_conflict"
                        return
                    new_bp = 0x80000000 | bi_target
                    b_matches_m = (bp == new_bp)

                if not _same_ptr_s_b() and not b_matches_m:
                    abort_reason = "ebx_field_conflict"
                    return
                _record_edit(sec, s_off, b_off, struct.pack("<I", new_bp))
                return

            if ftype in (7, 9):  # CString (4B) / FileRef (8B)
                w = 4 if ftype == 7 else 8
                if s_off < 0 or s_off + w > len(s_buf):
                    return
                sv = s_buf[s_off:s_off + w]
                mv = m_buf[s_off:s_off + w]
                if mv == sv:
                    return
                if not same_strs or b_off is None or b_off < 0 or b_off + w > len(b_buf):
                    abort_reason = "ebx_structural_conflict"
                    return
                bv = b_buf[b_off:b_off + w]
                if bv != sv and bv != mv:
                    abort_reason = "ebx_field_conflict"
                    return
                _record_edit(sec, s_off, b_off, mv)
                return

            if ftype == 4:  # Array (4B index)
                if s_off < 0 or s_off + 4 > len(s_buf):
                    return
                sai = struct.unpack_from("<I", s_buf, s_off)[0]
                mai = struct.unpack_from("<I", m_buf, s_off)[0]
                if mai != sai:
                    abort_reason = "ebx_structural_conflict"
                    return
                if sai == 0 or sai >= len(stock["arrays"]):
                    return
                sao, sac, sacls = stock["arrays"][sai]
                if sao == 0 or sac == 0 or sacls >= len(s_classes):
                    return
                af = s_classes[sacls]["fields"]
                if len(af) != 1:
                    return
                e_name, e_ft, e_fcls, _ = af[0]
                e_type = (e_ft >> 4) & 31
                step = s_classes[e_fcls]["sz"] if (e_type == 2 and e_fcls < len(s_classes)) else _EBX_ELEM_WIDTH.get(e_type, 0)
                if step <= 0 or sao + sac * step > len(s_body):
                    return
                if m_body[sao:sao + sac * step] == s_body[sao:sao + sac * step]:
                    return
                if b_off is None or b_off < 0 or b_off + 4 > len(b_buf):
                    abort_reason = "ebx_structural_conflict"
                    return
                bai = struct.unpack_from("<I", b_buf, b_off)[0]
                if bai == 0 or bai >= len(base["arrays"]):
                    abort_reason = "ebx_structural_conflict"
                    return
                bao, bac, bacls = base["arrays"][bai]
                if bao == 0 or bac < sac or bacls != sacls or bao + sac * step > len(b_body):
                    abort_reason = "ebx_structural_conflict"
                    return
                for k in range(sac):
                    _walk_field("body", e_name, e_ft, e_fcls, sao + k * step, bao + k * step, depth + 1)
                    if abort_reason is not None:
                        return

        def _walk_struct(sec: str, cidx: int, s_base: int, b_base: int | None, depth: int) -> None:
            if abort_reason is not None or depth > 32 or cidx < 0 or cidx >= len(s_classes):
                return
            for fname, ft, fcls, fdo in s_classes[cidx]["fields"]:
                if fname == "$":
                    _walk_struct(sec, fcls, s_base, b_base, depth + 1)
                else:
                    _walk_field(sec, fname, ft, fcls, s_base + fdo, (b_base + fdo) if b_base is not None else None, depth)
                if abort_reason is not None:
                    return

        for s_idx, inst in enumerate(s_insts):
            _, cidx, _, s_fbase, _, _ = inst
            b_idx = s_to_b.get(s_idx)
            b_fbase = b_insts[b_idx][3] if b_idx is not None else None
            _walk_struct("objs", cidx, s_fbase, b_fbase, 0)
            if abort_reason is not None:
                return None, {"status": abort_reason}

        # Strict completeness check: refuse to silently drop any unexplained byte change
        if not diff_objs.issubset(explained_objs) or not diff_body.issubset(explained_body):
            return None, {"status": "ebx_structural_conflict"}

        for sec, b_off, new_bytes in mod_edits:
            field_edit_count += 1
            for i, bv in enumerate(new_bytes):
                key = (sec, b_off + i)
                prev = byte_edits.get(key)
                if prev is not None and prev != bv:
                    return None, {"status": "ebx_field_conflict"}
                byte_edits[key] = bv

    merged_objs = bytearray(base["objs"])
    merged_body = bytearray(base["body"])
    for (sec, pos), bv in byte_edits.items():
        if sec == "objs":
            merged_objs[pos] = bv
        else:
            merged_body[pos] = bv

    start = struct.unpack_from("<I", base["raw"], 4)[0]
    objs_start = start + len(base["strs"])
    merged_raw = base["raw"][:objs_start] + bytes(merged_objs) + bytes(merged_body)
    try:
        parse_ebx(merged_raw)
    except Exception:
        return None, {"status": "ebx_merge_error"}

    return merged_raw, {
        "status": "merged",
        "mode": merge_mode,
        "edits": field_edit_count,
        "bytes_patched": len(byte_edits),
    }


_FUSE_CONFLICT_REASON_ZH = {
    "direct_override": "直接覆盖冲突（同名资源内容不同）",
    "handler_mismatch": "处理器类型不一致",
    "stock_conflict": "动画库原版记录冲突",
    "n_van_mismatch": "动画库基线版本不一致",
    "refl_conflict": "动画库反射表扩展冲突",
    "tex_incompatible": "贴图块尺寸或 GUID 不一致",
    "loc_incompatible": "本地化处理器格式不兼容",
    "unknown_handler": "未知处理器冲突",
    "ebx_base_missing": "直接覆盖冲突（缺少原版 EBX 对照，请先导出原版资产后再融合）",
    "ebx_field_conflict": "同名 EBX 同一字段数值冲突（双方修改了相同参数）",
    "ebx_structural_conflict": "同名 EBX 结构冲突（双方均修改了实例/数组结构，无法自动合并）",
    "ebx_merge_error": "同名 EBX 解析或三方合并失败",
}


def _fuse_reason_label(reason: str) -> str:
    return _FUSE_CONFLICT_REASON_ZH.get(reason, reason)


def fuse_mods(
    input_paths: list[Path],
    base_dir: Path,
    out_dir: Path,
    modules: list[str],
    fuse_name: str = "Fused",
    no_features: bool = False,
    shared_policy: str = "duplicate",
    max_part_mb: int = 0,
    dry_run: bool = False,
    log_cb=None,
    split_categories: bool = False,
    conflict_policy: str = "asset",
) -> dict:
    """Fuse non-conflicting mods into a single master pack (default) or 7 category packs, isolating only hard-conflicting mods."""
    policy = "whole_mod" if str(conflict_policy or "").strip().casefold() == "whole_mod" else "asset"
    if not input_paths:
        raise ValueError("input_paths must not be empty")
    selected = parse_module_selection(modules)
    safe_fuse = re.sub(r'[\\/:*?"<>|]+', "_", (fuse_name or "Fused").strip()) or "Fused"
    out_dir = Path(out_dir)
    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = max(0, int(max_part_mb)) * 1024 * 1024

    def _log(msg: str) -> None:
        if log_cb is not None:
            log_cb(msg)

    with tempfile.TemporaryDirectory() as td:
        stage_root = Path(td)
        staged_sources: list[dict] = []
        bucket_order = ["shared"] + [b for b in selected if b != "features"] + ([] if no_features else ["features"])

        # Stage 1: split every input .fbmod into modular packages in temp dir
        for idx, ip in enumerate(input_paths):
            ip = Path(ip)
            _log(f"[{idx + 1}/{len(input_paths)}] 预拆分 {ip.name} ...")
            sub_dir = stage_root / f"src_{idx}"
            rep = _split_mod_multi(
                input_path=ip,
                base_dir=base_dir,
                out_dir=sub_dir,
                modules=selected,
                no_features=no_features,
                shared_policy=shared_policy,
                dry_run=False,
                _promote_sole_category=False,
            )
            readers_by_bucket: dict[str, FbmodReader] = {}
            meta_by_bucket: dict[str, dict] = {}
            for m in rep.get("modules_output", []):
                if m.get("output"):
                    bkt = m["bucket"]
                    readers_by_bucket[bkt] = FbmodReader(Path(m["output"]))
                    meta_by_bucket[bkt] = m
            staged_sources.append({
                "idx": idx,
                "input": ip,
                "stem": ip.stem,
                "title": rep.get("title") or ip.stem,
                "display": f"{ip.name} ({rep.get('title') or ip.stem})",
                "report": rep,
                "readers_by_bucket": readers_by_bucket,
                "meta_by_bucket": meta_by_bucket,
            })

        # Stage 2: whole-mod post-conversion conflict detection across staged outputs
        # Map (kind, name_cf) -> {src_idx: list[(reader, rec)]}
        by_key: dict[tuple[str, str], dict[int, list[tuple[FbmodReader, dict]]]] = collections.defaultdict(
            lambda: collections.defaultdict(list)
        )
        for src in staged_sources:
            sidx = src["idx"]
            for rdr in src["readers_by_bucket"].values():
                for rec in rdr.records:
                    if rec["kind"] in ("embed", "bundle"):
                        continue
                    by_key[(rec["kind"], rec["name"].casefold())][sidx].append((rdr, rec))

        conflicting_indices: set[int] = set()
        direct_conflict_keys_by_src: dict[int, set[tuple[str, str]]] = collections.defaultdict(set)
        conflicts_by_src: dict[int, list[dict]] = collections.defaultdict(list)
        fuse_conflicts: list[dict] = []
        merged_regular_ebx: dict[tuple[str, str], dict] = {}

        for (kind, name_cf), per_src in by_key.items():
            if len(per_src) < 2:
                continue
            src_ids = sorted(per_src.keys())
            all_recs = [pair[1] for sid in src_ids for pair in per_src[sid]]
            handlers = {r["handler"] for r in all_recs}
            shas = {r["sha1"] for r in all_recs}
            if len(handlers) == 1 and len(shas) == 1:
                continue

            is_conflict = False
            reason = ""
            if len(handlers) > 1:
                is_conflict = True
                reason = "handler_mismatch"
            elif 0 in handlers:
                if kind == "ebx" and not any(r["flags"] & 0x08 for r in all_recs):
                    stock_path = find_base_ebx(base_dir, all_recs[0]["name"])
                    if stock_path is not None:
                        try:
                            stock_raw = stock_path.read_bytes()
                            uniq_raws: list[bytes] = []
                            seen_s: set[bytes] = set()
                            for sid in src_ids:
                                rdr, rec = per_src[sid][0]
                                if rec["sha1"] not in seen_s:
                                    seen_s.add(rec["sha1"])
                                    uniq_raws.append(rdr.read_unpacked(rec))
                            merged_raw, mstats = try_three_way_merge_ebx(stock_raw, uniq_raws)
                        except Exception:
                            merged_raw, mstats = None, {"status": "ebx_merge_error"}
                        if merged_raw is not None:
                            merged_regular_ebx[(kind, name_cf)] = {
                                "src_ids": list(src_ids),
                                "stock_path": stock_path,
                                "payload_bytes": encode_cas(merged_raw),
                                "size": len(merged_raw),
                                "stats": mstats,
                            }
                            _log(
                                f"  [EBX三方合并] {all_recs[0]['name']}"
                                f"（合并 {len(src_ids)} 个来源，{mstats.get('edits', 0)} 处字段修改）"
                            )
                        else:
                            is_conflict = True
                            reason = mstats.get("status", "direct_override")
                    else:
                        is_conflict = True
                        reason = "ebx_base_missing"
                else:
                    is_conflict = True
                    reason = "direct_override"
            else:
                handler_id = next(iter(handlers))
                payloads: list[bytes] = []
                for sid in src_ids:
                    rdr, rec = per_src[sid][0]
                    payloads.append(rdr.read_stored(rec))
                merged, mstats = _try_merge_handler_group(handler_id, payloads, f"{safe_fuse}_check")
                if merged is None:
                    is_conflict = True
                    reason = mstats.get("status", "handler_incompatible")

            if is_conflict:
                display_list = [staged_sources[sid]["display"] for sid in src_ids]
                reason_label = _fuse_reason_label(reason)
                entry = {
                    "kind": kind,
                    "name": all_recs[0]["name"],
                    "reason": reason,
                    "reason_label": reason_label,
                    "sources": display_list,
                }
                fuse_conflicts.append(entry)
                if len(fuse_conflicts) <= 20:
                    _log(f"  [冲突] {kind}:{entry['name']}（{reason_label}）涉及：{'、'.join(display_list)}")
                for sid in src_ids:
                    conflicting_indices.add(sid)
                    direct_conflict_keys_by_src[sid].add((kind, name_cf))
                    conflicts_by_src[sid].append(entry)

        # Build per-source isolation sets according to conflict_policy:
        # - "whole_mod": isolate every record of a conflicting mod (safest, zero partial splits)
        # - "asset": isolate only hard-conflicting records + paired companion EBX/RES + referenced chunks
        conflict_emit_keys: dict[int, set[tuple[str, str]]] = collections.defaultdict(set)
        exclude_from_fused: dict[int, set[tuple[str, str]]] = collections.defaultdict(set)
        for sidx in sorted(conflicting_indices):
            src = staged_sources[sidx]
            direct_keys = set(direct_conflict_keys_by_src[sidx])
            all_keys_s: set[tuple[str, str]] = set()
            chunk_names_s: list[str] = []
            chunk_prefix_s: dict[bytes, list[tuple[bytes, int]]] = collections.defaultdict(list)
            non_embed_pairs_s: list[tuple[FbmodReader, dict]] = []
            for rdr in src["readers_by_bucket"].values():
                for rec in rdr.records:
                    if rec["kind"] in ("embed", "bundle"):
                        continue
                    k = (rec["kind"], rec["name"].casefold())
                    all_keys_s.add(k)
                    non_embed_pairs_s.append((rdr, rec))
                    if policy == "asset" and rec["kind"] == "chunk" and rec["index"] >= 0 and rec["handler"] == 0:
                        try:
                            g16 = uuid.UUID(k[1]).bytes_le
                            c_idx = len(chunk_names_s)
                            chunk_names_s.append(k[1])
                            chunk_prefix_s[g16[:4]].append((g16, c_idx))
                        except ValueError:
                            pass

            if policy == "whole_mod":
                conflict_emit_keys[sidx] = set(all_keys_s)
                exclude_from_fused[sidx] = set(all_keys_s)
                continue

            iso_keys = set(direct_keys)
            for c_kind, c_nc in list(direct_keys):
                if c_kind == "ebx" and ("res", c_nc) in all_keys_s:
                    iso_keys.add(("res", c_nc))
                elif c_kind == "res" and ("ebx", c_nc) in all_keys_s:
                    iso_keys.add(("ebx", c_nc))

            iso_ref_chunks: set[str] = set()
            non_iso_ref_chunks: set[str] = set()
            if chunk_prefix_s:
                seen_scan_key: set[tuple[str, str]] = set()
                for rdr, rec in non_embed_pairs_s:
                    if rec["kind"] not in ("ebx", "res") or rec["index"] < 0 or rec["handler"] != 0:
                        continue
                    k = (rec["kind"], rec["name"].casefold())
                    if k in seen_scan_key:
                        continue
                    seen_scan_key.add(k)
                    if rec["kind"] == "res" and (rec["size"] <= 0 or rec["size"] > 16 * 1024 * 1024):
                        continue
                    try:
                        raw = rdr.read_unpacked(rec)
                    except Exception:
                        continue
                    hits = _scan_bytes_for_guids(raw, chunk_prefix_s)
                    if hits:
                        target_set = iso_ref_chunks if k in iso_keys else non_iso_ref_chunks
                        for c_idx in hits:
                            target_set.add(chunk_names_s[c_idx])

            emit_s = set(iso_keys)
            excl_s = set(iso_keys)
            for cname in iso_ref_chunks:
                emit_s.add(("chunk", cname))
                if cname not in non_iso_ref_chunks:
                    excl_s.add(("chunk", cname))
            conflict_emit_keys[sidx] = emit_s
            exclude_from_fused[sidx] = excl_s

        conflict_sources = [s for s in staged_sources if conflict_emit_keys[s["idx"]]]
        if policy == "whole_mod":
            _log(
                f"冲突检测完成（整包隔离模式）：可融合 {len(staged_sources) - len(conflict_sources)} 个 Mod，"
                f"需整包隔离 {len(conflict_sources)} 个冲突 Mod（共 {len(fuse_conflicts)} 处非合并冲突，已自动三方合并 {len(merged_regular_ebx)} 处同名 EBX）。"
            )
        else:
            _log(
                f"冲突检测完成（尝试强行融合模式）：共 {len(staged_sources)} 个来源参与融合，"
                f"其中 {len(conflict_sources)} 个 Mod 存在 {len(fuse_conflicts)} 处不可自动合并的硬冲突"
                f"（仅隔离硬冲突资产及强关联数据块，其余不冲突部分照常并入融合包；已自动三方合并 {len(merged_regular_ebx)} 处同名 EBX）。"
            )

        modules_output: list[dict] = []
        handler_merged_total = 0
        ebx_merged_total = 0
        emitted_merged_ebx: set[tuple[str, str]] = set()
        actual_fused_src_ids: set[int] = set()

        # Stage 3A: Fuse all non-conflicting records from EVERY source mod
        if staged_sources:
            fused_names_short = "、".join(s["title"] for s in staged_sources)
            first_rdr = next((r for s in staged_sources for r in s["readers_by_bucket"].values()), None)
            profile = first_rdr.profile if first_rdr is not None else "bf1"
            head = max((r.head for s in staged_sources for r in s["readers_by_bucket"].values()), default=0)

            fuse_buckets = bucket_order if split_categories else ["all"]
            for bkt in fuse_buckets:
                if split_categories:
                    bucket_readers = [(s, s["readers_by_bucket"][bkt]) for s in staged_sources if bkt in s["readers_by_bucket"]]
                else:
                    bucket_readers = [(s, r) for s in staged_sources for r in s["readers_by_bucket"].values()]
                if not bucket_readers:
                    continue

                embed_specs: list[dict] = []
                embed_seen = False
                bundle_by_name: dict[str, dict] = {}
                groups: dict[tuple[str, str], list[tuple[dict, FbmodReader, dict]]] = collections.defaultdict(list)

                for src, rdr in bucket_readers:
                    for rec in rdr.records:
                        if rec["kind"] == "embed":
                            if not embed_seen:
                                embed_specs.append({
                                    "kind": rec["kind"],
                                    "name": rec["name"],
                                    "size": rec["size"],
                                    "flags": rec["flags"],
                                    "handler": rec["handler"],
                                    "user_data": rec["user_data"],
                                    "bundles": rec["bundles"],
                                    "extra_bytes": rec["extra_bytes"],
                                    "payload_slice": (str(rdr.path), rec["file_offset"], rec["stored_size"], rec["sha1"]) if rec["index"] >= 0 else None,
                                })
                            continue
                        if rec["kind"] == "bundle":
                            bn = rec["name"].casefold()
                            if bn not in bundle_by_name:
                                bundle_by_name[bn] = {
                                    "kind": "bundle",
                                    "name": rec["name"],
                                    "size": 0,
                                    "flags": 0,
                                    "handler": 0,
                                    "user_data": "",
                                    "bundles": (),
                                    "extra_bytes": rec["extra_bytes"],
                                    "payload_slice": None,
                                }
                            continue
                        rkey = (rec["kind"], rec["name"].casefold())
                        if rkey in exclude_from_fused[src["idx"]]:
                            continue
                        groups[rkey].append((src, rdr, rec))
                    if embed_specs:
                        embed_seen = True

                if not groups:
                    continue

                bundle_specs = list(bundle_by_name.values())
                if bkt == "all":
                    suffix = "All"
                    label = "融合总包"
                else:
                    suffix = _bucket_suffix(bkt)
                    label = _bucket_label(bkt)

                def _spec_bytes(s: dict) -> int:
                    if "payload_bytes" in s and s["payload_bytes"] is not None:
                        return len(s["payload_bytes"])
                    if s.get("payload_slice") is not None:
                        return int(s["payload_slice"][2])
                    return 0

                src_by_idx: dict[int, dict] = {}
                shared_regular_specs: list[dict] = []
                per_src_regular: dict[int, list[dict]] = collections.defaultdict(list)
                per_src_handlers: dict[int, list[tuple[str, str, dict, FbmodReader, dict]]] = collections.defaultdict(list)

                for (kind, nc), items in groups.items():
                    first_src, first_rdr, first_rec = items[0]
                    for s, _, _ in items:
                        src_by_idx[s["idx"]] = s
                    if first_rec["handler"] != 0:
                        seen_src_h: set[int] = set()
                        for s, rdr, rc in items:
                            if s["idx"] in seen_src_h:
                                continue
                            seen_src_h.add(s["idx"])
                            per_src_handlers[s["idx"]].append((kind, nc, s, rdr, rc))
                    else:
                        m_info = merged_regular_ebx.get((kind, nc))
                        if m_info is not None:
                            if (kind, nc) in emitted_merged_ebx:
                                continue
                            emitted_merged_ebx.add((kind, nc))
                            surv_sids = sorted(sid for sid in by_key[(kind, nc)] if (kind, nc) not in exclude_from_fused[sid])
                            surv_pairs = [pair for sid in surv_sids for pair in by_key[(kind, nc)][sid]]
                            merged_bundles: list[int] = []
                            seen_b: set[int] = set()
                            for _, rc in surv_pairs:
                                for bh in rc["bundles"]:
                                    if bh not in seen_b:
                                        seen_b.add(bh)
                                        merged_bundles.append(bh)
                            surv_shas = {rc["sha1"] for _, rc in surv_pairs}
                            if len(surv_shas) > 1:
                                if surv_sids == m_info["src_ids"]:
                                    pb = m_info["payload_bytes"]
                                    sz_out = m_info["size"]
                                else:
                                    stock_raw = m_info["stock_path"].read_bytes()
                                    sub_raws: list[bytes] = []
                                    seen_sub: set[bytes] = set()
                                    for sid in surv_sids:
                                        rdr_s, rc_s = by_key[(kind, nc)][sid][0]
                                        if rc_s["sha1"] not in seen_sub:
                                            seen_sub.add(rc_s["sha1"])
                                            sub_raws.append(rdr_s.read_unpacked(rc_s))
                                    m_raw_sub, _ = try_three_way_merge_ebx(stock_raw, sub_raws)
                                    assert m_raw_sub is not None
                                    pb = encode_cas(m_raw_sub)
                                    sz_out = len(m_raw_sub)
                                reg_spec = {
                                    "kind": first_rec["kind"],
                                    "name": first_rec["name"],
                                    "size": sz_out,
                                    "flags": first_rec["flags"],
                                    "handler": 0,
                                    "user_data": first_rec["user_data"],
                                    "bundles": tuple(merged_bundles),
                                    "extra_bytes": first_rec["extra_bytes"],
                                    "payload_bytes": pb,
                                }
                                ebx_merged_total += 1
                                shared_regular_specs.append(reg_spec)
                                continue
                        merged_bundles = []
                        seen_b = set()
                        for _, _, rc in items:
                            for bh in rc["bundles"]:
                                if bh not in seen_b:
                                    seen_b.add(bh)
                                    merged_bundles.append(bh)
                        reg_spec = {
                            "kind": first_rec["kind"],
                            "name": first_rec["name"],
                            "size": first_rec["size"],
                            "flags": first_rec["flags"],
                            "handler": 0,
                            "user_data": first_rec["user_data"],
                            "bundles": tuple(merged_bundles),
                            "extra_bytes": first_rec["extra_bytes"],
                            "payload_slice": (str(first_rdr.path), first_rec["file_offset"], first_rec["stored_size"], first_rec["sha1"]) if first_rec["index"] >= 0 else None,
                        }
                        sids = sorted({s["idx"] for s, _, _ in items})
                        if len(sids) >= 2:
                            shared_regular_specs.append(reg_spec)
                        else:
                            per_src_regular[sids[0]].append(reg_spec)

                src_order = sorted(src_by_idx)
                actual_fused_src_ids.update(src_order)
                base_shared_bytes = sum(_spec_bytes(s) for s in shared_regular_specs)
                src_bytes: dict[int, int] = {
                    sidx: sum(_spec_bytes(s) for s in per_src_regular[sidx])
                    + sum(int(rc["stored_size"]) for _, _, _, _, rc in per_src_handlers[sidx])
                    for sidx in src_order
                }
                total_bytes = base_shared_bytes + sum(src_bytes.values())

                if max_bytes <= 0 or total_bytes <= max_bytes or len(src_order) <= 1:
                    shard_src_lists: list[list[int]] = [src_order]
                else:
                    shard_src_lists = []
                    cur_srcs: list[int] = []
                    cur_bytes = base_shared_bytes
                    for sidx in src_order:
                        sz = src_bytes[sidx]
                        if cur_srcs and cur_bytes + sz > max_bytes:
                            shard_src_lists.append(cur_srcs)
                            cur_srcs = [sidx]
                            cur_bytes = sz
                        else:
                            cur_srcs.append(sidx)
                            cur_bytes += sz
                    if cur_srcs:
                        shard_src_lists.append(cur_srcs)

                n_parts = len(shard_src_lists)
                base_fname = f"{safe_fuse}_1.fbmod" if bkt == "all" else f"{safe_fuse}_{suffix}_1.fbmod"

                for pi, shard_sids in enumerate(shard_src_lists, start=1):
                    shard_regular: list[dict] = (list(shared_regular_specs) if pi == 1 else [])
                    for sidx in shard_sids:
                        shard_regular.extend(per_src_regular[sidx])

                    shard_h_groups: dict[tuple[str, str], list[tuple[dict, FbmodReader, dict]]] = collections.defaultdict(list)
                    for sidx in shard_sids:
                        for kind, nc, s, rdr, rc in per_src_handlers[sidx]:
                            shard_h_groups[(kind, nc)].append((s, rdr, rc))

                    shard_handlers: list[dict] = []
                    shard_handler_merged = 0
                    for (kind, _nc), items in shard_h_groups.items():
                        first_src, first_rdr, first_rec = items[0]
                        hid = first_rec["handler"]
                        merged_bundles: list[int] = []
                        seen_b: set[int] = set()
                        for _, _, rc in items:
                            for bh in rc["bundles"]:
                                if bh not in seen_b:
                                    seen_b.add(bh)
                                    merged_bundles.append(bh)
                        uniq_payloads: list[bytes] = []
                        seen_sha: set[bytes] = set()
                        for _, rdr, rc in items:
                            if rc["sha1"] not in seen_sha:
                                seen_sha.add(rc["sha1"])
                                uniq_payloads.append(rdr.read_stored(rc))
                        if len(uniq_payloads) == 1:
                            shard_handlers.append({
                                "kind": first_rec["kind"],
                                "name": first_rec["name"],
                                "size": first_rec["size"],
                                "flags": first_rec["flags"],
                                "handler": hid,
                                "user_data": first_rec["user_data"],
                                "bundles": tuple(merged_bundles),
                                "extra_bytes": first_rec["extra_bytes"],
                                "payload_slice": (str(first_rdr.path), first_rec["file_offset"], first_rec["stored_size"], first_rec["sha1"]),
                            })
                        else:
                            owner_key = f"{safe_fuse}_{suffix}_p{pi}"
                            merged_pb, _ = _try_merge_handler_group(hid, uniq_payloads, owner_key)
                            assert merged_pb is not None
                            shard_handlers.append({
                                "kind": first_rec["kind"],
                                "name": first_rec["name"],
                                "size": len(merged_pb),
                                "flags": first_rec["flags"],
                                "handler": hid,
                                "user_data": first_rec["user_data"],
                                "bundles": tuple(merged_bundles),
                                "extra_bytes": first_rec["extra_bytes"],
                                "payload_bytes": merged_pb,
                            })
                            shard_handler_merged += 1
                            handler_merged_total += 1

                    all_non_embed = shard_handlers + shard_regular
                    part_specs = list(embed_specs)
                    if bundle_specs and any(bool(s.get("bundles")) for s in all_non_embed):
                        part_specs.extend(bundle_specs)
                    part_specs.extend(all_non_embed)

                    shard_sources: list[str] = []
                    seen_src_titles: set[str] = set()
                    for sidx in shard_sids:
                        t = src_by_idx[sidx]["title"]
                        if t not in seen_src_titles:
                            seen_src_titles.add(t)
                            shard_sources.append(t)
                    shard_src_desc = "、".join(shard_sources) if shard_sources else fused_names_short

                    if bkt == "all":
                        if n_parts > 1:
                            fname = f"{safe_fuse}_{pi}.fbmod"
                            if pi == 1:
                                title = f"{safe_fuse} [{label} · 基座 1/{n_parts}]"
                                shard_note = f"【融合基座 1/{n_parts}】可单独启用；启用后续分片（_2~_{n_parts}）时必须同时勾选本包"
                                if shared_regular_specs:
                                    shard_note += f"（含 {len(shared_regular_specs)} 条跨分片共享基础资产）"
                            else:
                                title = f"{safe_fuse} [{label} · 扩展 {pi}/{n_parts}]"
                                shard_note = f"【融合扩展 {pi}/{n_parts}】启用本包时请同时勾选基座 {base_fname}"
                        else:
                            fname = f"{safe_fuse}.fbmod"
                            title = f"{safe_fuse} [{label}]"
                            shard_note = "所有不冲突来源已直合为单个总包"
                    elif n_parts > 1:
                        fname = f"{safe_fuse}_{suffix}_{pi}.fbmod"
                        if pi == 1:
                            title = f"{safe_fuse} [{label} · 融合基座 1/{n_parts}]"
                            shard_note = f"【融合基座 1/{n_parts}】可单独启用；启用后续分片（_2~_{n_parts}）时必须同时勾选本包"
                            if shared_regular_specs:
                                shard_note += f"（含 {len(shared_regular_specs)} 条跨分片共享基础资产）"
                        else:
                            title = f"{safe_fuse} [{label} · 融合扩展 {pi}/{n_parts}]"
                            shard_note = f"【融合扩展 {pi}/{n_parts}】启用本包时请同时勾选基座 {base_fname}"
                    else:
                        fname = f"{safe_fuse}_{suffix}.fbmod"
                        title = f"{safe_fuse} [{label} · 融合包]"
                        shard_note = "所有不冲突来源已融合为单包"

                    non_embed = [s for s in part_specs if s["kind"] not in ("embed", "bundle")]
                    bkt_stats = _describe_specs(non_embed)
                    feat_parts = f"共 {len(non_embed)} 条资源"
                    if bkt_stats.get("handler_labels"):
                        feat_parts += f"（{'、'.join(bkt_stats['handler_labels'])}）"
                    desc = f"本包来源：{shard_src_desc}（{label}）；{shard_note}；{feat_parts}"
                    if shard_handler_merged:
                        desc += f"；已无损合并 {shard_handler_merged} 个共享表处理器"
                    desc += "。"

                    requires_base_shard = base_fname if (n_parts > 1 and pi > 1) else None
                    is_standalone = (bkt == "all" or shared_policy != "shared" or bkt == "shared") and not requires_base_shard

                    fb_fuse = _to_frosty_ascii(safe_fuse, "Fused")
                    fb_sources = []
                    for st_name in shard_sources:
                        ast = _to_frosty_ascii(st_name, "")
                        if ast and ast not in fb_sources:
                            fb_sources.append(ast)
                    fb_src_desc = ", ".join(fb_sources) if fb_sources else f"{len(shard_sources)} mod(s)"
                    if bkt == "all":
                        if n_parts > 1:
                            if pi == 1:
                                fb_title = f"{fb_fuse} [All - Base 1/{n_parts}]"
                                fb_shard = f"Base Shard 1/{n_parts} (standalone; required by _2.._{n_parts}"
                                if shared_regular_specs:
                                    fb_shard += f", +{len(shared_regular_specs)} shared assets"
                                fb_shard += ")"
                            else:
                                fb_title = f"{fb_fuse} [All - Part {pi}/{n_parts}]"
                                fb_shard = f"Extension Shard {pi}/{n_parts} (requires {base_fname})"
                        else:
                            fb_title = f"{fb_fuse} [Fused All]"
                            fb_shard = "Single master fused pack"
                    elif n_parts > 1:
                        if pi == 1:
                            fb_title = f"{fb_fuse} [{suffix} - Base 1/{n_parts}]"
                            fb_shard = f"Base Shard 1/{n_parts} (standalone; required by _2.._{n_parts}"
                            if shared_regular_specs:
                                fb_shard += f", +{len(shared_regular_specs)} shared assets"
                            fb_shard += ")"
                        else:
                            fb_title = f"{fb_fuse} [{suffix} - Part {pi}/{n_parts}]"
                            fb_shard = f"Extension Shard {pi}/{n_parts} (requires {base_fname})"
                    else:
                        fb_title = f"{fb_fuse} [{suffix} - Fused]"
                        fb_shard = "Single fused pack"
                    fb_feat = f"Records: {len(non_embed)}"
                    if bkt_stats.get("handler_ascii_labels"):
                        fb_feat += f" ({', '.join(bkt_stats['handler_ascii_labels'])})"
                    fb_desc = f"[BF1WeaponBase Fusion] Sources: {fb_src_desc} ({suffix}) | {fb_shard} | {fb_feat}"
                    if shard_handler_merged:
                        fb_desc += f" | Merged handlers: {shard_handler_merged}"
                    fb_desc += "."

                    meta = [fb_title, "BF1WeaponBase Fusion", suffix, "1.0", fb_desc, ""]
                    out_path = out_dir / fname
                    slots = size = 0
                    if not dry_run:
                        _log(f"写入融合包：{fname}（{len(non_embed)} 条记录）...")
                        slots, size = write_fbmod_streaming(out_path, profile, head, meta, part_specs)

                    modules_output.append({
                        "bucket": bkt,
                        "label": label,
                        "suffix": suffix,
                        "title": title,
                        "fbmod_title": fb_title,
                        "description": desc,
                        "fbmod_description": fb_desc,
                        "standalone": is_standalone,
                        "requires_base_shard": requires_base_shard,
                        "is_conflict_pack": False,
                        "part_index": pi,
                        "part_total": n_parts,
                        "source_mods": shard_sources,
                        "stats": bkt_stats,
                        "output": str(out_path) if not dry_run else None,
                        "filename": fname,
                        "records": len(part_specs),
                        "non_embed_records": len(non_embed),
                        "slots": slots,
                        "bytes": size,
                    })

        fused_sources = [s for s in staged_sources if s["idx"] in actual_fused_src_ids]

        # Stage 3B: Emit ONLY the hard-conflicting records (+ paired RES/chunks) per conflicting source
        stem_counts = collections.Counter(s["stem"].casefold() for s in conflict_sources)
        for src in conflict_sources:
            sidx = src["idx"]
            emit_keys_s = conflict_emit_keys[sidx]
            if not emit_keys_s:
                continue
            out_stem = f"{src['stem']}_{sidx + 1}" if stem_counts[src["stem"].casefold()] > 1 else src["stem"]
            peers = sorted({
                p for c in conflicts_by_src[sidx] for p in c["sources"] if p != src["display"]
            })
            c_count = len(conflicts_by_src[sidx])
            peer_txt = "、".join(peers[:5])
            if len(peers) > 5:
                peer_txt += f" 等 {len(peers)} 个 Mod"
            has_fused_part = sidx in actual_fused_src_ids
            if not split_categories:
                # Default master-pack mode: emit each hard-conflicting mod's conflicting assets as ONE pack
                all_rdrs = list(src["readers_by_bucket"].values())
                if not all_rdrs:
                    continue
                base_rdr = all_rdrs[0]
                embed_specs_c: list[dict] = []
                embed_seen_c = False
                bundle_by_name_c: dict[str, dict] = {}
                rec_by_key_c: dict[tuple[str, str], dict] = {}
                for rdr in all_rdrs:
                    for rec in rdr.records:
                        if rec["kind"] == "embed":
                            if not embed_seen_c:
                                embed_specs_c.append({
                                    "kind": rec["kind"],
                                    "name": rec["name"],
                                    "size": rec["size"],
                                    "flags": rec["flags"],
                                    "handler": rec["handler"],
                                    "user_data": rec["user_data"],
                                    "bundles": rec["bundles"],
                                    "extra_bytes": rec["extra_bytes"],
                                    "payload_slice": (str(rdr.path), rec["file_offset"], rec["stored_size"], rec["sha1"]) if rec["index"] >= 0 else None,
                                })
                            continue
                        if rec["kind"] == "bundle":
                            bn = rec["name"].casefold()
                            if bn not in bundle_by_name_c:
                                bundle_by_name_c[bn] = {
                                    "kind": "bundle",
                                    "name": rec["name"],
                                    "size": 0,
                                    "flags": 0,
                                    "handler": 0,
                                    "user_data": "",
                                    "bundles": (),
                                    "extra_bytes": rec["extra_bytes"],
                                    "payload_slice": None,
                                }
                            continue
                        key = (rec["kind"], rec["name"].casefold())
                        if key not in emit_keys_s:
                            continue
                        if key not in rec_by_key_c:
                            rec_by_key_c[key] = {
                                "kind": rec["kind"],
                                "name": rec["name"],
                                "size": rec["size"],
                                "flags": rec["flags"],
                                "handler": rec["handler"],
                                "user_data": rec["user_data"],
                                "bundles": rec["bundles"],
                                "extra_bytes": rec["extra_bytes"],
                                "payload_slice": (str(rdr.path), rec["file_offset"], rec["stored_size"], rec["sha1"]) if rec["index"] >= 0 else None,
                            }
                        else:
                            cur = rec_by_key_c[key]
                            if rec["bundles"]:
                                merged_b = list(cur["bundles"])
                                seen_b_c = set(merged_b)
                                for bh in rec["bundles"]:
                                    if bh not in seen_b_c:
                                        seen_b_c.add(bh)
                                        merged_b.append(bh)
                                cur["bundles"] = tuple(merged_b)
                    if embed_specs_c:
                        embed_seen_c = True

                non_embed_c = list(rec_by_key_c.values())
                if not non_embed_c:
                    continue
                specs = list(embed_specs_c)
                if bundle_by_name_c and any(bool(s.get("bundles")) for s in non_embed_c):
                    specs.extend(bundle_by_name_c.values())
                specs.extend(non_embed_c)
                suffix = "Conflict"
                label = "冲突独立包"
                fname = f"{out_stem}-{suffix}.fbmod"
                out_path = out_dir / fname
                title_zh = f"{src['title']} [冲突独立包]"
                fb_src_title = _to_frosty_ascii(src["title"], _to_frosty_ascii(src["stem"], f"Mod_{sidx + 1}"))
                fb_peers = ", ".join(filter(None, (_to_frosty_ascii(p, "") for p in peers[:5]))) or f"{len(peers)} mod(s)"
                if policy == "whole_mod":
                    reason_txt = (
                        f"【整包隔离模式 · 未并入融合总包】此 Mod 与「{peer_txt}」存在 {c_count} 处不可自动合并的硬冲突，"
                        f"其全部功能保留在此独立包中（共 {len(non_embed_c)} 条），请按需在 Frosty Mod Manager 自行决定加载哪一方。"
                    )
                    fb_title = f"{fb_src_title} [Conflict Isolated]"
                    fb_reason = (
                        f"[Whole-Mod Conflict Isolation - Not Fused] {c_count} non-mergeable conflict(s) with: {fb_peers}. "
                        f"Kept standalone; enable only one side in Frosty Mod Manager."
                    )
                elif has_fused_part:
                    reason_txt = (
                        f"【尝试强行融合 · 仅隔离硬冲突资产】此 Mod 与「{peer_txt}」存在 {c_count} 处不可自动合并的硬冲突，"
                        f"其余不冲突部分已并入融合总包，本包仅包含冲突资产及强关联数据块（共 {len(non_embed_c)} 条），请放在融合总包之后按需启用。"
                    )
                    fb_title = f"{fb_src_title} [Conflict Only]"
                    fb_reason = (
                        f"[Isolated Hard-Conflict Assets Only] {c_count} non-mergeable conflict(s) with: {fb_peers} ({len(non_embed_c)} record(s)). "
                        f"Non-conflicting assets were fused into the master pack; place this after the fused pack if you want this side."
                    )
                else:
                    reason_txt = (
                        f"【全部记录均为硬冲突 · 未并入融合总包】此 Mod 与「{peer_txt}」存在 {c_count} 处不可自动合并的硬冲突，"
                        f"请按需在 Frosty Mod Manager 自行决定加载哪一方。"
                    )
                    fb_title = f"{fb_src_title} [Conflict Only]"
                    fb_reason = (
                        f"[Isolated Hard-Conflict Assets Only] {c_count} non-mergeable conflict(s) with: {fb_peers} ({len(non_embed_c)} record(s)). "
                        f"Place after the fused pack and enable only one side."
                    )
                meta = [
                    fb_title,
                    _to_frosty_ascii(base_rdr.details[1], ""),
                    _to_frosty_ascii(base_rdr.details[2], suffix),
                    _to_frosty_ascii(base_rdr.details[3], "1.0"),
                    fb_reason,
                    _to_frosty_ascii(base_rdr.details[5], ""),
                ]
                slots = size = 0
                if not dry_run:
                    _log(f"写入冲突独立包：{fname}（仅含 {len(non_embed_c)} 条硬冲突/关联记录）...")
                    slots, size = write_fbmod_streaming(out_path, base_rdr.profile, base_rdr.head, meta, specs)
                modules_output.append({
                    "bucket": "all",
                    "label": label,
                    "suffix": suffix,
                    "title": title_zh,
                    "fbmod_title": fb_title,
                    "description": reason_txt,
                    "fbmod_description": fb_reason,
                    "standalone": not has_fused_part,
                    "is_conflict_pack": True,
                    "partial_fused": has_fused_part,
                    "source_mods": [src["display"]],
                    "stats": _describe_specs(non_embed_c),
                    "output": str(out_path) if not dry_run else None,
                    "filename": fname,
                    "records": len(specs),
                    "non_embed_records": len(non_embed_c),
                    "slots": slots,
                    "bytes": size,
                })
                continue

            for bkt, rdr in src["readers_by_bucket"].items():
                orig_m = src["meta_by_bucket"][bkt]
                embed_specs_b: list[dict] = []
                bundle_specs_b: list[dict] = []
                non_embed_b: list[dict] = []
                for rec in rdr.records:
                    spec_item = {
                        "kind": rec["kind"],
                        "name": rec["name"],
                        "size": rec["size"],
                        "flags": rec["flags"],
                        "handler": rec["handler"],
                        "user_data": rec["user_data"],
                        "bundles": rec["bundles"],
                        "extra_bytes": rec["extra_bytes"],
                        "payload_slice": (str(rdr.path), rec["file_offset"], rec["stored_size"], rec["sha1"]) if rec["index"] >= 0 else None,
                    }
                    if rec["kind"] == "embed":
                        embed_specs_b.append(spec_item)
                    elif rec["kind"] == "bundle":
                        bundle_specs_b.append(spec_item)
                    elif (rec["kind"], rec["name"].casefold()) in emit_keys_s:
                        non_embed_b.append(spec_item)
                if not non_embed_b:
                    continue
                specs = list(embed_specs_b)
                if bundle_specs_b and any(bool(s.get("bundles")) for s in non_embed_b):
                    specs.extend(bundle_specs_b)
                specs.extend(non_embed_b)

                suffix = orig_m["suffix"]
                label = orig_m["label"]
                fname = f"{out_stem}-{suffix}.fbmod"
                out_path = out_dir / fname
                title_zh = f"{src['title']} [{suffix} - {label} · 冲突独立包]"
                fb_src_title = _to_frosty_ascii(src["title"], _to_frosty_ascii(src["stem"], f"Mod_{sidx + 1}"))
                fb_peers = ", ".join(filter(None, (_to_frosty_ascii(p, "") for p in peers[:5]))) or f"{len(peers)} mod(s)"
                if policy == "whole_mod":
                    reason_txt = (
                        f"【整包隔离模式 · 未并入融合包】此 Mod 与「{peer_txt}」存在 {c_count} 处不可自动合并的直接覆盖冲突，"
                        f"其全部功能均保留在独立拆分包中，请按需在 Frosty Mod Manager 自行决定加载哪一方。"
                    )
                    fb_title = f"{fb_src_title} [{suffix} - Conflict Isolated]"
                    fb_reason = (
                        f"[Whole-Mod Conflict Isolation - Not Fused] {c_count} non-mergeable direct conflict(s) with: {fb_peers}. "
                        f"Kept standalone; enable only one side in Frosty Mod Manager."
                    )
                else:
                    reason_txt = (
                        f"【尝试强行融合 · 仅隔离硬冲突资产】此 Mod 与「{peer_txt}」存在 {c_count} 处不可自动合并的直接覆盖冲突，"
                        f"其余不冲突部分已并入融合包，本包仅包含该分类内的冲突资产及强关联数据块（共 {len(non_embed_b)} 条），请放在融合包之后按需启用。"
                    )
                    fb_title = f"{fb_src_title} [{suffix} - Conflict Only]"
                    fb_reason = (
                        f"[Isolated Hard-Conflict Assets Only] {c_count} non-mergeable direct conflict(s) with: {fb_peers} ({len(non_embed_b)} record(s)). "
                        f"Non-conflicting assets were fused; place after the fused pack and enable only one side."
                    )
                fb_orig_desc = _to_frosty_ascii(orig_m.get("fbmod_description", orig_m.get("description", "")), "")
                meta = [
                    fb_title,
                    _to_frosty_ascii(rdr.details[1], ""),
                    _to_frosty_ascii(rdr.details[2], suffix),
                    _to_frosty_ascii(rdr.details[3], "1.0"),
                    f"{fb_reason}\n\n{fb_orig_desc}".strip(),
                    _to_frosty_ascii(rdr.details[5], ""),
                ]

                slots = size = 0
                if not dry_run:
                    _log(f"写入冲突独立包：{fname}（仅含 {len(non_embed_b)} 条硬冲突/关联记录）...")
                    slots, size = write_fbmod_streaming(out_path, rdr.profile, rdr.head, meta, specs)

                modules_output.append({
                    "bucket": bkt,
                    "label": label,
                    "suffix": suffix,
                    "title": title_zh,
                    "fbmod_title": fb_title,
                    "description": reason_txt,
                    "fbmod_description": fb_reason,
                    "standalone": not has_fused_part,
                    "is_conflict_pack": True,
                    "partial_fused": has_fused_part,
                    "source_mods": [src["display"]],
                    "stats": _describe_specs(non_embed_b),
                    "output": str(out_path) if not dry_run else None,
                    "filename": fname,
                    "records": len(specs),
                    "non_embed_records": len(non_embed_b),
                    "slots": slots,
                    "bytes": size,
                })

    mode_label = "7 类分包融合" if split_categories else "直合总包融合"
    policy_label = "整包隔离" if policy == "whole_mod" else "尝试强行融合"
    if conflict_sources:
        if policy == "whole_mod":
            conflict_tail = f"，并整包隔离了 {len(conflict_sources)} 个存在硬冲突的 Mod（其全部功能均未进入融合包，请按需自行勾选）。"
        else:
            conflict_tail = f"，并将 {len(conflict_sources)} 个 Mod 的 {len(fuse_conflicts)} 处硬冲突资产单独隔离为冲突独立包（不冲突部分已并入融合包，请把冲突包放在融合包之后按需启用）。"
    else:
        conflict_tail = "。"
    post_reminder = (
        f"{mode_label}完成（{policy_label}）！共融合 {len(fused_sources)} 个来源的不冲突内容"
        + (f"（含 {ebx_merged_total} 处同名 EBX 自动三方合并）" if ebx_merged_total else "")
        + conflict_tail
        + " 请在 Frosty Mod Manager 中移除或取消勾选原始 Mod，再启用本目录内的新包。"
    )

    report = {
        "input": str(input_paths[0]),
        "source_mods": [s["display"] for s in staged_sources],
        "fused_sources": [s["display"] for s in fused_sources],
        "conflicting_sources": [s["display"] for s in conflict_sources],
        "fuse_name": safe_fuse,
        "split_categories": bool(split_categories),
        "conflict_policy": policy,
        "max_part_mb": max(0, int(max_part_mb)),
        "mode": "fuse",
        "selected_modules": selected,
        "no_features": no_features,
        "shared_policy": shared_policy,
        "dry_run": dry_run,
        "modules_output": modules_output,
        "fuse_conflicts": fuse_conflicts,
        "handler_merged_count": handler_merged_total,
        "ebx_merged_count": ebx_merged_total,
        "post_split_reminder": post_reminder,
        "readme_output": None,
        "internal_overlap_summary": {
            "handler_overlap_count": handler_merged_total,
            "ebx_merged_count": ebx_merged_total,
            "identical_overlap_count": 0,
            "conflict_count": len(fuse_conflicts),
            "conflicts": fuse_conflicts[:50],
        },
    }
    if not dry_run and modules_output:
        report["readme_output"] = str(write_output_readme(out_dir, [report]))
    return report


def write_output_readme(out_dir: Path, reports: list[dict]) -> Path:
    """Write a UTF-8 README.md in out_dir describing every exported .fbmod output."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    readme_path = out_dir / "README.md"

    all_entries: list[dict] = []
    orig_sources: list[str] = []
    fused_sources_list: list[str] = []
    conflicting_sources_list: list[str] = []
    fuse_conflicts: list[dict] = []
    is_fuse_mode = False
    fuse_conflict_policy = "asset"
    for rep in reports:
        if rep.get("mode") == "fuse":
            is_fuse_mode = True
            if rep.get("conflict_policy") == "whole_mod":
                fuse_conflict_policy = "whole_mod"
            for s in rep.get("source_mods", []):
                if s not in orig_sources:
                    orig_sources.append(s)
            for s in rep.get("fused_sources", []):
                if s not in fused_sources_list:
                    fused_sources_list.append(s)
            for s in rep.get("conflicting_sources", []):
                if s not in conflicting_sources_list:
                    conflicting_sources_list.append(s)
            fuse_conflicts.extend(rep.get("fuse_conflicts", []))
            for m in rep.get("modules_output", []):
                if m.get("is_conflict_pack"):
                    standalone_txt = "冲突独立包（按需自选）"
                elif m.get("requires_base_shard"):
                    if rep.get("shared_policy") == "shared" and m.get("bucket") != "shared":
                        standalone_txt = f"否（需配合 0_Shared 与 {m['requires_base_shard']}）"
                    else:
                        standalone_txt = f"否（需配合 {m['requires_base_shard']} 基座）"
                else:
                    standalone_txt = "是" if m.get("standalone", True) else "否（需配 0_Shared）"
                all_entries.append({
                    "source": "、".join(m.get("source_mods", [])),
                    "filename": m["filename"],
                    "subdir": m.get("subdir", ""),
                    "title": m.get("title", ""),
                    "label": m.get("label", m["bucket"]),
                    "bytes": m.get("bytes", 0),
                    "records": m.get("non_embed_records", m.get("records", 0)),
                    "standalone": standalone_txt,
                    "description": m.get("description", ""),
                    "stats": m.get("stats", {}),
                    "is_conflict_pack": bool(m.get("is_conflict_pack")),
                })
            continue

        in_name = Path(rep.get("input", "")).name
        in_title = rep.get("title") or Path(rep.get("input", "")).stem
        src_disp = f"{in_name} ({in_title})" if in_title else in_name
        if src_disp not in orig_sources:
            orig_sources.append(src_disp)

        if rep.get("mode") == "multi":
            for m in rep.get("modules_output", []):
                all_entries.append({
                    "source": src_disp,
                    "filename": m["filename"],
                    "subdir": m.get("subdir", ""),
                    "title": m.get("title", ""),
                    "label": m.get("label", m["bucket"]),
                    "bytes": m.get("bytes", 0),
                    "records": m.get("non_embed_records", m.get("records", 0)),
                    "standalone": "是" if m.get("standalone", True) else "否（需配 0_Shared）",
                    "description": m.get("description", ""),
                    "stats": m.get("stats", {}),
                    "is_conflict_pack": False,
                })
        else:
            if rep.get("weapons_output"):
                w_name = Path(rep["weapons_output"]).name
                all_entries.append({
                    "source": src_disp,
                    "filename": w_name,
                    "title": rep.get("weapons_title", ""),
                    "label": "武器与增量资源",
                    "bytes": rep.get("weapons_bytes", 0),
                    "records": rep.get("weapons_records", 0),
                    "standalone": "是",
                    "description": rep.get("weapons_description", "包含转换后的自动合并处理器与新增资源。"),
                    "stats": {},
                    "is_conflict_pack": False,
                })
            if rep.get("features_output"):
                f_name = Path(rep["features_output"]).name
                all_entries.append({
                    "source": src_disp,
                    "filename": f_name,
                    "title": rep.get("features_title", ""),
                    "label": "功能配套",
                    "bytes": rep.get("features_bytes", 0),
                    "records": rep.get("features_non_embed", rep.get("features_records", 0)),
                    "standalone": "建议配合对应主包启用",
                    "description": rep.get("features_description", "包含其余非增量功能改动。"),
                    "stats": {},
                    "is_conflict_pack": False,
                })

    heading = "# 融合与拆分输出结果说明" if is_fuse_mode else "# 拆分输出结果说明"
    lines: list[str] = [
        heading,
        "",
        f"> **重要提醒**：请在 Frosty Mod Manager 中**移除或取消勾选**以下原始 Mod，再启用本目录内的新包，避免原包与新包同时启用造成冲突：",
    ]
    for s in orig_sources:
        lines.append(f"> - `{s}`")
    if is_fuse_mode:
        is_whole_iso = fuse_conflict_policy == "whole_mod"
        lines.extend([
            "",
            "## 一、无冲突与冲突隔离清单（当前模式：" + ("整包隔离" if is_whole_iso else "尝试强行融合 · 仅隔离冲突资产") + "）",
            "",
            "### ✅ " + ("无冲突（已并入融合包）" if is_whole_iso else "已并入融合包（包含无冲突及部分冲突 Mod 的不冲突部分）"),
            "",
        ])
        if fused_sources_list:
            for s in fused_sources_list:
                lines.append(f"- `{s}`")
        else:
            lines.append("- （无：本次输入 Mod 均存在直接覆盖冲突，已全部按冲突独立包输出）")
        lines.extend([
            "",
            "### ⚠️ " + ("存在冲突（已整包隔离，未进入融合包）" if is_whole_iso else "含硬冲突资产（仅冲突资产及强关联数据块已单独隔离）"),
            "",
        ])
        if conflicting_sources_list:
            for s in conflicting_sources_list:
                lines.append(f"- `{s}`")
        else:
            lines.append("- （无冲突：所有输入 Mod 均已无损融合）")
        sec_overview = "## 二、输出文件总览"
    else:
        sec_overview = "## 一、输出文件总览"

    lines.extend([
        "",
        sec_overview,
        "",
        "| 导出文件名 | Mod Manager 显示标题（ModTitle） | 模块类型 | 体积 | 记录数 | 独立启用 | 简要说明 |",
        "| --- | --- | --- | ---: | ---: | --- | --- |",
    ])
    for e in all_entries:
        mb = f"{e['bytes'] / (1024 * 1024):.2f} MB"
        fpath = f"{e['subdir']}/{e['filename']}" if e.get("subdir") else e["filename"]
        lines.append(
            f"| `{fpath}` | {e['title']} | {e['label']} | {mb} | {e['records']} | {e['standalone']} | {e['description']} |"
        )

    if fuse_conflicts:
        conflict_detail_note = (
            "以下资源在多个 Mod 间存在无法自动合并的直接覆盖冲突。当前为**整包隔离**模式，涉及 Mod 的全部功能均未写入融合包，请按需在 Mod Manager 自行决定启用哪一方："
            if fuse_conflict_policy == "whole_mod"
            else "以下资源在多个 Mod 间存在无法自动合并的直接覆盖冲突。当前为**尝试强行融合**模式：**不冲突部分仍已并入融合包**，仅将下列冲突资产及强关联数据块单独隔离到各自的冲突独立包中，请放在融合包之后按需启用："
        )
        lines.extend([
            "",
            "## 三、冲突位置明细（哪里冲突了）",
            "",
            conflict_detail_note,
            "",
            "| 资源类型 | 冲突资源路径 | 冲突原因 | 涉及 Mod |",
            "| --- | --- | --- | --- |",
        ])
        for c in fuse_conflicts[:500]:
            rl = c.get("reason_label") or _fuse_reason_label(c.get("reason", ""))
            lines.append(f"| `{c['kind']}` | `{c['name']}` | {rl} | {'、'.join(c['sources'])} |")
        if len(fuse_conflicts) > 500:
            lines.append(f"\n> 共 {len(fuse_conflicts)} 处冲突，此处仅展示前 500 条。")

    if is_fuse_mode:
        sec_detail = "## 四、各文件详细说明" if fuse_conflicts else "## 三、各文件详细说明"
        sec_order = "## 五、推荐加载顺序（Frosty Mod Manager 从上到下）" if fuse_conflicts else "## 四、推荐加载顺序（Frosty Mod Manager 从上到下）"
    else:
        sec_detail = "## 二、各文件详细说明"
        sec_order = "## 三、推荐加载顺序（Frosty Mod Manager 从上到下）"

    lines.extend(["", sec_detail, ""])
    for e in all_entries:
        mb = f"{e['bytes'] / (1024 * 1024):.2f} MB"
        fpath = f"{e['subdir']}/{e['filename']}" if e.get("subdir") else e["filename"]
        lines.append(f"### `{fpath}`")
        lines.append(f"- **来源 Mod**：`{e['source']}`")
        lines.append(f"- **Mod Manager 显示标题**：`{e['title']}`")
        lines.append(f"- **模块分类**：{e['label']}")
        lines.append(f"- **体积 / 记录数**：{mb} / {e['records']} 条")
        lines.append(f"- **独立启用**：{e['standalone']}")
        lines.append(f"- **具体说明**：{e['description']}")
        st = e.get("stats") or {}
        if st.get("handler_labels"):
            lines.append(f"- **自动合并处理器**：{'、'.join(st['handler_labels'])}")
        lines.append("")

    lines.extend([
        sec_order,
        "",
        "1. 若本次包含 `0_Shared` 共享底座包，请先勾选并置于最上方。",
        "2. 启用你需要的各功能模块融合/拆分包（`1_Weapons` / `2_Maps` / `3_Characters` / `4_Voices` / `5_Vehicles` / `6_AudioUI`）；若某类被自动分片为 `_1` / `_2`，`_1` 为融合基座（可单独启用），启用 `_2` / `_3` 等扩展分片时请同时勾选对应的 `_1` 基座。",
        "3. 如需要未拆出的全局规则、平衡或其余功能，再启用 `7_Features`（不启用则完全不生效）。",
        "4. 若本次生成了「冲突独立包」，请放在融合包之后并按需自行决定启用哪一方。",
        "",
    ])
    readme_path.write_text("\n".join(lines), encoding="utf-8")
    return readme_path


def _split_mod_multi(
    input_path: Path,
    base_dir: Path,
    out_dir: Path,
    modules: list[str],
    no_features: bool = False,
    shared_policy: str = "duplicate",
    owner: str | None = None,
    dry_run: bool = False,
    _promote_sole_category: bool = True,
) -> dict:
    """Split a full-replacement .fbmod into user-selected self-contained module packages."""
    selected = parse_module_selection(modules)
    if shared_policy not in ("duplicate", "shared", "fallback"):
        raise ValueError(f"invalid shared_policy: {shared_policy}")
    effective_policy = shared_policy
    notes: list[str] = []
    if no_features and shared_policy == "fallback":
        effective_policy = "duplicate"
        notes.append("已开启仅导出选中模块（不生成 7_Features），共享策略 fallback 自动切换为 duplicate 以保证单包独立可用。")

    reader = FbmodReader(input_path)
    stem = input_path.stem
    owner = owner or "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in (reader.details[0] or stem))
    chunks_by_guid = {r["name"].casefold(): r for r in reader.records if r["kind"] == "chunk" and r["index"] >= 0}

    # Pre-scan localization EBX files and compute diff entries.
    dropped_chunks: set[str] = set()
    loc_diffs: dict[str, list[tuple[int, str]]] = {}
    loc_report: dict[str, dict] = {}
    missing_base_assets: list[str] = []
    uppercase_no_bundle: list[str] = []
    shuffled_ebx: list[dict] = []

    for r in reader.records:
        if r["kind"] != "embed" and not r["bundles"] and r["name"] != r["name"].lower():
            uppercase_no_bundle.append(f"{r['kind']}:{r['name']}")
        if r["kind"] != "ebx" or r["index"] < 0 or (r["flags"] & 0x08) or r["handler"] != 0:
            continue
        nc = r["name"].casefold()
        if not is_loc_ebx(nc):
            continue
        ve = find_base_ebx(base_dir, nc)
        if ve is None:
            missing_base_assets.append(r["name"])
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
        v_bin_p = find_base_chunk(base_dir, v_bin_g) if v_bin_g else None
        v_hist_p = find_base_chunk(base_dir, v_hist_g) if v_hist_g else None
        if v_bin_p is None or v_hist_p is None:
            missing_base_assets.append(f"{r['name']} (chunks {v_bin_g}, {v_hist_g})")
            continue
        v_map = decode_loc_chunk(v_bin_p.read_bytes(), v_hist_p.read_bytes())
        m_map = decode_loc_chunk(
            reader.read_unpacked(m_bin_rec) if m_bin_rec else v_bin_p.read_bytes(),
            reader.read_unpacked(m_hist_rec) if m_hist_rec else v_hist_p.read_bytes(),
        )
        diff_entries = [(sid, txt) for sid, txt in m_map.items() if v_map.get(sid) != txt]
        loc_report[r["name"]] = {"base_strings": len(v_map), "mod_strings": len(m_map), "changed_or_added": len(diff_entries)}
        if diff_entries:
            loc_diffs[nc] = diff_entries

    # Identify tex chunks that will become BWT1 patches so they aren't pulled into closure.
    tex_patch_chunks: set[str] = set()
    for r in reader.records:
        if r["kind"] == "chunk" and r["index"] >= 0 and r["handler"] == 0:
            nc = r["name"].casefold()
            if nc in dropped_chunks:
                continue
            if find_base_tex_chunk(base_dir, nc) is not None:
                tex_patch_chunks.add(nc)

    # Initial classification of non-shared records
    added_ebx_names = _collect_added_ebx_names(reader.records)
    tags: dict[int, str] = {}
    prebuilt_handlers: list[dict] = []
    for i, r in enumerate(reader.records):
        kind = r["kind"]
        if kind in ("embed", "bundle"):
            continue
        nc = r["name"].casefold()
        if kind == "chunk":
            if nc in dropped_chunks or nc in tex_patch_chunks:
                continue
            tags[i] = "unassigned"
            continue
        if kind == "ebx" and r["index"] >= 0 and not (r["flags"] & 0x08) and r["handler"] == 0 and _is_shared_table_ebx(nc):
            continue
        if kind == "res" and r.get("res_type") == H_ANT and r["index"] >= 0 and r["handler"] == 0:
            if find_base_ant(base_dir, nc) is not None:
                continue
        if r["index"] >= 0 and r["handler"] != 0 and (
            (kind == "ebx" and (_is_shared_table_ebx(nc) or nc == "persistence/inventory/inventory"))
            or (kind == "res" and r.get("res_type") == H_ANT)
        ):
            prebuilt_handlers.append(r)
            continue
        tags[i] = classify_record_tag(r, added_ebx_names=added_ebx_names)

    graph = analyze_dependencies(reader, dropped_chunks=dropped_chunks | tex_patch_chunks)
    edges = graph["edges"]
    ebx_fg_to_idx = graph["ebx_fileguid_to_idx"]
    ebx_id_tokens = graph["ebx_id_tokens"]
    _absorb_exclusive_deps(reader, tags, edges, added_ebx_names=added_ebx_names)
    _resolve_chunk_tags_via_graph(reader, tags, edges)
    hard_coupled = _find_hard_coupled_deps(reader, tags, edges, added_ebx_names=added_ebx_names)

    # If the mod only contains one category (no unassigned/other-category items) and nothing
    # matched the caller's selection, output its sole category directly instead of 7_Features.
    if _promote_sole_category and not no_features and tags:
        real_parents = {_tag_to_parent(t) for t in tags.values() if t not in ("unassigned", "features")}
        has_feat_or_unassigned = any(t in ("unassigned", "features") for t in tags.values())
        any_selected_hit = any(_tag_to_bucket(t, selected) != "features" for t in tags.values() if t != "unassigned")
        if not any_selected_hit and len(real_parents) == 1 and not has_feat_or_unassigned:
            sole_parent = next(iter(real_parents))
            has_other_cat = False
            for tc_nc in tex_patch_chunks:
                vt = find_base_tex_chunk(base_dir, tc_nc)
                if vt is not None:
                    tmeta = json.loads(vt[1].read_text(encoding="utf-8"))
                    ttag = classify_record_tag({
                        "kind": "res",
                        "name": tmeta.get("res_name", ""),
                        "flags": 0,
                        "res_type": int(tmeta.get("res_type", H_TEX)),
                    })
                    if _tag_to_parent(ttag) != sole_parent:
                        has_other_cat = True
                        break
            if not has_other_cat:
                selected = [sole_parent]
                notes.append(
                    f"该 Mod 仅包含「{_bucket_label(sole_parent)}」单一分类（无其它可拆分内容），"
                    f"已跳过 7_Features 并直接输出为 {_bucket_suffix(sole_parent)}。"
                )

    # Map direct tag -> bucket (selected bucket or 'features')
    direct_bucket: dict[int, str] = {}
    for i, tag in tags.items():
        if tag == "unassigned":
            direct_bucket[i] = "features"
        else:
            direct_bucket[i] = _tag_to_bucket(tag, selected)

    # BFS closure per selected bucket: ONLY follow outgoing edges to NEW assets (flags & 0x08) or chunks.
    required_by: dict[int, set[str]] = collections.defaultdict(set)
    for i, bkt in direct_bucket.items():
        if bkt != "features":
            required_by[i].add(bkt)

    for bkt in selected:
        seeds = [i for i, b in direct_bucket.items() if b == bkt]
        visited = set(seeds)
        queue = collections.deque(seeds)
        while queue:
            cur = queue.popleft()
            for tgt in edges.get(cur, ()):
                if tgt in visited:
                    continue
                if tgt not in direct_bucket:
                    continue
                trec = reader.records[tgt]
                if trec["kind"] != "chunk" and not _is_added_record(trec, added_ebx_names):
                    continue  # Never pull existing-asset overrides from another category!
                visited.add(tgt)
                required_by[tgt].add(bkt)
                queue.append(tgt)

    # Apply shared_policy across selected buckets
    bucket_specs: dict[str, list[dict]] = collections.defaultdict(list)
    duplicated_bytes = 0
    shared_record_count = 0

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
            "name": name.lower(),
            "size": len(payload),
            "flags": 0,
            "handler": handler_id,
            "user_data": "",
            "bundles": (),
            "extra_bytes": b"",
            "payload_bytes": payload,
        }

    final_buckets_for_idx: dict[int, set[str]] = {}
    for i, bkt in direct_bucket.items():
        owners = required_by.get(i)
        if not owners:
            final_buckets_for_idx[i] = {"features"} if not no_features else set()
            continue
        if len(owners) == 1:
            final_buckets_for_idx[i] = set(owners)
            continue
        shared_record_count += 1
        if effective_policy == "duplicate":
            final_buckets_for_idx[i] = set(owners)
            duplicated_bytes += (len(owners) - 1) * reader.records[i]["stored_size"]
        elif effective_policy == "shared":
            final_buckets_for_idx[i] = {"shared"}
        else:  # fallback
            final_buckets_for_idx[i] = {"features"} if not no_features else set(owners)

    for i, targets in final_buckets_for_idx.items():
        if not targets:
            continue
        spec = slice_spec(reader.records[i])
        for bkt in targets:
            bucket_specs[bkt].append(spec)

    # Map EBX FileGuid -> primary owning bucket for handler slicing
    guid_to_bucket: dict[bytes, str] = {}
    for fg, idx in ebx_fg_to_idx.items():
        targets = final_buckets_for_idx.get(idx)
        if not targets:
            continue
        # Prefer direct owner if still in targets, else deterministic sorted first
        d_bkt = direct_bucket.get(idx)
        guid_to_bucket[fg] = d_bkt if (d_bkt in targets) else sorted(targets)[0]

    # Pick logical owner buckets for single-target handlers (prefer buckets actually populated by this mod)
    populated_buckets = {b for b, specs in bucket_specs.items() if specs}

    def _pick_populated_bucket(candidates: list[str]) -> str:
        valid = [b for b in candidates if b != "features"]
        for b in valid:
            if b in populated_buckets:
                return b
        return valid[0] if valid else "features"

    weapons_bucket = _pick_populated_bucket([_tag_to_bucket("weapons.new", selected), _tag_to_bucket("weapons.modified", selected)])
    characters_bucket = _pick_populated_bucket([_tag_to_bucket("characters.new", selected), _tag_to_bucket("characters.modified", selected)])
    vehicles_bucket = _pick_populated_bucket([_tag_to_bucket("vehicles.new", selected), _tag_to_bucket("vehicles.modified", selected)])
    maps_assets_bucket = _pick_populated_bucket([_tag_to_bucket("maps.assets", selected), _tag_to_bucket("maps.config", selected)])
    maps_cfg_bucket = _pick_populated_bucket([_tag_to_bucket("maps.config", selected), _tag_to_bucket("maps.assets", selected)])
    ui_bucket = _pick_populated_bucket([_tag_to_bucket("ui.icons", selected), _tag_to_bucket("audio.bgm", selected)])

    ant_bucket = _pick_populated_bucket([weapons_bucket, characters_bucket, vehicles_bucket])
    pool_target_buckets = [
        b for b in selected
        if b in (
            "weapons", "weapons.new", "weapons.modified",
            "vehicles", "vehicles.new", "vehicles.modified",
            "characters", "characters.new", "characters.modified",
            "maps", "maps.assets", "maps.config",
        )
    ]

    def _keep_bucket(bkt: str) -> bool:
        return not (no_features and bkt == "features")

    # Convert shared tables, level configs, ANT banks, and BWT1 tex patches into target buckets
    converted = {"refs": 0, "refs_dropped": 0, "ui": 0, "mvdb": 0, "level": 0, "level_dropped": 0, "loc": 0, "loc_dropped": 0, "dropped_chunks": len(dropped_chunks), "ant": 0, "ant_dropped": 0, "tex": 0, "tex_dropped": 0}
    non_additive_arrays: list[dict] = []
    ui_report = None
    mvdb_reports: dict[str, dict] = {}
    level_reports: dict[str, dict] = {}
    ant_reports: dict[str, dict] = {}
    tex_reports: dict[str, dict] = {}
    has_antstate = False

    # Pre-index localization SIDs referenced by each bucket's EBX string tables
    bucket_sids: dict[str, set[int]] = collections.defaultdict(set)
    for i, tokens in ebx_id_tokens.items():
        targets = final_buckets_for_idx.get(i)
        if not targets:
            continue
        hashes = set()
        for tok in tokens:
            hashes.add(_fb_hash_string(tok))
            hashes.add(_djb2(tok))
        for bkt in targets:
            bucket_sids[bkt].update(hashes)

    # Slice localization diffs
    for nc, diff_entries in loc_diffs.items():
        by_bkt: dict[str, list[tuple[int, str]]] = collections.defaultdict(list)
        for sid, txt in diff_entries:
            matched = [bkt for bkt, sids in bucket_sids.items() if sid in sids and _keep_bucket(bkt)]
            if matched:
                for bkt in matched:
                    by_bkt[bkt].append((sid, txt))
            elif _keep_bucket("features"):
                by_bkt["features"].append((sid, txt))
        for bkt, entries in by_bkt.items():
            bucket_specs[bkt].append(handler_spec(nc, H_TEXT, build_loc_reg(entries)))
            converted["loc"] += 1

    for r in reader.records:
        kind = r["kind"]
        nc = r["name"].casefold()

        if kind == "chunk" and nc in tex_patch_chunks:
            vt = find_base_tex_chunk(base_dir, nc)
            if vt is not None:
                v_chunk_p, v_meta_p = vt
                meta = json.loads(v_meta_p.read_text(encoding="utf-8"))
                tex_tag = classify_record_tag({
                    "kind": "res",
                    "name": meta.get("res_name", ""),
                    "flags": 0,
                    "res_type": int(meta.get("res_type", H_TEX)),
                })
                tex_bkt = ui_bucket if tex_tag == "features" else _tag_to_bucket(tex_tag, selected)
                patch, t_info = diff_tex_chunk(v_chunk_p.read_bytes(), reader.read_unpacked(r), nc, owner)
                tex_reports[r["name"]] = t_info
                if patch is not None:
                    if _keep_bucket(tex_bkt):
                        res_meta = bytes.fromhex(meta.get("res_meta_hex", ""))
                        extra = struct.pack("<IQI", int(meta["res_type"]), int(meta["res_rid"]), len(res_meta)) + res_meta
                        bucket_specs[tex_bkt].append({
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
                elif t_info.get("status") == "unchanged":
                    converted["tex_dropped"] += 1
                else:
                    if _keep_bucket(tex_bkt):
                        bucket_specs[tex_bkt].append(slice_spec(r))
            continue

        if kind == "res" and r.get("res_type") == H_ANT and r["index"] >= 0 and r["handler"] == 0:
            va = find_base_ant(base_dir, nc)
            if va is not None:
                delta, a_stats = diff_ant_bank(va.read_bytes(), reader.read_unpacked(r), owner)
                ant_reports[r["name"]] = a_stats
                if delta is not None:
                    if _keep_bucket(ant_bucket):
                        bucket_specs[ant_bucket].append({
                            "kind": "res",
                            "name": r["name"].lower(),
                            "size": len(delta),
                            "flags": 0,
                            "handler": H_ANT,
                            "user_data": "",
                            "bundles": (),
                            "extra_bytes": r["extra_bytes"],
                            "payload_bytes": delta,
                        })
                        converted["ant"] += 1
                else:
                    converted["ant_dropped"] += 1
            else:
                has_antstate = True
            continue

        if kind != "ebx" or r["index"] < 0 or (r["flags"] & 0x08) or r["handler"] != 0:
            continue
        if is_loc_ebx(nc):
            continue

        if is_kit_or_netreg(nc):
            ve = find_base_ebx(base_dir, nc)
            if ve is None:
                missing_base_assets.append(r["name"])
                if _keep_bucket("features"):
                    bucket_specs["features"].append(slice_spec(r))
                continue
            m_raw = reader.read_unpacked(r)
            shuf = check_ebx_layout(m_raw)
            if shuf:
                shuffled_ebx.append({"name": r["name"], "types": shuf})
            if nc.startswith("gameplay/kits/") and nc.endswith("spec"):
                fallback_bkt = characters_bucket if characters_bucket != "features" else "features"
            elif "vehicles" in nc:
                fallback_bkt = _pick_populated_bucket([vehicles_bucket, weapons_bucket, characters_bucket])
            else:
                fallback_bkt = _pick_populated_bucket([weapons_bucket, characters_bucket, vehicles_bucket])
            grouped, warns = diff_refs_table_grouped(ve.read_bytes(), m_raw, owner, guid_to_bucket, fallback_bkt)
            if warns:
                non_additive_arrays.append({"table": r["name"], "arrays": warns})
            if grouped:
                for bkt, payload in grouped.items():
                    if _keep_bucket(bkt):
                        bucket_specs[bkt].append(handler_spec(r["name"], H_TABLE, payload))
                        converted["refs"] += 1
            else:
                converted["refs_dropped"] += 1
            continue

        if nc == "ui/metadata/uiweaponmetadata":
            ve = find_base_ebx(base_dir, nc)
            if ve is None:
                missing_base_assets.append(r["name"])
                if _keep_bucket("features"):
                    bucket_specs["features"].append(slice_spec(r))
                continue
            m_raw = reader.read_unpacked(r)
            shuf = check_ebx_layout(m_raw)
            if shuf:
                shuffled_ebx.append({"name": r["name"], "types": shuf})
            reg, ui_report = diff_uiweaponmetadata(ve.read_bytes(), m_raw, owner)
            if reg is not None and _keep_bucket(weapons_bucket):
                bucket_specs[weapons_bucket].append(handler_spec(r["name"], H_TABLE, reg))
                converted["ui"] += 1
            continue

        if is_mvdb(nc):
            ve = find_base_ebx(base_dir, nc)
            if ve is None:
                missing_base_assets.append(r["name"])
                if _keep_bucket("features"):
                    bucket_specs["features"].append(slice_spec(r))
                continue
            m_raw = reader.read_unpacked(r)
            shuf = check_ebx_layout(m_raw)
            if shuf:
                shuffled_ebx.append({"name": r["name"], "types": shuf})
            if "weapons" in nc and weapons_bucket != "features":
                default_mvdb_bkt = weapons_bucket
            elif "vehicles" in nc and vehicles_bucket != "features":
                default_mvdb_bkt = vehicles_bucket
            elif ("characters" in nc or "soldiers" in nc) and characters_bucket != "features":
                default_mvdb_bkt = characters_bucket
            elif "levels/" in nc and maps_assets_bucket != "features":
                default_mvdb_bkt = maps_assets_bucket
            else:
                default_mvdb_bkt = "features"
            grouped, m_info = diff_mvdb_grouped(ve.read_bytes(), m_raw, owner, guid_to_bucket, default_mvdb_bkt)
            mvdb_reports[r["name"]] = m_info
            for bkt, payload in grouped.items():
                if _keep_bucket(bkt):
                    bucket_specs[bkt].append(handler_spec(r["name"], H_MVDB, payload))
                    converted["mvdb"] += 1
            continue

        if is_level_description(nc) or is_level_data(nc):
            ve = find_base_ebx(base_dir, nc)
            if ve is None:
                missing_base_assets.append(r["name"])
                if _keep_bucket("features"):
                    bucket_specs["features"].append(slice_spec(r))
                continue
            m_raw = reader.read_unpacked(r)
            shuf = check_ebx_layout(m_raw)
            if shuf:
                shuffled_ebx.append({"name": r["name"], "types": shuf})
            reg, l_info = diff_level_ebx(ve.read_bytes(), m_raw, owner)
            level_reports[r["name"]] = l_info
            if reg is not None:
                if _keep_bucket(maps_cfg_bucket):
                    bucket_specs[maps_cfg_bucket].append(handler_spec(r["name"], H_TABLE, reg))
                    converted["level"] += 1
                # Broadcast idempotent max_i32 memory pool raises so standalone modules never starve when 7_Features is disabled.
                max_lines = _extract_max_i32_lines(reg)
                if max_lines:
                    for pb in pool_target_buckets:
                        if pb == maps_cfg_bucket or not _keep_bucket(pb):
                            continue
                        pool_reg = (f"format=1\nname={owner}_{pb}_pool\n" + "\n".join(max_lines) + "\n").encode("utf-8")
                        bucket_specs[pb].append(handler_spec(r["name"], H_TABLE, pool_reg))
            elif l_info.get("status") == "unchanged":
                converted["level_dropped"] += 1
            else:
                if _keep_bucket(maps_cfg_bucket):
                    bucket_specs[maps_cfg_bucket].append(slice_spec(r))
            continue

    # Route pre-existing incremental handlers (from already-built modular packages) to active subject buckets
    for r in prebuilt_handlers:
        nc = r["name"].casefold()
        if r["kind"] == "ebx" and (is_level_description(nc) or is_level_data(nc)):
            if r["handler"] == H_TABLE and _is_pure_max_i32_table_payload(reader.read_stored(r)):
                targets = [b for b in pool_target_buckets if b in populated_buckets and _keep_bucket(b)]
                if not targets:
                    fb = _pick_populated_bucket([weapons_bucket, characters_bucket, vehicles_bucket])
                    if _keep_bucket(fb):
                        targets = [fb]
                for tb in targets:
                    bucket_specs[tb].append(slice_spec(r))
            elif _keep_bucket(maps_cfg_bucket):
                bucket_specs[maps_cfg_bucket].append(slice_spec(r))
        elif nc == "ui/metadata/uiweaponmetadata":
            if _keep_bucket(weapons_bucket):
                bucket_specs[weapons_bucket].append(slice_spec(r))
        elif is_mvdb(nc):
            if "weapons" in nc and weapons_bucket != "features":
                mv_bkt = weapons_bucket
            elif "vehicles" in nc and vehicles_bucket != "features":
                mv_bkt = vehicles_bucket
            elif ("characters" in nc or "soldiers" in nc) and characters_bucket != "features":
                mv_bkt = characters_bucket
            elif "levels/" in nc and maps_assets_bucket != "features":
                mv_bkt = maps_assets_bucket
            else:
                mv_bkt = _pick_populated_bucket([weapons_bucket, characters_bucket, vehicles_bucket])
            if _keep_bucket(mv_bkt):
                bucket_specs[mv_bkt].append(slice_spec(r))
        elif r["kind"] == "res" and r.get("res_type") == H_ANT:
            if _keep_bucket(ant_bucket):
                bucket_specs[ant_bucket].append(slice_spec(r))
        elif is_loc_ebx(nc):
            tb = _pick_populated_bucket([weapons_bucket, characters_bucket, vehicles_bucket, maps_assets_bucket, maps_cfg_bucket, ui_bucket])
            if _keep_bucket(tb):
                bucket_specs[tb].append(slice_spec(r))
        else:
            if nc.startswith("gameplay/kits/") and nc.endswith("spec"):
                tb = characters_bucket if characters_bucket != "features" else "features"
            elif "vehicles" in nc:
                tb = _pick_populated_bucket([vehicles_bucket, weapons_bucket, characters_bucket])
            else:
                tb = _pick_populated_bucket([weapons_bucket, characters_bucket, vehicles_bucket])
            if _keep_bucket(tb):
                bucket_specs[tb].append(slice_spec(r))

    # Attach required bundle declarations and embeds to each non-empty bucket
    embed_specs = [slice_spec(r) for r in reader.records if r["kind"] == "embed"]
    bundle_specs = [slice_spec(r) for r in reader.records if r["kind"] == "bundle"]

    bucket_order = ["shared"] + [b for b in selected if b != "features"] + ([] if no_features else ["features"])
    modules_output: list[dict] = []
    seen_overlap_idx: dict[tuple[str, str], list[tuple[str, int, bytes]]] = collections.defaultdict(list)

    for bkt in bucket_order:
        specs = bucket_specs.get(bkt)
        if not specs:
            continue
        has_bundles = any(bool(s.get("bundles")) for s in specs)
        full_specs = list(embed_specs)
        if has_bundles and bundle_specs:
            full_specs.extend(bundle_specs)
        full_specs.extend(specs)

        suffix = _bucket_suffix(bkt)
        out_path = out_dir / f"{stem}-{suffix}.fbmod"
        orig_display_title = reader.details[0] or stem
        title_zh = f"{orig_display_title} [{suffix} - {_bucket_label(bkt)}]"
        desc, bkt_stats = _describe_bucket_output(bkt, orig_display_title, specs, effective_policy, hard_coupled)
        orig_desc = (reader.details[4] or "").strip()

        fb_base_title = _to_frosty_ascii(orig_display_title, _to_frosty_ascii(stem, "SplitMod"))
        fb_title = f"{fb_base_title} [{suffix}]"
        fb_desc = _describe_bucket_output_ascii(bkt, fb_base_title, bkt_stats, effective_policy, hard_coupled)
        fb_orig_desc = _to_frosty_ascii(orig_desc, "")
        meta = [
            fb_title,
            _to_frosty_ascii(reader.details[1], ""),
            _to_frosty_ascii(reader.details[2], suffix),
            _to_frosty_ascii(reader.details[3], "1.0"),
            f"{fb_desc}\n\n{fb_orig_desc}" if fb_orig_desc else fb_desc,
            _to_frosty_ascii(reader.details[5], ""),
        ]

        slots = size = 0
        if not dry_run:
            slots, size = write_fbmod_streaming(out_path, reader.profile, reader.head, meta, full_specs)

        for s in full_specs:
            if s["kind"] == "embed":
                continue
            sha = hashlib.sha1(s["payload_bytes"]).digest() if "payload_bytes" in s else (s["payload_slice"][3] if s.get("payload_slice") else b"")
            seen_overlap_idx[(s["kind"], s["name"].casefold())].append((out_path.name, s["handler"], sha))

        modules_output.append({
            "bucket": bkt,
            "label": _bucket_label(bkt),
            "suffix": suffix,
            "title": title_zh,
            "fbmod_title": fb_title,
            "description": desc,
            "fbmod_description": fb_desc,
            "standalone": (effective_policy != "shared" or bkt == "shared"),
            "stats": bkt_stats,
            "output": str(out_path) if not dry_run else None,
            "filename": out_path.name,
            "records": len(full_specs),
            "non_embed_records": len(specs),
            "slots": slots,
            "bytes": size,
        })

    # Internal overlap summary across produced modules
    int_handler = 0
    int_identical = 0
    int_conflicts: list[dict] = []
    for (k, nm), entries in seen_overlap_idx.items():
        if len({e[0] for e in entries}) < 2:
            continue
        if all(e[1] != 0 for e in entries):
            int_handler += 1
        elif len({e[2] for e in entries}) == 1:
            int_identical += 1
        else:
            int_conflicts.append({"kind": k, "name": nm, "mods": [e[0] for e in entries]})

    shared_size_warning = None
    if effective_policy == "duplicate" and duplicated_bytes > DUP_SIZE_WARN_BYTES:
        shared_size_warning = (
            f"跨模块共享依赖重复体积为 {duplicated_bytes / (1024 * 1024):.1f} MB，超过 100 MB；"
            f"如需减少磁盘占用，可改用 --shared-policy shared。"
        )
        notes.append(shared_size_warning)

    orig_display = f"{input_path.name} ({reader.details[0] or stem})"
    post_split_reminder = (
        f"拆分完成！请在 Frosty Mod Manager 中移除或取消勾选原始 Mod「{orig_display}」，"
        f"再启用本次导出的拆分包，避免原包与拆分包同时启用造成冲突。"
    )

    report = {
        "input": str(input_path),
        "owner": owner,
        "title": reader.details[0],
        "version": reader.details[3],
        "head": reader.head,
        "dry_run": dry_run,
        "mode": "multi",
        "selected_modules": selected,
        "no_features": no_features,
        "shared_policy": effective_policy,
        "shared_record_count": shared_record_count,
        "duplicated_bytes": duplicated_bytes,
        "shared_size_warning": shared_size_warning,
        "notes": notes,
        "post_split_reminder": post_split_reminder,
        "readme_output": None,
        "modules_output": modules_output,
        "features_output": next((m["output"] for m in modules_output if m["bucket"] == "features"), None),
        "converted": converted,
        "has_antstate": has_antstate,
        "hard_coupled_dependencies": hard_coupled,
        "ui_weapon_metadata": ui_report,
        "mvdb": mvdb_reports,
        "levels": level_reports,
        "ant": ant_reports,
        "tex_patches": tex_reports,
        "localization": loc_report,
        "non_additive_arrays": non_additive_arrays,
        "missing_base_assets": missing_base_assets,
        "uppercase_no_bundle": uppercase_no_bundle,
        "shuffled_ebx": shuffled_ebx,
        "internal_overlap_summary": {
            "handler_overlap_count": int_handler,
            "identical_overlap_count": int_identical,
            "conflict_count": len(int_conflicts),
            "conflicts": int_conflicts[:50],
        },
    }
    if not dry_run and modules_output:
        report["readme_output"] = str(write_output_readme(out_dir, [report]))
    return report


def split_mod(
    input_path: Path,
    base_dir: Path,
    out_dir: Path,
    owner: str | None = None,
    weapons_name: str | None = None,
    features_name: str | None = None,
    dry_run: bool = False,
    modules: list[str] | str | None = None,
    no_features: bool = False,
    shared_policy: str = "duplicate",
) -> dict:
    if modules is not None:
        return _split_mod_multi(
            input_path=input_path,
            base_dir=base_dir,
            out_dir=out_dir,
            modules=parse_module_selection(modules),
            no_features=no_features,
            shared_policy=shared_policy,
            owner=owner,
            dry_run=dry_run,
        )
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
    missing_base_assets: list[str] = []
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
        ve = find_base_ebx(base_dir, nc)
        if ve is None:
            missing_base_assets.append(r["name"])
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
        v_bin_p = find_base_chunk(base_dir, v_bin_g) if v_bin_g else None
        v_hist_p = find_base_chunk(base_dir, v_hist_g) if v_hist_g else None
        if v_bin_p is None or v_hist_p is None:
            missing_base_assets.append(f"{r['name']} (chunks {v_bin_g}, {v_hist_g})")
            continue
        v_str_raw = v_bin_p.read_bytes()
        v_hist_raw = v_hist_p.read_bytes()
        m_str_raw = reader.read_unpacked(m_bin_rec) if m_bin_rec else v_str_raw
        m_hist_raw = reader.read_unpacked(m_hist_rec) if m_hist_rec else v_hist_raw
        v_map = decode_loc_chunk(v_str_raw, v_hist_raw)
        m_map = decode_loc_chunk(m_str_raw, m_hist_raw)
        diff_entries = [(sid, txt) for sid, txt in m_map.items() if v_map.get(sid) != txt]
        loc_report[r["name"]] = {"base_strings": len(v_map), "mod_strings": len(m_map), "changed_or_added": len(diff_entries)}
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
            vt = find_base_tex_chunk(base_dir, nc)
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
                    va = find_base_ant(base_dir, nc)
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

        # Modified base game EBX (flags & 0x08 == 0, handler == 0, and index >= 0)
        if is_loc_ebx(nc):
            if nc in loc_handlers:
                weapons_specs.append(handler_spec(r["name"], H_TEXT, loc_handlers[nc]))
                converted["loc"] += 1
            else:
                converted["loc_dropped"] += 1
            continue

        if is_kit_or_netreg(nc):
            ve = find_base_ebx(base_dir, nc)
            if ve is None:
                missing_base_assets.append(r["name"])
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
            ve = find_base_ebx(base_dir, nc)
            if ve is None:
                missing_base_assets.append(r["name"])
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
            ve = find_base_ebx(base_dir, nc)
            if ve is None:
                missing_base_assets.append(r["name"])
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
            ve = find_base_ebx(base_dir, nc)
            if ve is None:
                missing_base_assets.append(r["name"])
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

        # Everything else modifying a base game EBX belongs in the Features package.
        features_specs.append(slice_spec(r))

    non_embed_features = sum(1 for s in features_specs if s["kind"] != "embed")
    orig_display_title = reader.details[0] or stem
    w_desc = f"源自「{orig_display_title}」的增量资源包，包含已转换的自动合并处理器（Table/Mvdb/Text/TexPatch/Ant）及新增模型、贴图与数据块，可与其它同类增量包共存。"
    f_desc = f"源自「{orig_display_title}」的功能配套包，包含未转换为增量合并器的其余功能与已有资产改动（共 {non_embed_features} 条），建议配合对应主包按需启用。"
    fb_base_title = _to_frosty_ascii(orig_display_title, _to_frosty_ascii(stem, "SplitMod"))
    fb_orig_desc = _to_frosty_ascii(reader.details[4], "")
    fb_w_desc = f"[BF1WeaponBase Split - Weapons] Incremental package converted from {fb_base_title} (Table/Mvdb/Text/TexPatch/Ant handlers + new assets)."
    fb_f_desc = f"[BF1WeaponBase Split - Features] Companion feature package from {fb_base_title} ({non_embed_features} remaining record(s))."
    base_fb_meta = [
        fb_base_title,
        _to_frosty_ascii(reader.details[1], ""),
        _to_frosty_ascii(reader.details[2], ""),
        _to_frosty_ascii(reader.details[3], "1.0"),
        fb_orig_desc,
        _to_frosty_ascii(reader.details[5], ""),
    ]
    w_meta = list(base_fb_meta)
    w_meta[0] = f"{fb_base_title} (Weapons)"
    w_meta[4] = f"{fb_w_desc}\n\n{fb_orig_desc}".strip() if fb_orig_desc else fb_w_desc
    f_meta = list(base_fb_meta)
    f_meta[0] = f"{fb_base_title} (Features)"
    f_meta[4] = f"{fb_f_desc}\n\n{fb_orig_desc}".strip() if fb_orig_desc else fb_f_desc

    w_slots = w_size = f_slots = f_size = 0
    if not dry_run:
        w_slots, w_size = write_fbmod_streaming(weapons_path, reader.profile, reader.head, w_meta, weapons_specs)
        if non_embed_features > 0:
            f_slots, f_size = write_fbmod_streaming(features_path, reader.profile, reader.head, f_meta, features_specs)

    orig_display = f"{input_path.name} ({orig_display_title})"
    post_split_reminder = (
        f"拆分完成！请在 Frosty Mod Manager 中移除或取消勾选原始 Mod「{orig_display}」，"
        f"再启用本次导出的拆分包，避免原包与拆分包同时启用造成冲突。"
    )

    report = {
        "input": str(input_path),
        "owner": owner,
        "title": reader.details[0],
        "version": reader.details[3],
        "head": reader.head,
        "dry_run": dry_run,
        "weapons_title": w_meta[0],
        "features_title": f_meta[0] if non_embed_features > 0 else None,
        "weapons_description": w_desc,
        "features_description": f_desc if non_embed_features > 0 else None,
        "post_split_reminder": post_split_reminder,
        "readme_output": None,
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
        "missing_base_assets": missing_base_assets,
        "uppercase_no_bundle": uppercase_no_bundle,
        "shuffled_ebx": shuffled_ebx,
        "load_order_note": (
            "Load all BF1WeaponBase handler weapon packs BEFORE any remaining non-handler *_win32_antstate mod."
            if has_antstate
            else "No *_win32_antstate override in Weapons output; freely composable with any other weapon packs."
        ),
    }
    if not dry_run:
        report["readme_output"] = str(write_output_readme(out_dir, [report]))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--audit-overlap", nargs="+", type=Path, help="Header-only overlap audit across multiple .fbmod files")
    parser.add_argument("--inspect", action="store_true", help="Inspect mod composition (modules 1~7 & coupling) without writing files")
    parser.add_argument("--check-conflicts", action="store_true", help="Compare input mod against Mod Manager mods before splitting")
    parser.add_argument("--copy-if-clean", action="store_true", help="If --check-conflicts finds zero conflicts, copy input directly into --mods-dir")
    parser.add_argument("--manager-dir", type=Path, help="Frosty Mod Manager installation directory")
    parser.add_argument("--mods-dir", type=Path, help="BF1 mods directory (defaults to <manager-dir>/Mods/bf1)")
    parser.add_argument("--compare-mode", choices=("all", "default", "custom", "selected"), default="all", help="Comparison target mode for --check-conflicts")
    parser.add_argument("--compare-dir", type=Path, help="Custom mods directory when --compare-mode=custom")
    parser.add_argument("--compare-files", nargs="+", help="Specific .fbmod filenames/paths when --compare-mode=selected")
    parser.add_argument("--pack", default="Default", help="Frosty Mod Manager pack name for --compare-mode=default")
    parser.add_argument("--list-mods", action="store_true", help="List all .fbmod files in --mods-dir as filename (ModTitle)")
    parser.add_argument("--input", type=Path, help="Input full-replacement .fbmod")
    parser.add_argument("--inputs", nargs="+", type=Path, help="Multiple input .fbmod files for --fuse")
    parser.add_argument("--fuse", action="store_true", help="Fuse non-conflicting mods into unified category packs and isolate conflicting mods")
    parser.add_argument("--fuse-name", default="Fused", help="Output filename prefix for --fuse mode")
    parser.add_argument("--split-categories", action="store_true", help="In --fuse mode, split outputs into 7 category packs instead of direct single master pack")
    parser.add_argument("--conflict-policy", choices=("asset", "whole_mod"), default="asset", help="Hard-conflict isolation mode in --fuse: 'asset' (force-fuse non-conflicting parts, isolate only conflicting assets) or 'whole_mod' (safest, isolate entire conflicting mod)")
    parser.add_argument("--max-part-mb", type=int, default=0, help="Optional shard size cap in MB for --fuse mode (0 = unlimited)")
    parser.add_argument("--base-dir", dest="base_dir", type=Path, help="Directory with base game reference EBX/loc/ant/tex assets")
    parser.add_argument("--out-dir", type=Path, help="Output directory")
    parser.add_argument("--modules", type=str, help="Comma-separated module numbers/names/sub-tags (1~6, weapons.new, etc.) or 'all'")
    parser.add_argument("--no-features", action="store_true", help="Do not emit fallback 7_Features.fbmod")
    parser.add_argument("--shared-policy", choices=("duplicate", "shared", "fallback"), default="duplicate", help="How to handle read-only assets shared across >=2 selected modules")
    parser.add_argument("--owner", help="Sort/owner key written into handler registrations")
    parser.add_argument("--weapons-name", help="Custom filename for the Weapons .fbmod (legacy 2-way mode)")
    parser.add_argument("--features-name", help="Custom filename for the Features .fbmod (legacy 2-way mode)")
    parser.add_argument("--report", type=Path, help="Write JSON report to this path")
    parser.add_argument("--dry-run", action="store_true", help="Analyze without writing output .fbmod files")
    args = parser.parse_args()

    mods_dir = args.mods_dir or (args.manager_dir / "Mods" / "bf1" if args.manager_dir else None)

    if args.list_mods:
        if not mods_dir:
            parser.error("--list-mods requires --mods-dir or --manager-dir")
        mods = list_manager_mods(mods_dir, manager_dir=args.manager_dir, pack=args.pack)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(mods, ensure_ascii=False, indent=2), encoding="utf-8")
        for m in mods:
            tag = "[已启用]" if m["enabled_default"] else "[未启用]"
            print(f"{tag} {m['display']}  ({m['bytes'] / (1024 * 1024):.2f} MB)")
        return 0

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

    if args.inspect:
        if not args.input:
            parser.error("--inspect requires --input")
        info = inspect_mod(args.input)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        print(format_inspect_summary(info))
        return 0

    if args.check_conflicts:
        if not args.input:
            parser.error("--check-conflicts requires --input")
        targets = resolve_compare_targets(
            compare_mode=args.compare_mode,
            mods_dir=mods_dir,
            manager_dir=args.manager_dir,
            compare_dir=args.compare_dir,
            compare_files=args.compare_files,
            pack=args.pack,
        )
        res = check_mod_conflicts(args.input, targets)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        if res["is_clean"]:
            print(f"[无冲突] {res['input_display']} 与已比对的 {res['checked_mod_count']} 个 Mod 无冲突，可直接放入 Mod Manager。")
            if args.copy_if_clean and mods_dir:
                mods_dir.mkdir(parents=True, exist_ok=True)
                dest = mods_dir / args.input.name
                shutil.copy2(args.input, dest)
                print(f"已复制到: {dest}")
        else:
            print(
                f"[存在冲突] {res['input_display']}：可转换共享表冲突 {res['convertible_overlap_count']} 处，"
                f"直接覆盖冲突 {res['direct_overlap_count']} 处（涉及 {len(res['conflicting_mods'])} 个 Mod）。"
            )
            for cm in res["conflicting_mods"][:20]:
                print(f"  - {cm['display']}: 共享表={cm['convertible_count']}, 直接覆盖={cm['direct_count']}")
        return 0

    if args.fuse:
        fuse_inputs = args.inputs or ([args.input] if args.input else [])
        if not fuse_inputs or not args.base_dir or not args.out_dir:
            parser.error("--fuse requires --inputs (or --input), --base-dir, and --out-dir")
        fuse_mods_spec = args.modules if args.modules else "all"
        report = fuse_mods(
            input_paths=fuse_inputs,
            base_dir=args.base_dir,
            out_dir=args.out_dir,
            modules=parse_module_selection(fuse_mods_spec),
            fuse_name=args.fuse_name,
            no_features=args.no_features,
            shared_policy=args.shared_policy,
            max_part_mb=args.max_part_mb,
            dry_run=args.dry_run,
            log_cb=print,
            split_categories=args.split_categories,
            conflict_policy=args.conflict_policy,
        )
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "mode": "fuse",
            "fuse_name": report["fuse_name"],
            "split_categories": report["split_categories"],
            "conflict_policy": report["conflict_policy"],
            "max_part_mb": report["max_part_mb"],
            "fused_sources": report["fused_sources"],
            "conflicting_sources": report["conflicting_sources"],
            "fuse_conflicts": len(report["fuse_conflicts"]),
            "handler_merged_count": report["handler_merged_count"],
            "modules_output": report["modules_output"],
            "post_split_reminder": report["post_split_reminder"],
        }, ensure_ascii=False, indent=2))
        if not args.dry_run and report.get("post_split_reminder"):
            print(f"\n[重要提醒] {report['post_split_reminder']}")
        return 0

    if not args.input or not args.base_dir or not args.out_dir:
        parser.error("--input, --base-dir, and --out-dir are required")

    report = split_mod(
        input_path=args.input,
        base_dir=args.base_dir,
        out_dir=args.out_dir,
        owner=args.owner,
        weapons_name=args.weapons_name,
        features_name=args.features_name,
        dry_run=args.dry_run,
        modules=args.modules,
        no_features=args.no_features,
        shared_policy=args.shared_policy,
    )
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if report.get("mode") == "multi":
        print(json.dumps({
            "input": report["input"],
            "mode": "multi",
            "selected_modules": report["selected_modules"],
            "shared_policy": report["shared_policy"],
            "duplicated_bytes": report["duplicated_bytes"],
            "modules_output": report["modules_output"],
            "converted": report["converted"],
            "internal_overlap_summary": report["internal_overlap_summary"],
            "missing_base_assets": len(report["missing_base_assets"]),
            "notes": report["notes"],
            "post_split_reminder": report["post_split_reminder"],
        }, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({
            "input": report["input"],
            "weapons_records": report["weapons_records"],
            "weapons_bytes": report["weapons_bytes"],
            "features_non_embed": report["features_non_embed"],
            "features_bytes": report["features_bytes"],
            "converted": report["converted"],
            "has_antstate": report["has_antstate"],
            "missing_base_assets": len(report["missing_base_assets"]),
            "non_additive_arrays": len(report["non_additive_arrays"]),
            "uppercase_no_bundle": len(report["uppercase_no_bundle"]),
            "shuffled_ebx": len(report["shuffled_ebx"]),
            "post_split_reminder": report["post_split_reminder"],
        }, ensure_ascii=False, indent=2))
    if not args.dry_run and report.get("post_split_reminder"):
        print(f"\n[重要提醒] {report['post_split_reminder']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
