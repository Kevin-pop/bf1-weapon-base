"""Read-only ModArchiveReader adapter for compiled Frostbite ModData/<Profile> directories."""
from __future__ import annotations

import hashlib
import json
import os
import struct
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .binary_io import decode_cas
from .frostbite_db import (
    DbList,
    DbObject,
    read_cat,
    read_db_object,
    strip_frostbite_sig,
)


def is_moddata_dir(path: Path | str) -> bool:
    """Return True when path looks like a compiled Frostbite ModData/<Profile> folder."""
    p = Path(path)
    return (
        p.is_dir()
        and (p / "Patch" / "layout.toc").is_file()
        and (p / "Patch" / "win32").is_dir()
    )


def _resolve_game_dir(profile_dir: Path, game_dir: Path | None) -> Path:
    if game_dir is not None:
        g = Path(game_dir)
        if not (g / "Patch" / "win32").is_dir():
            raise FileNotFoundError(f"游戏目录缺少 Patch\\win32：{g}")
        return g
    # Standard layout: <game_dir>\ModData\<Profile>
    if profile_dir.parent.name.casefold() == "moddata":
        cand = profile_dir.parent.parent
        if (cand / "Patch" / "win32").is_dir():
            return cand
    # Symlink fallback: <Profile>\Data -> <game_dir>\Data
    data_link = profile_dir / "Data"
    if data_link.exists():
        try:
            resolved = data_link.resolve(strict=True)
            cand = resolved.parent
            if (cand / "Patch" / "win32").is_dir():
                return cand
        except OSError:
            pass
    raise FileNotFoundError(f"无法定位原版游戏目录（未找到 Patch\\win32）：{profile_dir}")


def _index_cas_catalogs(patch_dir: Path) -> dict[bytes, tuple[str, int, int]]:
    """Map sha1 -> (cas_path_str, offset, stored_size) across all cas.cat files under patch_dir."""
    cas_map: dict[bytes, tuple[str, int, int]] = {}
    if not patch_dir.is_dir():
        return cas_map
    for cat_p in sorted(patch_dir.rglob("cas.cat")):
        try:
            cat = read_cat(cat_p.read_bytes())
        except Exception:
            continue
        parent = cat_p.parent
        for e in cat.entries:
            if e.sha1 in cas_map:
                continue
            cas_p = parent / f"cas_{e.cas_index:02d}.cas"
            if cas_p.is_file():
                cas_map[e.sha1] = (str(cas_p), e.offset, e.size)
    return cas_map


def _bundle_entry_key(kind: str, entry: DbObject) -> str:
    if kind == "chunk":
        g = entry.get("id")
        if isinstance(g, (bytes, bytearray)) and len(g) == 16:
            return str(uuid.UUID(bytes_le=bytes(g))).casefold()
        return str(g or "").casefold()
    return str(entry.get("name", "")).casefold()


def _parse_sb_bundles(sb_path: Path) -> dict[str, dict[str, dict[str, DbObject]]]:
    """Return {bundle_path_lower: {'ebx': {name_l: obj}, 'res': {name_l: obj}, 'chunks': {guid_l: obj}}}."""
    root, _ = read_db_object(sb_path.read_bytes())
    out: dict[str, dict[str, dict[str, DbObject]]] = {}
    if not isinstance(root, DbObject):
        return out
    bundles = root.get("bundles")
    if not isinstance(bundles, DbList):
        return out
    for b in bundles:
        if not isinstance(b, DbObject):
            continue
        bpath = str(b.get("path", "")).casefold()
        bucket: dict[str, dict[str, DbObject]] = {"ebx": {}, "res": {}, "chunks": {}}
        for list_key, norm_key in (("ebx", "ebx"), ("res", "res"), ("chunks", "chunk")):
            items = b.get(list_key)
            if not isinstance(items, DbList):
                continue
            for it in items:
                if not isinstance(it, DbObject):
                    continue
                k = _bundle_entry_key(norm_key, it)
                if k:
                    bucket[list_key][k] = it
        out[bpath] = bucket
    return out


def _parse_chunks0_toc(toc_path: Path) -> dict[str, DbObject]:
    """Return {chunk_guid_lower: DbObject} from a BF1 chunks0.toc file."""
    body = strip_frostbite_sig(toc_path.read_bytes())
    root, _ = read_db_object(body)
    out: dict[str, DbObject] = {}
    if not isinstance(root, DbObject):
        return out
    chunks = root.get("chunks")
    if not isinstance(chunks, DbList):
        return out
    for it in chunks:
        if not isinstance(it, DbObject):
            continue
        k = _bundle_entry_key("chunk", it)
        if k:
            out[k] = it
    return out


