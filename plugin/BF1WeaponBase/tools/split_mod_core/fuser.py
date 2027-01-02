"""Multi-mod fusion engine with Strategy-based conflict isolation policies."""
from __future__ import annotations

import re
import uuid
from .classifier import _is_added_record

import collections
import json
import os
import struct
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path

from .binary_io import (
    BF1_STOCK_HEAD,
    FbmodReader,
    _open_input_reader,
    decode_cas,
    default_frosty_embed_specs,
    encode_cas,
    write_fbmod_streaming,
)
from .classifier import (
    _absorb_exclusive_deps,
    _bucket_label,
    _bucket_suffix,
    _collect_added_ebx_names,
    _is_pure_max_i32_table_payload,
    _resolve_chunk_tags_via_graph,
    _scan_bytes_for_guids,
    _tag_to_bucket,
    _tag_to_parent,
    analyze_dependencies,
    classify_record_tag,
    is_kit_or_netreg,
    is_level_data,
    is_level_description,
    is_loc_ebx,
    is_mvdb,
    parse_module_selection,
)
from .packaging import _describe_bucket_output, _describe_bucket_output_ascii, _describe_specs, _shard_bucket_specs, _to_frosty_ascii, write_output_readme
from .splitter import _split_mod_multi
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
    _FROSTY_PUNCT_MAP,
    _FUSE_CONFLICT_REASON_ZH,
    _HANDLER_ASCII_LABELS,
    _HANDLER_LABELS,
    _fuse_reason_label,
)
from .conflicts import detect_mod_version_duplicates
from .ebx_codec import find_base_ant, find_base_chunk, find_base_ebx, find_base_tex_chunk
from .ebx_merger import try_three_way_merge_ebx
from .field_decisions import DecisionCollector, DecisionManifest, FieldDecisionResolver
from .param_tuner import (
    _build_sibling_unlock_guid_map,
    _build_weapon_customization_reachability,
    apply_scalar_patches_to_ebx,
    build_unlock_guid_map_from_reader,
    detect_rof_changed_weapon,
)
from .handlers import (
    _try_merge_handler_group,
    build_loc_reg,
    decode_loc_chunk,
    diff_ant_bank,
    diff_level_ebx,
    diff_mvdb,
    diff_refs_table,
    diff_tex_chunk,
    diff_uiweaponmetadata,
    extract_loc_guids,
)
from .skin_relocator import (
    SkinRelocator,
    make_skin_slug,
    patch_weapon_ebx_add_skins,
    write_standalone_skin_fbmod,
)


class ConflictPolicyStrategy(ABC):
    """Strategy defining how hard conflicts are isolated during `fuse_mods`."""

    name: str = ""
    description: str = ""

    @abstractmethod
    def normalize_name(self) -> str:
        ...


class AssetConflictPolicy(ConflictPolicyStrategy):
    """Force-fuse non-conflicting assets; isolate only conflicting assets + paired EBX/RES/chunks."""

    name = "asset"
    description = "尝试强行融合：仅隔离硬冲突资源及其强关联依赖，其余资源进入融合包"

    def normalize_name(self) -> str:
        return "asset"


class WholeModConflictPolicy(ConflictPolicyStrategy):
    """Isolate entire conflicting mods as standalone packages while fusing clean mods."""

    name = "whole_mod"
    description = "整包隔离：存在硬冲突的 Mod 整包单独输出为冲突独立包"

    def normalize_name(self) -> str:
        return "whole_mod"


class ConflictPolicyRegistry:
    """Registry/Factory resolving conflict-isolation policy names to strategy instances."""

    def __init__(self) -> None:
        self._policies: dict[str, ConflictPolicyStrategy] = {}

    def register(self, policy: ConflictPolicyStrategy) -> ConflictPolicyStrategy:
        self._policies[policy.name] = policy
        return policy

    def resolve(self, name: str | None) -> ConflictPolicyStrategy:
        key = (name or "asset").strip().lower()
        policy = self._policies.get(key)
        if policy is None:
            supported = ", ".join(sorted(self._policies))
            raise ValueError(f"Unsupported conflict_policy {name!r} (supported: {supported})")
        return policy

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._policies))


