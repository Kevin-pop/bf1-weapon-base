"""Automated standalone relocation for BF1 stock-overriding vehicle mods.

Converts a vehicle mod that overwrites vanilla BF1 vehicle assets (e.g.,
``gameplay/vehicles/ger_halberstadt_clii/...``) into a self-contained,
additive-only standalone vehicle under a dedicated namespace so it can coexist
with vanilla vehicles and other vehicle/skin mods without mesh or blueprint
collisions.

Architecture (matching ``split_mod_core`` design patterns):
  - **Strategy + Registry** (``VehicleArchetypeStrategy`` /
    ``VEHICLE_ARCHETYPE_REGISTRY``): classifies stock vehicles (attack planes,
    light tanks, generic vehicles), extracts closed subgraphs, and produces
    additive ``BlueprintBundle`` / spawn-pool registration metadata.
  - **Builder / Rewriter** (``EbxRelocationRewriter``): performs lossless
    Frosty EBX v2 binary relocation (Partition/File GUID, exported Instance
    GUIDs, 32-byte Import table, ``CString`` path table with 16-byte section
    alignment, ``ResourceRef`` 64-bit RES RIDs, and ``Guid`` chunk references)
    with round-trip ``parse_ebx`` + ``walk_ebx_instances`` self-validation.
  - **Facade / Pipeline** (``VehicleRelocator``): ``analyze`` -> ``build_plan``
    -> ``relocate`` -> ``audit_additive``.
"""
from __future__ import annotations

import collections
import hashlib
import struct
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from .ebx_codec import _djb2, parse_ebx, walk_ebx_instances


# ---------------------------------------------------------------------------
# Frostbite EBX v2 constants
# ---------------------------------------------------------------------------

EBX_MAGIC_V2 = 0x0FB2D1CE

_FTYPE_STRUCT = 2
_FTYPE_POINTER = 3
_FTYPE_ARRAY = 4
_FTYPE_CSTRING = 7
_FTYPE_GUID = 21
_FTYPE_RESOURCE_REF = 23

# Deterministic UUIDv5 namespaces for reproducible relocations across runs.
_NS_FILE_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf100001")
_NS_INST_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf100002")
_NS_CHUNK_GUID = uuid.UUID("7f3b5c10-9e42-4c8d-b2d1-0000bf100003")


def _pad16_len(n: int) -> int:
    return (16 - (n % 16)) % 16


def _deterministic_guid_bytes(namespace: uuid.UUID, key: str) -> bytes:
    """Return a deterministic 16-byte Frostbite GUID (little-endian layout)."""
    return uuid.uuid5(namespace, key).bytes_le


def _deterministic_res_rid(new_path: str, old_rid: int) -> int:
    """Derive a deterministic non-zero 64-bit Frostbite RES RID."""
    digest = hashlib.blake2b(f"{new_path.lower()}|{old_rid:016x}".encode("utf-8"), digest_size=8).digest()
    rid = struct.unpack("<Q", digest)[0]
    return rid if rid != 0 else 1


def _sanitize_slug(slug: str) -> str:
    """Normalize a vehicle slug to Frosty-safe lowercase ASCII (prevents silent skips)."""
    out = []
    for ch in slug.strip().lower():
        if ch.isalnum() or ch in ("_", "-"):
            out.append(ch)
        elif ch in (" ", "/", "."):
            out.append("_")
    cleaned = "".join(out).strip("_-")
    if not cleaned:
        raise ValueError(f"Invalid vehicle slug: {slug!r}")
    return cleaned


# ---------------------------------------------------------------------------
# Reader protocol (decoupled from FbmodReader for clean testing)
# ---------------------------------------------------------------------------

class ModRecordReader(Protocol):
    records: list[dict[str, Any]]

    def read_unpacked(self, rec: dict[str, Any]) -> bytes:
        ...


# ---------------------------------------------------------------------------
# Core Data Models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VehicleSubgraph:
    """Closed asset subgraph for one stock-overriding vehicle inside a mod."""

    vehicle_key: str
    archetype: str
    blueprint_name: str
    bundle_name: str
    ebx_records: tuple[dict[str, Any], ...]
    res_records: tuple[dict[str, Any], ...]
    chunk_records: tuple[dict[str, Any], ...] = ()
    shared_non_relocated: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass
class RelocationPlan:
    """Immutable-intent mapping table computed before rewriting any binary payload."""

    vehicle_key: str
    archetype: str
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
class RelocatedRecord:
    """One rewritten EBX/RES/Chunk record ready to be packed into a standalone .fbmod."""

    kind: str  # "ebx" | "res" | "chunk"
    old_name: str
    new_name: str
    payload: bytes
    flags: int = 0x08  # Added asset flag (never overwrites stock)
    res_type: int = 0
    res_rid: int = 0
    extra_bytes: bytes = b""
    bundles: tuple[int, ...] = ()
    extra_meta: dict[str, Any] = field(default_factory=dict)
    payload_slice: tuple[Path, int, int, bytes] | None = None
    orig_size: int = 0


def _make_chunk_payload(
    reader: ModRecordReader,
    crec: dict[str, Any],
) -> tuple[bytes, int, tuple[Path, int, int, bytes] | None]:
    """Return zero-copy payload_slice for FbmodReader chunks; fallback to read_unpacked for mocks."""
    rpath = getattr(reader, "path", None)
    stored_sz = int(crec.get("stored_size", 0) or 0)
    sha1 = crec.get("sha1") or b""
    if rpath is not None and stored_sz > 0 and len(sha1) == 20:
        return (
            b"",
            int(crec.get("size", 0) or 0),
            (Path(rpath), int(crec["file_offset"]), stored_sz, bytes(sha1)),
        )
    raw = reader.read_unpacked(crec)
    return raw, len(raw), None


def _encode_relocated_records_parallel(
    records: list[RelocatedRecord],
    encode_cas_fn: Any,
) -> list[bytes | None]:
    """Encode CAS payloads in parallel (skipping records that use zero-copy payload_slice)."""
    import os
    from concurrent.futures import ThreadPoolExecutor

    need_idx = [i for i, r in enumerate(records) if r.payload_slice is None]
    out: list[bytes | None] = [None] * len(records)
    if not need_idx:
        return out
    if len(need_idx) >= 16:
        workers = min(8, os.cpu_count() or 4, len(need_idx))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            encoded = list(ex.map(lambda i: encode_cas_fn(records[i].payload), need_idx))
        for i, blob in zip(need_idx, encoded):
            out[i] = blob
    else:
        for i in need_idx:
            out[i] = encode_cas_fn(records[i].payload)
    return out