def _read_mods_json_details(profile_dir: Path) -> list[str]:
    mj = profile_dir / "Patch" / "mods.json"
    title = profile_dir.name
    author = "ModData"
    category = "Profile"
    version = ""
    desc = f"Compiled ModData profile: {profile_dir.name}"
    if mj.is_file():
        try:
            items = json.loads(mj.read_text(encoding="utf-8", errors="replace"))
            if isinstance(items, list) and items:
                names = [str(it.get("name", "")).strip() for it in items if isinstance(it, dict) and it.get("name")]
                versions = [str(it.get("version", "")).strip() for it in items if isinstance(it, dict) and it.get("version")]
                if names:
                    desc = "Includes: " + ", ".join(names)
                if versions:
                    version = versions[0]
                if len(items) == 1 and names:
                    title = names[0]
                    category = str(items[0].get("category", "Profile") or "Profile")
        except Exception:
            pass
    return [title, author, category, version, desc, ""]


def _cache_file_for(profile_dir: Path) -> Path:
    lt = profile_dir / "Patch" / "layout.toc"
    mj = profile_dir / "Patch" / "mods.json"
    lt_st = lt.stat()
    mj_sig = f"{mj.stat().st_size}:{mj.stat().st_mtime_ns}" if mj.is_file() else "none"
    key = f"{profile_dir.resolve()}|{lt_st.st_size}:{lt_st.st_mtime_ns}|{mj_sig}"
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    cache_dir = Path(tempfile.gettempdir()) / "bf1_weapon_base_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"moddata_{h}.json"


