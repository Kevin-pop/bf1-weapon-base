"""Direct ModData-Plus builder supporting both (ModData + .fbmod) and dual-ModData overlays."""
from __future__ import annotations

import collections
import hashlib
import json
import os
import shutil
import struct
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .binary_io import ModReaderFactory, decode_cas, encode_cas
from .constants import H_ANT, H_FROSTY_LOC, H_MVDB, H_TABLE, H_TEX, H_TEXT
from .ebx_codec import find_base_ebx
from .ebx_merger import try_three_way_merge_ebx
from .frostbite_db import (
    CatEntry,
    CatFile,
    DbGuid,
    DbInt32,
    DbInt64,
    DbList,
    DbObject,
    DbSha1,
    read_cat,
    read_db_object,
    strip_frostbite_sig,
    wrap_frostbite_sig,
    write_cat,
    write_db_object,
    write_sb_with_offsets,
)
from .handler_materialize import (
    materialize_ant,
    materialize_ebx_table,
    materialize_loc,
    materialize_mvdb,
    materialize_tex_patch,
)
from .handlers import extract_loc_guids
from .moddata_reader import _resolve_game_dir, is_moddata_dir

PLUS_MANIFEST_NAME = ".bf1wb-plus.json"


def _sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        while True:
            buf = f.read(1 << 20)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            buf = f.read(1 << 20)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _link_dir(link_path: Path, target_dir: Path) -> None:
    try:
        os.symlink(str(target_dir), str(link_path), target_is_directory=True)
        return
    except OSError:
        pass
    # NTFS directory junction fallback (works without Developer Mode / admin rights)
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0 or not link_path.exists():
        raise OSError(f"无法创建 Data 目录链接 {link_path} -> {target_dir}: {res.stdout} {res.stderr}")


def _remove_link_or_dir(p: Path) -> None:
    """Remove a symlink/junction safely without traversing into its target."""
    if not p.exists() and not p.is_symlink():
        return
    if p.is_symlink():
        try:
            p.unlink()
            return
        except OSError:
            os.rmdir(p)
            return
    # Windows NTFS junction check: os.path.islink is False on older Python, detect ReparsePoint via lstat
    st = os.lstat(p)
    reparse = getattr(st, "st_file_attributes", 0) & 0x400
    if reparse:
        os.rmdir(p)
        return
    shutil.rmtree(p)


def _hardlink_tree(src_root: Path, dst_root: Path) -> None:
    """Hardlink all files from src_root into dst_root, falling back to copy on cross-volume/non-NTFS."""
    for dirpath, _dirnames, filenames in os.walk(src_root):
        rel = Path(dirpath).relative_to(src_root)
        target_dir = dst_root / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for fn in filenames:
            src_f = Path(dirpath) / fn
            dst_f = target_dir / fn
            try:
                os.link(src_f, dst_f)
            except OSError:
                shutil.copy2(src_f, dst_f)


