"""Pure-Python lossless codecs for Frostbite 3 (BF1) DbObject (.toc/.sb) and CAS catalog (cas.cat) files."""
from __future__ import annotations

from dataclasses import dataclass, field
import struct
from typing import Any, Iterator

FROSTBITE_SIG_MAGIC = b"\x00\xd1\xce\x01"
FROSTBITE_SIG_SIZE = 556
CAT_MAGIC = b"NyanNyanNyanNyan"


def strip_frostbite_sig(data: bytes) -> bytes:
    """Strip the 556-byte 0x00D1CE01 signature header when present."""
    if len(data) >= FROSTBITE_SIG_SIZE and data[:4] == FROSTBITE_SIG_MAGIC:
        return data[FROSTBITE_SIG_SIZE:]
    return data


def wrap_frostbite_sig(payload: bytes) -> bytes:
    """Prepend an unsigned 556-byte 0x00D1CE01 header accepted by BF1 offline."""
    return FROSTBITE_SIG_MAGIC + b"\x00" * (FROSTBITE_SIG_SIZE - 4) + payload


# ---------------------------------------------------------------------------
# Lossless typed wrappers for Frostbite DbObject
# ---------------------------------------------------------------------------

class DbInt32(int):
    pass


class DbInt64(int):
    pass


class DbFloat32(float):
    pass


class DbFloat64(float):
    pass


class DbGuid(bytes):
    def __new__(cls, raw: bytes) -> "DbGuid":
        if len(raw) != 16:
            raise ValueError(f"DbGuid requires 16 bytes, got {len(raw)}")
        return super().__new__(cls, raw)


class DbSha1(bytes):
    def __new__(cls, raw: bytes) -> "DbSha1":
        if len(raw) != 20:
            raise ValueError(f"DbSha1 requires 20 bytes, got {len(raw)}")
        return super().__new__(cls, raw)


class DbList(list):
    """Ordered Frostbite DbObject list (tag 0x01)."""


class DbObject:
    """Ordered key-value Frostbite DbObject dictionary (tag 0x02)."""

    __slots__ = ("items_list",)

    def __init__(self, items: list[tuple[str, Any]] | None = None) -> None:
        self.items_list: list[tuple[str, Any]] = list(items) if items else []

    def get(self, key: str, default: Any = None) -> Any:
        for k, v in self.items_list:
            if k == key:
                return v
        return default

    def __getitem__(self, key: str) -> Any:
        for k, v in self.items_list:
            if k == key:
                return v
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return any(k == key for k, _ in self.items_list)

    def set(self, key: str, value: Any) -> None:
        for i, (k, _) in enumerate(self.items_list):
            if k == key:
                self.items_list[i] = (key, value)
                return
        self.items_list.append((key, value))

    def keys(self) -> list[str]:
        return [k for k, _ in self.items_list]

    def __iter__(self) -> Iterator[tuple[str, Any]]:
        return iter(self.items_list)

    def __len__(self) -> int:
        return len(self.items_list)

    def __repr__(self) -> str:
        return f"DbObject({self.items_list!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DbObject):
            return False
        return self.items_list == other.items_list


# ---------------------------------------------------------------------------
# LEB128 helpers
# ---------------------------------------------------------------------------

