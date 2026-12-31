"""Mod record classification, module taxonomy helpers, and dependency graph analysis."""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from .binary_io import FbmodReader
from .ebx_codec import parse_ebx

import collections
import struct

from .constants import (
    CODE_TO_SUBTAG,
    H_ANT,
    H_FROSTY_LOC,
    H_MVDB,
    H_TABLE,
    H_TEX,
    H_TEXT,
    MODULE_DEFS,
    MODULE_ORDER,
    NUM_TO_MODULE,
    SELECTABLE_MODULES,
    SUBTAG_DEFS,
    WEAPON_RES_TYPES,
    _ABSORBABLE_TAGS,
    _PRIMARY_SUBJECT_PARENTS,
)

def is_kit_or_netreg(name_cf: str) -> bool:
    return (
        name_cf.startswith("gameplay/kits/")
        or "/kits/" in name_cf
        or name_cf.endswith("_networkregistry_win32")
        or name_cf.startswith("gameplay/teams/bfteamdata_")
    )


def audit_overlaps(mod_paths: list[Path]) -> dict:
    """Header-only streaming overlap audit across multiple .fbmod archives."""
    seen: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)
    for mp in mod_paths:
        rdr = FbmodReader(mp)
        label = mp.name
        for rec in rdr.records:
            if rec["index"] < 0 or rec["kind"] == "embed":
                continue
            key = (rec["kind"], rec["name"].casefold())
            seen[key].append({"mod": label, "handler": rec["handler"], "flags": rec["flags"]})

    handler_overlaps = []
    non_handler_overlaps = []
    for (kind, name), entries in sorted(seen.items()):
        mods = {e["mod"] for e in entries}
        if len(mods) < 2:
            continue
        item = {
            "kind": kind,
            "name": name,
            "mods": [{"mod": e["mod"], "handler": f"0x{e['handler']:08x}" if e["handler"] else "0x0"} for e in entries],
        }
        if all(e["handler"] != 0 for e in entries):
            handler_overlaps.append(item)
        else:
            non_handler_overlaps.append(item)
    return {
        "mods": [str(p) for p in mod_paths],
        "handler_overlap_count": len(handler_overlaps),
        "non_handler_overlap_count": len(non_handler_overlaps),
        "handler_overlaps": handler_overlaps,
        "non_handler_overlaps": non_handler_overlaps,
    }


def is_mvdb(name_cf: str) -> bool:
    return name_cf.endswith("/meshvariationdb_win32")


def is_loc_ebx(name_cf: str) -> bool:
    return name_cf.startswith("localization/fs_") and name_cf.endswith("_loc")


def is_level_description(name_cf: str) -> bool:
    return "/levels/" in ("/" + name_cf) and name_cf.endswith("/description")


def is_level_data(name_cf: str) -> bool:
    if "/levels/" not in ("/" + name_cf) or name_cf.endswith("/description"):
        return False
    parts = name_cf.split("/")
    return len(parts) >= 2 and parts[-1] == parts[-2]


def _bucket_suffix(bucket: str) -> str:
    if bucket == "shared":
        return "0_Shared"
    if bucket in MODULE_DEFS:
        return MODULE_DEFS[bucket]["suffix"]
    if bucket in SUBTAG_DEFS:
        return SUBTAG_DEFS[bucket]["suffix"]
    return bucket


def _bucket_label(bucket: str) -> str:
    if bucket == "shared":
        return "共享依赖底座"
    if bucket in MODULE_DEFS:
        return MODULE_DEFS[bucket]["label"]
    if bucket in SUBTAG_DEFS:
        return SUBTAG_DEFS[bucket]["label"]
    return bucket


def parse_module_selection(spec: str | list[str]) -> list[str]:
    """Parse user module selection into canonical deduplicated module/sub-tag tokens."""
    if isinstance(spec, str):
        raw_tokens = [t.strip().casefold() for t in re.split(r"[,;\s]+", spec.strip()) if t.strip()]
    else:
        raw_tokens = [str(t).strip().casefold() for t in spec if str(t).strip()]
    if not raw_tokens:
        raise ValueError("empty module selection")
    if "all" in raw_tokens:
        if len(raw_tokens) > 1:
            raise ValueError("'all' cannot be combined with specific modules")
        return list(SELECTABLE_MODULES)

    selected: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if tok in NUM_TO_MODULE:
            canon = NUM_TO_MODULE[tok]
        elif tok in CODE_TO_SUBTAG:
            canon = CODE_TO_SUBTAG[tok]
        elif tok in MODULE_DEFS:
            canon = tok
        elif tok in SUBTAG_DEFS:
            canon = tok
        else:
            raise ValueError(f"unknown module or sub-tag: {tok}")
        if canon == "features":
            continue
        if canon not in seen:
            seen.add(canon)
            selected.append(canon)

    # Reject overlapping parent + child selections (e.g. weapons + weapons.new)
    for tok in selected:
        if tok in SUBTAG_DEFS:
            parent = SUBTAG_DEFS[tok]["parent"]
            if parent != tok and parent in seen:
                raise ValueError(f"cannot select both '{parent}' and sub-tag '{tok}'; pick one level")

    # Canonical order
    order_keys = list(SELECTABLE_MODULES) + list(SUBTAG_DEFS.keys())
    order_map = {k: i for i, k in enumerate(order_keys)}
    selected.sort(key=lambda t: order_map.get(t, 999))
    return selected