class ModDataReader:
    """Read-only diff reader exposing a compiled ModData/<Profile> folder as ModArchiveReader records."""

    def __init__(self, path: Path | str, game_dir: Path | None = None, use_cache: bool = True) -> None:
        self.path = Path(path)
        if not is_moddata_dir(self.path):
            raise ValueError(f"Not a valid Frostbite ModData profile directory: {self.path}")
        self.game_dir = _resolve_game_dir(self.path, game_dir)
        self.profile = "bf1"
        self.head = 1386013
        self.details = _read_mods_json_details(self.path)
        self.records: list[dict[str, Any]] = []
        self.parse_warning = ""

        cache_path = _cache_file_for(self.path)
        if use_cache and cache_path.is_file():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                recs = []
                for item in cached.get("records", []):
                    rec = dict(item)
                    rec["sha1"] = bytes.fromhex(rec["sha1"]) if rec.get("sha1") else b""
                    rec["extra_bytes"] = bytes.fromhex(rec["extra_bytes"]) if rec.get("extra_bytes") else b""
                    rec["bundles"] = tuple(rec.get("bundles", ()))
                    recs.append(rec)
                self.records = recs
                self.details = cached.get("details", self.details)
                return
            except Exception:
                pass

        self._build_diff_records()
        if use_cache:
            try:
                ser = []
                for r in self.records:
                    item = dict(r)
                    item["sha1"] = r["sha1"].hex() if r.get("sha1") else ""
                    item["extra_bytes"] = r["extra_bytes"].hex() if r.get("extra_bytes") else ""
                    item["bundles"] = list(r.get("bundles", ()))
                    ser.append(item)
                tmp = cache_path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps({"details": self.details, "records": ser}, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(tmp, cache_path)
            except Exception:
                pass

    def _build_diff_records(self) -> None:
        mod_patch = self.path / "Patch"
        stock_patch = self.game_dir / "Patch"

        cas_map = _index_cas_catalogs(mod_patch)
        stock_cas_map = _index_cas_catalogs(stock_patch)
        for sha1, loc in stock_cas_map.items():
            cas_map.setdefault(sha1, loc)

        # Assign synthetic integer bundle IDs for changed bundles
        bundle_ids: dict[str, int] = {}

        def _bid(bpath_l: str) -> int:
            if bpath_l not in bundle_ids:
                bundle_ids[bpath_l] = len(bundle_ids)
            return bundle_ids[bpath_l]

        merged: dict[tuple[str, str], dict[str, Any]] = {}
        bundle_sets: dict[tuple[str, str], set[int]] = {}

        def _upsert(kind: str, key_l: str, name_orig: str, obj: DbObject, is_new: bool, bid: int | None) -> None:
            sha1 = bytes(obj.get("sha1", b"") or b"")
            orig_size = int(obj.get("originalSize", 0) or 0)
            loc = cas_map.get(sha1)
            extra = b""
            res_type = 0
            res_rid = 0
            flags = 0x02 if kind == "chunk" else (0x08 if is_new else 0x00)
            if kind == "res":
                res_type = int(obj.get("resType", 0) or 0) & 0xFFFFFFFF
                res_rid = int(obj.get("resRid", 0) or 0) & 0xFFFFFFFFFFFFFFFF
                meta = bytes(obj.get("resMeta", b"") or b"")
                extra = struct.pack("<IQI", res_type, res_rid, len(meta)) + meta
            elif kind == "chunk":
                lo = int(obj.get("logicalOffset", 0) or 0) & 0xFFFFFFFF
                ls = int(obj.get("logicalSize", orig_size) or 0) & 0xFFFFFFFF
                h32 = int(obj.get("h32", 0) or 0) & 0xFFFFFFFF
                extra = struct.pack("<IIIIII", 0, 0, lo, ls, 0, h32)

            mk = (kind, key_l)
            if mk not in merged:
                rec: dict[str, Any] = {
                    "kind": kind,
                    "index": len(merged) if loc is not None else -1,
                    "name": name_orig,
                    "sha1": sha1,
                    "size": orig_size,
                    "flags": flags,
                    "handler": 0,
                    "user_data": "",
                    "file_offset": loc[1] if loc is not None else 0,
                    "stored_size": loc[2] if loc is not None else 0,
                    "cas_path": loc[0] if loc is not None else "",
                    "bundles": (),
                    "extra_bytes": extra,
                }
                if kind == "res":
                    rec["res_type"] = res_type
                    rec["res_rid"] = res_rid
                merged[mk] = rec
                bundle_sets[mk] = set()
            elif is_new:
                merged[mk]["flags"] |= 0x08
            if bid is not None:
                bundle_sets[mk].add(bid)

        mod_win32 = mod_patch / "win32"
        stock_win32 = stock_patch / "win32"

        # 1. Diff all *.sb files under Patch/win32
        for mod_sb in sorted(mod_win32.rglob("*.sb")):
            rel = mod_sb.relative_to(mod_win32)
            stock_sb = stock_win32 / rel
            if stock_sb.is_file() and mod_sb.stat().st_size == stock_sb.stat().st_size:
                if mod_sb.read_bytes() == stock_sb.read_bytes():
                    continue
            try:
                mod_bundles = _parse_sb_bundles(mod_sb)
            except Exception as exc:
                self.parse_warning = f"部分 SuperBundle 解析失败 ({rel}): {exc}"
                continue
            stock_bundles: dict[str, dict[str, dict[str, DbObject]]] = {}
            if stock_sb.is_file():
                try:
                    stock_bundles = _parse_sb_bundles(stock_sb)
                except Exception:
                    stock_bundles = {}

            for bpath_l, m_bucket in mod_bundles.items():
                s_bucket = stock_bundles.get(bpath_l, {"ebx": {}, "res": {}, "chunks": {}})
                bid: int | None = None
                for list_key, kind in (("ebx", "ebx"), ("res", "res"), ("chunks", "chunk")):
                    s_map = s_bucket[list_key]
                    for key_l, m_obj in m_bucket[list_key].items():
                        s_obj = s_map.get(key_l)
                        m_sha1 = bytes(m_obj.get("sha1", b"") or b"")
                        s_sha1 = bytes(s_obj.get("sha1", b"") or b"") if s_obj is not None else b""
                        if s_obj is not None and m_sha1 == s_sha1:
                            continue
                        if bid is None:
                            bid = _bid(bpath_l)
                        name_orig = key_l if kind == "chunk" else str(m_obj.get("name", key_l))
                        _upsert(kind, key_l, name_orig, m_obj, is_new=(s_obj is None), bid=bid)

        # 2. Diff global Patch/win32/chunks0.toc
        mod_c0 = mod_win32 / "chunks0.toc"
        stock_c0 = stock_win32 / "chunks0.toc"
        if mod_c0.is_file():
            try:
                m_chunks = _parse_chunks0_toc(mod_c0)
                s_chunks = _parse_chunks0_toc(stock_c0) if stock_c0.is_file() else {}
                for guid_l, m_obj in m_chunks.items():
                    s_obj = s_chunks.get(guid_l)
                    m_sha1 = bytes(m_obj.get("sha1", b"") or b"")
                    s_sha1 = bytes(s_obj.get("sha1", b"") or b"") if s_obj is not None else b""
                    if s_obj is not None and m_sha1 == s_sha1:
                        continue
                    _upsert("chunk", guid_l, guid_l, m_obj, is_new=(s_obj is None), bid=None)
            except Exception as exc:
                if not self.parse_warning:
                    self.parse_warning = f"chunks0.toc 解析失败: {exc}"

        records: list[dict[str, Any]] = []
        for mk, rec in merged.items():
            rec["bundles"] = tuple(sorted(bundle_sets[mk]))
            records.append(rec)
        self.records = records

    def read_stored(self, rec: dict[str, Any]) -> bytes:
        cas_path = rec.get("cas_path") or ""
        if not cas_path:
            raise FileNotFoundError(f"CAS payload not indexed for {rec.get('name')}")
        with open(cas_path, "rb") as f:
            f.seek(rec["file_offset"])
            data = f.read(rec["stored_size"])
        if len(data) != rec["stored_size"]:
            raise IOError(f"Truncated CAS payload for {rec.get('name')}")
        return data

    def read_unpacked(self, rec: dict[str, Any]) -> bytes:
        expected = rec["size"] if rec.get("kind") != "chunk" and rec.get("size", 0) > 0 else None
        return decode_cas(self.read_stored(rec), expected)