CONFLICT_POLICY_REGISTRY = ConflictPolicyRegistry()
CONFLICT_POLICY_REGISTRY.register(AssetConflictPolicy())
CONFLICT_POLICY_REGISTRY.register(WholeModConflictPolicy())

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
    decisions_path: Path | None = None,
    export_decisions_path: Path | None = None,
    auto_convert_texture_skins: bool = False,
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

        # Pre-Stage 1: optionally auto-convert pure weapon texture-override mods into additive skins
        effective_inputs: list[Path] = [Path(p) for p in input_paths]
        orig_inputs: list[Path] = [Path(p) for p in input_paths]
        pending_skin_weapon_patches: dict[str, list[tuple[bytes, int, int]]] = collections.defaultdict(list)
        auto_converted_skins: list[dict] = []
        if auto_convert_texture_skins:
            for idx, ip in enumerate(orig_inputs):
                try:
                    rd_pre = FbmodReader(ip)
                    an = SkinRelocator.analyze(rd_pre, base_dir)
                    if not an.is_pure_texture:
                        continue
                    conv_cands = [c for c in an.candidates if c.can_convert]
                    if not conv_cands:
                        continue
                    skin_results = []
                    for cand in conv_cands:
                        slug = make_skin_slug(ip.stem, cand.weapon_key)
                        dname = (an.mod_title or ip.stem).strip()
                        sres = SkinRelocator.relocate(
                            rd_pre,
                            base_dir,
                            candidate=cand,
                            skin_slug=slug,
                            display_name=dname,
                            rarity=3,
                        )
                        skin_results.append(sres)
                        pending_skin_weapon_patches[sres.stock_weapon_ebx].append(sres.weapon_ebx_patch_entry)
                    if skin_results:
                        skin_tmp = stage_root / f"auto_skin_{idx}.fbmod"
                        write_standalone_skin_fbmod(
                            skin_results,
                            base_dir,
                            skin_tmp,
                            title=an.mod_title or ip.stem,
                            include_weapon_ebx=False,
                            source_reader=rd_pre,
                        )
                        effective_inputs[idx] = skin_tmp
                        wkeys = [r.weapon_key for r in skin_results]
                        auto_converted_skins.append({
                            "source_file": ip.name,
                            "mod_title": an.mod_title or ip.stem,
                            "weapons": wkeys,
                            "skins": [
                                {
                                    "weapon_key": r.weapon_key,
                                    "skin_slug": r.skin_slug,
                                    "display_name": r.display_name,
                                }
                                for r in skin_results
                            ],
                        })
                        _log(f"[自动转皮肤] {ip.name} 为纯武器贴图 Mod，已自动转为独立新增皮肤（{', '.join(wkeys)}）")
                except Exception as _se:
                    _log(f"  [自动转皮肤] {ip.name} 跳过自动转换：{_se}")

        # Stage 1: split every input .fbmod into modular packages in temp dir (parallel when >= 2)
        def _stage_one(idx_ip: tuple[int, Path]) -> dict:
            idx, ip = idx_ip
            ip = Path(ip)
            orig_ip = orig_inputs[idx]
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
            return {
                "idx": idx,
                "input": orig_ip,
                "stem": orig_ip.stem,
                "title": rep.get("title") or orig_ip.stem,
                "display": f"{orig_ip.name} ({rep.get('title') or orig_ip.stem})",
                "report": rep,
                "readers_by_bucket": readers_by_bucket,
                "meta_by_bucket": meta_by_bucket,
            }

        if len(effective_inputs) >= 2:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            workers = min(8, os.cpu_count() or 4, len(effective_inputs))
            _log(f"正在并发预拆分 {len(effective_inputs)} 个 Mod（{workers} 线程）...")
            staged_by_idx: dict[int, dict] = {}
            done_cnt = 0
            with ThreadPoolExecutor(max_workers=workers) as ex:
                fut_map = {ex.submit(_stage_one, (idx, Path(ip))): (idx, orig_inputs[idx]) for idx, ip in enumerate(effective_inputs)}
                for fut in as_completed(fut_map):
                    idx, orig_ip = fut_map[fut]
                    staged_by_idx[idx] = fut.result()
                    done_cnt += 1
                    _log(f"[{done_cnt}/{len(effective_inputs)}] 已预拆分 {orig_ip.name}")
            staged_sources = [staged_by_idx[i] for i in range(len(effective_inputs))]
        else:
            for idx, ip in enumerate(effective_inputs):
                ip = Path(ip)
                _log(f"[{idx + 1}/{len(effective_inputs)}] 预拆分 {orig_inputs[idx].name} ...")
                staged_sources.append(_stage_one((idx, ip)))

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
        decision_resolver: FieldDecisionResolver | None = (
            FieldDecisionResolver(DecisionManifest.load(decisions_path))
            if decisions_path is not None
            else None
        )
        decision_collector: DecisionCollector | None = (
            DecisionCollector(mods=[s["input"].name for s in staged_sources])
            if export_decisions_path is not None
            else None
        )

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
                            uniq_names: list[str] = []
                            seen_s: set[bytes] = set()
                            for sid in src_ids:
                                rdr, rec = per_src[sid][0]
                                if rec["sha1"] not in seen_s:
                                    seen_s.add(rec["sha1"])
                                    uniq_raws.append(rdr.read_unpacked(rec))
                                    uniq_names.append(staged_sources[sid]["input"].name)
                            merged_raw, mstats = try_three_way_merge_ebx(
                                stock_raw,
                                uniq_raws,
                                asset_name=all_recs[0]["name"],
                                mod_names=uniq_names,
                                decision_resolver=decision_resolver,
                                decision_collector=decision_collector,
                            )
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
                            dec_n = mstats.get("decisions_applied", 0)
                            dec_tail = f"，含 {dec_n} 处用户决策" if dec_n else ""
                            _log(
                                f"  [EBX三方合并] {all_recs[0]['name']}"
                                f"（合并 {len(src_ids)} 个来源，{mstats.get('edits', 0)} 处字段修改{dec_tail}）"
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
                cand_names = [staged_sources[sid]["input"].name for sid in src_ids]
                if decision_resolver is not None and 0 in handlers:
                    chosen_mod = decision_resolver.resolve_record(
                        asset=all_recs[0]["name"],
                        kind=kind,
                        available_mods=cand_names,
                    )
                    if chosen_mod is not None and chosen_mod != "base":
                        chosen_sid = next(
                            (sid for sid in src_ids if staged_sources[sid]["input"].name == chosen_mod),
                            None,
                        )
                        if chosen_sid is not None:
                            c_rdr, c_rec = per_src[chosen_sid][0]
                            merged_regular_ebx[(kind, name_cf)] = {
                                "src_ids": list(src_ids),
                                "stock_path": None,
                                "payload_bytes": c_rdr.read_stored(c_rec),
                                "size": c_rec["size"],
                                "stats": {"status": "user_record_decision", "choice": chosen_mod},
                            }
                            _log(f"  [用户决策] {kind}:{all_recs[0]['name']} 采用 {chosen_mod}")
                            is_conflict = False
                if is_conflict and decision_collector is not None and reason != "ebx_field_conflict":
                    decision_collector.add_record_conflict(
                        asset=all_recs[0]["name"],
                        kind=kind,
                        reason=reason,
                        candidates=cand_names,
                    )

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
                                    sub_names: list[str] = []
                                    seen_sub: set[bytes] = set()
                                    for sid in surv_sids:
                                        rdr_s, rc_s = by_key[(kind, nc)][sid][0]
                                        if rc_s["sha1"] not in seen_sub:
                                            seen_sub.add(rc_s["sha1"])
                                            sub_raws.append(rdr_s.read_unpacked(rc_s))
                                            sub_names.append(staged_sources[sid]["input"].name)
                                    m_raw_sub, _ = try_three_way_merge_ebx(
                                        stock_raw,
                                        sub_raws,
                                        asset_name=first_rec["name"],
                                        mod_names=sub_names,
                                        decision_resolver=decision_resolver,
                                    )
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

                    if pending_skin_weapon_patches and pi == 1 and bkt in ("all", "weapons"):
                        existing_idx_by_name = {
                            str(sp.get("name", "")).lower(): i
                            for i, sp in enumerate(shard_regular)
                            if sp.get("kind") == "ebx" and sp.get("handler", 0) == 0
                        }
                        for w_ebx_low in list(pending_skin_weapon_patches.keys()):
                            skin_entries = pending_skin_weapon_patches.pop(w_ebx_low)
                            if w_ebx_low in existing_idx_by_name:
                                sp_e = shard_regular[existing_idx_by_name[w_ebx_low]]
                                if sp_e.get("payload_bytes") is not None:
                                    cur_raw = decode_cas(sp_e["payload_bytes"])
                                elif sp_e.get("payload_slice") is not None:
                                    p_path, p_off, p_sz, _ = sp_e["payload_slice"]
                                    with open(p_path, "rb") as _pf:
                                        _pf.seek(p_off)
                                        cur_raw = decode_cas(_pf.read(p_sz))
                                else:
                                    wp = find_base_ebx(base_dir, w_ebx_low)
                                    cur_raw = wp.read_bytes() if wp else b""
                                if cur_raw:
                                    patched = patch_weapon_ebx_add_skins(cur_raw, skin_entries)
                                    sp_e["payload_bytes"] = encode_cas(patched)
                                    sp_e["size"] = len(patched)
                                    sp_e.pop("payload_slice", None)
                            else:
                                wp = find_base_ebx(base_dir, w_ebx_low)
                                if wp is not None:
                                    patched = patch_weapon_ebx_add_skins(wp.read_bytes(), skin_entries)
                                    shard_regular.append({
                                        "kind": "ebx",
                                        "name": w_ebx_low,
                                        "size": len(patched),
                                        "flags": 0,
                                        "handler": 0,
                                        "user_data": "",
                                        "bundles": (),
                                        "extra_bytes": b"",
                                        "payload_bytes": encode_cas(patched),
                                    })

                    all_non_embed = shard_handlers + shard_regular
                    part_specs = list(embed_specs) if embed_specs else default_frosty_embed_specs()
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
                        if decision_resolver is not None and decision_resolver.manifest.param_overrides:
                            po_norm = {k.lower(): v for k, v in decision_resolver.manifest.param_overrides.items() if v}
                            for sp in part_specs:
                                if sp.get("kind") == "ebx" and str(sp.get("name", "")).lower() in po_norm:
                                    sp_name = str(sp["name"])
                                    patches = po_norm[sp_name.lower()]
                                    try:
                                        if sp.get("payload_bytes") is not None:
                                            unpacked = decode_cas(sp["payload_bytes"])
                                        elif sp.get("payload_slice") is not None:
                                            p_path, p_off, p_sz, _ = sp["payload_slice"]
                                            with open(p_path, "rb") as _pf:
                                                _pf.seek(p_off)
                                                unpacked = decode_cas(_pf.read(p_sz))
                                        else:
                                            continue
                                        new_raw, p_cnt, p_warns = apply_scalar_patches_to_ebx(unpacked, patches)
                                        if p_cnt > 0:
                                            sp["payload_bytes"] = encode_cas(new_raw)
                                            sp["size"] = len(new_raw)
                                            sp.pop("payload_slice", None)
                                            _log(f"  [参数调优] {sp_name} 已应用 {p_cnt} 处自定义视觉/手感参数")
                                        for pw in p_warns:
                                            decision_resolver.warnings.append(f"[参数调优] {sp_name}: {pw}")
                                    except Exception as _pe:
                                        decision_resolver.warnings.append(f"[参数调优] {sp_name} 写回失败: {_pe}")
                        _log(f"写入融合包：{fname}（{len(non_embed)} 条记录）...")
                        slots, size = write_fbmod_streaming(out_path, profile, head or BF1_STOCK_HEAD, meta, part_specs)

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
                specs = list(embed_specs_c) if embed_specs_c else default_frosty_embed_specs()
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
                    slots, size = write_fbmod_streaming(out_path, base_rdr.profile, base_rdr.head or BF1_STOCK_HEAD, meta, specs)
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
                specs = list(embed_specs_b) if embed_specs_b else default_frosty_embed_specs()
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
                    slots, size = write_fbmod_streaming(out_path, rdr.profile, rdr.head or BF1_STOCK_HEAD, meta, specs)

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

        # Always detect weapons whose RateOfFire changed vs vanilla (or vs introducing base mod)
        # MUST run inside `with tempfile.TemporaryDirectory() as td:` while staged .fbmod files still exist!
        tuning_suggestions: list[dict] = []
        try:
            all_stage_readers = [
                rdr for st in staged_sources for rdr in st["readers_by_bucket"].values()
            ]
            tuning_suggestions = _collect_rof_tuning_suggestions(
                all_stage_readers,
                by_key,
                base_dir,
                merged_regular_ebx=merged_regular_ebx,
            )
            if tuning_suggestions:
                _log(f"检测到 {len(tuning_suggestions)} 把武器射速相对原版有变动，已开放按镜子槽位调优。")
        except Exception as _te:
            _log(f"  [提示] 射速变动扫描跳过: {_te}")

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
        + (f"（含 {len(auto_converted_skins)} 个纯贴图 Mod 自动转为独立新增皮肤）" if auto_converted_skins else "")
        + conflict_tail
        + " 请在 Frosty Mod Manager 中移除或取消勾选原始 Mod，再启用本目录内的新包。"
    )

    decisions_exported_str: str | None = None
    if decision_collector is not None and export_decisions_path is not None:
        decision_collector.tuning_suggestions = tuning_suggestions
        prev_manifest = decision_resolver.manifest if decision_resolver is not None else None
        saved_dec = decision_collector.build_manifest(previous=prev_manifest).save(export_decisions_path)
        decisions_exported_str = str(saved_dec)
        _log(f"已导出冲突决策表：{saved_dec}")
    elif decision_resolver is not None and not dry_run:
        # Always keep a reusable snapshot of the applied decisions next to the fused pack
        snap_path = out_dir / f"{safe_fuse}_decisions.json"
        decision_resolver.manifest.save(snap_path)
        decisions_exported_str = str(snap_path)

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
        "decisions_exported": decisions_exported_str,
        "decisions_applied_fields": len(decision_resolver.applied_fields) if decision_resolver else 0,
        "decisions_applied_records": len(decision_resolver.applied_records) if decision_resolver else 0,
        "decision_warnings": list(decision_resolver.warnings) if decision_resolver else [],
        "tuning_suggestions": tuning_suggestions,
        "auto_converted_skins": auto_converted_skins,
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