def _read_7bit(buf: bytes | memoryview, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("Truncated LEB128 integer in DbObject")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 63:
            raise ValueError("LEB128 integer overflow in DbObject")


def _write_7bit(val: int) -> bytes:
    if val < 0:
        raise ValueError(f"LEB128 requires non-negative int, got {val}")
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


# ---------------------------------------------------------------------------
# DbObject reader / writer
# ---------------------------------------------------------------------------

_TAG_END = 0x00
_TAG_LIST = 0x01
_TAG_OBJECT = 0x02
_TAG_BOOL = 0x06
_TAG_STRING = 0x07
_TAG_INT32 = 0x08
_TAG_INT64 = 0x09
_TAG_FLOAT32 = 0x0B
_TAG_FLOAT64 = 0x0C
_TAG_GUID = 0x0F
_TAG_SHA1 = 0x10
_TAG_BYTES = 0x13
_FLAG_UNNAMED = 0x80


def _read_db_value(buf: memoryview, pos: int, tag: int) -> tuple[Any, int]:
    base = tag & 0x1F
    if base == _TAG_LIST:
        size, pos = _read_7bit(buf, pos)
        end = pos + size
        if end > len(buf):
            raise ValueError("Truncated DbList")
        lst = DbList()
        while pos < end:
            sub_tag = buf[pos]
            pos += 1
            if sub_tag == _TAG_END:
                break
            if not (sub_tag & _FLAG_UNNAMED):
                nul = bytes(buf[pos:end]).find(b"\x00")
                if nul < 0:
                    raise ValueError("Unterminated key inside DbList")
                pos += nul + 1
            val, pos = _read_db_value(buf, pos, sub_tag)
            lst.append(val)
        return lst, end
    if base == _TAG_OBJECT:
        size, pos = _read_7bit(buf, pos)
        end = pos + size
        if end > len(buf):
            raise ValueError("Truncated DbObject")
        items: list[tuple[str, Any]] = []
        while pos < end:
            sub_tag = buf[pos]
            pos += 1
            if sub_tag == _TAG_END:
                break
            if sub_tag & _FLAG_UNNAMED:
                key = ""
            else:
                nul = bytes(buf[pos:end]).find(b"\x00")
                if nul < 0:
                    raise ValueError("Unterminated key inside DbObject")
                key = bytes(buf[pos : pos + nul]).decode("utf-8", errors="replace")
                pos += nul + 1
            val, pos = _read_db_value(buf, pos, sub_tag)
            items.append((key, val))
        return DbObject(items), end
    if base == _TAG_BOOL:
        if pos + 1 > len(buf):
            raise ValueError("Truncated DbBool")
        return bool(buf[pos]), pos + 1
    if base == _TAG_STRING:
        slen, pos = _read_7bit(buf, pos)
        if pos + slen > len(buf):
            raise ValueError("Truncated DbString")
        raw = bytes(buf[pos : pos + slen])
        if raw.endswith(b"\x00"):
            raw = raw[:-1]
        return raw.decode("utf-8", errors="replace"), pos + slen
    if base == _TAG_INT32:
        if pos + 4 > len(buf):
            raise ValueError("Truncated DbInt32")
        return DbInt32(struct.unpack_from("<i", buf, pos)[0]), pos + 4
    if base == _TAG_INT64:
        if pos + 8 > len(buf):
            raise ValueError("Truncated DbInt64")
        return DbInt64(struct.unpack_from("<q", buf, pos)[0]), pos + 8
    if base == _TAG_FLOAT32:
        if pos + 4 > len(buf):
            raise ValueError("Truncated DbFloat32")
        return DbFloat32(struct.unpack_from("<f", buf, pos)[0]), pos + 4
    if base == _TAG_FLOAT64:
        if pos + 8 > len(buf):
            raise ValueError("Truncated DbFloat64")
        return DbFloat64(struct.unpack_from("<d", buf, pos)[0]), pos + 8
    if base == _TAG_GUID:
        if pos + 16 > len(buf):
            raise ValueError("Truncated DbGuid")
        return DbGuid(bytes(buf[pos : pos + 16])), pos + 16
    if base == _TAG_SHA1:
        if pos + 20 > len(buf):
            raise ValueError("Truncated DbSha1")
        return DbSha1(bytes(buf[pos : pos + 20])), pos + 20
    if base == _TAG_BYTES:
        blen, pos = _read_7bit(buf, pos)
        if pos + blen > len(buf):
            raise ValueError("Truncated DbBytes")
        return bytes(buf[pos : pos + blen]), pos + blen
    raise ValueError(f"Unsupported Frostbite DbObject tag: 0x{tag:02x} at offset {pos - 1}")


def read_db_object(data: bytes, offset: int = 0) -> tuple[Any, int]:
    """Decode one Frostbite DbObject (or DbList) starting at offset."""
    view = memoryview(data)
    if offset >= len(view):
        raise ValueError("Empty DbObject buffer")
    tag = view[offset]
    return _read_db_value(view, offset + 1, tag)


def _encode_db_value(val: Any, name: str | None) -> bytes:
    if isinstance(val, DbList):
        body = bytearray()
        for item in val:
            body.extend(_encode_db_value(item, None))
        body.append(_TAG_END)
        tag = _TAG_LIST
        payload = _write_7bit(len(body)) + bytes(body)
    elif isinstance(val, DbObject):
        body = bytearray()
        for k, v in val.items_list:
            body.extend(_encode_db_value(v, k))
        body.append(_TAG_END)
        tag = _TAG_OBJECT
        payload = _write_7bit(len(body)) + bytes(body)
    elif isinstance(val, bool):
        tag = _TAG_BOOL
        payload = b"\x01" if val else b"\x00"
    elif isinstance(val, str):
        raw = val.encode("utf-8") + b"\x00"
        tag = _TAG_STRING
        payload = _write_7bit(len(raw)) + raw
    elif isinstance(val, DbInt32):
        tag = _TAG_INT32
        payload = struct.pack("<i", int(val))
    elif isinstance(val, DbInt64):
        tag = _TAG_INT64
        payload = struct.pack("<q", int(val))
    elif isinstance(val, int):
        if -0x80000000 <= val <= 0x7FFFFFFF:
            tag = _TAG_INT32
            payload = struct.pack("<i", val)
        else:
            tag = _TAG_INT64
            payload = struct.pack("<q", val)
    elif isinstance(val, DbFloat32):
        tag = _TAG_FLOAT32
        payload = struct.pack("<f", float(val))
    elif isinstance(val, (DbFloat64, float)):
        tag = _TAG_FLOAT64
        payload = struct.pack("<d", float(val))
    elif isinstance(val, DbGuid):
        tag = _TAG_GUID
        payload = bytes(val)
    elif isinstance(val, DbSha1):
        tag = _TAG_SHA1
        payload = bytes(val)
    elif isinstance(val, (bytes, bytearray)):
        raw = bytes(val)
        tag = _TAG_BYTES
        payload = _write_7bit(len(raw)) + raw
    else:
        raise TypeError(f"Unsupported DbObject value type: {type(val).__name__}")

    if name is None:
        return bytes([tag | _FLAG_UNNAMED]) + payload
    return bytes([tag]) + name.encode("utf-8") + b"\x00" + payload


def write_db_object(obj: Any) -> bytes:
    """Serialize a root DbObject/DbList losslessly to bytes."""
    return _encode_db_value(obj, None)


def write_sb_with_offsets(bundles: DbList) -> tuple[bytes, list[tuple[str, int, int]]]:
    """Serialize a SuperBundle {'bundles': [...]} and return exact (path, offset, size) per bundle."""
    list_body = bytearray()
    offsets: list[tuple[str, int, int]] = []
    # Root is unnamed DbObject containing key 'bundles' (DbList).
    # We compute prefix size once we know list_body's encoded length.
    rel_entries: list[tuple[str, int, int]] = []
    for item in bundles:
        start = len(list_body)
        raw = _encode_db_value(item, None)
        list_body.extend(raw)
        bpath = str(item.get("path", "")) if isinstance(item, DbObject) else ""
        rel_entries.append((bpath, start, len(raw)))
    list_body.append(_TAG_END)

    list_bytes = bytes([_TAG_LIST]) + b"bundles\x00" + _write_7bit(len(list_body)) + bytes(list_body)
    obj_body = list_bytes + bytes([_TAG_END])
    root_hdr = bytes([_TAG_OBJECT | _FLAG_UNNAMED]) + _write_7bit(len(obj_body))
    prefix_len = len(root_hdr) + len(b"\x01bundles\x00") + len(_write_7bit(len(list_body)))
    for bpath, rel_start, size in rel_entries:
        offsets.append((bpath, prefix_len + rel_start, size))
    return root_hdr + obj_body, offsets


# ---------------------------------------------------------------------------
# CAS catalog (cas.cat / NyanNyanNyanNyan) reader / writer
# ---------------------------------------------------------------------------

@dataclass
class CatEntry:
    sha1: bytes
    offset: int
    size: int
    logical_offset: int
    cas_index: int


@dataclass
class CatPatchEntry:
    sha1: bytes
    base_sha1: bytes
    delta_sha1: bytes


@dataclass
class CatFile:
    entries: list[CatEntry] = field(default_factory=list)
    patches: list[CatPatchEntry] = field(default_factory=list)
    trailing: bytes = b""

    @property
    def by_sha1(self) -> dict[bytes, CatEntry]:
        return {e.sha1: e for e in self.entries}


def read_cat(data: bytes) -> CatFile:
    """Parse a BF1 Frostbite v2 cas.cat file (with or without 556B 00D1CE01 header)."""
    body = strip_frostbite_sig(data)
    if len(body) < 24 or body[:16] != CAT_MAGIC:
        raise ValueError("Invalid Frostbite cas.cat magic (expected NyanNyanNyanNyan)")
    res_count, patch_count = struct.unpack_from("<2I", body, 16)
    pos = 24
    need = pos + res_count * 36 + patch_count * 60
    if need > len(body):
        raise ValueError(f"Truncated cas.cat: need {need} bytes, got {len(body)}")
    entries: list[CatEntry] = []
    for _ in range(res_count):
        sha1, off, sz, loff, cidx = struct.unpack_from("<20s4I", body, pos)
        entries.append(CatEntry(sha1=sha1, offset=off, size=sz, logical_offset=loff, cas_index=cidx))
        pos += 36
    patches: list[CatPatchEntry] = []
    for _ in range(patch_count):
        sha1, base_sha1, delta_sha1 = struct.unpack_from("<20s20s20s", body, pos)
        patches.append(CatPatchEntry(sha1=sha1, base_sha1=base_sha1, delta_sha1=delta_sha1))
        pos += 60
    return CatFile(entries=entries, patches=patches, trailing=body[pos:])


def write_cat(cat: CatFile, signed_header: bool = True) -> bytes:
    """Serialize a BF1 Frostbite v2 cas.cat file losslessly."""
    out = bytearray(CAT_MAGIC)
    out.extend(struct.pack("<2I", len(cat.entries), len(cat.patches)))
    for e in cat.entries:
        if len(e.sha1) != 20:
            raise ValueError(f"CatEntry sha1 must be 20 bytes, got {len(e.sha1)}")
        out.extend(struct.pack("<20s4I", e.sha1, e.offset, e.size, e.logical_offset, e.cas_index))
    for p in cat.patches:
        out.extend(struct.pack("<20s20s20s", p.sha1, p.base_sha1, p.delta_sha1))
    if cat.trailing:
        out.extend(cat.trailing)
    payload = bytes(out)
    return wrap_frostbite_sig(payload) if signed_header else payload
