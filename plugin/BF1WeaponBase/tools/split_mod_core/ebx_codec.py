"""Frosty EBX v2 binary parser, instance walker, base-asset lookup, and EbxBinaryBuilder."""
from __future__ import annotations

import functools
import struct
from pathlib import Path

from .constants import _EBX_ELEM_WIDTH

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


@functools.lru_cache(maxsize=8192)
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


def _ebx_inst_guid(ebx: dict, classes: list[dict], inst: tuple[int, int, str, int, int, bool]) -> bytes | None:
    _, cidx, _, fbase, _, is_exp = inst
    if not is_exp:
        return None
    align = max(classes[cidx]["align"], 1)
    guid_off = fbase - (16 if align != 4 else 8)
    if guid_off < 0 or guid_off + 16 > len(ebx["objs"]):
        return None
    return ebx["objs"][guid_off:guid_off + 16]


def _ebx_class_layout_sig(classes: list[dict], cidx: int) -> tuple | None:
    if cidx < 0 or cidx >= len(classes):
        return None
    c = classes[cidx]
    fields_sig = []
    for fn, ft, fcls, fdo in c["fields"]:
        fcls_name = classes[fcls]["name"] if 0 <= fcls < len(classes) else fcls
        fields_sig.append((fn, ft, fcls_name, fdo))
    return (c["name"], c["sz"], c["align"], c["typ"], tuple(fields_sig))



class EbxBinaryBuilder:
    """Builder for assembling Frosty EBX v2 binaries with guaranteed 16-byte section alignment.

    Starts from a Frosty-serialized base EBX (preserving its type descriptors, field table,
    strings table, and file GUID) and provides safe, high-level operations to:
      - deduplicate and append external imports (`add_import`),
      - append 4-byte count-prefixed, 16-byte aligned arrays (`append_array`),
      - append new internal instances with Frosty v2 alignment (`append_instance`),
      - assemble and self-validate the final EBX v2 binary (`build`).
    """

    def __init__(self, base_ebx: dict, base_classes: list[dict], base_insts: list[tuple[int, int, str, int, int, bool]]):
        self.base = base_ebx
        self.classes = base_classes
        self.base_insts = base_insts
        self.cls_by_name: dict[str, int] = {c["name"]: i for i, c in enumerate(base_classes)}
        self.array_cls_by_elem: dict[tuple[int, str], int] = {}
        for ci, c in enumerate(base_classes):
            if c["name"] == "array" and len(c["fields"]) == 1:
                _, eft, efcls, _ = c["fields"][0]
                et = (eft >> 4) & 31
                ename = base_classes[efcls]["name"] if 0 <= efcls < len(base_classes) else ""
                self.array_cls_by_elem.setdefault((et, ename), ci)

        self.imports: list[bytes] = list(base_ebx["imports"])
        self.import_index: dict[bytes, int] = {imp: i for i, imp in enumerate(self.imports)}

        # Truncate base objs right after the last instance so appended instances align cleanly
        last_inst = base_insts[-1]
        last_end = last_inst[3] + last_inst[4]
        self.objs = bytearray(base_ebx["objs"][:last_end])
        self.body = bytearray(base_ebx["body"])
        self.arrays: list[tuple[int, int, int]] = list(base_ebx["arrays"])
        self.repeats: list[tuple[int, int]] = [
            struct.unpack_from("<HH", base_ebx["raw"], base_ebx["inst_at"] + r * 4)
            for r in range(base_ebx["rep"])
        ]
        self.instance_count = len(base_insts)

    def add_import(self, imp32: bytes) -> int:
        idx = self.import_index.get(imp32)
        if idx is None:
            idx = len(self.imports)
            self.import_index[imp32] = idx
            self.imports.append(imp32)
        return idx

    def append_array(self, acls: int, count: int, payload: bytes) -> int:
        """Append a 4-byte count-prefixed, 16-byte aligned array to body and return its array index."""
        if count == 0:
            return 0
        pad = (16 - ((len(self.body) + 4) % 16)) % 16
        if pad:
            self.body.extend(b"\x00" * pad)
        self.body.extend(struct.pack("<I", count))
        ao = len(self.body)
        self.body.extend(payload)
        ai = len(self.arrays)
        self.arrays.append((ao, count, acls))
        return ai

    def append_internal_instance(self, b_cidx: int, payload: bytes) -> int:
        """Append one non-exported internal instance of class `b_cidx` and return its 1-based pointer."""
        bc = self.classes[b_cidx]
        align = max(bc["align"], 1)
        if len(self.objs) % align:
            self.objs.extend(b"\x00" * (align - (len(self.objs) % align)))
        if align != 4:
            self.objs.extend(b"\x00" * 8)
        self.objs.extend(payload)
        if self.repeats and self.repeats[-1][0] == b_cidx and len(self.repeats) > self.base["exp"]:
            self.repeats[-1] = (b_cidx, self.repeats[-1][1] + 1)
        else:
            self.repeats.append((b_cidx, 1))
        self.instance_count += 1
        return self.instance_count

    def build(self) -> bytes:
        """Finalize 16-byte alignments, pack the EBX v2 header, and validate via parse + walk."""
        objs_final = bytearray(self.objs)
        if len(objs_final) % 16:
            objs_final.extend(b"\x00" * (16 - (len(objs_final) % 16)))
        body_final = bytearray(self.body)
        if len(body_final) % 16:
            body_final.extend(b"\x00" * (16 - (len(body_final) % 16)))

        base_d0 = 64 + 32 * len(self.base["imports"])
        type_tables = self.base["raw"][base_d0:self.base["inst_at"]]
        imports_blob = b"".join(self.imports)
        repeats_blob = b"".join(struct.pack("<HH", ci, cnt) for ci, cnt in self.repeats)
        inst_at_new = 64 + len(imports_blob) + len(type_tables)
        arr_at_new = (inst_at_new + len(repeats_blob) + 15) & ~15
        pad_rep_to_arr = b"\x00" * (arr_at_new - (inst_at_new + len(repeats_blob)))
        arrays_blob = b"".join(struct.pack("<III", ao, ac, acls) for ao, ac, acls in self.arrays)
        start_new = (arr_at_new + len(arrays_blob) + 15) & ~15
        pad_arr_to_start = b"\x00" * (start_new - (arr_at_new + len(arrays_blob)))

        strs_blob = self.base["strs"]
        size_new = len(strs_blob) + len(objs_final) + len(body_final)

        hdr = bytearray(self.base["raw"][:64])
        struct.pack_into("<I", hdr, 4, start_new)
        struct.pack_into("<I", hdr, 8, size_new)
        struct.pack_into("<I", hdr, 12, len(self.imports))
        struct.pack_into("<H", hdr, 16, len(self.repeats))
        struct.pack_into("<I", hdr, 28, len(strs_blob))
        struct.pack_into("<I", hdr, 32, len(self.arrays))
        struct.pack_into("<I", hdr, 36, len(objs_final))

        raw = (
            bytes(hdr)
            + imports_blob
            + type_tables
            + repeats_blob
            + pad_rep_to_arr
            + arrays_blob
            + pad_arr_to_start
            + strs_blob
            + bytes(objs_final)
            + bytes(body_final)
        )
        v_ebx = parse_ebx(raw)
        _, v_insts = walk_ebx_instances(v_ebx)
        if len(v_insts) != self.instance_count:
            raise ValueError(f"EBX instance count mismatch: expected {self.instance_count}, got {len(v_insts)}")
        return raw
