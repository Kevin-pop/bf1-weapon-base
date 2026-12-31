"""Shared synthetic .fbmod / EBX builders for the split_mod test suite."""
import contextlib
import hashlib
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin" / "BF1WeaponBase"
TOOLS = PLUGIN / "tools"
SRC = PLUGIN / "src"

sys.path.insert(0, str(TOOLS))
import export_base_assets
import split_mod


def _djb2(name: str) -> int:
    h = 5381
    for b in name.encode("utf-8"):
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    return h


def _pad16(buf: bytearray):
    while len(buf) % 16:
        buf.append(0)


def _make_cas_raw(data: bytes) -> bytes:
    n = len(data)
    return struct.pack(">IBBH", n, 0, 0x70 | (n >> 16), n & 0xFFFF) + data


def _build_ebx(imports: list[bytes], fields: list[tuple[int, int, int, int]], classes: list[tuple[int, int, int]],
               insts: list[tuple[int, int]], arrays: list[tuple[int, int, int]],
               strings: bytes, objs: bytes, body: bytes, exported: int = 1) -> bytes:
    hdr = bytearray(64)
    des = bytearray()
    for fh, ft, fcls, foff in fields:
        des += struct.pack("<IHHII", fh, ft, fcls, foff, 0)
    for cname, fstart, fcount in classes:
        des += struct.pack("<IIBBH4s", _djb2(cname), fstart, fcount, 0, 0, b"\0" * 4)
    for cidx, cnt in insts:
        des += struct.pack("<HH", cidx, cnt)
    _pad16(des)

    arr_tbl = bytearray()
    for off, cnt, typ in arrays:
        arr_tbl += struct.pack("<III", off, cnt, typ)
    _pad16(arr_tbl)

    pre = bytearray(hdr)
    for im in imports:
        assert len(im) == 32
        pre += im
    pre += des
    pre += arr_tbl
    _pad16(pre)

    strs = bytearray(strings)
    _pad16(strs)
    ob = bytearray(objs)
    _pad16(ob)
    bd = bytearray(body)
    _pad16(bd)

    struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(ob) + len(bd), len(imports))
    struct.pack_into("<6H", pre, 16, len(insts), exported, 0, len(classes), len(fields), 0)
    struct.pack_into("<3I", pre, 28, len(strs), len(arrays), len(ob))
    return bytes(pre + strs + ob + bd)


def _make_kit(imports: list[bytes], arr0_indices: list[int], arr1_indices: list[int]) -> bytes:
    body = bytearray()
    # arr0
    if arr0_indices:
        off0 = len(body) + 4
        body += struct.pack("<I", len(arr0_indices))
        for idx in arr0_indices:
            body += struct.pack("<I", 0x80000000 | idx)
        _pad16(body)
    else:
        off0 = 0
    # arr1
    if arr1_indices:
        off1 = len(body) + 4
        body += struct.pack("<I", len(arr1_indices))
        for idx in arr1_indices:
            body += struct.pack("<I", 0x80000000 | idx)
        _pad16(body)
    else:
        off1 = 0
    objs = bytearray(32)
    struct.pack_into("<II", objs, 16, 0, 1)
    return _build_ebx(
        imports=imports,
        fields=[(_djb2("Primary"), 0, 0, 0), (_djb2("Secondary"), 0, 0, 4)],
        classes=[("Kit", 0, 2)],
        insts=[(0, 1)],
        arrays=[(off0, len(arr0_indices), 2), (off1, len(arr1_indices), 2)],
        strings=b"\0",
        objs=bytes(objs),
        body=bytes(body),
    )


