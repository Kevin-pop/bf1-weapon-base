"""Mod inspection, Frosty Mod Manager integration, version deduplication, and conflict checker."""
from __future__ import annotations

import os
from .classifier import _absorb_exclusive_deps, _collect_added_ebx_names, _find_hard_coupled_deps, _is_added_record, _is_pure_max_i32_table_payload, _resolve_chunk_tags_via_graph, _tag_to_parent
from .constants import _fuse_reason_label
from .handlers import extract_loc_guids

import collections

import json
import re
from pathlib import Path

from .binary_io import FbmodReader, _open_input_reader
from .classifier import (
    _is_shared_table_ebx,
    analyze_dependencies,
    classify_record_tag,
    is_kit_or_netreg,
    is_level_data,
    is_level_description,
    is_loc_ebx,
    is_mvdb,
)
from .constants import (
    H_ANT,
    H_FROSTY_LOC,
    H_MVDB,
    H_TABLE,
    H_TEX,
    H_TEXT,
    MODULE_DEFS,
    MODULE_ORDER,
    STOCK_LOC_CHUNK_GUIDS,
    SUBTAG_DEFS,
)
from .ebx_codec import find_base_ebx
from .ebx_merger import try_three_way_merge_ebx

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
    total_bytes = (
        sum(int(r.get("stored_size", 0) or 0) for r in reader.records)
        if input_path.is_dir()
        else input_path.stat().st_size
    )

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
    if rec["kind"] == "chunk":
        return nc in STOCK_LOC_CHUNK_GUIDS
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


def _classify_conflict_aspect(kind: str, name: str) -> tuple[str, str]:
    """Classify a conflicting record into an intuitive human-readable aspect."""
    k = (kind or "").lower()
    p = (name or "").lower()
    leaf = p.rsplit("/", 1)[-1]
    if k == "chunk":
        if p in STOCK_LOC_CHUNK_GUIDS:
            return "ui", "🖼️ 语言文本块"
        return "chunk", "📎 关联数据块"
    if (
        p.startswith("sound/")
        or "/sound/" in p
        or "/audio/" in p
        or leaf.endswith("_wave")
        or leaf.endswith("_sound")
        or "_sound_" in leaf
    ):
        return "audio", "🔊 音效/语音"
    if p.startswith("ui/") or "/ui/" in p or "localization" in p:
        return "ui", "🖼️ 界面/图标"
    if k == "res":
        if (
            "_mesh" in leaf
            or "mesh1p" in leaf
            or "mesh3p" in leaf
            or "/meshes/" in p
            or leaf.endswith("_lod")
        ):
            return "mesh", "📦 模型"
        if (
            leaf.startswith("t_")
            or "texture" in p
            or any(leaf.endswith(s) for s in ("_cs", "_nrm", "_nma", "_d", "_s", "_m", "_tex", "_col", "_alb", "_msk", "_mask"))
        ):
            return "texture", "🎨 贴图/皮肤"
        return "res_other", "🎨 资源/材质"
    # ebx
    if leaf.startswith("t_") or "texture" in p:
        return "texture", "🎨 贴图/皮肤"
    if "_mesh" in leaf or "mesh1p" in leaf or "mesh3p" in leaf:
        return "mesh", "📦 模型"
    return "gameplay", "⚙️ 数值/逻辑"


def _summarize_conflict_impact(direct_overlaps: list[dict]) -> tuple[dict[str, int], dict]:
    """Compute intuitive aspect counts and plain-language impact guidance for direct overlaps."""
    if not direct_overlaps:
        return {}, {"level": "none", "badge": "", "summary": ""}
    counts: collections.Counter[str] = collections.Counter()
    key_counts: collections.Counter[str] = collections.Counter()
    for it in direct_overlaps:
        ak = it.get("aspect")
        al = it.get("aspect_label")
        if not ak or not al:
            ak, al = _classify_conflict_aspect(it.get("kind", ""), it.get("name", ""))
            it["aspect"] = ak
            it["aspect_label"] = al
        key_counts[ak] += 1
        counts[al] += 1

    # Display order: gameplay -> mesh -> texture -> audio -> ui -> res_other (omit raw chunk if paired assets exist)
    has_non_chunk = any(k != "chunk" for k in key_counts)
    ordered_labels = [
        "⚙️ 数值/逻辑",
        "📦 模型",
        "🎨 贴图/皮肤",
        "🔊 音效/语音",
        "🖼️ 界面/图标",
        "🎨 资源/材质",
    ]
    if not has_non_chunk:
        ordered_labels.append("📎 关联数据块")
    direct_by_aspect = {lbl: counts[lbl] for lbl in ordered_labels if counts.get(lbl, 0) > 0}

    has_gp = key_counts.get("gameplay", 0) > 0
    has_mesh = key_counts.get("mesh", 0) > 0
    has_tex = key_counts.get("texture", 0) > 0 or key_counts.get("res_other", 0) > 0
    has_audio = key_counts.get("audio", 0) > 0
    has_ui = key_counts.get("ui", 0) > 0
    has_cosmetic = has_mesh or has_tex or has_audio or has_ui

    if has_gp and has_cosmetic:
        impact = {
            "level": "mixed",
            "badge": "逻辑+外观冲突",
            "summary": "同时涉及数值/逻辑与外观资源：建议先走「Mod 融合」自动合并逻辑文件，外观部分按加载顺序保留靠后者，或将其中一方转为新增武器/载具 Mod。",
        }
    elif has_gp:
        impact = {
            "level": "gameplay",
            "badge": "数值/逻辑冲突",
            "summary": "双方改到了同一份数值/逻辑文件：同时开启会被后加载者整份覆盖，建议走「Mod 融合」或将其中一方转为新增武器/载具 Mod。",
        }
    elif has_mesh:
        impact = {
            "level": "cosmetic",
            "badge": "模型/皮肤替换",
            "summary": "属于同一武器/道具的模型与贴图替换（通常不会闪退）：建议二选一，或把想要的外观排在加载顺序后面。",
        }
    elif has_audio and not has_tex and not has_ui:
        impact = {
            "level": "cosmetic",
            "badge": "音效覆盖",
            "summary": "仅涉及音频/音效覆盖（不会闪退）：加载顺序靠后的 Mod 生效，按喜好调整先后顺序即可，无需拆包或转新增 Mod。",
        }
    else:
        impact = {
            "level": "cosmetic",
            "badge": "贴图/外观覆盖",
            "summary": "仅涉及贴图/界面外观覆盖（不会闪退）：加载顺序靠后的 Mod 生效，按喜好排在后面或二选一即可。",
        }
    return direct_by_aspect, impact