@dataclass
class AdditiveAuditReport:
    """Audit result guaranteeing the relocated output touches zero vanilla vehicle paths."""

    passed: bool
    violations: list[str] = field(default_factory=list)
    uppercase_paths: list[str] = field(default_factory=list)
    unremapped_internal_refs: list[str] = field(default_factory=list)
    relocated_ebx_count: int = 0
    relocated_res_count: int = 0
    relocated_chunk_count: int = 0


@dataclass
class RelocationResult:
    """Complete output of relocating one stock-overriding vehicle into a standalone vehicle."""

    plan: RelocationPlan
    records: list[RelocatedRecord]
    bundle_manifest: dict[str, Any]
    spawn_hook_spec: dict[str, Any]
    audit: AdditiveAuditReport
    stats: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Strategy + Registry: Vehicle Archetypes
# ---------------------------------------------------------------------------

class VehicleArchetypeStrategy(ABC):
    """Strategy defining how a BF1 vehicle family is detected and mounted."""

    name: str = ""
    priority: int = 100
    bundle_prefix: str = "gameplay/blueprintbundles/vehicle_"

    @abstractmethod
    def matches(self, vehicle_key: str, blueprint_name: str) -> bool:
        ...

    @abstractmethod
    def stock_bundle_name(self, vehicle_key: str) -> str:
        ...

    def new_bundle_name(self, new_slug: str) -> str:
        return f"{self.bundle_prefix}{new_slug}".lower()

    def build_spawn_hook_spec(self, plan: RelocationPlan) -> dict[str, Any]:
        """Metadata describing how to mount the relocated vehicle additively into BF1 spawn pools."""
        return {
            "archetype": self.name,
            "new_slug": plan.new_slug,
            "vehicle_blueprint": plan.new_blueprint_name,
            "blueprint_bundle": plan.new_bundle_name,
            "mesh_variation_db": f"{plan.new_bundle_name}/meshvariationdb_win32",
            "network_registry": f"{plan.new_bundle_name}_networkregistry_win32",
            "source_stock_vehicle": plan.vehicle_key,
            "additive_only": True,
            "runtime_notes": [
                "Raise MeshStreamingPoolSize in level Description if LOD locks to lowest tier.",
                "Ensure dsound.dll sound-memory patch is installed when running multiple standalone vehicles.",
            ],
        }


class AttackPlaneArchetypeStrategy(VehicleArchetypeStrategy):
    """BF1 2-seater attack planes (Halberstadt CL.II, Bristol F2.B, Salmson 2, Rumpler C.I)."""

    name = "attack_plane"
    priority = 10
    bundle_prefix = "gameplay/blueprintbundles/vehicle_air_fighter_"
    _STOCK_KEYS = frozenset({
        "ger_halberstadt_clii",
        "gbr_bristol_f2b",
        "fra_salmson_2",
        "ahu_rumpler_ci",
    })

    def matches(self, vehicle_key: str, blueprint_name: str) -> bool:
        return vehicle_key.lower() in self._STOCK_KEYS

    def stock_bundle_name(self, vehicle_key: str) -> str:
        return f"gameplay/blueprintbundles/vehicle_air_fighter_{vehicle_key.lower()}"


class LightTankArchetypeStrategy(VehicleArchetypeStrategy):
    """BF1 light tank family (Renault FT-17)."""

    name = "light_tank"
    priority = 20
    bundle_prefix = "gameplay/blueprintbundles/vehicle_lighttank_"
    _STOCK_KEYS = frozenset({
        "fra_renault-ft17",
    })

    def matches(self, vehicle_key: str, blueprint_name: str) -> bool:
        return vehicle_key.lower() in self._STOCK_KEYS

    def stock_bundle_name(self, vehicle_key: str) -> str:
        key = vehicle_key.lower()
        if key == "fra_renault-ft17":
            return "gameplay/blueprintbundles/vehicle_lighttank_fra-ft17"
        return f"gameplay/blueprintbundles/vehicle_lighttank_{key}"


class GenericVehicleArchetypeStrategy(VehicleArchetypeStrategy):
    """Fallback archetype for any BF1 vehicle under ``gameplay/vehicles/<key>/<key>``."""

    name = "generic_vehicle"
    priority = 100
    bundle_prefix = "gameplay/blueprintbundles/vehicle_custom_"

    def matches(self, vehicle_key: str, blueprint_name: str) -> bool:
        return bool(vehicle_key) and blueprint_name.lower().startswith("gameplay/vehicles/")

    def stock_bundle_name(self, vehicle_key: str) -> str:
        return f"gameplay/blueprintbundles/vehicle_{vehicle_key.lower()}"


class VehicleArchetypeRegistry:
    """Priority-ordered registry of vehicle archetype strategies."""

    def __init__(self) -> None:
        self._strategies: list[VehicleArchetypeStrategy] = []

    def register(self, strategy: VehicleArchetypeStrategy) -> VehicleArchetypeStrategy:
        self._strategies.append(strategy)
        self._strategies.sort(key=lambda s: s.priority)
        return strategy

    @property
    def strategies(self) -> tuple[VehicleArchetypeStrategy, ...]:
        return tuple(self._strategies)

    def resolve(self, vehicle_key: str, blueprint_name: str) -> VehicleArchetypeStrategy:
        for strat in self._strategies:
            if strat.matches(vehicle_key, blueprint_name):
                return strat
        raise ValueError(f"No archetype strategy matched vehicle {vehicle_key!r} ({blueprint_name!r})")


VEHICLE_ARCHETYPE_REGISTRY = VehicleArchetypeRegistry()
VEHICLE_ARCHETYPE_REGISTRY.register(AttackPlaneArchetypeStrategy())
VEHICLE_ARCHETYPE_REGISTRY.register(LightTankArchetypeStrategy())
VEHICLE_ARCHETYPE_REGISTRY.register(GenericVehicleArchetypeStrategy())


# ---------------------------------------------------------------------------
# Binary EBX v2 Relocation Rewriter (Builder Pattern)
# ---------------------------------------------------------------------------