def _collect_rof_tuning_suggestions(
    readers: list[FbmodReader],
    by_key: dict,
    base_dir: Path,
    merged_regular_ebx: dict | None = None,
    merged_raw_by_key: dict[tuple[str, str], bytes] | None = None,
) -> list[dict]:
    """Detect weapons whose RateOfFire changed vs vanilla (or vs introducing base mod)."""
    unlock_gmap: dict[str, str] = {}
    for rdr in readers:
        try:
            unlock_gmap.update(build_unlock_guid_map_from_reader(rdr))
        except Exception:
            continue

    merged_map = merged_regular_ebx or {}
    merged_raw_map = merged_raw_by_key or {}
    opened_mods: list[tuple[Path, FbmodReader]] = [
        (Path(getattr(rdr, "path", "")), rdr) for rdr in readers
    ]
    tuning_suggestions: list[dict] = []
    for (kind, name_cf), per_src in by_key.items():
        if kind != "ebx" or "/weapons/" not in name_cf or name_cf.endswith("_gunsway"):
            continue
        src_ids = sorted(per_src.keys())
        first_entry = per_src[src_ids[0]]
        first_rdr, first_rec = first_entry[0] if isinstance(first_entry, list) else first_entry
        if first_rec.get("handler", 0) != 0 or first_rec.get("index", 0) < 0:
            continue
        asset_name = first_rec["name"]
        stock_path = find_base_ebx(base_dir, asset_name)
        if stock_path is not None:
            try:
                base_raw = stock_path.read_bytes()
            except OSError:
                continue
            is_standalone = False
        elif len(src_ids) >= 2:
            try:
                base_raw = first_rdr.read_unpacked(first_rec)
            except Exception:
                continue
            is_standalone = True
        else:
            continue

        if b"RateOfFire" not in base_raw:
            continue

        candidate_raws: list[bytes] = []
        if (kind, name_cf) in merged_raw_map:
            candidate_raws.append(merged_raw_map[(kind, name_cf)])
        elif (kind, name_cf) in merged_map:
            try:
                candidate_raws.append(decode_cas(merged_map[(kind, name_cf)]["payload_bytes"]))
            except Exception:
                continue
        else:
            # No pre-merged payload (single source, or unmerged conflict): check from newest to oldest
            # so a non-ROF mod (e.g. optic/skin mod) listed last does not mask an earlier ROF mod.
            for sid in reversed(src_ids):
                entry = per_src[sid]
                rdr, rec = entry[0] if isinstance(entry, list) else entry
                if rec.get("handler", 0) != 0 or rec.get("index", 0) < 0:
                    continue
                try:
                    candidate_raws.append(rdr.read_unpacked(rec))
                except Exception:
                    continue

        if not candidate_raws or all(r == base_raw for r in candidate_raws):
            continue

        sug = None
        matched_raw: bytes | None = None
        for final_raw in candidate_raws:
            if final_raw == base_raw:
                continue
            sug = detect_rof_changed_weapon(
                asset_name,
                final_raw,
                base_raw,
                guid_to_name=unlock_gmap,
                is_standalone_new=is_standalone,
            )
            if sug is not None:
                matched_raw = final_raw
                break
        if sug is not None and matched_raw is not None:
            # Only crawl sibling unlock GUIDs on disk for weapons whose ROF actually changed.
            w_gmap: dict[str, str] = {}
            try:
                w_gmap.update(_build_sibling_unlock_guid_map(base_dir, asset_name))
            except Exception:
                pass
            if w_gmap:
                w_gmap.update(unlock_gmap)
                sug2 = detect_rof_changed_weapon(
                    asset_name,
                    matched_raw,
                    base_raw,
                    guid_to_name=w_gmap,
                    is_standalone_new=is_standalone,
                )
                if sug2 is not None:
                    sug = sug2
            # Prune unreachable/SP/AI optic slots and enrich remaining labels using customization reachability
            try:
                reach = _build_weapon_customization_reachability(base_dir, opened_mods, asset_name)
                if reach.get("has_customization") and reach.get("reachable_guids"):
                    r_guids: set[str] = reach["reachable_guids"]
                    g2v: dict[str, list[str]] = reach["guid_to_variants"]
                    pruned_slots: list[dict] = []
                    for slot in (sug.get("slots") or []):
                        ug = str(slot.get("unlock_guid") or "")
                        if ug and ug not in r_guids:
                            continue
                        if ug and ug in g2v:
                            slot["equipped_by_variants"] = g2v[ug]
                            sl = str(slot.get("slot_label") or "")
                            if any(k in sl for k in ("未命名瞄具槽", "基础无包", "nopackage", "nooptics")):
                                v_str = " / ".join(g2v[ug])
                                u_leaf = str(slot.get("unlock_asset") or "").rsplit("/", 1)[-1]
                                slot["slot_label"] = f"{v_str} ({u_leaf})" if u_leaf else v_str
                        pruned_slots.append(slot)
                    if pruned_slots:
                        sug["slots"] = pruned_slots
            except Exception:
                pass
            tuning_suggestions.append(sug)
    tuning_suggestions.sort(key=lambda x: (0 if x.get("needs_shake_attention") else 1, x["asset"].lower()))
    return tuning_suggestions