def check_mod_conflicts(
    input_path: Path,
    target_mod_paths: list[Path],
    base_dir: Path | None = None,
    *,
    pending_target_paths: set[str] | None = None,
    reader_cache: dict[str, object] | None = None,
) -> dict:
    """Conflict check of input_path (.fbmod or .fbproject) against target_mod_paths."""
    in_path = Path(input_path)
    in_resolved = in_path.resolve()
    in_key = str(in_resolved).casefold()
    if reader_cache is not None and in_key in reader_cache:
        in_reader = reader_cache[in_key]
    else:
        in_reader = _open_input_reader(in_path)
        if reader_cache is not None:
            reader_cache[in_key] = in_reader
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
            tp_resolved = tp.resolve()
            if tp_resolved == in_resolved:
                continue
            tp_key = str(tp_resolved).casefold()
        except Exception:
            tp_key = str(tp).casefold()
        if not tp.exists():
            continue
        if reader_cache is not None and tp_key in reader_cache:
            tr = reader_cache[tp_key]
        else:
            try:
                tr = _open_input_reader(tp)
            except Exception:
                continue
            if reader_cache is not None:
                reader_cache[tp_key] = tr
        is_pending_peer = bool(pending_target_paths and tp_key in pending_target_paths)
        t_source = "pending" if is_pending_peer else "existing"
        t_title = (tr.details[0] or "").strip()
        base_display = f"{tp.name} ({t_title})" if t_title else tp.name
        t_display = f"[待处理] {base_display}" if is_pending_peer else base_display
        checked_mods.append({
            "filename": tp.name,
            "title": t_title,
            "display": t_display,
            "path": str(tp),
            "source": t_source,
        })
        stat_key = f"{t_source}:{tp_key}"
        stat = per_mod_stats.setdefault(stat_key, {
            "filename": tp.name,
            "title": t_title,
            "display": t_display,
            "source": t_source,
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
            aspect_key, aspect_label = _classify_conflict_aspect(key[0], key[1])
            item = {
                "kind": key[0],
                "name": key[1],
                "other_mod": tp.name,
                "other_display": t_display,
                "input_handler": f"0x{in_rec['handler']:08x}" if in_rec["handler"] else "0x0",
                "other_handler": f"0x{rec['handler']:08x}" if rec["handler"] else "0x0",
                "module_key": mod_key,
                "module_label": mod_label,
                "aspect": aspect_key,
                "aspect_label": aspect_label,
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
    direct_by_aspect, conflict_impact = _summarize_conflict_impact(direct_overlaps)
    in_wep_mesh_count = sum(
        1
        for rec in (getattr(in_reader, "records", None) or [])
        if str(rec.get("kind") or "").lower() == "res"
        and "gameplay/weapons/" in str(rec.get("name") or "").lower()
        and (
            int(rec.get("res_type") or 0) == 0x49B156D4
            or str(rec.get("name") or "").lower().endswith("_mesh")
        )
    )
    if in_wep_mesh_count > 0 and conflict_impact.get("badge") == "贴图/外观覆盖":
        conflict_impact = {
            "level": "cosmetic",
            "badge": "含模型修改（贴图+模型）",
            "summary": (
                f"该 Mod 自身同时修改了 {in_wep_mesh_count} 个武器模型（Mesh）；虽然本次冲突仅重叠在贴图，"
                "但转为纯贴图皮肤会出现 UV 错位，建议按加载顺序二选一或转为新增武器 Mod。"
            ),
        }
    return {
        "input": str(in_path),
        "input_filename": in_path.name,
        "file_type": "fbproject" if is_project else "fbmod",
        "parse_warning": getattr(in_reader, "parse_warning", None),
        "input_title": in_title,
        "input_display": f"{in_path.name} ({in_title})" if in_title else in_path.name,
        "input_weapon_mesh_count": in_wep_mesh_count,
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
        "direct_by_aspect": direct_by_aspect,
        "conflict_impact": conflict_impact,
        "convertible_by_module": dict(convertible_by_module.most_common()),
        "conflicting_mods": conflicting_mods,
        "convertible_overlaps": convertible_overlaps[:200],
        "direct_overlaps": direct_overlaps[:200],
        "handler_overlaps": handler_overlaps[:100],
    }