class EbxRelocationRewriter:
    """Lossless Frosty EBX v2 binary rewriter for GUID, Import, CString, and ResourceRef relocation.

    Guarantees:
      - Preserves Frosty class/field descriptor ordering (avoids BF1 field-order crash).
      - Maintains 16-byte alignment for ``strs``, ``objs``, and ``body`` sections.
      - Self-validates every rewritten payload via ``parse_ebx`` + ``walk_ebx_instances``.
    """

    def __init__(
        self,
        plan: RelocationPlan,
        *,
        parse_fn: Callable[[bytes], dict[str, Any]] | None = None,
        walk_fn: Callable[[dict[str, Any]], tuple[list[dict[str, Any]], list[tuple[Any, ...]]]] | None = None,
    ) -> None:
        self.plan = plan
        self._parse = parse_fn or parse_ebx
        self._walk = walk_fn or walk_ebx_instances

    def rewrite(self, raw: bytes) -> tuple[bytes, dict[str, int]]:
        """Rewrite an EBX v2 binary according to ``self.plan`` and return ``(new_bytes, stats)``."""
        parsed = self._parse(raw)
        classes, insts = self._walk(parsed)

        stats = {
            "file_guid_remapped": 0,
            "imports_remapped": 0,
            "inst_guids_remapped": 0,
            "cstrings_remapped": 0,
            "res_refs_remapped": 0,
            "guids_remapped": 0,
        }

        str_at = parsed.get("str_at", struct.unpack_from("<I", raw, 4)[0])
        pre = bytearray(raw[:str_at])
        strs = bytearray(parsed["strs"])
        objs = bytearray(parsed["objs"])
        body = bytearray(parsed["body"])

        # 1) Remap File (Partition) GUID at header offset 40..56
        old_fg = bytes(pre[40:56])
        if old_fg in self.plan.file_guid_map:
            pre[40:56] = self.plan.file_guid_map[old_fg]
            stats["file_guid_remapped"] = 1

        # 2) Remap 32-byte Import entries (file_guid_16B + inst_guid_16B) starting at offset 64
        n_imp = len(parsed["imports"])
        for i in range(n_imp):
            imp_off = 64 + i * 32
            imp_fg = bytes(pre[imp_off:imp_off + 16])
            imp_ig = bytes(pre[imp_off + 16:imp_off + 32])
            new_fg = self.plan.file_guid_map.get(imp_fg, imp_fg)
            new_ig = self.plan.inst_guid_map.get(imp_ig, imp_ig)
            if new_fg != imp_fg or new_ig != imp_ig:
                pre[imp_off:imp_off + 16] = new_fg
                pre[imp_off + 16:imp_off + 32] = new_ig
                stats["imports_remapped"] += 1

        # 3) Remap exported Instance GUIDs in `objs`
        for inst in insts:
            _, cidx, _, fbase, _, is_exp = inst
            if not is_exp:
                continue
            align = max(classes[cidx]["align"], 1) if 0 <= cidx < len(classes) else 4
            guid_off = fbase - (16 if align != 4 else 8)
            if 0 <= guid_off <= len(objs) - 16:
                old_ig = bytes(objs[guid_off:guid_off + 16])
                new_ig = self.plan.inst_guid_map.get(old_ig)
                if new_ig is not None and new_ig != old_ig:
                    objs[guid_off:guid_off + 16] = new_ig
                    stats["inst_guids_remapped"] += 1

        # 4) Walk all fields in `objs` and `body` to remap CStrings, ResourceRefs, and Guids
        strs_content = bytearray(strs.rstrip(b"\x00"))
        if not strs_content:
            strs_content.append(0)
        elif strs_content[-1] != 0:
            strs_content.append(0)

        str_cache: dict[str, int] = {}
        pos = 0
        while pos < len(strs_content):
            nul = strs_content.find(b"\x00", pos)
            if nul < 0:
                break
            try:
                s_val = strs_content[pos:nul].decode("utf-8")
                str_cache.setdefault(s_val, pos)
            except UnicodeDecodeError:
                pass
            pos = nul + 1

        def _intern_str(val: str) -> int:
            existing = str_cache.get(val)
            if existing is not None:
                return existing
            off = len(strs_content)
            strs_content.extend(val.encode("utf-8") + b"\x00")
            str_cache[val] = off
            return off

        def _read_cstr(off: int) -> str | None:
            if off == 0xFFFFFFFF or off >= len(parsed["strs"]):
                return None
            nul = parsed["strs"].find(b"\x00", off)
            if nul < 0:
                return None
            try:
                return parsed["strs"][off:nul].decode("utf-8")
            except UnicodeDecodeError:
                return None

        visited_arrays: set[int] = set()
        arrays = parsed["arrays"]

        def _walk_struct(buf: bytearray, cidx: int, base_off: int, depth: int = 0) -> None:
            if depth > 24 or cidx < 0 or cidx >= len(classes):
                return
            for fname, ft, fcls, fdo in classes[cidx]["fields"]:
                if fname == "$":
                    _walk_struct(buf, fcls, base_off, depth + 1)
                    continue
                ftype = (ft >> 4) & 31
                foff = base_off + fdo
                if ftype == _FTYPE_STRUCT:
                    _walk_struct(buf, fcls, foff, depth + 1)
                elif ftype == _FTYPE_CSTRING:
                    if 0 <= foff <= len(buf) - 4:
                        soff = struct.unpack_from("<I", buf, foff)[0]
                        old_s = _read_cstr(soff)
                        if old_s:
                            new_s = self.plan.remap_path(old_s)
                            if new_s != old_s:
                                new_off = _intern_str(new_s)
                                struct.pack_into("<I", buf, foff, new_off)
                                stats["cstrings_remapped"] += 1
                elif ftype == _FTYPE_RESOURCE_REF:
                    if 0 <= foff <= len(buf) - 8:
                        old_rid = struct.unpack_from("<Q", buf, foff)[0]
                        new_rid = self.plan.res_rid_map.get(old_rid)
                        if new_rid is not None and new_rid != old_rid:
                            struct.pack_into("<Q", buf, foff, new_rid)
                            stats["res_refs_remapped"] += 1
                elif ftype == _FTYPE_GUID:
                    if 0 <= foff <= len(buf) - 16:
                        old_g = bytes(buf[foff:foff + 16])
                        new_g = (
                            self.plan.chunk_guid_map.get(old_g)
                            or self.plan.file_guid_map.get(old_g)
                            or self.plan.inst_guid_map.get(old_g)
                        )
                        if new_g is not None and new_g != old_g:
                            buf[foff:foff + 16] = new_g
                            stats["guids_remapped"] += 1
                elif ftype == _FTYPE_ARRAY:
                    if 0 <= foff <= len(buf) - 4:
                        ai = struct.unpack_from("<I", buf, foff)[0]
                        if 0 < ai < len(arrays) and ai not in visited_arrays:
                            visited_arrays.add(ai)
                            ao, ac, acls = arrays[ai]
                            if ac > 0 and 0 <= acls < len(classes) and len(classes[acls]["fields"]) == 1:
                                _, eft, efcls, _ = classes[acls]["fields"][0]
                                et = (eft >> 4) & 31
                                if et == _FTYPE_STRUCT and 0 <= efcls < len(classes):
                                    step = classes[efcls]["sz"]
                                    if step > 0 and ao + ac * step <= len(body):
                                        for k in range(ac):
                                            _walk_struct(body, efcls, ao + k * step, depth + 1)
                                elif et == _FTYPE_CSTRING and ao + ac * 4 <= len(body):
                                    for k in range(ac):
                                        eoff = ao + k * 4
                                        soff = struct.unpack_from("<I", body, eoff)[0]
                                        old_s = _read_cstr(soff)
                                        if old_s:
                                            new_s = self.plan.remap_path(old_s)
                                            if new_s != old_s:
                                                struct.pack_into("<I", body, eoff, _intern_str(new_s))
                                                stats["cstrings_remapped"] += 1
                                elif et == _FTYPE_RESOURCE_REF and ao + ac * 8 <= len(body):
                                    for k in range(ac):
                                        eoff = ao + k * 8
                                        old_rid = struct.unpack_from("<Q", body, eoff)[0]
                                        new_rid = self.plan.res_rid_map.get(old_rid)
                                        if new_rid is not None and new_rid != old_rid:
                                            struct.pack_into("<Q", body, eoff, new_rid)
                                            stats["res_refs_remapped"] += 1
                                elif et == _FTYPE_GUID and ao + ac * 16 <= len(body):
                                    for k in range(ac):
                                        eoff = ao + k * 16
                                        old_g = bytes(body[eoff:eoff + 16])
                                        new_g = (
                                            self.plan.chunk_guid_map.get(old_g)
                                            or self.plan.file_guid_map.get(old_g)
                                            or self.plan.inst_guid_map.get(old_g)
                                        )
                                        if new_g is not None and new_g != old_g:
                                            body[eoff:eoff + 16] = new_g
                                            stats["guids_remapped"] += 1

        for inst in insts:
            _, cidx, _, fbase, _, _ = inst
            _walk_struct(objs, cidx, fbase, 0)

        # 5) Re-pad `strs` to 16-byte boundary and update header lengths
        if stats["cstrings_remapped"] > 0:
            new_strs = bytearray(strs_content)
            new_strs.extend(b"\x00" * _pad16_len(len(new_strs)))
        else:
            new_strs = strs

        data_len = len(new_strs) + len(objs) + len(body)
        struct.pack_into("<I", pre, 8, data_len)
        struct.pack_into("<I", pre, 28, len(new_strs))
        struct.pack_into("<I", pre, 36, len(objs))

        out = bytes(pre) + bytes(new_strs) + bytes(objs) + bytes(body)

        # 6) Round-trip self-validation
        chk = self._parse(out)
        self._walk(chk)
        return out, stats