def _replace_with_bytes(dst: Path, data: bytes) -> None:
    """Break any hardlink before writing so the source base profile is never mutated."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    dst.write_bytes(data)


def _find_default_cat_dir(patch_dir: Path) -> Path:
    """Pick the primary install-chunk directory holding cas.cat in patch_dir."""
    cats = sorted(patch_dir.rglob("cas.cat"))
    if not cats:
        raise FileNotFoundError(f"基底 ModData Patch 目录中未找到任何 cas.cat：{patch_dir}")
    # Prefer the directory with the highest total CAS size (typically the main patch chunk dir)
    best = max(
        cats,
        key=lambda c: sum(f.stat().st_size for f in c.parent.glob("cas_*.cas")),
    )
    return best.parent


class _CasWriter:
    """Incremental CAS shard appender backed by a single installChunk cas.cat."""

    def __init__(self, cat_dir: Path, max_cas_bytes: int) -> None:
        self.cat_dir = cat_dir
        self.max_cas_bytes = max_cas_bytes
        self.cat_path = cat_dir / "cas.cat"
        self.cat: CatFile = read_cat(self.cat_path.read_bytes()) if self.cat_path.is_file() else CatFile()
        self.by_sha1: dict[bytes, CatEntry] = self.cat.by_sha1
        existing_indices = [
            int(p.stem.split("_")[1])
            for p in cat_dir.glob("cas_*.cas")
            if p.stem.split("_")[1].isdigit()
        ]
        self.next_index = (max(existing_indices) + 1) if existing_indices else 1
        self.cur_index: int | None = None
        self.cur_buf = bytearray()
        self.dirty = False

    def _flush_cur(self) -> None:
        if self.cur_index is None or not self.cur_buf:
            return
        out_p = self.cat_dir / f"cas_{self.cur_index:02d}.cas"
        _replace_with_bytes(out_p, bytes(self.cur_buf))
        self.cur_index = None
        self.cur_buf = bytearray()

    def put(self, stored_bytes: bytes) -> bytes:
        sha1 = hashlib.sha1(stored_bytes).digest()
        if sha1 in self.by_sha1:
            return sha1
        if self.cur_index is None or (len(self.cur_buf) > 0 and len(self.cur_buf) + len(stored_bytes) > self.max_cas_bytes):
            self._flush_cur()
            self.cur_index = self.next_index
            self.next_index += 1
        off = len(self.cur_buf)
        self.cur_buf.extend(stored_bytes)
        entry = CatEntry(sha1=sha1, offset=off, size=len(stored_bytes), logical_offset=0, cas_index=self.cur_index)
        self.cat.entries.append(entry)
        self.by_sha1[sha1] = entry
        self.dirty = True
        return sha1

    def commit(self) -> None:
        self._flush_cur()
        if self.dirty:
            _replace_with_bytes(self.cat_path, write_cat(self.cat, signed_header=True))


def _unpack_res_extra(extra: bytes) -> tuple[int, int, bytes]:
    if len(extra) >= 16:
        res_type, res_rid, mlen = struct.unpack_from("<IQI", extra, 0)
        meta = extra[16 : 16 + mlen]
        return res_type, res_rid, meta
    return 0, 0, b""


def _index_cas_locations(patch_dir: Path) -> dict[bytes, tuple[Path, int, int]]:
    out: dict[bytes, tuple[Path, int, int]] = {}
    for cat_p in sorted(patch_dir.rglob("cas.cat")):
        try:
            cat = read_cat(cat_p.read_bytes())
        except Exception:
            continue
        for e in cat.entries:
            if e.sha1 in out:
                continue
            cas_p = cat_p.parent / f"cas_{e.cas_index:02d}.cas"
            if cas_p.is_file():
                out[e.sha1] = (cas_p, e.offset, e.size)
    return out


def _read_cas_bytes(cas_locs: dict[bytes, tuple[Path, int, int]], sha1: bytes) -> bytes | None:
    loc = cas_locs.get(sha1)
    if loc is None:
        return None
    cas_p, off, sz = loc
    with cas_p.open("rb") as f:
        f.seek(off)
        raw = f.read(sz)
    return raw if len(raw) == sz else None


def _build_entry_dbobj(
    kind: str,
    name: str,
    sha1: bytes,
    orig_size: int,
    extra: bytes,
    res_type: int = 0,
    res_rid: int = 0,
) -> DbObject:
    if kind == "ebx":
        return DbObject([
            ("name", name),
            ("sha1", DbSha1(sha1)),
            ("originalSize", DbInt64(orig_size)),
        ])
    if kind == "res":
        rt, rr, meta = _unpack_res_extra(extra)
        rt = res_type or rt
        rr = res_rid or rr
        return DbObject([
            ("name", name),
            ("sha1", DbSha1(sha1)),
            ("originalSize", DbInt64(orig_size)),
            ("resType", DbInt32(rt if rt < 0x80000000 else rt - 0x100000000)),
            ("resRid", DbInt64(rr if rr < 0x8000000000000000 else rr - 0x10000000000000000)),
            ("resMeta", meta),
        ])
    # chunk
    g = uuid.UUID(name)
    return DbObject([
        ("id", DbGuid(g.bytes_le)),
        ("sha1", DbSha1(sha1)),
        ("logicalSize", DbInt32(orig_size if orig_size < 0x80000000 else orig_size - 0x100000000)),
    ])


def _overlay_mods_json_entries(overlay_path: Path, rdr: Any) -> list[dict[str, Any]]:
    if overlay_path.is_dir():
        mj = overlay_path / "Patch" / "mods.json"
        if mj.is_file():
            try:
                data = json.loads(mj.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, list):
                    return [dict(it) for it in data if isinstance(it, dict)]
            except Exception:
                pass
        return [{
            "name": overlay_path.name,
            "version": "",
            "file_name": overlay_path.name,
            "category": "ModData",
            "link": "",
        }]
    details = list(getattr(rdr, "details", ["", "", "", "", "", ""]))
    while len(details) < 6:
        details.append("")
    return [{
        "name": details[0] or overlay_path.stem,
        "version": details[3] or "",
        "file_name": overlay_path.name,
        "category": details[2] or "",
        "link": "",
    }]


def build_moddata_plus(
    base_profile: Path | str,
    overlays: list[Path | str],
    out_name: str | None = None,
    game_dir: Path | None = None,
    base_dir: Path | None = None,
    conflict_policy: str = "overlay_wins",
    max_cas_mb: int = 800,
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Build an atomic non-destructive ModData/<Base>-Plus combining base_profile with .fbmod and/or ModData overlays."""
    log = log_cb or (lambda _msg: None)
    base_p = Path(base_profile)
    if not is_moddata_dir(base_p):
        raise ValueError(f"基底目录不是有效的 ModData 方案：{base_p}")
    g_dir = _resolve_game_dir(base_p, game_dir)
    overlay_paths = [Path(p) for p in overlays]
    if not overlay_paths:
        raise ValueError("请至少添加一个附加 .fbmod 或 ModData 方案。")

    target_name = (out_name or f"{base_p.name}-Plus").strip()
    if not target_name or target_name.casefold() == base_p.name.casefold():
        raise ValueError(f"输出方案名不能与基底方案相同：{target_name!r}")
    out_profile = base_p.parent / target_name
    staging = base_p.parent / f"{target_name}.__staging__"
    if staging.exists() or staging.is_symlink():
        _remove_link_or_dir(staging)

    base_layout_sha1_before = _sha1_file(base_p / "Patch" / "layout.toc")
    max_cas_bytes = max(16, int(max_cas_mb)) * 1024 * 1024

    merged_ebx_count = 0
    overridden_conflicts: list[dict[str, str]] = []
    materialized_handlers: dict[str, int] = collections.Counter()
    written_assets: dict[bytes, tuple[str, str]] = {}  # sha1 -> (kind, name)
    bundleless_names: list[tuple[str, str]] = []

    log(f"准备构建 {target_name}（基底：{base_p.name}，叠加项：{len(overlay_paths)}）")
    staging.mkdir(parents=True, exist_ok=True)
    try:
        # 1. Link Data & hardlink Patch from base profile
        _link_dir(staging / "Data", g_dir / "Data")
        _hardlink_tree(base_p / "Patch", staging / "Patch")

        st_patch = staging / "Patch"
        st_win32 = st_patch / "win32"
        cas_writer = _CasWriter(_find_default_cat_dir(st_patch), max_cas_bytes)
        base_cas_locs = _index_cas_locations(base_p / "Patch")
        stock_cas_locs = _index_cas_locations(g_dir / "Patch")
        all_cas_locs = dict(base_cas_locs)
        for sha1, loc in stock_cas_locs.items():
            all_cas_locs.setdefault(sha1, loc)

        # 2. Load all SuperBundles into memory for lookup & incremental rewrite
        sb_docs: dict[Path, DbList] = {}
        # asset_key (kind, name_l) -> list of (sb_rel_path, bundle_idx, entry_idx)
        asset_locs: dict[tuple[str, str], list[tuple[Path, int, int]]] = collections.defaultdict(list)
        sb_bundle_idx: dict[Path, dict[str, int]] = {}

        for sb_p in sorted(st_win32.rglob("*.sb")):
            rel = sb_p.relative_to(st_win32)
            root, _ = read_db_object(sb_p.read_bytes())
            if not isinstance(root, DbObject):
                continue
            bundles = root.get("bundles")
            if not isinstance(bundles, DbList):
                continue
            sb_docs[rel] = bundles
            bmap: dict[str, int] = {}
            for bi, b in enumerate(bundles):
                if not isinstance(b, DbObject):
                    continue
                bpath_l = str(b.get("path", "")).casefold()
                bmap[bpath_l] = bi
                for list_key, kind in (("ebx", "ebx"), ("res", "res"), ("chunks", "chunk")):
                    items = b.get(list_key)
                    if not isinstance(items, DbList):
                        continue
                    for ei, it in enumerate(items):
                        if not isinstance(it, DbObject):
                            continue
                        if kind == "chunk":
                            g = it.get("id")
                            key_l = str(uuid.UUID(bytes_le=bytes(g))).casefold() if isinstance(g, (bytes, bytearray)) and len(g) == 16 else ""
                        else:
                            key_l = str(it.get("name", "")).casefold()
                        if key_l:
                            asset_locs[(kind, key_l)].append((rel, bi, ei))
            sb_bundle_idx[rel] = bmap

        # Global chunks0.toc
        c0_path = st_win32 / "chunks0.toc"
        c0_obj: DbObject | None = None
        c0_map: dict[str, int] = {}
        c0_dirty = False
        if c0_path.is_file():
            parsed_c0, _ = read_db_object(strip_frostbite_sig(c0_path.read_bytes()))
            if isinstance(parsed_c0, DbObject):
                c0_obj = parsed_c0
                cl = c0_obj.get("chunks")
                if not isinstance(cl, DbList):
                    cl = DbList()
                    c0_obj.set("chunks", cl)
                for idx, it in enumerate(cl):
                    if isinstance(it, DbObject):
                        g = it.get("id")
                        if isinstance(g, (bytes, bytearray)) and len(g) == 16:
                            c0_map[str(uuid.UUID(bytes_le=bytes(g))).casefold()] = idx

        dirty_sbs: set[Path] = set()
        default_sb_rel = next(iter(sb_docs)) if sb_docs else None

        # Keep track of current unpacked bytes for already-present assets when resolving overlaps/handlers
        def _read_current_unpacked(kind: str, key_l: str) -> bytes | None:
            locs = asset_locs.get((kind, key_l))
            if locs:
                rel, bi, ei = locs[0]
                lk = "chunks" if kind == "chunk" else kind
                ent = sb_docs[rel][bi][lk][ei]
                sha1 = bytes(ent.get("sha1", b"") or b"")
                stored = _read_cas_bytes(all_cas_locs, sha1)
                if stored is not None:
                    osize = int(ent.get("originalSize", ent.get("logicalSize", 0)) or 0)
                    return decode_cas(stored, osize if (kind != "chunk" and osize > 0) else None)
            if kind == "chunk" and c0_obj is not None and key_l in c0_map:
                ent = c0_obj["chunks"][c0_map[key_l]]
                sha1 = bytes(ent.get("sha1", b"") or b"")
                stored = _read_cas_bytes(all_cas_locs, sha1)
                if stored is not None:
                    return decode_cas(stored, None)
            if kind == "ebx" and base_dir is not None:
                vp = find_base_ebx(Path(base_dir), key_l)
                if vp is not None and vp.is_file():
                    return vp.read_bytes()
            return None

        def _put_global_chunk(guid_l: str, stored_bytes: bytes, orig_size: int) -> bytes:
            nonlocal c0_obj, c0_dirty
            sha1 = cas_writer.put(stored_bytes)
            all_cas_locs[sha1] = (cas_writer.cat_dir / f"cas_{cas_writer.by_sha1[sha1].cas_index:02d}.cas", cas_writer.by_sha1[sha1].offset, cas_writer.by_sha1[sha1].size)
            written_assets[sha1] = ("chunk", guid_l)
            if c0_obj is None:
                c0_obj = DbObject([("chunks", DbList())])
            cl = c0_obj["chunks"]
            new_ent = _build_entry_dbobj("chunk", guid_l, sha1, orig_size, b"")
            if guid_l in c0_map:
                cl[c0_map[guid_l]] = new_ent
            else:
                c0_map[guid_l] = len(cl)
                cl.append(new_ent)
            c0_dirty = True
            return sha1

        def _put_bundle_asset(
            kind: str,
            name: str,
            stored_bytes: bytes,
            orig_size: int,
            extra: bytes,
            res_type: int = 0,
            res_rid: int = 0,
            target_sb_rel: Path | None = None,
            target_bundle_idx: int | None = None,
        ) -> bytes:
            sha1 = cas_writer.put(stored_bytes)
            ce = cas_writer.by_sha1[sha1]
            all_cas_locs[sha1] = (cas_writer.cat_dir / f"cas_{ce.cas_index:02d}.cas", ce.offset, ce.size)
            key_l = name.casefold()
            written_assets[sha1] = (kind, name)
            new_ent = _build_entry_dbobj(kind, name, sha1, orig_size, extra, res_type=res_type, res_rid=res_rid)

            locs = asset_locs.get((kind, key_l))
            if locs:
                for rel, bi, ei in locs:
                    lk = "chunks" if kind == "chunk" else kind
                    sb_docs[rel][bi][lk][ei] = new_ent
                    dirty_sbs.add(rel)
                return sha1

            if kind == "chunk" and target_sb_rel is None:
                return _put_global_chunk(key_l, stored_bytes, orig_size)

            rel = target_sb_rel or default_sb_rel
            if rel is None or rel not in sb_docs:
                if kind == "chunk":
                    return _put_global_chunk(key_l, stored_bytes, orig_size)
                raise ValueError(f"找不到可用于挂载新增资产 {name} 的 SuperBundle。")
            bi = target_bundle_idx if target_bundle_idx is not None else 0
            bobj = sb_docs[rel][bi]
            lk = "chunks" if kind == "chunk" else kind
            lst = bobj.get(lk)
            if not isinstance(lst, DbList):
                lst = DbList()
                bobj.set(lk, lst)
            ei = len(lst)
            lst.append(new_ent)
            asset_locs[(kind, key_l)].append((rel, bi, ei))
            dirty_sbs.add(rel)
            return sha1

        # 3. Collect overlay records (uniformly handling .fbmod AND ModData profiles!)
        handler_batches: dict[tuple[str, str, int], list[tuple[str, dict[str, Any], bytes]]] = collections.defaultdict(list)
        plain_records: list[tuple[str, Any, dict[str, Any]]] = []
        mods_json_path = st_patch / "mods.json"
        mods_list: list[dict[str, Any]] = []
        if mods_json_path.is_file():
            try:
                raw_mj = json.loads(mods_json_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw_mj, list):
                    mods_list = [dict(x) for x in raw_mj if isinstance(x, dict)]
            except Exception:
                mods_list = []

        overlay_manifest_entries: list[dict[str, Any]] = []
        for ov_p in overlay_paths:
            if not ov_p.exists():
                raise FileNotFoundError(f"叠加项不存在：{ov_p}")
            rdr = ModReaderFactory.open(ov_p)
            src_label = ov_p.name
            if ov_p.is_dir():
                overlay_manifest_entries.append({
                    "path": str(ov_p),
                    "type": "moddata",
                    "layout_sha1": _sha1_file(ov_p / "Patch" / "layout.toc"),
                })
            else:
                overlay_manifest_entries.append({
                    "path": str(ov_p),
                    "type": "fbmod",
                    "sha256": _sha256_file(ov_p),
                })
            mods_list.extend(_overlay_mods_json_entries(ov_p, rdr))
            for rec in rdr.records:
                kind = rec.get("kind", "")
                if kind in ("embed", "bundle") or rec.get("index", -1) < 0:
                    continue
                if not rec.get("bundles") and kind != "chunk":
                    bundleless_names.append((kind, str(rec.get("name", ""))))
                hid = int(rec.get("handler", 0) or 0)
                if hid != 0:
                    handler_batches[(kind, str(rec["name"]).casefold(), hid)].append((src_label, rec, rdr.read_stored(rec)))
                else:
                    plain_records.append((src_label, rdr, rec))

        # 4. Apply plain records (with 3-way EBX merge on overlap)
        base_ebx_seen: set[str] = {k[1] for k in asset_locs if k[0] == "ebx"}
        for src_label, rdr, rec in plain_records:
            kind = rec["kind"]
            name = str(rec["name"])
            key_l = name.casefold()
            if kind == "ebx" and key_l in base_ebx_seen:
                left_raw = _read_current_unpacked("ebx", key_l)
                right_raw = rdr.read_unpacked(rec)
                if left_raw is not None and left_raw != right_raw:
                    stock_raw: bytes | None = None
                    if base_dir is not None:
                        vp = find_base_ebx(Path(base_dir), key_l)
                        if vp is not None and vp.is_file():
                            stock_raw = vp.read_bytes()
                    merged_raw: bytes | None = None
                    reason = "missing_stock_base"
                    if stock_raw is not None:
                        merged_raw, merge_info = try_three_way_merge_ebx(
                            stock_raw,
                            [left_raw, right_raw],
                            asset_name=key_l,
                            mod_names=[base_p.name, src_label],
                        )
                        reason = str(merge_info.get("reason") or merge_info.get("status") or "") if isinstance(merge_info, dict) else str(merge_info)
                    if merged_raw is not None:
                        merged_ebx_count += 1
                        packed = encode_cas(merged_raw)
                        _put_bundle_asset("ebx", name, packed, len(merged_raw), rec.get("extra_bytes", b""))
                        continue
                    if conflict_policy == "strict":
                        raise ValueError(f"EBX 冲突无法自动三方合并（{name}，来源 {src_label}，原因 {reason}）")
                    overridden_conflicts.append({"kind": kind, "name": name, "source": src_label, "reason": reason})
                elif left_raw == right_raw:
                    continue
            stored = rdr.read_stored(rec)
            orig_sz = int(rec.get("size", 0) or len(stored))
            if kind == "chunk" and not rec.get("bundles"):
                _put_global_chunk(key_l, stored, orig_sz)
            else:
                _put_bundle_asset(
                    kind,
                    name,
                    stored,
                    orig_sz,
                    rec.get("extra_bytes", b""),
                    res_type=int(rec.get("res_type", 0) or 0),
                    res_rid=int(rec.get("res_rid", 0) or 0),
                )
            if kind == "ebx":
                base_ebx_seen.add(key_l)

        # 5. Materialize custom handlers (H_TABLE, H_MVDB, H_TEXT, H_FROSTY_LOC, H_ANT, H_TEX)
        for (kind, key_l, hid), items in sorted(handler_batches.items()):
            name = str(items[0][1]["name"])
            payloads = [pl for _, _, pl in items]
            if hid == H_TABLE:
                base_raw = _read_current_unpacked("ebx", key_l)
                if base_raw is None:
                    raise ValueError(f"H_TABLE 目标资产缺少原版/基底字节：{name}")
                merged = materialize_ebx_table(base_raw, payloads)
                _put_bundle_asset("ebx", name, encode_cas(merged), len(merged), b"")
                materialized_handlers["H_TABLE"] += len(payloads)
            elif hid == H_MVDB:
                base_raw = _read_current_unpacked("ebx", key_l)
                if base_raw is None:
                    raise ValueError(f"H_MVDB 目标资产缺少原版/基底字节：{name}")
                merged = materialize_mvdb(base_raw, payloads)
                _put_bundle_asset("ebx", name, encode_cas(merged), len(merged), b"")
                materialized_handlers["H_MVDB"] += len(payloads)
            elif hid in (H_TEXT, H_FROSTY_LOC):
                ebx_raw = _read_current_unpacked("ebx", key_l)
                if ebx_raw is None:
                    raise ValueError(f"本地化目标资产缺少原版/基底 EBX：{name}")
                bin_g, hist_g = extract_loc_guids(ebx_raw)
                if not bin_g or not hist_g:
                    raise ValueError(f"无法从本地化 EBX 解析 BinaryChunk/HistogramChunk：{name}")
                base_str = _read_current_unpacked("chunk", bin_g.casefold())
                base_hist = _read_current_unpacked("chunk", hist_g.casefold())
                if base_str is None or base_hist is None:
                    raise ValueError(f"缺少本地化基础 Chunk ({name}: {bin_g}, {hist_g})")
                new_str, new_hist = materialize_loc(base_str, base_hist, payloads)
                _put_global_chunk(bin_g.casefold(), encode_cas(new_str), len(new_str))
                _put_global_chunk(hist_g.casefold(), encode_cas(new_hist), len(new_hist))
                materialized_handlers["H_TEXT"] += len(payloads)
            elif hid == H_ANT:
                base_raw = _read_current_unpacked("res", key_l)
                if base_raw is None:
                    raise ValueError(f"H_ANT 目标资产缺少原版/基底字节：{name}")
                is_menu = key_l.endswith("/frontend_win32_antstate")
                merged = materialize_ant(base_raw, payloads, is_menu=is_menu)
                _put_bundle_asset("res", name, encode_cas(merged), len(merged), items[0][1].get("extra_bytes", b""), res_type=H_ANT)
                materialized_handlers["H_ANT"] += len(payloads)
            elif hid == H_TEX:
                base_raw = _read_current_unpacked("chunk", key_l)
                if base_raw is None:
                    raise ValueError(f"H_TEX 目标 Chunk 缺少原版/基底字节：{name}")
                merged = materialize_tex_patch(base_raw, payloads)
                _put_global_chunk(key_l, encode_cas(merged), len(merged))
                materialized_handlers["H_TEX"] += len(payloads)
            else:
                raise ValueError(f"不支持的无头处理器 ID：0x{hid:08x} ({name})")

        # 6. Commit CAS shards & catalog, modified SuperBundles + TOCs, chunks0.toc, and mods.json
        cas_writer.commit()
        for rel in sorted(dirty_sbs):
            sb_bytes, bundle_offs = write_sb_with_offsets(sb_docs[rel])
            sb_p = st_win32 / rel
            _replace_with_bytes(sb_p, sb_bytes)
            toc_p = sb_p.with_suffix(".toc")
            if toc_p.is_file():
                toc_obj, _ = read_db_object(strip_frostbite_sig(toc_p.read_bytes()))
                if isinstance(toc_obj, DbObject):
                    t_bundles = toc_obj.get("bundles")
                    off_by_id = {bp.casefold(): (bo, bs) for bp, bo, bs in bundle_offs}
                    if isinstance(t_bundles, DbList):
                        for tb in t_bundles:
                            if isinstance(tb, DbObject):
                                bid = str(tb.get("id", "")).casefold()
                                if bid in off_by_id:
                                    bo, bs = off_by_id[bid]
                                    tb.set("offset", DbInt64(bo))
                                    tb.set("size", DbInt64(bs))
                    _replace_with_bytes(toc_p, wrap_frostbite_sig(write_db_object(toc_obj)))

        if c0_dirty and c0_obj is not None:
            _replace_with_bytes(c0_path, wrap_frostbite_sig(write_db_object(c0_obj)))

        _replace_with_bytes(mods_json_path, json.dumps(mods_list, ensure_ascii=False, indent=2).encode("utf-8"))

        # 7. Four mandatory readback checks before atomic rename
        check_cat_locs = _index_cas_locations(st_patch)
        for sha1, (kind, name) in written_assets.items():
            loc = check_cat_locs.get(sha1)
            if loc is None:
                raise RuntimeError(f"回读校验失败：SHA-1 缺失于 cas.cat ({kind} {name})")
            cas_p, off, sz = loc
            if off + sz > cas_p.stat().st_size:
                raise RuntimeError(f"回读校验失败：CAS 偏移越界 ({cas_p.name} {off}+{sz})")

        bad_case = [(k, n) for k, n in bundleless_names if n != n.lower()]
        for rel in sorted(dirty_sbs):
            sb_raw = (st_win32 / rel).read_bytes()
            read_db_object(sb_raw)
            toc_p = (st_win32 / rel).with_suffix(".toc")
            if toc_p.is_file():
                toc_obj, _ = read_db_object(strip_frostbite_sig(toc_p.read_bytes()))
                if isinstance(toc_obj, DbObject) and isinstance(toc_obj.get("bundles"), DbList):
                    for tb in toc_obj["bundles"]:
                        bo = int(tb.get("offset", 0) or 0)
                        bs = int(tb.get("size", 0) or 0)
                        if bo + bs > len(sb_raw):
                            raise RuntimeError(f"回读校验失败：{toc_p.name} bundle 越界 ({bo}+{bs} > {len(sb_raw)})")

        if _sha1_file(base_p / "Patch" / "layout.toc") != base_layout_sha1_before:
            raise RuntimeError("回读校验失败：基底 ModData 的 layout.toc 被意外修改！")

        manifest = {
            "schema": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "base_profile": base_p.name,
            "base_layout_sha1": base_layout_sha1_before,
            "overlays": overlay_manifest_entries,
            "merged_ebx_count": merged_ebx_count,
            "overridden_conflicts": overridden_conflicts,
            "materialized_handlers": dict(materialized_handlers),
            "bundleless_uppercase_warnings": bad_case,
        }
        (staging / PLUS_MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        if out_profile.exists() or out_profile.is_symlink():
            if not (out_profile / PLUS_MANIFEST_NAME).is_file():
                raise FileExistsError(f"目标目录已存在且非本工具创建的 Plus 方案，拒绝覆盖：{out_profile}")
            _remove_link_or_dir(out_profile)
        os.replace(staging, out_profile)

        log(f"已生成 {out_profile.name}（合并 EBX={merged_ebx_count}，物化处理器={dict(materialized_handlers)}，覆盖冲突={len(overridden_conflicts)}）")
        return {
            "output_dir": str(out_profile),
            "profile_name": out_profile.name,
            "manifest": manifest,
        }
    except Exception:
        if staging.exists() or staging.is_symlink():
            _remove_link_or_dir(staging)
        raise


def remove_moddata_plus(profile_dir: Path | str) -> dict[str, Any]:
    """Safely remove a ModData-Plus profile created by build_moddata_plus without touching game Data."""
    p = Path(profile_dir)
    if not (p / PLUS_MANIFEST_NAME).is_file():
        raise PermissionError(f"拒绝删除非本工具创建的 ModData 目录（缺少 {PLUS_MANIFEST_NAME}）：{p}")
    data_link = p / "Data"
    if data_link.exists() or data_link.is_symlink():
        _remove_link_or_dir(data_link)
    shutil.rmtree(p)
    return {"removed": str(p)}