def _tag_to_parent(tag: str) -> str:
    if tag in SUBTAG_DEFS:
        return SUBTAG_DEFS[tag]["parent"]
    return "features"


def _tag_to_bucket(tag: str, selected_buckets: list[str]) -> str:
    sel_set = set(selected_buckets)
    if tag in sel_set:
        return tag
    parent = _tag_to_parent(tag)
    if parent in sel_set:
        return parent
    return "features"


def _collect_added_ebx_names(records: list[dict]) -> set[str]:
    """Return casefolded names of EBX assets flagged as Added (0x08); companion RES share their new-asset status."""
    return {
        r["name"].casefold()
        for r in records
        if r["kind"] == "ebx" and r.get("index", 0) >= 0 and (r["flags"] & 0x08)
    }


def _is_added_record(rec: dict, added_ebx_names: set[str] | None = None) -> bool:
    """True for Added (0x08) EBX assets and companion RES payloads sharing the same asset path."""
    if rec["flags"] & 0x08:
        return True
    return bool(added_ebx_names and rec["kind"] == "res" and rec["name"].casefold() in added_ebx_names)


def classify_record_tag(rec: dict, added_ebx_names: set[str] | None = None) -> str:
    """Classify a non-embed, non-bundle, non-shared-table record into a fine-grained tag."""
    kind = rec["kind"]
    if kind == "chunk":
        return "unassigned"
    nc = rec["name"].casefold()
    is_new = _is_added_record(rec, added_ebx_names)

    # 1. Voices (kept separately selectable by design)
    if any(p in nc for p in ("sound/vo/", "/vo/", "audio/vo/", "voiceover", "/dialogue/", "/chatter/", "/announcer/", "sound/core/soldier/emotes/", "sound/core/soldier/events/")):
        return "voices"

    # 2. Weapons (including weapon/optics/accessory audio, gadgets & UI icons)
    # Guard against vehicle-scoped paths (e.g. gameplay/vehicles/.../arcreticle) matching generic optics keywords.
    is_vehicle_path = (
        nc.startswith(("vehicles/", "gameplay/vehicles/", "stationary/", "emplacements/", "sound/vehicles/", "gameplay/vehiclespawnerprefabs/"))
        or "/vehicles/" in nc
    )
    if not is_vehicle_path and (
        nc.startswith(("weapons/", "gameplay/weapons/", "sound/weapons/", "animations/weapons/", "gameplay/gadgets/", "gadgets/", "sound/gadgets/", "animations/gadgets/"))
        or any(
            p in nc
            for p in (
                "/weapons/",
                "/accessories/",
                "/attachments/",
                "/optics/",
                "/gadgets/",
                "/fieldkits/",
                "/melee/",
                "sound/weapon",
                "medicalcrate",
                "ammocrate",
                "ammobag",
                "medbag",
                "weaponunlock",
                "weaponblueprint",
                "weaponcustomization",
                "weaponmodifier",
                "weaponskin",
                "weaponsocketsconfiguration",
                "uiweaponaccessorymetadata",
                "uibattlepackskinmetadata",
                "soldierweapon",
                "magnification",
                "reticle",
                "reflex",
                "ironsight",
            )
        )
    ):
        return "weapons.new" if is_new else "weapons.modified"

    # 3. Vehicles & heavy emplacements (including vehicle audio, spawners, HUD & UI icons)
    if (
        nc.startswith(("vehicles/", "gameplay/vehicles/", "stationary/", "emplacements/", "sound/vehicles/", "gameplay/vehiclespawnerprefabs/"))
        or any(
            p in nc
            for p in (
                "/vehicles/",
                "/stationary/",
                "/emplacements/",
                "vehiclespawnerprefabs",
                "vehicles_spawnable",
                "vehiclehud",
                "vhud",
                "uivehicleicons",
                "vehiclepackages",
                "vehicledeploy",
                "vehicleinventoryloadout",
                "uivehiclemetadata",
                "uivehicleaccessorymetadata",
                "vehicle_custom_",
                "vehiclecategories",
                "inputconcepts_tank",
                "gameplay/blueprintbundles/vehicle_",
                "gameplay/blueprintbundles/vehicles_",
                "/vehicle_",
                "vehiclepresentationprefab",
                "behemothstexturemapping",
            )
        )
    ):
        return "vehicles.new" if is_new else "vehicles.modified"

    # 4. Characters, soldier models, teams, specializations & new kit/hero slots (including character/kit UI icons)
    if (
        nc.startswith(("characters/", "gameplay/characters/", "soldiers/", "gameplay/soldiers/", "gameplay/teams/", "gameplay/gamemodes/teams/", "gameplay/specializations/", "gameplay/perks/", "gameplay/traits/", "fx/soldier/", "bf1bot/elitedeploy/"))
        or nc.startswith("gameplay/kits/")
        or (is_new and "/kits/" in nc)
        or (nc.startswith("ui/") and "/kits/" in nc)
        or any(p in nc for p in ("/characters/", "/soldiers/", "/specializations/", "/perks/", "specialization", "mpsoldier", "kitpickup", "kitcategories"))
    ):
        return "characters.new" if is_new else "characters.modified"

    # 5. Maps (including map loading art / environment audio under levels/)
    if is_level_description(nc) or is_level_data(nc):
        return "maps.config"
    if (
        nc.startswith(("levels/", "terrain/", "props/", "architecture/", "environments/", "sky/", "lighting/", "artassets/", "lodgroups/vegetation_"))
        or "/levels/" in nc
        or "/artassets/" in nc
    ):
        return "maps.assets"

    # 6. Global background audio & generic UI icons/textures (not owned by a subject above)
    if any(p in nc for p in ("sound/music/", "sound/ui/", "sound/menu/", "sound/ambient/", "/music/", "sound/global/")):
        return "audio.bgm"
    if nc != "ui/metadata/uiweaponmetadata" and (
        any(
            p in nc
            for p in (
                "ui/static/",
                "ui/textures/",
                "ui/icons/",
                "ui/art/",
                "ui/hud/",
                "ui/ingame/hud/",
                "ui/shared/texturemappings/",
                "ui/fonts/",
                "ui/loading/",
                "ui/frontend/",
                "ui/images/",
                "ui/ingame/customization/lightrigs/",
                "ui/ingame/deploy/",
                "ui/ingame/eor/",
                "ui/shared/logic/uioperationfactionstrings_",
                "/loadinghints_",
                "webbrowser/fonts/",
                "gameplay/emblems/",
            )
        )
        or (kind == "res" and rec.get("res_type") == 0x957C32B1 and nc.startswith("ui/"))
    ):
        return "ui.icons"

    # 7. Fallback
    return "features"