# ---------------------------------------------------------------------------
# Main Pipeline Facade: VehicleRelocator
# ---------------------------------------------------------------------------

def _relocate_vehicle_worker(
    args: tuple[str, VehicleSubgraph, str, str],
) -> tuple[RelocationPlan, RelocationResult]:
    """Top-level picklable worker for multi-process vehicle relocation on Windows."""
    from .binary_io import FbmodReader

    mod_path, sg, new_slug, namespace = args
    reader = FbmodReader(Path(mod_path))
    rel = VehicleRelocator()
    plan = rel.build_plan(reader, sg, new_slug, namespace=namespace)
    res = rel.relocate(reader, sg, plan)
    return plan, res


class VehicleRelocator:
    """High-level facade to analyze, plan, relocate, and audit stock-overriding vehicle mods."""

    _SHARED_SKIP_PREFIXES = (
        "default/settings_win32",
        "ui/hud/",
        "ui/metadata/",
        "gameplay/input/",
        "levels/",
        "xpack",
        "localization/",
    )

    def __init__(
        self,
        *,
        registry: VehicleArchetypeRegistry | None = None,
        parse_fn: Callable[[bytes], dict[str, Any]] | None = None,
        walk_fn: Callable[[dict[str, Any]], tuple[list[dict[str, Any]], list[tuple[Any, ...]]]] | None = None,
    ) -> None:
        self.registry = registry or VEHICLE_ARCHETYPE_REGISTRY
        self._parse = parse_fn or parse_ebx
        self._walk = walk_fn or walk_ebx_instances

    def analyze(
        self,
        reader: ModRecordReader,
        *,
        fast_scan: bool = False,
        target_keys: set[str] | None = None,
    ) -> list[VehicleSubgraph]:
        """Discover all stock-overriding vehicles inside ``reader`` and extract closed subgraphs.

        When ``fast_scan=True``, skips full cross-folder EBX import parsing and RES/Chunk
        decompression for instant GUI previews. When ``target_keys`` is provided, only
        those vehicle keys undergo full RES/Chunk extraction.
        """
        ebx_recs = [r for r in reader.records if r["kind"] == "ebx"]
        res_recs = [r for r in reader.records if r["kind"] == "res"]
        chunk_recs = [r for r in reader.records if r["kind"] == "chunk"]

        use_fast_hdr = (self._parse is parse_ebx and self._walk is walk_ebx_instances)
        veh_bp_hash = _djb2("VehicleBlueprint")
        unpacked_ebx_cache: dict[str, bytes] = {}

        roots: list[tuple[str, str, VehicleArchetypeStrategy]] = []
        for rec in ebx_recs:
            if rec.get("handler", 0) != 0 or rec.get("index", 0) < 0:
                continue
            name_low = rec["name"].lower()
            parts = name_low.split("/")
            if len(parts) == 4 and parts[0] == "gameplay" and parts[1] == "vehicles":
                vkey = parts[2]
                try:
                    raw = reader.read_unpacked(rec)
                except Exception:
                    continue
                if len(raw) < 64:
                    continue
                unpacked_ebx_cache[name_low] = raw
                is_veh_bp = False
                if use_fast_hdr:
                    if struct.unpack_from("<I", raw, 0)[0] == EBX_MAGIC_V2:
                        imp = struct.unpack_from("<I", raw, 12)[0]
                        rep, _, _, nc, nf, ns = struct.unpack_from("<6H", raw, 16)
                        if rep > 0 and nc > 0:
                            d0 = 64 + 32 * imp
                            class_at = d0 + ns + 16 * nf
                            inst_at = class_at + 16 * nc
                            if inst_at + 2 <= len(raw):
                                cidx = struct.unpack_from("<H", raw, inst_at)[0]
                                if cidx < nc and struct.unpack_from("<I", raw, class_at + 16 * cidx)[0] == veh_bp_hash:
                                    is_veh_bp = True
                else:
                    try:
                        p = self._parse(raw)
                        _, insts = self._walk(p)
                        is_veh_bp = bool(insts and insts[0][2] == "VehicleBlueprint")
                    except Exception:
                        continue
                if is_veh_bp:
                    strat = self.registry.resolve(vkey, name_low)
                    roots.append((vkey, name_low, strat))

        if not roots:
            return []

        subgraphs: list[VehicleSubgraph] = []
        shared_global = tuple(
            sorted({
                r["name"].lower()
                for r in ebx_recs
                if not (r.get("flags", 0) & 0x08)
                and r["name"].lower().startswith(self._SHARED_SKIP_PREFIXES)
            })
        )

        # Pre-index relocatable EBX by File GUID for cross-folder BFS closure:
        # includes both added (flags & 0x08) EBX and non-shared modified vehicle-subsystem EBX
        # (e.g. gameplay/vehicles/common/weapondata/...), while excluding shared global tables.
        all_root_vkeys = {vk for vk, _, _ in roots}
        relocatable_ebx_by_fg: dict[bytes, dict[str, Any]] = {}
        ebx_imports_by_name: dict[str, list[bytes]] = {}
        if not fast_scan:
            for rec in ebx_recs:
                if rec.get("handler", 0) != 0 or rec.get("index", 0) < 0:
                    continue
                nl = rec["name"].lower()
                is_added = bool(rec.get("flags", 0) & 0x08)
                is_shared = (not is_added) and nl.startswith(self._SHARED_SKIP_PREFIXES)
                if is_shared:
                    continue
                raw = unpacked_ebx_cache.get(nl)
                if raw is None:
                    try:
                        raw = reader.read_unpacked(rec)
                    except Exception:
                        continue
                    unpacked_ebx_cache[nl] = raw
                if len(raw) < 64:
                    continue
                if use_fast_hdr:
                    if struct.unpack_from("<I", raw, 0)[0] != EBX_MAGIC_V2:
                        continue
                    imp = struct.unpack_from("<I", raw, 12)[0]
                    ebx_imports_by_name[nl] = [
                        raw[64 + 32 * i : 80 + 32 * i] for i in range(imp)
                    ]
                else:
                    try:
                        p_rec = self._parse(raw)
                    except Exception:
                        continue
                    ebx_imports_by_name[nl] = [imp[:16] for imp in p_rec["imports"]]
                relocatable_ebx_by_fg[raw[40:56]] = rec

        # Pre-parse chunk GUIDs once outside the vehicle loop
        parsed_chunks: list[tuple[bytes, dict[str, Any]]] = []
        if not fast_scan:
            for crec in chunk_recs:
                try:
                    cguid_le = uuid.UUID(crec["name"]).bytes_le
                except ValueError:
                    continue
                parsed_chunks.append((cguid_le, crec))

        norm_targets = {k.lower() for k in target_keys} if target_keys else None

        for vkey, bp_name, strat in roots:
            if norm_targets is not None and vkey.lower() not in norm_targets:
                continue
            veh_prefix = f"gameplay/vehicles/{vkey}/"
            other_veh_prefixes = tuple(f"gameplay/vehicles/{ok}/" for ok in all_root_vkeys if ok != vkey)
            bundle_name = strat.stock_bundle_name(vkey)
            bundle_prefixes = (
                bundle_name + "/",
                bundle_name + "_networkregistry",
            )

            sub_ebx: list[dict[str, Any]] = []
            seen_ebx: set[str] = set()
            sub_res: list[dict[str, Any]] = []
            seen_res: set[str] = set()
            warnings: list[str] = []

            queue: collections.deque[str] = collections.deque()
            for rec in ebx_recs:
                nl = rec["name"].lower()
                if nl == bp_name or nl.startswith(veh_prefix) or nl == bundle_name or nl.startswith(bundle_prefixes):
                    if nl not in seen_ebx:
                        seen_ebx.add(nl)
                        sub_ebx.append(rec)
                        queue.append(nl)

            # BFS transitive closure over imports to pull in cross-folder added & subsystem EBX dependencies
            if not fast_scan:
                while queue:
                    cur_nl = queue.popleft()
                    for imp_fg in ebx_imports_by_name.get(cur_nl, ()):
                        dep = relocatable_ebx_by_fg.get(imp_fg)
                        if dep is not None:
                            dnl = dep["name"].lower()
                            if other_veh_prefixes and dnl.startswith(other_veh_prefixes):
                                continue
                            if dnl not in seen_ebx:
                                seen_ebx.add(dnl)
                                sub_ebx.append(dep)
                                queue.append(dnl)

            for rec in res_recs:
                nl = rec["name"].lower()
                if nl.startswith(veh_prefix) or nl in seen_ebx:
                    if nl not in seen_res:
                        seen_res.add(nl)
                        sub_res.append(rec)

            sub_chunks: list[dict[str, Any]] = []
            if not fast_scan and parsed_chunks:
                rel_blobs = (
                    [reader.read_unpacked(r) for r in sub_res]
                    + [r.get("extra_bytes", b"") for r in sub_res]
                    + [unpacked_ebx_cache.get(r["name"].lower()) or reader.read_unpacked(r) for r in sub_ebx]
                )
                joined_rel = b"\x00".join(b for b in rel_blobs if b)
                for cguid_le, crec in parsed_chunks:
                    if cguid_le in joined_rel:
                        sub_chunks.append(crec)

            if shared_global:
                warnings.append(
                    f"Mod also modifies {len(shared_global)} shared non-vehicle asset(s) "
                    f"(e.g. {', '.join(shared_global[:3])}); kept outside vehicle relocation."
                )

            subgraphs.append(
                VehicleSubgraph(
                    vehicle_key=vkey,
                    archetype=strat.name,
                    blueprint_name=bp_name,
                    bundle_name=bundle_name,
                    ebx_records=tuple(sub_ebx),
                    res_records=tuple(sub_res),
                    chunk_records=tuple(sub_chunks),
                    shared_non_relocated=shared_global,
                    warnings=tuple(warnings),
                )
            )

        return subgraphs

    def build_plan(
        self,
        reader: ModRecordReader,
        subgraph: VehicleSubgraph,
        new_slug: str,
        *,
        namespace: str = "gameplay/vehicles/standalone",
        clone_chunks: bool = True,
    ) -> RelocationPlan:
        """Build a deterministic, collision-free ``RelocationPlan`` for ``subgraph``."""
        slug = _sanitize_slug(new_slug)
        ns = namespace.strip("/").lower()
        target_root = f"{ns}/{slug}"
        strat = self.registry.resolve(subgraph.vehicle_key, subgraph.blueprint_name)
        new_bundle = strat.new_bundle_name(slug)
        new_bp = f"{target_root}/{slug}"

        plan = RelocationPlan(
            vehicle_key=subgraph.vehicle_key,
            archetype=subgraph.archetype,
            new_slug=slug,
            target_root=target_root,
            new_blueprint_name=new_bp,
            new_bundle_name=new_bundle,
            skipped_shared=list(subgraph.shared_non_relocated),
            warnings=list(subgraph.warnings),
        )

        old_veh_prefix = f"gameplay/vehicles/{subgraph.vehicle_key}/"
        old_bundle = subgraph.bundle_name.lower()

        def _map_asset_path(old_name: str) -> str:
            nl = old_name.lower()
            if nl == subgraph.blueprint_name.lower():
                return new_bp
            if nl.startswith(old_veh_prefix):
                rel = nl[len(old_veh_prefix):]
                if rel.startswith(subgraph.vehicle_key):
                    rel = slug + rel[len(subgraph.vehicle_key):]
                return f"{target_root}/{rel}".lower()
            if nl == old_bundle:
                return new_bundle
            if nl.startswith(old_bundle + "/"):
                return f"{new_bundle}/{nl[len(old_bundle) + 1:]}".lower()
            if nl.startswith(old_bundle + "_"):
                return f"{new_bundle}{nl[len(old_bundle):]}".lower()
            if nl.startswith("gameplay/vehicles/"):
                tail = nl[len("gameplay/vehicles/"):]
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
            plan.file_guid_map[old_fg] = _deterministic_guid_bytes(_NS_FILE_GUID, f"{new_low}|file")
            for idx, inst in enumerate(insts):
                _, cidx, _, fbase, _, is_exp = inst
                if not is_exp:
                    continue
                align = max(classes[cidx]["align"], 1) if 0 <= cidx < len(classes) else 4
                guid_off = fbase - (16 if align != 4 else 8)
                if 0 <= guid_off <= len(parsed["objs"]) - 16:
                    old_ig = parsed["objs"][guid_off:guid_off + 16]
                    plan.inst_guid_map[old_ig] = _deterministic_guid_bytes(_NS_INST_GUID, f"{new_low}|inst|{idx}")

        for rec in subgraph.res_records:
            old_low = rec["name"].lower()
            new_low = _map_asset_path(old_low)
            plan.path_map[old_low] = new_low
            old_rid = int(rec.get("res_rid", 0))
            if old_rid:
                plan.res_rid_map[old_rid] = _deterministic_res_rid(new_low, old_rid)

        if clone_chunks:
            for crec in subgraph.chunk_records:
                try:
                    old_cguid = uuid.UUID(crec["name"]).bytes_le
                except ValueError:
                    continue
                new_cguid = _deterministic_guid_bytes(_NS_CHUNK_GUID, f"{target_root}|chunk|{crec['name'].lower()}")
                plan.chunk_guid_map[old_cguid] = new_cguid

        return plan

    def relocate(
        self,
        reader: ModRecordReader,
        subgraph: VehicleSubgraph,
        plan: RelocationPlan,
    ) -> RelocationResult:
        """Execute ``plan`` on ``subgraph``, producing additive-only relocated records + audit."""
        rewriter = EbxRelocationRewriter(plan, parse_fn=self._parse, walk_fn=self._walk)
        relocated: list[RelocatedRecord] = []
        agg_stats = {
            "ebx_relocated": 0,
            "res_relocated": 0,
            "chunks_relocated": 0,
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
                agg_stats["imports_remapped"] += st["imports_remapped"]
                agg_stats["cstrings_remapped"] += st["cstrings_remapped"]
                agg_stats["res_refs_remapped"] += st["res_refs_remapped"]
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
            new_low = plan.path_map[old_low]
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

        for crec in subgraph.chunk_records:
            old_low = crec["name"].lower()
            try:
                old_cg = uuid.UUID(old_low).bytes_le
            except ValueError:
                continue
            new_cg = plan.chunk_guid_map.get(old_cg, old_cg)
            new_name = str(uuid.UUID(bytes_le=new_cg))
            chunk_extra = crec.get("extra_bytes", b"")
            if len(chunk_extra) != 24:
                chunk_extra = b"\x00" * 24
            chunk_payload, chunk_orig_size, chunk_slice = _make_chunk_payload(reader, crec)
            relocated.append(
                RelocatedRecord(
                    kind="chunk",
                    old_name=old_low,
                    new_name=new_name,
                    payload=chunk_payload,
                    flags=0x08,
                    extra_bytes=chunk_extra,
                    payload_slice=chunk_slice,
                    orig_size=chunk_orig_size,
                )
            )
            agg_stats["chunks_relocated"] += 1

        strat = self.registry.resolve(subgraph.vehicle_key, subgraph.blueprint_name)
        spawn_hook = strat.build_spawn_hook_spec(plan)
        bundle_manifest = {
            "bundle_name": plan.new_bundle_name,
            "vehicle_blueprint": plan.new_blueprint_name,
            "ebx_assets": [r.new_name for r in relocated if r.kind == "ebx"],
            "res_assets": [r.new_name for r in relocated if r.kind == "res"],
            "chunk_assets": [r.new_name for r in relocated if r.kind == "chunk"],
        }

        audit = self.audit_additive(plan, relocated)
        return RelocationResult(
            plan=plan,
            records=relocated,
            bundle_manifest=bundle_manifest,
            spawn_hook_spec=spawn_hook,
            audit=audit,
            stats=agg_stats,
        )

    def audit_additive(
        self,
        plan: RelocationPlan,
        records: Iterable[RelocatedRecord],
    ) -> AdditiveAuditReport:
        """Verify strict additive-only invariants (no stock paths, no uppercase names, no dangling old GUIDs)."""
        rec_list = list(records)
        violations: list[str] = []
        uppercase_paths: list[str] = []
        unremapped_refs: list[str] = []

        old_paths = set(plan.path_map.keys())
        old_fgs = set(plan.file_guid_map.keys())

        ebx_cnt = res_cnt = chunk_cnt = 0
        for rec in rec_list:
            if rec.kind == "ebx":
                ebx_cnt += 1
            elif rec.kind == "res":
                res_cnt += 1
            elif rec.kind == "chunk":
                chunk_cnt += 1

            if rec.kind in ("ebx", "res") and rec.new_name != rec.new_name.lower():
                uppercase_paths.append(rec.new_name)

            if rec.new_name.lower() in old_paths:
                violations.append(f"Relocated {rec.kind} still uses stock path: {rec.new_name}")

            if not (rec.flags & 0x08):
                violations.append(f"Relocated {rec.kind} missing added-asset flag 0x08: {rec.new_name}")

            if rec.kind == "ebx" and len(rec.payload) >= 64:
                parsed = self._parse(rec.payload)
                fg = rec.payload[40:56]
                if fg in old_fgs:
                    unremapped_refs.append(f"{rec.new_name}: file_guid not remapped")
                for imp in parsed["imports"]:
                    if imp[:16] in old_fgs:
                        unremapped_refs.append(f"{rec.new_name}: import still references old file_guid {imp[:16].hex()}")

        passed = not (violations or uppercase_paths or unremapped_refs)
        return AdditiveAuditReport(
            passed=passed,
            violations=violations,
            uppercase_paths=uppercase_paths,
            unremapped_internal_refs=unremapped_refs,
            relocated_ebx_count=ebx_cnt,
            relocated_res_count=res_cnt,
            relocated_chunk_count=chunk_cnt,
        )


def _fnv1_i32(text: str) -> int:
    """Frosty FNV-1 32-bit signed hash used for bundle IDs."""
    h = 5381
    for b in text.lower().encode("utf-8"):
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    return h - 0x100000000 if h >= 0x80000000 else h


class VehicleRegistryMounter:
    """Step 2 mounter: synthesizes standalone BlueprintBundle EBX and writes an additive .fbmod."""

    def __init__(self, registry: VehicleArchetypeRegistry | None = None) -> None:
        self.registry = registry or VEHICLE_ARCHETYPE_REGISTRY

    def synthesize_blueprint_bundle(
        self,
        base_dir: Path,
        plan: RelocationPlan,
        relocated_records: Iterable[RelocatedRecord],
    ) -> RelocatedRecord | None:
        """Clone the archetype's vanilla BlueprintBundle EBX and repoint it to the relocated VehicleBlueprint."""
        from .ebx_codec import find_base_ebx

        strat = self.registry.resolve(plan.vehicle_key, plan.new_blueprint_name)
        stock_bundle_name = strat.stock_bundle_name(plan.vehicle_key)
        stock_bundle_path = find_base_ebx(Path(base_dir), stock_bundle_name)
        if stock_bundle_path is None:
            return None

        bp_rec = next(
            (r for r in relocated_records if r.kind == "ebx" and r.new_name.lower() == plan.new_blueprint_name.lower()),
            None,
        )
        if bp_rec is None or len(bp_rec.payload) < 64:
            return None

        bp_parsed = parse_ebx(bp_rec.payload)
        bp_classes, bp_insts = walk_ebx_instances(bp_parsed)
        if not bp_insts:
            return None
        new_bp_fg = bp_rec.payload[40:56]
        _, c0, _, fbase0, _, exp0 = bp_insts[0]
        if not exp0:
            return None
        align0 = max(bp_classes[c0]["align"], 1) if 0 <= c0 < len(bp_classes) else 4
        goff0 = fbase0 - (16 if align0 != 4 else 8)
        if not (0 <= goff0 <= len(bp_parsed["objs"]) - 16):
            return None
        new_bp_ig = bp_parsed["objs"][goff0:goff0 + 16]

        raw = bytearray(stock_bundle_path.read_bytes())
        if len(raw) < 64:
            return None
        parsed = parse_ebx(bytes(raw))
        classes, insts = walk_ebx_instances(parsed)
        if len(parsed["imports"]) < 1 or not insts:
            return None

        # 1) New deterministic File GUID for the standalone BlueprintBundle EBX
        new_bb_name = plan.new_bundle_name.lower()
        raw[40:56] = _deterministic_guid_bytes(_NS_FILE_GUID, f"{new_bb_name}|file")

        # 2) Repoint Import #0 (Blueprint reference) to the relocated VehicleBlueprint
        raw[64:80] = new_bp_fg
        raw[80:96] = new_bp_ig

        # 3) New deterministic Exported Instance GUID for root BlueprintBundle instance
        str_at = struct.unpack_from("<I", raw, 4)[0]
        objs_start = str_at + len(parsed["strs"])
        _, bc0, _, bfbase0, _, bexp0 = insts[0]
        if bexp0:
            balign0 = max(classes[bc0]["align"], 1) if 0 <= bc0 < len(classes) else 4
            bgoff0 = bfbase0 - (16 if balign0 != 4 else 8)
            if 0 <= bgoff0 <= len(parsed["objs"]) - 16:
                raw[objs_start + bgoff0:objs_start + bgoff0 + 16] = _deterministic_guid_bytes(
                    _NS_INST_GUID, f"{new_bb_name}|inst|0"
                )

        # Self-validate round-trip
        bb_bytes = bytes(raw)
        bb_check = parse_ebx(bb_bytes)
        walk_ebx_instances(bb_check)
        return RelocatedRecord(
            kind="ebx",
            old_name=stock_bundle_name.lower(),
            new_name=new_bb_name,
            payload=bb_bytes,
            flags=0x08,
        )

    def write_standalone_fbmod(
        self,
        result: RelocationResult,
        dest_path: str | Path,
        *,
        base_dir: str | Path | None = None,
        faction_mode: str = "follow_mod",
        target_factions: list[str] | None = None,
        title: str = "",
        author: str = "",
        version: str = "",
        superbundle: str = "win32/globals",
        bundle_type: int = 2,
        source_reader: object | None = None,
        title_suffix: str = "(Standalone)",
    ) -> dict[str, Any]:
        """Materialize a relocated standalone vehicle as a valid additive-only Frosty v5 .fbmod."""
        from .binary_io import (
            BF1_STOCK_HEAD,
            FbmodReader,
            build_derived_mod_details,
            encode_cas,
            extract_source_mod_embeds,
            write_fbmod_streaming,
        )
        from .ebx_codec import check_ebx_layout
        from .relocator_mounter import build_vehicle_mount_specs

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        plan = result.plan

        all_recs = list(result.records)
        bb_synthesized = False
        has_bb = any(r.kind == "ebx" and r.new_name.lower() == plan.new_bundle_name.lower() for r in all_recs)
        if not has_bb and base_dir is not None:
            bb_rec = self.synthesize_blueprint_bundle(Path(base_dir), plan, all_recs)
            if bb_rec is not None:
                all_recs.append(bb_rec)
                bb_synthesized = True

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

        strat = self.registry.resolve(plan.vehicle_key, plan.new_blueprint_name)
        stock_bundle_name = strat.stock_bundle_name(plan.vehicle_key)
        mount_specs, mount_report = build_vehicle_mount_specs(
            Path(base_dir) if base_dir is not None else None,
            new_slug=plan.new_slug,
            stock_bundle_name=stock_bundle_name,
            new_bundle_name=plan.new_bundle_name,
            faction_mode=faction_mode,
            target_factions=target_factions,
        )
        specs.extend(mount_specs)

        extra_desc = (
            f"Auto-relocated standalone vehicle '{plan.new_slug}' (from stock '{plan.vehicle_key}'). "
            f"Additive-only: {len(all_recs)} assets in bundle {full_bundle_name}, "
            f"{len(mount_specs)} bundle collection mount(s)."
        )
        details = build_derived_mod_details(
            source_reader,
            title=title,
            title_suffix=title_suffix,
            fallback_title=f"Standalone Vehicle - {plan.new_slug}",
            default_author="BF1WeaponBase VehicleRelocator",
            default_category="Vehicles",
            default_version="1.0",
            author=author,
            version=version,
            extra_description=extra_desc,
        )
        embed_specs = extract_source_mod_embeds(source_reader)
        slots, nbytes = write_fbmod_streaming(dest, "bf1", BF1_STOCK_HEAD, details, embed_specs + specs)

        # Round-trip verify with FbmodReader
        verify_reader = FbmodReader(dest)
        return {
            "output": str(dest),
            "records": len(verify_reader.records),
            "slots": slots,
            "bytes": nbytes,
            "bundle_name": full_bundle_name,
            "bundle_hash": bundle_hash,
            "blueprint_bundle_synthesized": bb_synthesized,
            "shuffled_ebx": shuffled_ebx,
            "audit_passed": result.audit.passed,
            "mounted_collections": mount_report["mounted_collections"],
            "unmounted_custom_factions": mount_report["unmounted_custom_factions"],
            "mount_skipped_reason": mount_report["skipped_reason"],
        }

    def write_combined_fbmod(
        self,
        items: list[dict[str, Any]],
        dest_path: str | Path,
        *,
        base_dir: str | Path | None = None,
        pack_slug: str = "combined_vehicles",
        title: str = "",
        author: str = "",
        version: str = "",
        superbundle: str = "win32/globals",
        bundle_type: int = 2,
        source_reader: object | None = None,
        title_suffix: str = "",
    ) -> dict[str, Any]:
        """Materialize multiple relocated standalone vehicles into one additive Frosty v5 .fbmod."""
        from .binary_io import (
            BF1_STOCK_HEAD,
            FbmodReader,
            build_derived_mod_details,
            encode_cas,
            extract_source_mod_embeds,
            write_fbmod_streaming,
        )
        from .ebx_codec import check_ebx_layout
        from .relocator_mounter import build_vehicle_mount_specs, merge_table_handler_specs

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        bundle_extra = superbundle.encode("ascii") + b"\x00" + struct.pack("<I", int(bundle_type))

        raw_specs: list[dict[str, Any]] = []
        bundle_names: list[str] = []
        shuffled_ebx: list[str] = []
        mounted_collections: list[str] = []
        unmounted_custom_factions: list[str] = []
        all_bb_synthesized = True
        any_bb_synthesized = False
        all_audit_passed = True
        total_assets = 0

        for it in items:
            result: RelocationResult = it["result"]
            fac_mode = str(it.get("faction_mode") or "follow_mod")
            fac_targets = it.get("target_factions")
            plan = result.plan

            all_recs = list(result.records)
            bb_synthesized = False
            has_bb = any(r.kind == "ebx" and r.new_name.lower() == plan.new_bundle_name.lower() for r in all_recs)
            if not has_bb and base_dir is not None:
                bb_rec = self.synthesize_blueprint_bundle(Path(base_dir), plan, all_recs)
                if bb_rec is not None:
                    all_recs.append(bb_rec)
                    bb_synthesized = True
            any_bb_synthesized = any_bb_synthesized or bb_synthesized or has_bb
            all_bb_synthesized = all_bb_synthesized and (bb_synthesized or has_bb)
            all_audit_passed = all_audit_passed and bool(result.audit.passed)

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

            strat = self.registry.resolve(plan.vehicle_key, plan.new_blueprint_name)
            stock_bundle_name = strat.stock_bundle_name(plan.vehicle_key)
            mount_specs, mount_report = build_vehicle_mount_specs(
                Path(base_dir) if base_dir is not None else None,
                new_slug=plan.new_slug,
                stock_bundle_name=stock_bundle_name,
                new_bundle_name=plan.new_bundle_name,
                faction_mode=fac_mode,
                target_factions=fac_targets,
            )
            raw_specs.extend(mount_specs)
            for mc in mount_report["mounted_collections"]:
                if mc not in mounted_collections:
                    mounted_collections.append(mc)
            for uf in mount_report["unmounted_custom_factions"]:
                if uf not in unmounted_custom_factions:
                    unmounted_custom_factions.append(uf)

        specs = merge_table_handler_specs(raw_specs, owner=pack_slug)
        slugs = [it["result"].plan.new_slug for it in items]
        auto_suffix = title_suffix or f"(Standalone Pack x{len(items)})"
        extra_desc = (
            f"Combined additive standalone vehicles ({len(items)}): {', '.join(slugs)}. "
            f"{total_assets} assets across {len(bundle_names)} bundle(s), "
            f"{len(mounted_collections)} collection mount(s)."
        )
        details = build_derived_mod_details(
            source_reader,
            title=title,
            title_suffix=auto_suffix,
            fallback_title=f"Standalone Vehicles Pack - {pack_slug}",
            default_author="BF1WeaponBase VehicleRelocator",
            default_category="Vehicles",
            default_version="1.0",
            author=author,
            version=version,
            extra_description=extra_desc,
        )
        embed_specs = extract_source_mod_embeds(source_reader)
        slots, nbytes = write_fbmod_streaming(dest, "bf1", BF1_STOCK_HEAD, details, embed_specs + specs)

        verify_reader = FbmodReader(dest)
        return {
            "output": str(dest),
            "records": len(verify_reader.records),
            "slots": slots,
            "bytes": nbytes,
            "bundle_name": ", ".join(bundle_names),
            "bundle_names": bundle_names,
            "blueprint_bundle_synthesized": any_bb_synthesized and all_bb_synthesized,
            "shuffled_ebx": shuffled_ebx,
            "audit_passed": all_audit_passed,
            "mounted_collections": mounted_collections,
            "unmounted_custom_factions": unmounted_custom_factions,
            "mount_skipped_reason": "" if mounted_collections else "未匹配到可挂载的原版载具集合",
        }