def _make_ui_ebx(rows: list[tuple[str, bytes]], sub_types: tuple[int, int, int] = (6, 8, 4)) -> bytes:
    strs = bytearray(b"\0")
    objs = bytearray(60)
    body = bytearray()
    # arr0: dummy empty, arr1: list of internal object IDs
    arr1_off = 4
    body += struct.pack("<I", len(rows))
    for i in range(len(rows)):
        body += struct.pack("<I", 2 + i)  # root is id 1, items start at 2
    _pad16(body)
    arrays = [(0, 0, 0), (arr1_off, len(rows), 4)]
    for name, vec_data in rows:
        name_off = len(strs)
        strs += name.encode("ascii") + b"\0"
        row = bytearray(144)
        struct.pack_into("<I", row, 12, name_off)
        # Write 0xffffffff sentinel for unset optional string fields to test handling
        for soff in (20, 24, 28, 32, 36, 40, 44, 64, 68):
            struct.pack_into("<I", row, soff, 0xFFFFFFFF)
        # Sub-array at offset 0 (4B ref)
        a0 = len(arrays)
        off0 = len(body) + 4
        body += struct.pack("<II", 1, 0x01020304)
        _pad16(body)
        arrays.append((off0, 1, sub_types[0]))
        struct.pack_into("<I", row, 0, a0)
        # Sub-array at offset 112 (8B vec2)
        a1 = len(arrays)
        off1 = len(body) + 4
        body += struct.pack("<I", len(vec_data) // 8) + vec_data
        _pad16(body)
        arrays.append((off1, len(vec_data) // 8, sub_types[1]))
        struct.pack_into("<I", row, 112, a1)
        # Sub-array at offset 116 (empty)
        a2 = len(arrays)
        arrays.append((0, 0, sub_types[2]))
        struct.pack_into("<I", row, 116, a2)
        objs += row
    # Keep cls=2 as last class to match base game UIWeaponMetaData layout (instCount=3).
    return _build_ebx(
        imports=[],
        fields=[],
        classes=[("Root", 0, 0), ("Pad", 0, 0), ("Item", 0, 0)],
        insts=[(0, 1), (1, 0), (2, len(rows))],
        arrays=arrays,
        strings=bytes(strs),
        objs=bytes(objs),
        body=bytes(body),
        exported=1,
    )


def _make_mvdb(imports: list[bytes], entries: list[tuple[int, int, list[tuple[int, int]]]]) -> bytes:
    body = bytearray()
    arrays = [(0, 0, 3)]
    ent_off = len(body) + 4
    body += struct.pack("<I", len(entries))
    ent_placeholder_pos = len(body)
    body += bytes(len(entries) * 12)
    _pad16(body)
    arrays.append((ent_off, len(entries), 4))  # index 1 = Entries
    for i, (mesh_idx, var_hash, mats) in enumerate(entries):
        mat_arr_idx = len(arrays)
        moff = len(body) + 4
        body += struct.pack("<I", len(mats))
        for m_idx, mv_idx in mats:
            mp = (0x80000000 | m_idx) if m_idx >= 0 else 0
            mvp = (0x80000000 | mv_idx) if mv_idx >= 0 else 0
            body += struct.pack("<II", mp, mvp)
        _pad16(body)
        arrays.append((moff, len(mats), 5))
        struct.pack_into("<III", body, ent_placeholder_pos + i * 12, 0x80000000 | mesh_idx, var_hash, mat_arr_idx)
    objs = bytearray(32)
    struct.pack_into("<I", objs, 20, 1)  # Entries at doff=12 -> objs[8+12=20] (real BF1 bias)
    return _build_ebx(
        imports=imports,
        fields=[(_djb2("Entries"), 0, 0, 12)],
        classes=[("MeshVariationDatabase", 0, 1)],
        insts=[(0, 1)],
        arrays=arrays,
        strings=b"\0",
        objs=bytes(objs),
        body=bytes(body),
        exported=1,
    )


def _make_loc_ebx(bin_guid: bytes, hist_guid: bytes) -> bytes:
    objs = bytearray(64)
    objs[24:40] = bin_guid   # BinaryChunk at doff=16 -> objs[8+16=24] (real BF1 bias)
    objs[44:60] = hist_guid  # HistogramChunk at doff=36 -> objs[8+36=44]
    return _build_ebx(
        imports=[],
        fields=[(_djb2("BinaryChunk"), 0, 0, 16), (_djb2("HistogramChunk"), 0, 0, 36)],
        classes=[("UIItemDescriptionAsset", 0, 2)],
        insts=[(0, 1)],
        arrays=[],
        strings=b"\0",
        objs=bytes(objs),
        body=b"",
        exported=1,
    )


def _make_loc_chunks(strings: dict[int, str], hist_chars: list[int] | None = None) -> tuple[bytes, bytes]:
    # Build histogram chunk (magic 0x39001, dataSize, count, values[256+...])
    values = [0] * 256
    char_to_byte = {}
    if hist_chars:
        for i, cp in enumerate(hist_chars):
            slot = 0x98 + i
            values[slot] = cp
            char_to_byte[chr(cp)] = slot
    hist = bytearray(struct.pack("<III", 0x00039001, 0, len(hist_chars or [])))
    for v in values:
        hist += struct.pack("<H", v)
    struct.pack_into("<I", hist, 4, len(hist) - 8)

    # Build strings chunk (magic 0x39000, dataSize, numStr, dataOff, strOff, name[128])
    s_blob = bytearray()
    entries = []
    for sid, txt in sorted(strings.items()):
        roff = len(s_blob)
        for ch in txt:
            if ord(ch) < 0x80:
                s_blob.append(ord(ch))
            else:
                s_blob.append(char_to_byte[ch])
        s_blob.append(0)
        entries.append((sid, roff))
    hdr = bytearray(struct.pack("<5I", 0x00039000, 0, len(entries), 140, 140 + 8 * len(entries)))
    hdr += b"Global".ljust(128, b"\0")
    tbl = b"".join(struct.pack("<II", sid, roff) for sid, roff in entries)
    chunk = bytearray(hdr + tbl + s_blob)
    struct.pack_into("<I", chunk, 4, len(chunk) - 8)
    return bytes(chunk), bytes(hist)


def _write_fbmod(path: Path, records: list[dict], title: str):
    specs = []
    for rec in records:
        data = rec.get("payload")
        s = {
            "kind": rec["kind"],
            "name": rec["name"],
            "size": rec.get("size", 0),
            "flags": rec.get("flags", 0),
            "handler": rec.get("handler", 0),
            "user_data": "",
            "bundles": (),
            "extra_bytes": rec.get("extra_bytes", b""),
        }
        if data is not None:
            s["payload_bytes"] = data
        specs.append(s)
    split_mod.write_fbmod_streaming(path, "bf1", 1386013, [title, "t", "cat", "1.0", "d", ""], specs)


def _find_csc():
    windir = os.environ.get("WINDIR")
    if not windir:
        return None
    p = Path(windir) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    return str(p) if p.exists() else None


def _build_ebx_with_guid(
    file_guid: bytes,
    imports: list[bytes],
    fields: list[tuple[int, int, int, int]],
    classes: list[tuple[int, int, int]],
    insts: list[tuple[int, int]],
    arrays: list[tuple[int, int, int]],
    strings: bytes,
    objs: bytes,
    body: bytes,
    exported: int = 1,
) -> bytes:
    raw = bytearray(_build_ebx(imports, fields, classes, insts, arrays, strings, objs, body, exported))
    assert len(file_guid) == 16
    raw[40:56] = file_guid
    return bytes(raw)


def _make_simple_level_desc(pool_val: int) -> bytes:
    name_tbl = b"MemoryLevelDescriptionComponent\0TextureStreamingPoolSize\0"
    h_cls = _djb2("MemoryLevelDescriptionComponent")
    h_fld = _djb2("TextureStreamingPoolSize")
    hdr = bytearray(64)
    # 1 field (offset 0), 1 class (sz=48, align=4), 1 exported inst
    des = bytearray(name_tbl)
    des += struct.pack("<IHHII", h_fld, 0, 0, 0, 0)
    des += struct.pack("<IIBBHH2s", h_cls, 0, 1, 4, 0, 48, b"\0\0")
    # Fix class header: key(4), first(4), cnt(1), align(1), typ(2), sz(2), pad(2)
    class_off = len(name_tbl) + 16
    struct.pack_into("<IIBBHH2s", des, class_off, h_cls, 0, 1, 4, 0, 48, b"\0\0")
    des += struct.pack("<HH", 0, 1)
    _pad16(des)
    pre = hdr + des
    _pad16(pre)
    strs = bytearray(b"\0")
    _pad16(strs)
    objs = bytearray(64)
    # Exported inst: align=4 -> +16 header, fbase=16-8=8, fld_off=0 -> ints at offset 8
    struct.pack_into("<9i", objs, 8, *([pool_val] * 9))
    _pad16(objs)
    body = bytearray()
    _pad16(body)
    struct.pack_into("<4I", pre, 0, 0x0FB2D1CE, len(pre), len(strs) + len(objs) + len(body), 0)
    struct.pack_into("<6H", pre, 16, 1, 1, 0, 1, 1, len(name_tbl))
    struct.pack_into("<3I", pre, 28, len(strs), 0, len(objs))
    return bytes(pre + strs + objs + body)


@contextlib.contextmanager
def _gui_test_server(prefs_dir: Path | None = None):
    """Start an isolated split_mod_gui HTTP server with _prefs_path redirected to a temp dir."""
    import threading
    import urllib.request
    import split_mod_gui

    tmp_ctx = tempfile.TemporaryDirectory() if prefs_dir is None else None
    pdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(prefs_dir)
    orig_prefs_path = split_mod_gui._prefs_path
    split_mod_gui._prefs_path = lambda: pdir / "test_gui_prefs.json"
    server, job = split_mod_gui.create_server("127.0.0.1", 0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base_url = f"http://127.0.0.1:{port}"
    try:
        yield base_url, opener, job, server
    finally:
        split_mod_gui._prefs_path = orig_prefs_path
        server.shutdown()
        server.server_close()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _gui_post_json(opener, url: str, data: dict, timeout: int = 10) -> tuple[int, dict]:
    import json
    import urllib.request

    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _gui_get_json(opener, url: str, timeout: int = 5) -> tuple[int, dict]:
    import json

    with opener.open(url, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


__all__ = [n for n in dir() if not n.startswith("__")]