def _fb_hash_string(s: str) -> int:
    """Frostbite localization StringId hash (DJB2 seeded with 0xFFFFFFFF)."""
    h = 0xFFFFFFFF
    for b in s.encode("utf-8"):
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    return h


def _extract_id_tokens(ebx_strs: bytes) -> set[str]:
    out: set[str] = set()
    pos = 0
    n = len(ebx_strs)
    while pos < n:
        end = ebx_strs.find(b"\0", pos)
        if end < 0:
            end = n
        if end > pos + 3:
            raw = ebx_strs[pos:end]
            if raw.startswith(b"ID_"):
                out.add(raw.decode("utf-8", errors="ignore"))
        pos = end + 1
    return out


def _scan_bytes_for_guids(blob: bytes, prefix_index: dict[bytes, list[tuple[bytes, int]]]) -> set[int]:
    hits: set[int] = set()
    if not prefix_index or len(blob) < 16:
        return hits
    limit = len(blob) - 16
    p = 0
    while p <= limit:
        cands = prefix_index.get(blob[p:p + 4])
        if cands:
            slice16 = blob[p:p + 16]
            for g16, idx in cands:
                if slice16 == g16:
                    hits.add(idx)
        p += 4
    return hits


def _is_shared_table_ebx(nc: str) -> bool:
    return (
        is_loc_ebx(nc)
        or is_kit_or_netreg(nc)
        or nc == "ui/metadata/uiweaponmetadata"
        or is_mvdb(nc)
        or is_level_description(nc)
        or is_level_data(nc)
    )