def scan_fuse_decisions(
    input_paths: list[Path],
    base_dir: Path,
    modules: list[str] | None = None,
    decisions_path: Path | None = None,
) -> DecisionManifest:
    """Fast read-only conflict decision scan across multiple .fbmod inputs.

    Avoids Stage-1 full splits, temp disk writes, dependency graph walks, and CAS
    re-encoding: opens each .fbmod TOC directly, skips non-overlapping assets and
    auto-convertible shared tables, and only unpacks & 3-way diffs truly overlapping
    regular EBX records.
    """
    from .classifier import _tag_to_parent, classify_record_tag
    from .conflicts import _is_convertible_record
    from .constants import MODULE_ORDER

    selected = list(modules) if modules else list(MODULE_ORDER)
    filter_modules = set(selected) != set(MODULE_ORDER)
    selected_set = set(selected)

    readers: list[tuple[int, Path, FbmodReader]] = []
    for idx, raw_ip in enumerate(input_paths):
        ip = Path(raw_ip)
        try:
            readers.append((idx, ip, FbmodReader(ip)))
        except Exception:
            continue

    by_key: dict[tuple[str, str], dict[int, tuple[FbmodReader, dict]]] = collections.defaultdict(dict)
    for idx, _ip, rdr in readers:
        for rec in rdr.records:
            if rec["kind"] in ("embed", "bundle") or rec["index"] < 0:
                continue
            if filter_modules:
                parent = _tag_to_parent(classify_record_tag(rec))
                if parent not in selected_set and not _is_convertible_record(rec):
                    continue
            key = (rec["kind"], rec["name"].casefold())
            if idx not in by_key[key]:
                by_key[key][idx] = (rdr, rec)

    name_by_idx = {idx: ip.name for idx, ip, _ in readers}
    collector = DecisionCollector(mods=[ip.name for _, ip, _ in readers])
    prev_manifest = DecisionManifest.load(decisions_path) if decisions_path and Path(decisions_path).is_file() else None
    stock_cache: dict[str, bytes | None] = {}
    merged_raw_by_key: dict[tuple[str, str], bytes] = {}

    for (kind, _name_cf), per_src in by_key.items():
        if len(per_src) < 2:
            continue
        src_ids = sorted(per_src.keys())
        all_recs = [per_src[sid][1] for sid in src_ids]
        handlers = {r["handler"] for r in all_recs}
        shas = {r["sha1"] for r in all_recs}
        if len(handlers) == 1 and len(shas) == 1:
            continue

        # Shared tables that _split_mod_multi converts to additive custom handlers auto-merge cleanly
        if all(_is_convertible_record(r) for r in all_recs):
            continue

        cand_names = [name_by_idx[sid] for sid in src_ids]
        asset_name = all_recs[0]["name"]

        if len(handlers) > 1:
            collector.add_record_conflict(
                asset=asset_name,
                kind=kind,
                reason="handler_mismatch",
                candidates=cand_names,
            )
            continue

        if 0 in handlers:
            if kind == "ebx" and not any(r["flags"] & 0x08 for r in all_recs):
                nc = asset_name.casefold()
                # materialgrid_win32 is auto-merged structurally (never emits scalar field decisions)
                if nc.endswith("/materialgrid_win32") and find_base_ebx(base_dir, asset_name) is not None:
                    continue
                if nc not in stock_cache:
                    sp = find_base_ebx(base_dir, asset_name)
                    if sp is not None:
                        try:
                            stock_cache[nc] = sp.read_bytes()
                        except OSError:
                            stock_cache[nc] = None
                    else:
                        stock_cache[nc] = None
                stock_raw = stock_cache[nc]
                if stock_raw is None:
                    collector.add_record_conflict(
                        asset=asset_name,
                        kind=kind,
                        reason="ebx_base_missing",
                        candidates=cand_names,
                    )
                    continue
                try:
                    uniq_raws: list[bytes] = []
                    uniq_names: list[str] = []
                    seen_s: set[bytes] = set()
                    for sid in src_ids:
                        rdr, rec = per_src[sid]
                        if rec["sha1"] not in seen_s:
                            seen_s.add(rec["sha1"])
                            uniq_raws.append(rdr.read_unpacked(rec))
                            uniq_names.append(name_by_idx[sid])
                    merged_raw, mstats = try_three_way_merge_ebx(
                        stock_raw,
                        uniq_raws,
                        asset_name=asset_name,
                        mod_names=uniq_names,
                        decision_resolver=None,
                        decision_collector=collector,
                    )
                except Exception:
                    merged_raw, mstats = None, {"status": "ebx_merge_error"}
                if merged_raw is not None:
                    merged_raw_by_key[(kind, _name_cf)] = merged_raw
                else:
                    reason = mstats.get("status", "direct_override")
                    if reason != "ebx_field_conflict":
                        collector.add_record_conflict(
                            asset=asset_name,
                            kind=kind,
                            reason=reason,
                            candidates=cand_names,
                        )
            else:
                collector.add_record_conflict(
                    asset=asset_name,
                    kind=kind,
                    reason="direct_override",
                    candidates=cand_names,
                )
        else:
            handler_id = next(iter(handlers))
            payloads = [per_src[sid][0].read_stored(per_src[sid][1]) for sid in src_ids]
            merged, mstats = _try_merge_handler_group(handler_id, payloads, "scan_check")
            if merged is None:
                collector.add_record_conflict(
                    asset=asset_name,
                    kind=kind,
                    reason=mstats.get("status", "handler_incompatible"),
                    candidates=cand_names,
                )

    try:
        collector.tuning_suggestions = _collect_rof_tuning_suggestions(
            [rdr for _, _, rdr in readers],
            by_key,
            base_dir,
            merged_raw_by_key=merged_raw_by_key,
        )
    except Exception:
        pass

    return collector.build_manifest(previous=prev_manifest)

