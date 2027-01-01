"""Split, inspect, conflict-check, and fuse BF1 Frosty v5 .fbmod / .fbproject packages.

This module serves as the CLI entry point and backwards-compatible facade over
`split_mod_core` (modularized with Factory, Builder, Strategy, and Registry patterns).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from split_mod_core import *  # noqa: F401, F403
from split_mod_core.binary_io import (
    FbmodReader,
    FbprojectReader,
    ModArchiveReader,
    ModReaderFactory,
    _lz4_decompress,
    _open_input_reader,
    decode_cas,
    encode_cas,
    export_fbproject_to_fbmod,
    list_input_files,
    write_fbmod_streaming,
)
from split_mod_core.classifier import (
    _absorb_exclusive_deps,
    _bucket_label,
    _bucket_suffix,
    _collect_added_ebx_names,
    _extract_id_tokens,
    _fb_hash_string,
    _find_hard_coupled_deps,
    _is_added_record,
    _is_pure_max_i32_table_payload,
    _is_shared_table_ebx,
    _resolve_chunk_tags_via_graph,
    _scan_bytes_for_guids,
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
from split_mod_core.conflicts import (
    _is_convertible_record,
    _normalize_mod_family_key,
    _normalize_mod_title_key,
    _parse_pack_entries,
    check_mod_conflicts,
    detect_mod_version_duplicates,
    format_inspect_summary,
    inspect_mod,
    list_frosty_packs,
    list_manager_mods,
    load_frosty_enabled_mods,
    resolve_compare_targets,
)
from split_mod_core.constants import (
    ANT_BASE_ID,
    ANT_DIFF_MAGIC,
    ANT_LOCAL,
    CODE_TO_SUBTAG,
    DUP_SIZE_WARN_BYTES,
    H_ANT,
    H_FROSTY_LOC,
    H_MVDB,
    H_TABLE,
    H_TEX,
    H_TEXT,
    KIND_CODE,
    KIND_NAMES,
    LOC_PREFIX,
    MODULE_DEFS,
    MODULE_ORDER,
    NUM_TO_MODULE,
    SELECTABLE_MODULES,
    STREAM_CHUNK,
    SUBTAG_DEFS,
    TEX_PATCH_MAGIC,
    WEAPON_RES_TYPES,
    _ABSORBABLE_TAGS,
    _EBX_ELEM_WIDTH,
    _EBX_SAFE_VALUE_WIDTHS,
    _FBPROJECT_MAGIC,
    _FBPROJECT_PATH_RE,
    _FROSTY_PUNCT_MAP,
    _FUSE_CONFLICT_REASON_ZH,
    _HANDLER_ASCII_LABELS,
    _HANDLER_LABELS,
    _MEM_POOL_FIELDS,
    _PRIMARY_SUBJECT_PARENTS,
    _fuse_reason_label,
)
from split_mod_core.ebx_codec import (
    EbxBinaryBuilder,
    _djb2,
    _ebx_class_layout_sig,
    _ebx_inst_guid,
    _find_field_offset,
    _get_str,
    check_ebx_layout,
    find_base_ant,
    find_base_chunk,
    find_base_ebx,
    find_base_tex_chunk,
    parse_ebx,
    walk_ebx_instances,
)
from split_mod_core.ebx_merger import (
    EBX_MERGER_REGISTRY,
    EbxMergeContext,
    EbxMergeResult,
    EbxMergeStrategy,
    EbxMergerRegistry,
    InplaceAdditiveMergeStrategy,
    MaterialGridMergeStrategy,
    SemanticFallbackMergeStrategy,
    _ebx_is_inplace_variant,
    _ebx_map_by_name,
    _ebx_map_stock_to_base,
    _ebx_try_semantic_three_way_merge,
    _try_three_way_merge_material_grid,
    try_three_way_merge_ebx,
)
from split_mod_core.fuser import (
    CONFLICT_POLICY_REGISTRY,
    AssetConflictPolicy,
    ConflictPolicyRegistry,
    ConflictPolicyStrategy,
    WholeModConflictPolicy,
    fuse_mods,
    scan_fuse_decisions,
)
from split_mod_core.packaging import (
    _describe_bucket_output,
    _describe_bucket_output_ascii,
    _describe_specs,
    _shard_bucket_specs,
    _to_frosty_ascii,
    write_output_readme,
)
from split_mod_core.handlers import (
    HANDLER_MERGER_REGISTRY,
    AntDiffHandlerMerger,
    HandlerMerger,
    HandlerMergerRegistry,
    LocHandlerMerger,
    TexPatchHandlerMerger,
    TextTableHandlerMerger,
    _detect_vector_delta,
    _extract_max_i32_lines,
    _mvdb_entries,
    _p32be,
    _parse_ant_bank,
    _parse_ant_diff_payload,
    _parse_tex_patch_payload,
    _rebase_ant_buf,
    _relocate_buf,
    _try_merge_handler_group,
    _u32be,
    _walk_ant_record,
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
    merge_ant_diff_payloads,
    merge_loc_handler_payloads,
    merge_tex_patch_payloads,
    merge_text_handler_payloads,
    parse_ant_schema,
)
from split_mod_core.splitter import _split_mod_multi, split_mod
from split_mod_core.field_decisions import (
    BatchRule,
    DecisionCollector,
    DecisionManifest,
    EbxScalarCodec,
    FieldConflictItem,
    FieldDecisionResolver,
    RecordConflictItem,
)
from split_mod_core.vehicle_relocator import (
    AdditiveAuditReport,
    EbxRelocationRewriter,
    RelocationPlan,
    RelocationResult,
    VehicleRegistryMounter,
    VehicleRelocator,
    VehicleSubgraph,
)
from split_mod_core.weapon_relocator import (
    WeaponRegistryMounter,
    WeaponRelocationPlan,
    WeaponRelocationResult,
    WeaponRelocator,
    WeaponSubgraph,
)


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
    parser.add_argument("--decisions", type=Path, help="Path to user-edited decisions.json to resolve field/record conflicts during --fuse")
    parser.add_argument("--export-decisions", type=Path, help="Export unresolved field/record conflicts to a user-editable decisions.json during --fuse")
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
            decisions_path=args.decisions,
            export_decisions_path=args.export_decisions,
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