def _is_pure_max_i32_table_payload(payload: bytes) -> bool:
    """Return True if an H_TABLE payload only contains format=/name=/max_i32= lines (at least one max_i32=)."""
    try:
        text = payload.decode("utf-8", errors="strict")
    except Exception:
        return False
    has_max = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("max_i32="):
            has_max = True
        elif not (line.startswith("format=") or line.startswith("name=")):
            return False
    return has_max


def analyze_dependencies(
    reader: FbmodReader,
    dropped_chunks: set[str] | None = None,
    max_res_scan_bytes: int = 16 * 1024 * 1024,
) -> dict:
    """Build lightweight static dependency graph across EBX imports and chunk GUIDs."""
    dropped = dropped_chunks or set()
    ebx_fileguid_to_idx: dict[bytes, int] = {}
    chunk_prefix_index: dict[bytes, list[tuple[bytes, int]]] = collections.defaultdict(list)
    chunk_guid_to_idx: dict[bytes, int] = {}
    edges: dict[int, set[int]] = collections.defaultdict(set)
    ebx_cache_imports: dict[int, list[bytes]] = {}
    ebx_cache_scan_bytes: dict[int, bytes] = {}
    ebx_id_tokens: dict[int, set[str]] = {}
    zero_guid = b"\0" * 16

    # Index active chunk records
    for i, r in enumerate(reader.records):
        if r["kind"] == "chunk" and r["index"] >= 0 and r["handler"] == 0:
            nc = r["name"].casefold()
            if nc in dropped:
                continue
            try:
                g16 = uuid.UUID(nc).bytes_le
            except ValueError:
                continue
            chunk_guid_to_idx[g16] = i
            chunk_prefix_index[g16[:4]].append((g16, i))

    # Read EBX headers, imports, strings, and scan body for chunks
    for i, r in enumerate(reader.records):
        if r["kind"] != "ebx" or r["index"] < 0 or r["handler"] != 0:
            continue
        if not (r["flags"] & 0x08) and _is_shared_table_ebx(r["name"].casefold()):
            continue
        try:
            raw = reader.read_unpacked(r)
        except Exception:
            continue
        if len(raw) < 64 or struct.unpack_from("<I", raw, 0)[0] != 0x0FB2D1CE:
            continue
        fg = raw[40:56]
        if fg != zero_guid:
            ebx_fileguid_to_idx[fg] = i
        try:
            parsed = parse_ebx(raw)
        except Exception:
            continue
        ebx_cache_imports[i] = parsed["imports"]
        tokens = _extract_id_tokens(parsed["strs"])
        if tokens:
            ebx_id_tokens[i] = tokens
        if chunk_prefix_index:
            ebx_cache_scan_bytes[i] = parsed["objs"] + parsed["body"]

    # Build EBX -> EBX edges
    for i, imps in ebx_cache_imports.items():
        for imp in imps:
            tgt = ebx_fileguid_to_idx.get(imp[:16])
            if tgt is not None and tgt != i:
                edges[i].add(tgt)

    # Build EBX -> chunk edges
    if chunk_prefix_index:
        for i, blob in ebx_cache_scan_bytes.items():
            hits = _scan_bytes_for_guids(blob, chunk_prefix_index)
            if hits:
                edges[i].update(hits)

        # Build RES -> chunk edges (capped to avoid decoding huge raw textures)
        for i, r in enumerate(reader.records):
            if r["kind"] != "res" or r["index"] < 0 or r["handler"] != 0:
                continue
            if r["size"] <= 0 or r["size"] > max_res_scan_bytes:
                continue
            try:
                raw = reader.read_unpacked(r)
            except Exception:
                continue
            hits = _scan_bytes_for_guids(raw, chunk_prefix_index)
            if hits:
                edges[i].update(hits)

    return {
        "ebx_fileguid_to_idx": ebx_fileguid_to_idx,
        "chunk_guid_to_idx": chunk_guid_to_idx,
        "edges": edges,
        "ebx_id_tokens": ebx_id_tokens,
    }


