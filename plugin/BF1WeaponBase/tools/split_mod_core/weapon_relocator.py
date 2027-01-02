"""Automated standalone relocation for BF1 stock-overriding weapon mods.

Converts a weapon mod that overwrites vanilla BF1 weapon assets (e.g.
``gameplay/weapons/smg/mp18/...`` or ``xpack1/gameplay/weapons/...``) into a
self-contained, additive-only standalone weapon package under a dedicated
namespace so it can coexist with vanilla weapons and other weapon mods without
overwriting stock blueprints, meshes, gunsway, or bullets.

Reuses ``EbxRelocationRewriter`` from ``vehicle_relocator.py`` for lossless
Frosty EBX v2 binary relocation (Partition/File GUID, Exported Instance GUIDs,
Import table, CString paths, ResourceRef RIDs, and Chunk GUIDs) with round-trip
``parse_ebx`` + ``walk_ebx_instances`` self-validation.
"""
from __future__ import annotations

import collections
import re
import struct
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .ebx_codec import _djb2, parse_ebx, walk_ebx_instances
from .vehicle_relocator import (
    AdditiveAuditReport,
    EbxRelocationRewriter,
    ModRecordReader,
    RelocatedRecord,
    _deterministic_guid_bytes,
    _deterministic_res_rid,
    _encode_relocated_records_parallel,
    _fnv1_i32,
    _make_chunk_payload,
    _sanitize_slug,
)

# Dedicated deterministic UUIDv5 namespaces for weapon relocation
_NS_WEP_FILE_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf200001")
_NS_WEP_INST_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf200002")
_NS_WEP_CHUNK_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf200003")

# Frosty global 'chunks' bundle FNV1 hash (pitfall F1 & B10):
# - SoundWaveAsset self-contained chunks MUST be registered in 0x5c4c462d,
#   otherwise music/voiceover/bayonet screams go silent in-game.
# - Streaming mesh3p LOD0/LOD1 chunks belong in 0x5c4c462d rather than resident bundles.
CHUNKS_BUNDLE_HASH = 0x5C4C462D

_AUDIO_EBX_CLASSES = frozenset({
    "SoundWaveAsset",
    "NewWaveAsset",
    "SoundPatchAsset",
    "LocalizedWaveAsset",
})


def _deterministic_weapon_res_rid(new_name: str, old_rid: int) -> int:
    """Generate a deterministic 64-bit RES RID with low bit = 1 (pitfall I2)."""
    return _deterministic_res_rid(new_name, old_rid) | 1


def _sanitize_fbmod_title(raw_title: str, fallback_slug: str) -> str:
    """Ensure Frosty .fbmod internal Title is ASCII-only (pitfall I1)."""
    ascii_only = "".join(ch for ch in (raw_title or "") if 32 <= ord(ch) <= 126)
    ascii_only = re.sub(r"\(\s*\)", "", ascii_only)
    ascii_only = re.sub(r"\s+", " ", ascii_only).strip(" -_|")
    if len(ascii_only) < 2:
        return f"Standalone Weapon - {fallback_slug}"
    return ascii_only

_WEAPON_DIR_RE = re.compile(
    r"^(?P<xpack>(?:xpack\d+/)?)gameplay/weapons/(?P<wclass>[^/]+)/(?P<wkey>[^/]+)/",
    re.IGNORECASE,
)

_IGNORED_WEAPON_CLASSES = frozenset({
    "common",
    "bundling",
    "prefabs",
    "accessories",
    "shared",
    "attachments",
    "skins",
    "camo",
    "camos",
    "fx",
    "sounds",
    "animations",
    "weaponports",
    "gadgets",
    "ui",
})

_IGNORED_WEAPON_KEYS = frozenset({
    "common",
    "bundling",
    "prefabs",
    "accessories",
    "shared",
    "attachments",
    "skins",
    "camo",
    "camos",
    "fx",
    "sounds",
    "animations",
    "ui",
    "kbullet",
    "bullets",
    "equipment",
    "gear",
    "optic",
    "optics",
    "theme",
    "deploy",
    "wpplayer",
    "rifles",
    "pistols",
    "support",
    "assault",
    "medic",
    "scout",
})

_WEAPON_ROOT_PRIORITY = {
    "SoldierWeaponBlueprint": 0,
    "SoldierWeaponUnlockAsset": 1,
    "SoldierWeaponData": 2,
    "VeniceSoldierWeaponCustomizationAsset": 3,
    "DataContainerAsset": 4,
    "BulletEntityData": 5,
    "SkinnedMeshAsset": 6,
    "RigidMeshAsset": 7,
}


@dataclass(frozen=True)
class WeaponSubgraph:
    """Closed asset subgraph for one stock-overriding weapon inside a mod."""

    weapon_key: str
    weapon_class: str
    root_prefix: str
    blueprint_name: str
    unlock_names: tuple[str, ...] = ()
    ebx_records: tuple[dict[str, Any], ...] = ()
    res_records: tuple[dict[str, Any], ...] = ()
    chunk_records: tuple[dict[str, Any], ...] = ()
    audio_chunk_names: tuple[str, ...] = ()
    streaming_chunk_names: tuple[str, ...] = ()
    shared_non_relocated: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass
