"""Binary archive I/O (CAS, LZ4, .fbmod, .fbproject) and ModReaderFactory."""
from __future__ import annotations

import subprocess

import tempfile

import hashlib
import os
import re
import struct
import uuid
import zlib
from pathlib import Path
from typing import Callable, Protocol

try:
    import lz4.block as _lz4_block
except ImportError:
    _lz4_block = None

from .constants import (
    KIND_CODE,
    KIND_NAMES,
    STREAM_CHUNK,
    _FBPROJECT_MAGIC,
    _FBPROJECT_PATH_RE,
)


class ModArchiveReader(Protocol):
    """Unified read-only interface for Frosty mod containers (.fbmod / .fbproject)."""

    path: Path
    records: list[dict]
    details: dict

    def read_stored(self, rec: dict) -> bytes: ...
    def read_unpacked(self, rec: dict) -> bytes: ...


class ModReaderFactory:
    """Registry-backed Factory for opening Frosty mod archives by extension."""

    _registry: dict[str, Callable[[Path], ModArchiveReader]] = {}

    @classmethod
    def register(cls, suffix: str, reader_cls: Callable[[Path], ModArchiveReader]) -> None:
        cls._registry[suffix.lower()] = reader_cls

    @classmethod
    def open(cls, path: Path | str) -> ModArchiveReader:
        p = Path(path)
        if p.is_dir():
            from .moddata_reader import ModDataReader, is_moddata_dir
            if is_moddata_dir(p):
                return ModDataReader(p)
        reader_cls = cls._registry.get(p.suffix.lower())
        if reader_cls is None:
            supported = ", ".join(sorted(cls._registry))
            raise ValueError(f"Unsupported mod container extension {p.suffix!r} (supported: {supported}, or ModData profile dir)")
        return reader_cls(p)

    @classmethod
    def supported_suffixes(cls) -> tuple[str, ...]:
        return tuple(sorted(cls._registry))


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


BF1_STOCK_HEAD = 1386013


def default_frosty_embed_specs() -> list[dict]:
    """Return the 5 mandatory Frosty v5 embed placeholder records (Icon + Screenshot0..3).

    FrostyModManager's ``FrostyMod`` constructor unconditionally parses
    ``Resources[0..4]`` as Icon and Screenshot0..3 via ``BitmapDecoder`` when
    ``ResourceIndex >= 0``.  Omitting these 5 records causes FMM to feed the
    first asset payload (chunk/EBX/RES) into ``BitmapDecoder`` and crash on
    startup with ``AggregateException`` -> ``NotSupportedException``.
    Omitting ``payload_bytes``/``payload_slice`` writes ``ResourceIndex = -1``,
    matching Frosty Editor's native empty icon/screenshot slots.
    """
    return [
        {
            "kind": "embed",
            "name": name,
            "size": 0,
            "flags": 0,
            "handler": 0,
            "user_data": "",
            "bundles": (),
            "extra_bytes": b"",
        }
        for name in ("Icon", "Screenshot0", "Screenshot1", "Screenshot2", "Screenshot3")
    ]


def extract_source_mod_embeds(source_reader: object | None) -> list[dict]:
    """Copy Frosty v5 embed records (Icon + Screenshot0..3) from ``source_reader``.

    Falls back to ``default_frosty_embed_specs()`` when ``source_reader`` is None
    or contains no embed records.
    """
    if source_reader is None:
        return default_frosty_embed_specs()
    recs = getattr(source_reader, "records", None) or []
    src_path = str(getattr(source_reader, "path", "") or "")
    embeds: list[dict] = []
    for rec in recs:
        if rec.get("kind") != "embed":
            continue
        spec: dict = {
            "kind": "embed",
            "name": rec["name"],
            "size": rec["size"],
            "flags": rec["flags"],
            "handler": rec["handler"],
            "user_data": rec["user_data"],
            "bundles": rec["bundles"],
            "extra_bytes": rec["extra_bytes"],
        }
        if rec.get("index", -1) >= 0 and src_path:
            spec["payload_slice"] = (src_path, rec["file_offset"], rec["stored_size"], rec["sha1"])
        embeds.append(spec)
    return embeds if embeds else default_frosty_embed_specs()


