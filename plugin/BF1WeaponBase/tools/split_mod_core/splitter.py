"""Single-mod splitting (legacy 2-pack and multi-module split) and README generation."""
from __future__ import annotations

import hashlib
import struct
from .classifier import _fb_hash_string, _is_added_record, _is_shared_table_ebx
from .constants import WEAPON_RES_TYPES, _fuse_reason_label
from .ebx_codec import _djb2

import collections
import json
import os
import tempfile
from pathlib import Path

from .binary_io import FbmodReader, _open_input_reader, encode_cas, write_fbmod_streaming
from .classifier import (
    _absorb_exclusive_deps,
    _bucket_label,
    _bucket_suffix,
    _collect_added_ebx_names,
    _find_hard_coupled_deps,
    _is_pure_max_i32_table_payload,
    _resolve_chunk_tags_via_graph,
    _tag_to_bucket,
    _tag_to_parent,
    analyze_dependencies,
    audit_overlaps,
    classify_record_tag,
    is_kit_or_netreg,
    is_level_data,
    is_level_description,
    is_loc_ebx,
    is_mvdb,
    parse_module_selection,
)
from .constants import (
    DUP_SIZE_WARN_BYTES,
    H_ANT,
    H_FROSTY_LOC,
    H_MVDB,
    H_TABLE,
    H_TEX,
    H_TEXT,
    MODULE_DEFS,
    MODULE_ORDER,
    SUBTAG_DEFS,
)
from .ebx_codec import check_ebx_layout, find_base_ant, find_base_chunk, find_base_ebx, find_base_tex_chunk
from .packaging import _describe_bucket_output, _describe_bucket_output_ascii, _describe_specs, _shard_bucket_specs, _to_frosty_ascii, write_output_readme
from .handlers import (
    _extract_max_i32_lines,
    build_loc_reg,
    decode_loc_chunk,
    diff_ant_bank,
    diff_level_ebx,
    diff_mvdb,
    diff_mvdb_grouped,
    diff_refs_table,
    diff_refs_table_grouped,
    diff_tex_chunk,
    diff_uiweaponmetadata,
    extract_loc_guids,
)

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