class WeaponRelocationPlan:
    """Deterministic mapping table computed before rewriting weapon binary payloads."""

    weapon_key: str
    weapon_class: str
    root_prefix: str
    new_slug: str
    target_root: str
    new_blueprint_name: str
    new_bundle_name: str
    path_map: dict[str, str] = field(default_factory=dict)
    file_guid_map: dict[bytes, bytes] = field(default_factory=dict)
    inst_guid_map: dict[bytes, bytes] = field(default_factory=dict)
    res_rid_map: dict[int, int] = field(default_factory=dict)
    chunk_guid_map: dict[bytes, bytes] = field(default_factory=dict)
    skipped_shared: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def remap_path(self, raw_path: str) -> str:
        """Remap an exact path or longest matching lowercase prefix."""
        low = raw_path.lower()
        exact = self.path_map.get(low)
        if exact is not None:
            return exact
        best_old = ""
        best_new = ""
        for old_p, new_p in self.path_map.items():
            if low.startswith(old_p + "/") and len(old_p) > len(best_old):
                best_old = old_p
                best_new = new_p
        if best_old:
            return best_new + low[len(best_old):]
        return raw_path


@dataclass
class WeaponRelocationResult:
    """Complete output of relocating one stock-overriding weapon into a standalone pack."""

    plan: WeaponRelocationPlan
    records: list[RelocatedRecord]
    audit: AdditiveAuditReport
    stats: dict[str, Any] = field(default_factory=dict)


def _relocate_weapon_worker(
    args: tuple[str, WeaponSubgraph, str, str],
) -> tuple[WeaponRelocationPlan, WeaponRelocationResult]:
    """Top-level picklable worker for multi-process weapon relocation on Windows."""
    from .binary_io import FbmodReader

    mod_path, sg, new_slug, namespace = args
    reader = FbmodReader(Path(mod_path))
    rel = WeaponRelocator()
    plan = rel.build_plan(reader, sg, new_slug, namespace=namespace)
    res = rel.relocate(reader, sg, plan)
    return plan, res