def build_derived_mod_details(
    source_reader: object | None,
    *,
    title: str = "",
    title_suffix: str = "(Standalone)",
    fallback_title: str = "",
    default_author: str = "BF1WeaponBase",
    default_category: str = "Weapons",
    default_version: str = "1.0",
    default_description: str = "",
    author: str = "",
    category: str = "",
    version: str = "",
    description: str = "",
    extra_description: str = "",
    sanitize_title_fn: object | None = None,
) -> list[str]:
    """Build Frosty v5 6-element ``details`` preserving original mod metadata.

    Preserves the source mod's original Title (appending ``title_suffix`` when not
    already present), Author, Category, Version, Description, and Link field.
    """
    src_details = list(getattr(source_reader, "details", None) or [])
    while len(src_details) < 6:
        src_details.append("")

    orig_title = (src_details[0] or "").strip()
    orig_author = (src_details[1] or "").strip()
    orig_category = (src_details[2] or "").strip()
    orig_version = (src_details[3] or "").strip()
    orig_desc = (src_details[4] or "").strip()
    orig_link = (src_details[5] or "").strip()

    explicit_title = (title or "").strip()
    suffix = (title_suffix or "").strip()
    if orig_title:
        if suffix and suffix.casefold() not in orig_title.casefold():
            mod_title = f"{orig_title} {suffix}"
        else:
            mod_title = orig_title
    else:
        mod_title = (fallback_title or "").strip() or explicit_title
        if suffix and mod_title and suffix.casefold() not in mod_title.casefold():
            mod_title = f"{mod_title} {suffix}"

    if sanitize_title_fn is not None and callable(sanitize_title_fn):
        mod_title = str(sanitize_title_fn(mod_title))

    mod_author = (author or "").strip() or orig_author or default_author
    mod_category = (category or "").strip() or orig_category or default_category
    mod_version = (version or "").strip() or orig_version or default_version

    if description:
        mod_desc = description.strip()
    elif orig_desc:
        mod_desc = f"{orig_desc}\n\n{extra_description.strip()}" if extra_description.strip() else orig_desc
    else:
        mod_desc = extra_description.strip() or default_description

    return [mod_title, mod_author, mod_category, mod_version, mod_desc, orig_link]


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


def list_input_files(folder: Path, recursive: bool = False) -> list[dict]:
    """List .fbmod, .fbproject, and compiled ModData profile directories inside folder."""
    from .moddata_reader import is_moddata_dir
    root = Path(folder)
    if not root.exists():
        return []
    matches: list[Path] = []
    if is_moddata_dir(root):
        matches.append(root)
    else:
        for child in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
            if child.is_dir() and is_moddata_dir(child):
                matches.append(child)
        it = root.rglob("*") if recursive else root.glob("*")
        for p in it:
            if p.is_file() and p.suffix.casefold() in (".fbmod", ".fbproject"):
                matches.append(p)
    matches.sort(key=lambda p: (str(p.relative_to(root)) if p != root else p.name).casefold())
    out: list[dict] = []
    for p in matches:
        is_md = p.is_dir()
        ext = p.suffix.casefold()
        ftype = "moddata" if is_md else ("fbproject" if ext == ".fbproject" else "fbmod")
        rel = p.name if p == root else str(p.relative_to(root))
        title = ""
        version = ""
        size = 0
        try:
            rdr = _open_input_reader(p)
            title = (rdr.details[0] or "").strip()
            version = (rdr.details[3] or "").strip()
            if is_md:
                size = sum(int(r.get("stored_size", 0) or 0) for r in rdr.records)
            else:
                size = p.stat().st_size
        except Exception:
            if not is_md:
                try:
                    size = p.stat().st_size
                except OSError:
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



ModReaderFactory.register(".fbmod", FbmodReader)
ModReaderFactory.register(".fbproject", FbprojectReader)


def record_source_path(rdr: ModArchiveReader, rec: dict) -> str:
    """Return the backing file path for a record payload (supports ModData per-CAS paths)."""
    return str(rec.get("cas_path") or rdr.path)


def _open_input_reader(path: Path) -> ModArchiveReader:
    return ModReaderFactory.open(path)