def _find_hard_coupled_deps(
    reader: FbmodReader,
    tags: dict[int, str],
    edges: dict[int, set[int]],
    added_ebx_names: set[str] | None = None,
) -> list[dict]:
    """Identify cross-category hard references from a source record to a new asset in another category."""
    pairs: dict[tuple[str, str], int] = collections.Counter()
    samples: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    for src_idx, targets in edges.items():
        src_tag = tags.get(src_idx, "unassigned")
        if src_tag in ("unassigned", "features"):
            continue
        src_parent = _tag_to_parent(src_tag)
        for tgt_idx in targets:
            tgt_rec = reader.records[tgt_idx]
            if tgt_rec["kind"] == "chunk":
                continue
            if not _is_added_record(tgt_rec, added_ebx_names):
                continue
            tgt_tag = tags.get(tgt_idx, "unassigned")
            if tgt_tag in ("unassigned", "features"):
                continue
            tgt_parent = _tag_to_parent(tgt_tag)
            if tgt_parent == src_parent:
                continue
            key = (src_parent, tgt_parent)
            pairs[key] += 1
            if len(samples[key]) < 5:
                samples[key].append(f"{reader.records[src_idx]['name']} -> {tgt_rec['name']}")
    out = []
    for (src_p, tgt_p), count in sorted(pairs.items()):
        out.append({
            "from_module": src_p,
            "from_label": _bucket_label(src_p),
            "to_module": tgt_p,
            "to_label": _bucket_label(tgt_p),
            "count": count,
            "samples": samples[(src_p, tgt_p)],
        })
    return out


def _absorb_exclusive_deps(
    reader: FbmodReader,
    tags: dict[int, str],
    edges: dict[int, set[int]],
    added_ebx_names: set[str] | None = None,
) -> None:
    """Re-home new generic-path assets (ui.icons/audio.bgm/features) exclusively referenced by one subject."""
    incoming: dict[int, set[int]] = collections.defaultdict(set)
    for src_idx, targets in edges.items():
        for tgt_idx in targets:
            incoming[tgt_idx].add(src_idx)

    # Weapon/accessory UI metadata names its icons by path string (often inside a table-handler
    # text payload), which the binary dependency graph cannot see: re-home those new icons to weapons.
    meta_blobs: list[bytes] = []
    for rec in reader.records:
        if rec["kind"] != "ebx" or rec.get("index", -1) < 0:
            continue
        if not rec["name"].casefold().endswith(("uiweaponmetadata", "uiweaponaccessorymetadata")):
            continue
        try:
            raw = reader.read_stored(rec) if rec["handler"] != 0 else reader.read_unpacked(rec)
        except Exception:
            continue
        meta_blobs.append(raw.lower())
    if meta_blobs:
        for idx, tag in list(tags.items()):
            if tag != "ui.icons":
                continue
            rec = reader.records[idx]
            if rec["kind"] == "chunk" or not _is_added_record(rec, added_ebx_names):
                continue
            needle = rec["name"].casefold().encode("utf-8")
            if any(needle in b for b in meta_blobs):
                tags[idx] = "weapons.new"

    for _ in range(8):
        changed = False
        for idx, tag in list(tags.items()):
            if tag not in _ABSORBABLE_TAGS:
                continue
            rec = reader.records[idx]
            if rec["kind"] == "chunk" or not _is_added_record(rec, added_ebx_names):
                continue
            src_tags = {
                tags[s]
                for s in incoming.get(idx, ())
                if tags.get(s) not in (None, "unassigned", "shared_table")
            }
            if not src_tags:
                continue
            parents = {_tag_to_parent(t) for t in src_tags}
            if len(parents) != 1:
                continue
            parent = next(iter(parents))
            if parent not in _PRIMARY_SUBJECT_PARENTS:
                continue
            new_tag = next(iter(src_tags)) if len(src_tags) == 1 else ("maps.assets" if parent == "maps" else f"{parent}.new")
            if new_tag != tag:
                tags[idx] = new_tag
                changed = True
        if not changed:
            break


def _resolve_chunk_tags_via_graph(reader: FbmodReader, tags: dict[int, str], edges: dict[int, set[int]]) -> None:
    """Assign unassigned chunk records based on which categories reference them."""
    reverse: dict[int, set[str]] = collections.defaultdict(set)
    for src_idx, targets in edges.items():
        src_tag = tags.get(src_idx, "unassigned")
        if src_tag == "unassigned":
            continue
        for tgt_idx in targets:
            if reader.records[tgt_idx]["kind"] == "chunk":
                reverse[tgt_idx].add(src_tag)
    for i, r in enumerate(reader.records):
        if r["kind"] != "chunk" or tags.get(i) != "unassigned":
            continue
        refs = reverse.get(i)
        if not refs:
            tags[i] = "features"
        elif len(refs) == 1:
            tags[i] = next(iter(refs))
        else:
            # Prefer a non-features owner if one exists, else pick deterministically.
            non_feat = sorted(t for t in refs if t != "features")
            tags[i] = non_feat[0] if non_feat else "features"