class WeaponRelocator:
    """High-level facade to analyze, plan, relocate, and audit stock-overriding weapon mods."""

    _SHARED_SKIP_PREFIXES = (
        "default/settings_win32",
        "ui/",
        "gameplay/input/",
        "gameplay/kits/",
        "gameplay/teams/",
        "levels/",
        "localization/",
        "persistence/",
        "animations/antanimations/levels/",
    )

    _SHARED_SKIP_SUBSTRINGS = (
        "meshvariationdb_win32",
        "_networkregistry",
        "uiweaponmetadata",
    )

    def __init__(
        self,
        *,
        parse_fn: Callable[[bytes], dict[str, Any]] | None = None,
        walk_fn: Callable[[dict[str, Any]], tuple[list[dict[str, Any]], list[tuple[Any, ...]]]] | None = None,
    ) -> None:
        self._parse = parse_fn or parse_ebx
        self._walk = walk_fn or walk_ebx_instances

    @classmethod
    def _is_shared_global(cls, name_low: str, is_added: bool) -> bool:
        if is_added:
            return False
        if name_low.startswith(cls._SHARED_SKIP_PREFIXES):
            return True
        return any(tok in name_low for tok in cls._SHARED_SKIP_SUBSTRINGS)

    def analyze(
        self,
        reader: ModRecordReader,
        *,
        fast_scan: bool = False,
        target_prefixes: set[str] | None = None,
    ) -> list[WeaponSubgraph]:
        """Discover all stock-overriding weapons inside ``reader`` and extract closed subgraphs.

        When ``fast_scan=True``, groups weapons purely from the archive TOC without
        decompressing EBX/RES payloads (used by the GUI scan button for instant previews
        even on 15k+ record packs). When ``target_prefixes`` is provided, only those
        weapon prefixes undergo full RES/Chunk extraction.
        """
        ebx_recs = [r for r in reader.records if r["kind"] == "ebx"]
        res_recs = [r for r in reader.records if r["kind"] == "res"]
        chunk_recs = [r for r in reader.records if r["kind"] == "chunk"]

        # Group weapon-folder EBX records by (root_prefix, wclass, wkey)
        grouped: dict[str, dict[str, Any]] = {}
        shared_global_set: set[str] = set()
        relocatable_ebx_by_fg: dict[bytes, dict[str, Any]] = {}
        ebx_imports_by_name: dict[str, list[bytes]] = {}
        root_class_by_name: dict[str, str] = {}
        unpacked_ebx_cache: dict[str, bytes] = {}

        use_fast_hdr = (self._parse is parse_ebx and self._walk is walk_ebx_instances)
        known_cls_by_hash = {
            _djb2(cname): cname
            for cname in (set(_WEAPON_ROOT_PRIORITY) | set(_AUDIO_EBX_CLASSES))
        }

        for rec in ebx_recs:
            if rec.get("handler", 0) != 0 or rec.get("index", 0) < 0:
                continue
            nl = rec["name"].lower()
            is_added = bool(rec.get("flags", 0) & 0x08)
            is_shared = self._is_shared_global(nl, is_added)
            if is_shared:
                shared_global_set.add(nl)
                continue

            rcls = ""
            if not fast_scan:
                try:
                    raw = reader.read_unpacked(rec)
                except Exception:
                    continue
                unpacked_ebx_cache[nl] = raw
                if len(raw) >= 64:
                    if use_fast_hdr:
                        magic = struct.unpack_from("<I", raw, 0)[0]
                        if magic == 0x0FB2D1CE:
                            imp = struct.unpack_from("<I", raw, 12)[0]
                            rep, _, _, nc, nf, ns = struct.unpack_from("<6H", raw, 16)
                            ebx_imports_by_name[nl] = [
                                raw[64 + 32 * i : 80 + 32 * i] for i in range(imp)
                            ]
                            relocatable_ebx_by_fg[raw[40:56]] = rec
                            if rep > 0 and nc > 0:
                                d0 = 64 + 32 * imp
                                class_at = d0 + ns + 16 * nf
                                inst_at = class_at + 16 * nc
                                if inst_at + 2 <= len(raw):
                                    cidx = struct.unpack_from("<H", raw, inst_at)[0]
                                    if cidx < nc:
                                        chash = struct.unpack_from("<I", raw, class_at + 16 * cidx)[0]
                                        rcls = known_cls_by_hash.get(chash, "")
                                        if rcls:
                                            root_class_by_name[nl] = rcls
                    else:
                        try:
                            p_rec = self._parse(raw)
                            ebx_imports_by_name[nl] = [imp[:16] for imp in p_rec["imports"]]
                            _, insts = self._walk(p_rec)
                            if insts:
                                rcls = str(insts[0][2] or "")
                                root_class_by_name[nl] = rcls
                            relocatable_ebx_by_fg[raw[40:56]] = rec
                        except Exception:
                            pass

            m = _WEAPON_DIR_RE.match(nl)
            if m:
                wclass = m.group("wclass").lower()
                wkey = m.group("wkey").lower()
                if wclass in _IGNORED_WEAPON_CLASSES or wkey in _IGNORED_WEAPON_KEYS:
                    continue
                prefix = m.group(0).lower()
                bucket = grouped.setdefault(
                    prefix,
                    {
                        "weapon_key": wkey,
                        "weapon_class": wclass,
                        "root_prefix": prefix,
                        "recs": [],
                        "unlocks": [],
                    },
                )
                bucket["recs"].append(rec)
                if rcls == "SoldierWeaponUnlockAsset" or (fast_scan and f"/u_{wkey}" in nl):
                    bucket["unlocks"].append(nl)

        shared_global = tuple(sorted(shared_global_set))
        all_prefixes = set(grouped.keys())
        norm_targets = {p.lower() for p in target_prefixes} if target_prefixes else None
        subgraphs: list[WeaponSubgraph] = []

        # Pre-index chunk GUIDs once outside the weapon loop
        parsed_chunks: list[tuple[bytes, dict[str, Any], str]] = []
        if not fast_scan:
            for crec in chunk_recs:
                try:
                    cguid_le = uuid.UUID(crec["name"]).bytes_le
                except ValueError:
                    continue
                parsed_chunks.append((cguid_le, crec, crec["name"].lower()))

        for prefix in sorted(grouped.keys()):
            if norm_targets is not None and prefix not in norm_targets:
                continue
            g = grouped[prefix]
            wkey = g["weapon_key"]
            wclass = g["weapon_class"]
            other_prefixes = tuple(op for op in all_prefixes if op != prefix)

            # Pick best primary blueprint/root EBX name
            seed_recs: list[dict[str, Any]] = g["recs"]
            best_bp = min(
                seed_recs,
                key=lambda r: (
                    _WEAPON_ROOT_PRIORITY.get(root_class_by_name.get(r["name"].lower(), ""), 99),
                    0 if r["name"].lower().endswith(f"/{wkey}") else 1,
                    len(r["name"]),
                ),
            )["name"].lower()

            sub_ebx: list[dict[str, Any]] = []
            seen_ebx: set[str] = set()
            queue: collections.deque[str] = collections.deque()
            for rec in seed_recs:
                nl = rec["name"].lower()
                if nl not in seen_ebx:
                    seen_ebx.add(nl)
                    sub_ebx.append(rec)
                    queue.append(nl)

            # BFS transitive closure over imports to pull in cross-folder bullets/meshes/textures/unlocks
            if not fast_scan:
                while queue:
                    cur_nl = queue.popleft()
                    for imp_fg in ebx_imports_by_name.get(cur_nl, ()):
                        dep = relocatable_ebx_by_fg.get(imp_fg)
                        if dep is None:
                            continue
                        dnl = dep["name"].lower()
                        if other_prefixes and dnl.startswith(other_prefixes):
                            continue
                        if dnl not in seen_ebx:
                            seen_ebx.add(dnl)
                            sub_ebx.append(dep)
                            queue.append(dnl)

            sub_res: list[dict[str, Any]] = []
            seen_res: set[str] = set()
            for rec in res_recs:
                nl = rec["name"].lower()
                if nl.startswith(prefix) or nl in seen_ebx:
                    if nl not in seen_res:
                        seen_res.add(nl)
                        sub_res.append(rec)

            sub_chunks: list[dict[str, Any]] = []
            audio_chunk_names: list[str] = []
            streaming_chunk_names: list[str] = []
            if not fast_scan and parsed_chunks:
                sub_ebx_blobs = {
                    r["name"].lower(): unpacked_ebx_cache.get(r["name"].lower()) or reader.read_unpacked(r)
                    for r in sub_ebx
                }
                sound_blobs = [
                    sub_ebx_blobs[r["name"].lower()]
                    for r in sub_ebx
                    if root_class_by_name.get(r["name"].lower(), "") in _AUDIO_EBX_CLASSES
                ]
                rel_blobs = (
                    [reader.read_unpacked(r) for r in sub_res]
                    + [r.get("extra_bytes", b"") for r in sub_res]
                    + list(sub_ebx_blobs.values())
                )
                joined_rel = b"\x00".join(b for b in rel_blobs if b)
                joined_sound = b"\x00".join(b for b in sound_blobs if b) if sound_blobs else b""
                for cguid_le, crec, cnl in parsed_chunks:
                    if cguid_le in joined_rel:
                        sub_chunks.append(crec)
                        if joined_sound and cguid_le in joined_sound:
                            audio_chunk_names.append(cnl)
                        src_bundles = tuple(crec.get("bundles") or ())
                        if CHUNKS_BUNDLE_HASH in src_bundles and len(src_bundles) == 1:
                            streaming_chunk_names.append(cnl)

            warnings: list[str] = []
            if shared_global:
                warnings.append(
                    f"源包同时改动了 {len(shared_global)} 项全局共享表"
                    f"（如 {', '.join(shared_global[:3])}），已排除在武器重定位之外以保证零覆盖。"
                )
            if not fast_scan and not any(root_class_by_name.get(r["name"].lower()) == "SoldierWeaponBlueprint" for r in sub_ebx):
                warnings.append("包内未包含主 SoldierWeaponBlueprint，仅对包含的附属资产（如模型/弹药/手感）做独立重定位。")

            subgraphs.append(
                WeaponSubgraph(
                    weapon_key=wkey,
                    weapon_class=wclass,
                    root_prefix=prefix,
                    blueprint_name=best_bp,
                    unlock_names=tuple(sorted(g["unlocks"])),
                    ebx_records=tuple(sub_ebx),
                    res_records=tuple(sub_res),
                    chunk_records=tuple(sub_chunks),
                    audio_chunk_names=tuple(sorted(set(audio_chunk_names))),
                    streaming_chunk_names=tuple(sorted(set(streaming_chunk_names))),
                    shared_non_relocated=shared_global,
                    warnings=tuple(warnings),
                )
            )

        return subgraphs

    @classmethod
    def detect_res_only_mesh_weapons(
        cls,
        reader: ModRecordReader,
        *,
        existing_prefixes: Iterable[str] = (),
    ) -> list[dict[str, Any]]:
        """Detect stock-overriding weapon mesh mods that only carry RES/Chunk records (0 EBX).

        These pure-RES mesh replacements cannot be relocated by ``WeaponRelocator`` alone
        because there is no weapon blueprint EBX in the source archive, but surfacing them
        avoids a misleading "no weapon assets found" message in the UI.
        """
        skip_prefixes = {p.lower() for p in existing_prefixes}
        grouped: dict[str, dict[str, Any]] = {}
        for rec in reader.records:
            if rec.get("kind") != "res":
                continue
            nl = str(rec.get("name") or "").lower()
            m = _WEAPON_DIR_RE.match(nl)
            if not m:
                continue
            wclass = m.group("wclass").lower()
            wkey = m.group("wkey").lower()
            if wclass in _IGNORED_WEAPON_CLASSES or wkey in _IGNORED_WEAPON_KEYS:
                continue
            prefix = m.group(0).lower()
            if prefix in skip_prefixes:
                continue
            leaf = nl.rsplit("/", 1)[-1]
            is_mesh = (
                "_mesh" in leaf
                or leaf.endswith("mesh1p")
                or leaf.endswith("mesh3p")
                or int(rec.get("res_type") or 0) == 0x49B156D4
            )
            bucket = grouped.setdefault(
                prefix,
                {
                    "weapon_key": wkey,
                    "weapon_class": wclass,
                    "root_prefix": prefix,
                    "mesh_res_names": [],
                    "texture_res_count": 0,
                    "res_count": 0,
                },
            )
            bucket["res_count"] += 1
            if is_mesh:
                bucket["mesh_res_names"].append(nl)
            elif leaf.startswith("t_") or int(rec.get("res_type") or 0) == 0x6BDE20BA:
                bucket["texture_res_count"] += 1
        out: list[dict[str, Any]] = []
        for prefix in sorted(grouped.keys()):
            g = grouped[prefix]
            if not g["mesh_res_names"]:
                continue
            out.append({
                "weapon_key": g["weapon_key"],
                "weapon_class": g["weapon_class"],
                "root_prefix": g["root_prefix"],
                "mesh_res_count": len(g["mesh_res_names"]),
                "mesh_res_names": list(g["mesh_res_names"]),
                "texture_res_count": g["texture_res_count"],
                "res_count": g["res_count"],
            })
        return out

    def build_plan(
        self,
        reader: ModRecordReader,
        subgraph: WeaponSubgraph,
        new_slug: str,
        *,
        namespace: str = "gameplay/weapons/standalone",
        clone_chunks: bool = True,
    ) -> WeaponRelocationPlan:
        """Build a deterministic, collision-free ``WeaponRelocationPlan`` for ``subgraph``."""
        slug = _sanitize_slug(new_slug)
        ns = namespace.strip("/").lower() or "gameplay/weapons/standalone"
        target_root = f"{ns}/{slug}"
        new_bundle = f"{target_root}/{slug}_bundle"
        new_bp = f"{target_root}/{slug}"

        plan = WeaponRelocationPlan(
            weapon_key=subgraph.weapon_key,
            weapon_class=subgraph.weapon_class,
            root_prefix=subgraph.root_prefix,
            new_slug=slug,
            target_root=target_root,
            new_blueprint_name=new_bp,
            new_bundle_name=new_bundle,
            skipped_shared=list(subgraph.shared_non_relocated),
            warnings=list(subgraph.warnings),
        )

        old_prefix = subgraph.root_prefix.lower()
        wkey = subgraph.weapon_key.lower()

        def _map_asset_path(old_name: str) -> str:
            nl = old_name.lower()
            if nl == subgraph.blueprint_name.lower() and nl.endswith(f"/{wkey}"):
                return new_bp
            if nl.startswith(old_prefix):
                rel = nl[len(old_prefix):]
                if rel == wkey:
                    rel = slug
                elif rel.startswith(wkey + "_"):
                    rel = slug + rel[len(wkey):]
                elif rel.startswith("u_" + wkey):
                    rel = "u_" + slug + rel[len("u_" + wkey):]
                return f"{target_root}/{rel}".lower()
            if nl.startswith("gameplay/weapons/"):
                tail = nl[len("gameplay/weapons/"):]
                return f"{target_root}/deps/{tail}".lower()
            return f"{target_root}/deps/{nl.rsplit('/', 1)[-1]}".lower()

        for rec in subgraph.ebx_records:
            old_low = rec["name"].lower()
            new_low = _map_asset_path(old_low)
            plan.path_map[old_low] = new_low

            raw = reader.read_unpacked(rec)
            if len(raw) < 64:
                continue
            parsed = self._parse(raw)
            classes, insts = self._walk(parsed)
            old_fg = raw[40:56]
            plan.file_guid_map[old_fg] = _deterministic_guid_bytes(_NS_WEP_FILE_GUID, f"{new_low}|file")
            for idx, inst in enumerate(insts):
                _, cidx, _, fbase, _, is_exp = inst
                if not is_exp:
                    continue
                align = max(classes[cidx]["align"], 1) if 0 <= cidx < len(classes) else 4
                guid_off = fbase - (16 if align != 4 else 8)
                if 0 <= guid_off <= len(parsed["objs"]) - 16:
                    old_ig = parsed["objs"][guid_off:guid_off + 16]
                    plan.inst_guid_map[old_ig] = _deterministic_guid_bytes(_NS_WEP_INST_GUID, f"{new_low}|inst|{idx}")

        for rec in subgraph.res_records:
            old_low = rec["name"].lower()
            new_low = _map_asset_path(old_low)
            plan.path_map.setdefault(old_low, new_low)
            old_rid = int(rec.get("res_rid", 0))
            if not old_rid:
                extra = rec.get("extra_bytes", b"")
                if len(extra) >= 12:
                    old_rid = struct.unpack_from("<Q", extra, 4)[0]
            if old_rid and old_rid not in plan.res_rid_map:
                plan.res_rid_map[old_rid] = _deterministic_weapon_res_rid(new_low, old_rid)

        if clone_chunks:
            for crec in subgraph.chunk_records:
                try:
                    old_cguid = uuid.UUID(crec["name"]).bytes_le
                except ValueError:
                    continue
                if old_cguid not in plan.chunk_guid_map:
                    plan.chunk_guid_map[old_cguid] = _deterministic_guid_bytes(
                        _NS_WEP_CHUNK_GUID, f"{target_root}|chunk|{crec['name'].lower()}"
                    )

        return plan

    def relocate(
        self,
        reader: ModRecordReader,
        subgraph: WeaponSubgraph,
        plan: WeaponRelocationPlan,
    ) -> WeaponRelocationResult:
        """Execute ``plan`` on ``subgraph``, producing additive-only relocated records + audit."""
        rewriter = EbxRelocationRewriter(plan, parse_fn=self._parse, walk_fn=self._walk)
        relocated: list[RelocatedRecord] = []
        agg_stats: dict[str, Any] = {
            "ebx_relocated": 0,
            "res_relocated": 0,
            "chunks_relocated": 0,
            "audio_chunks_registered": 0,
            "streaming_chunks_preserved": 0,
            "imports_remapped": 0,
            "cstrings_remapped": 0,
            "res_refs_remapped": 0,
            "chunk_refs_remapped": 0,
        }

        for rec in subgraph.ebx_records:
            old_low = rec["name"].lower()
            new_low = plan.path_map[old_low]
            raw = reader.read_unpacked(rec)
            if len(raw) >= 64:
                new_raw, st = rewriter.rewrite(raw)
                agg_stats["imports_remapped"] += st.get("imports_remapped", 0)
                agg_stats["cstrings_remapped"] += st.get("cstrings_remapped", 0)
                agg_stats["res_refs_remapped"] += st.get("res_refs_remapped", 0)
            else:
                new_raw = raw
            relocated.append(
                RelocatedRecord(
                    kind="ebx",
                    old_name=old_low,
                    new_name=new_low,
                    payload=new_raw,
                    flags=0x08,
                )
            )
            agg_stats["ebx_relocated"] += 1

        for rec in subgraph.res_records:
            old_low = rec["name"].lower()
            new_low = plan.path_map.get(old_low, old_low)
            raw = reader.read_unpacked(rec)
            buf = bytearray(raw)
            for old_cg, new_cg in plan.chunk_guid_map.items():
                pos = 0
                while True:
                    hit = buf.find(old_cg, pos)
                    if hit < 0:
                        break
                    buf[hit:hit + 16] = new_cg
                    agg_stats["chunk_refs_remapped"] += 1
                    pos = hit + 16
            old_rid = int(rec.get("res_rid", 0))
            if not old_rid and len(rec.get("extra_bytes", b"")) >= 12:
                old_rid = struct.unpack_from("<Q", rec["extra_bytes"], 4)[0]
            new_rid = plan.res_rid_map.get(old_rid, old_rid)
            ext_buf = bytearray(rec.get("extra_bytes", b""))
            if len(ext_buf) >= 16:
                struct.pack_into("<Q", ext_buf, 4, new_rid)
                for old_cg, new_cg in plan.chunk_guid_map.items():
                    epos = 16
                    while True:
                        ehit = ext_buf.find(old_cg, epos)
                        if ehit < 0:
                            break
                        ext_buf[ehit:ehit + 16] = new_cg
                        agg_stats["chunk_refs_remapped"] += 1
                        epos = ehit + 16
            else:
                ext_buf = bytearray(struct.pack("<IQI", int(rec.get("res_type", 0)), new_rid, 0))
            relocated.append(
                RelocatedRecord(
                    kind="res",
                    old_name=old_low,
                    new_name=new_low,
                    payload=bytes(buf),
                    flags=0x08,
                    res_type=int(rec.get("res_type", 0)),
                    res_rid=new_rid,
                    extra_bytes=bytes(ext_buf),
                )
            )
            agg_stats["res_relocated"] += 1

        audio_chunk_set = set(subgraph.audio_chunk_names)
        streaming_chunk_set = set(subgraph.streaming_chunk_names)
        full_bundle_name = f"win32/{plan.new_bundle_name.lower()}"
        bundle_hash = _fnv1_i32(full_bundle_name)

        for crec in subgraph.chunk_records:
            old_low = crec["name"].lower()
            try:
                old_cguid = uuid.UUID(old_low).bytes_le
            except ValueError:
                continue
            new_cguid = plan.chunk_guid_map.get(old_cguid, old_cguid)
            new_name = str(uuid.UUID(bytes_le=new_cguid))
            chunk_extra = crec.get("extra_bytes", b"")
            if len(chunk_extra) != 24:
                chunk_extra = b"\x00" * 24
            chunk_bundles: tuple[int, ...] = ()
            if old_low in audio_chunk_set:
                # Pitfall F1: SoundWaveAsset chunks MUST register in 0x5c4c462d + weapon bundle
                chunk_bundles = (bundle_hash, CHUNKS_BUNDLE_HASH)
                agg_stats["audio_chunks_registered"] += 1
            elif old_low in streaming_chunk_set:
                # Pitfall B10: streaming LOD chunks stay in 0x5c4c462d only
                chunk_bundles = (CHUNKS_BUNDLE_HASH,)
                agg_stats["streaming_chunks_preserved"] += 1
            chunk_payload, chunk_orig_size, chunk_slice = _make_chunk_payload(reader, crec)
            relocated.append(
                RelocatedRecord(
                    kind="chunk",
                    old_name=old_low,
                    new_name=new_name,
                    payload=chunk_payload,
                    flags=0x08,
                    bundles=chunk_bundles,
                    extra_bytes=chunk_extra,
                    payload_slice=chunk_slice,
                    orig_size=chunk_orig_size,
                )
            )
            agg_stats["chunks_relocated"] += 1

        audit = self.audit_additive(plan, relocated)
        return WeaponRelocationResult(plan=plan, records=relocated, audit=audit, stats=agg_stats)

    def audit_additive(
        self,
        plan: WeaponRelocationPlan,
        relocated: Iterable[RelocatedRecord],
    ) -> AdditiveAuditReport:
        """Verify that relocated weapon records touch zero original stock paths or shared globals."""
        recs = list(relocated)
        stock_paths = {p.lower() for p in plan.path_map.keys()}
        stock_paths.update(p.lower() for p in plan.skipped_shared)
        violations: list[str] = []
        ebx_cnt = res_cnt = chunk_cnt = 0

        for r in recs:
            nl = r.new_name.lower()
            if r.kind == "ebx":
                ebx_cnt += 1
            elif r.kind == "res":
                res_cnt += 1
            elif r.kind == "chunk":
                chunk_cnt += 1

            if r.kind == "res" and r.res_rid and (r.res_rid & 1) == 0:
                violations.append(f"res RID low bit is 0 (must be odd, pitfall I2): {nl} ({hex(r.res_rid)})")

            if r.kind in ("ebx", "res"):
                if nl in stock_paths:
                    violations.append(f"{r.kind} path collides with stock asset: {nl}")
                if nl != nl.strip() or not nl.startswith(plan.target_root.lower()):
                    violations.append(f"{r.kind} path escaped target namespace '{plan.target_root}': {nl}")

        return AdditiveAuditReport(
            passed=len(violations) == 0,
            violations=violations,
            relocated_ebx_count=ebx_cnt,
            relocated_res_count=res_cnt,
            relocated_chunk_count=chunk_cnt,
        )


class WeaponRegistryMounter:
    """Writes a relocated standalone weapon as an additive-only Frosty v5 .fbmod."""

    def write_standalone_fbmod(
        self,
        result: WeaponRelocationResult,
        dest_path: str | Path,
        *,
        base_dir: str | Path | None = None,
        faction_mode: str = "all",
        target_factions: list[str] | None = None,
        class_mode: str = "follow_mod",
        target_classes: list[str] | None = None,
        title: str = "",
        author: str = "",
        version: str = "",
        superbundle: str = "win32/globals",
        bundle_type: int = 2,
        source_reader: object | None = None,
        title_suffix: str = "(Standalone)",
    ) -> dict[str, Any]:
        """Materialize a relocated standalone weapon as a valid additive-only Frosty v5 .fbmod."""
        from .binary_io import (
            BF1_STOCK_HEAD,
            FbmodReader,
            build_derived_mod_details,
            encode_cas,
            extract_source_mod_embeds,
            write_fbmod_streaming,
        )
        from .ebx_codec import check_ebx_layout
        from .relocator_mounter import build_weapon_kit_mount_specs

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        plan = result.plan

        all_recs = list(result.records)
        full_bundle_name = f"win32/{plan.new_bundle_name.lower()}"
        bundle_hash = _fnv1_i32(full_bundle_name)
        bundle_extra = superbundle.encode("ascii") + b"\x00" + struct.pack("<I", int(bundle_type))

        specs: list[dict[str, Any]] = [
            {
                "kind": "bundle",
                "name": full_bundle_name,
                "size": 0,
                "flags": 0x08,
                "handler": 0,
                "user_data": "",
                "bundles": (),
                "extra_bytes": bundle_extra,
                "payload_slice": None,
            }
        ]

        shuffled_ebx: list[str] = []
        encoded_blobs = _encode_relocated_records_parallel(all_recs, encode_cas)
        for rec, stored in zip(all_recs, encoded_blobs):
            if rec.kind == "ebx" and len(rec.payload) >= 64:
                shuf = check_ebx_layout(rec.payload)
                if shuf:
                    shuffled_ebx.append(rec.new_name)
            spec: dict[str, Any] = {
                "kind": rec.kind,
                "name": rec.new_name.lower(),
                "size": rec.orig_size if rec.payload_slice is not None else len(rec.payload),
                "flags": rec.flags | 0x08,
                "handler": 0,
                "user_data": "",
                "bundles": rec.bundles if rec.bundles else (bundle_hash,),
                "extra_bytes": rec.extra_bytes,
            }
            if rec.payload_slice is not None:
                spec["payload_slice"] = rec.payload_slice
            else:
                spec["payload_bytes"] = stored
            specs.append(spec)

        mount_specs, mount_report = build_weapon_kit_mount_specs(
            Path(base_dir) if base_dir is not None else None,
            new_slug=plan.new_slug,
            weapon_class=plan.weapon_class,
            relocated_records=all_recs,
            faction_mode=faction_mode,
            target_factions=target_factions,
            class_mode=class_mode,
            target_classes=target_classes,
        )
        specs.extend(mount_specs)

        extra_desc = (
            f"Auto-relocated standalone weapon '{plan.new_slug}' (from stock '{plan.weapon_key}'). "
            f"Additive-only: {len(all_recs)} assets in bundle {full_bundle_name}, "
            f"{len(mount_specs)} kit table mount(s)."
        )
        details = build_derived_mod_details(
            source_reader,
            title=title,
            title_suffix=title_suffix,
            fallback_title=_sanitize_fbmod_title(title, plan.new_slug),
            default_author="BF1WeaponBase WeaponRelocator",
            default_category="Weapons",
            default_version="1.0",
            author=author,
            version=version,
            extra_description=extra_desc,
        )
        mod_title = details[0]
        embed_specs = extract_source_mod_embeds(source_reader)
        slots, nbytes = write_fbmod_streaming(dest, "bf1", BF1_STOCK_HEAD, details, embed_specs + specs)

        verify_reader = FbmodReader(dest)
        rid_odd_ok = all(
            (r.res_rid & 1) == 1
            for r in all_recs
            if r.kind == "res" and r.res_rid
        )
        return {
            "output": str(dest),
            "mod_title": mod_title,
            "records": len(verify_reader.records),
            "slots": slots,
            "bytes": nbytes,
            "bundle_name": full_bundle_name,
            "bundle_hash": bundle_hash,
            "audit_passed": result.audit.passed,
            "rid_odd_ok": rid_odd_ok,
            "audio_chunks_registered": int(result.stats.get("audio_chunks_registered", 0)),
            "streaming_chunks_preserved": int(result.stats.get("streaming_chunks_preserved", 0)),
            "shuffled_ebx": shuffled_ebx,
            "mounted_kits": mount_report["mounted_kits"],
            "mounted_unlocks": mount_report["mounted_unlocks"],
            "unmounted_custom_factions": mount_report["unmounted_custom_factions"],
            "unmounted_custom_classes": mount_report["unmounted_custom_classes"],
            "mount_skipped_reason": mount_report["skipped_reason"],
        }

    def write_combined_fbmod(
        self,
        items: list[dict[str, Any]],
        dest_path: str | Path,
        *,
        base_dir: str | Path | None = None,
        pack_slug: str = "combined_weapons",
        title: str = "",
        author: str = "",
        version: str = "",
        superbundle: str = "win32/globals",
        bundle_type: int = 2,
        source_reader: object | None = None,
        title_suffix: str = "",
    ) -> dict[str, Any]:
        """Materialize multiple relocated standalone weapons into one additive Frosty v5 .fbmod."""
        from .binary_io import (
            BF1_STOCK_HEAD,
            FbmodReader,
            build_derived_mod_details,
            encode_cas,
            extract_source_mod_embeds,
            write_fbmod_streaming,
        )
        from .ebx_codec import check_ebx_layout
        from .relocator_mounter import build_weapon_kit_mount_specs, merge_table_handler_specs

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        bundle_extra = superbundle.encode("ascii") + b"\x00" + struct.pack("<I", int(bundle_type))

        raw_specs: list[dict[str, Any]] = []
        bundle_names: list[str] = []
        shuffled_ebx: list[str] = []
        mounted_kits: list[str] = []
        mounted_unlocks: list[str] = []
        unmounted_custom_factions: list[str] = []
        unmounted_custom_classes: list[str] = []
        all_audit_passed = True
        rid_odd_ok = True
        audio_chunks_registered = 0
        streaming_chunks_preserved = 0
        total_assets = 0

        for it in items:
            result: WeaponRelocationResult = it["result"]
            fac_mode = str(it.get("faction_mode") or "all")
            fac_targets = it.get("target_factions")
            cls_mode = str(it.get("class_mode") or "follow_mod")
            cls_targets = it.get("target_classes")
            plan = result.plan

            all_recs = list(result.records)
            all_audit_passed = all_audit_passed and bool(result.audit.passed)
            audio_chunks_registered += int(result.stats.get("audio_chunks_registered", 0))
            streaming_chunks_preserved += int(result.stats.get("streaming_chunks_preserved", 0))
            if not all((r.res_rid & 1) == 1 for r in all_recs if r.kind == "res" and r.res_rid):
                rid_odd_ok = False

            full_bundle_name = f"win32/{plan.new_bundle_name.lower()}"
            bundle_hash = _fnv1_i32(full_bundle_name)
            bundle_names.append(full_bundle_name)
            raw_specs.append({
                "kind": "bundle",
                "name": full_bundle_name,
                "size": 0,
                "flags": 0x08,
                "handler": 0,
                "user_data": "",
                "bundles": (),
                "extra_bytes": bundle_extra,
                "payload_slice": None,
            })

            encoded_blobs = _encode_relocated_records_parallel(all_recs, encode_cas)
            for rec, stored in zip(all_recs, encoded_blobs):
                if rec.kind == "ebx" and len(rec.payload) >= 64:
                    shuf = check_ebx_layout(rec.payload)
                    if shuf:
                        shuffled_ebx.append(rec.new_name)
                spec: dict[str, Any] = {
                    "kind": rec.kind,
                    "name": rec.new_name.lower(),
                    "size": rec.orig_size if rec.payload_slice is not None else len(rec.payload),
                    "flags": rec.flags | 0x08,
                    "handler": 0,
                    "user_data": "",
                    "bundles": rec.bundles if rec.bundles else (bundle_hash,),
                    "extra_bytes": rec.extra_bytes,
                }
                if rec.payload_slice is not None:
                    spec["payload_slice"] = rec.payload_slice
                else:
                    spec["payload_bytes"] = stored
                raw_specs.append(spec)
            total_assets += len(all_recs)

            mount_specs, mount_report = build_weapon_kit_mount_specs(
                Path(base_dir) if base_dir is not None else None,
                new_slug=plan.new_slug,
                weapon_class=plan.weapon_class,
                relocated_records=all_recs,
                faction_mode=fac_mode,
                target_factions=fac_targets,
                class_mode=cls_mode,
                target_classes=cls_targets,
            )
            raw_specs.extend(mount_specs)
            for mk in mount_report["mounted_kits"]:
                if mk not in mounted_kits:
                    mounted_kits.append(mk)
            for mu in mount_report["mounted_unlocks"]:
                if mu not in mounted_unlocks:
                    mounted_unlocks.append(mu)
            for uf in mount_report["unmounted_custom_factions"]:
                if uf not in unmounted_custom_factions:
                    unmounted_custom_factions.append(uf)
            for uc in mount_report["unmounted_custom_classes"]:
                if uc not in unmounted_custom_classes:
                    unmounted_custom_classes.append(uc)

        specs = merge_table_handler_specs(raw_specs, owner=pack_slug)
        slugs = [it["result"].plan.new_slug for it in items]
        auto_suffix = title_suffix or f"(Standalone Pack x{len(items)})"
        extra_desc = (
            f"Combined additive standalone weapons ({len(items)}): {', '.join(slugs)}. "
            f"{total_assets} assets across {len(bundle_names)} bundle(s), "
            f"{len(mounted_kits)} kit table mount(s)."
        )
        details = build_derived_mod_details(
            source_reader,
            title=title,
            title_suffix=auto_suffix,
            fallback_title=_sanitize_fbmod_title(title, pack_slug),
            default_author="BF1WeaponBase WeaponRelocator",
            default_category="Weapons",
            default_version="1.0",
            author=author,
            version=version,
            extra_description=extra_desc,
        )
        mod_title = details[0]
        embed_specs = extract_source_mod_embeds(source_reader)
        slots, nbytes = write_fbmod_streaming(dest, "bf1", BF1_STOCK_HEAD, details, embed_specs + specs)

        verify_reader = FbmodReader(dest)
        return {
            "output": str(dest),
            "mod_title": mod_title,
            "records": len(verify_reader.records),
            "slots": slots,
            "bytes": nbytes,
            "bundle_name": ", ".join(bundle_names),
            "bundle_names": bundle_names,
            "audit_passed": all_audit_passed,
            "rid_odd_ok": rid_odd_ok,
            "audio_chunks_registered": audio_chunks_registered,
            "streaming_chunks_preserved": streaming_chunks_preserved,
            "shuffled_ebx": shuffled_ebx,
            "mounted_kits": mounted_kits,
            "mounted_unlocks": mounted_unlocks,
            "unmounted_custom_factions": unmounted_custom_factions,
            "unmounted_custom_classes": unmounted_custom_classes,
            "mount_skipped_reason": "" if mounted_kits else "未配置原版缓存或无解锁资产",
        }
