"""Interactive field- and record-level conflict decision engine for BF1 mod fusion.

Supports a two-phase user-in-the-loop workflow:
  1. Export: During a fusion dry-run or conflict pass, collect every true scalar
     field conflict (``ebx_field_conflict``) and non-auto-mergeable record
     conflict into a human-readable ``decisions.json`` manifest showing base
     values and each candidate mod's value.
  2. Apply: Load the user-edited ``decisions.json`` back into ``ebx_merger`` /
     ``fuser`` so each conflicting field takes the user's chosen mod, ``"base"``,
     or a ``{"custom": value}`` override while non-conflicting fields in the
     same EBX still auto-merge cleanly.
"""
from __future__ import annotations

import fnmatch
import json
import struct
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _match_multi_glob(value: str, pattern: str) -> bool:
    """Match lowercase `value` against one or more `|`-separated glob patterns."""
    pat = (pattern or "*").strip()
    if not pat or pat == "*":
        return True
    v_low = value.lower()
    for part in pat.split("|"):
        p = part.strip().lower()
        if p and fnmatch.fnmatchcase(v_low, p):
            return True
    return False

SCHEMA_VERSION = 1

# Frosty EBX v2 field type nibbles: (field_type_u16 >> 4) & 31
FTYPE_CSTRING = 7
FTYPE_ENUM = 8
FTYPE_BOOL = 10
FTYPE_INT8 = 11
FTYPE_UINT8 = 12
FTYPE_INT16 = 13
FTYPE_UINT16 = 14
FTYPE_INT32 = 15
FTYPE_UINT32 = 16
FTYPE_INT64 = 17
FTYPE_UINT64 = 18
FTYPE_FLOAT32 = 19
FTYPE_FLOAT64 = 20
FTYPE_GUID = 21
FTYPE_RESOURCE_REF = 22

_SCALAR_STRUCT_FMT: dict[int, tuple[str, int]] = {
    FTYPE_ENUM: ("<i", 4),
    FTYPE_BOOL: ("<?", 1),
    FTYPE_INT8: ("<b", 1),
    FTYPE_UINT8: ("<B", 1),
    FTYPE_INT16: ("<h", 2),
    FTYPE_UINT16: ("<H", 2),
    FTYPE_INT32: ("<i", 4),
    FTYPE_UINT32: ("<I", 4),
    FTYPE_INT64: ("<q", 8),
    FTYPE_UINT64: ("<Q", 8),
    FTYPE_FLOAT32: ("<f", 4),
    FTYPE_FLOAT64: ("<d", 8),
    FTYPE_RESOURCE_REF: ("<Q", 8),
}

_FTYPE_LABELS: dict[int, str] = {
    FTYPE_CSTRING: "CString",
    FTYPE_ENUM: "Enum",
    FTYPE_BOOL: "Bool",
    FTYPE_INT8: "Int8",
    FTYPE_UINT8: "UInt8",
    FTYPE_INT16: "Int16",
    FTYPE_UINT16: "UInt16",
    FTYPE_INT32: "Int32",
    FTYPE_UINT32: "UInt32",
    FTYPE_INT64: "Int64",
    FTYPE_UINT64: "UInt64",
    FTYPE_FLOAT32: "Float32",
    FTYPE_FLOAT64: "Float64",
    FTYPE_GUID: "Guid",
    FTYPE_RESOURCE_REF: "ResourceRef",
}


class EbxScalarCodec:
    """Bidirectional codec between raw Frosty EBX scalar bytes and JSON values."""

    @staticmethod
    def type_label(ftype: int) -> str:
        return _FTYPE_LABELS.get(ftype, f"Type({ftype})")

    @staticmethod
    def decode(ftype: int, raw: bytes) -> Any:
        if ftype == FTYPE_GUID and len(raw) == 16:
            return str(uuid.UUID(bytes_le=raw))
        spec = _SCALAR_STRUCT_FMT.get(ftype)
        if spec is not None:
            fmt, width = spec
            if len(raw) == width:
                val = struct.unpack(fmt, raw)[0]
                if ftype == FTYPE_FLOAT32:
                    return round(float(val), 6)
                if ftype == FTYPE_RESOURCE_REF:
                    return f"0x{val:016x}"
                return val
        return {"hex": raw.hex()}

    @staticmethod
    def encode(ftype: int, value: Any, expected_len: int | None = None) -> bytes:
        if isinstance(value, dict) and "hex" in value:
            raw = bytes.fromhex(str(value["hex"]))
            if expected_len is not None and len(raw) != expected_len:
                raise ValueError(f"hex payload length {len(raw)} != expected {expected_len}")
            return raw

        if ftype == FTYPE_GUID:
            return uuid.UUID(str(value)).bytes_le

        spec = _SCALAR_STRUCT_FMT.get(ftype)
        if spec is None:
            raise ValueError(f"unsupported custom value for EBX field type {ftype}; use {{'hex': '...'}}")

        fmt, width = spec
        if expected_len is not None and width != expected_len:
            raise ValueError(f"field width mismatch: codec={width}, expected={expected_len}")

        if ftype == FTYPE_BOOL:
            if isinstance(value, str):
                bval = value.strip().lower() in ("1", "true", "yes", "on")
            else:
                bval = bool(value)
            return struct.pack(fmt, bval)

        if ftype == FTYPE_RESOURCE_REF:
            ival = int(str(value), 0)
            return struct.pack(fmt, ival)

        if ftype in (FTYPE_FLOAT32, FTYPE_FLOAT64):
            return struct.pack(fmt, float(value))

        return struct.pack(fmt, int(value))


@dataclass
class BatchRule:
    """Wildcard rule resolving an entire group of field or record conflicts at once.

    Patterns support ``*``, ``?``, and ``|``-separated alternatives (e.g. ``*Health*|*Armor*``).
    """

    choice: str | dict[str, Any]
    asset_glob: str = "*"
    class_glob: str = "*"
    field_glob: str = "*"
    kind: str = "*"
    mod_pair: list[str] = field(default_factory=list)
    note: str = ""

    def matches_field(
        self,
        *,
        asset: str,
        class_name: str,
        field_name: str,
        candidate_mods: list[str],
    ) -> bool:
        if self.kind not in ("*", "", "ebx", "field"):
            return False
        if self.mod_pair:
            cand_set = set(candidate_mods)
            if not all(m in cand_set for m in self.mod_pair):
                return False
        return (
            _match_multi_glob(asset, self.asset_glob)
            and _match_multi_glob(class_name, self.class_glob)
            and _match_multi_glob(field_name, self.field_glob)
        )

    def matches_record(
        self,
        *,
        asset: str,
        kind: str,
        candidate_mods: list[str],
    ) -> bool:
        if self.kind not in ("*", "") and self.kind.lower() != kind.lower():
            return False
        if self.field_glob not in ("*", ""):
            return False
        if self.mod_pair:
            cand_set = set(candidate_mods)
            if not all(m in cand_set for m in self.mod_pair):
                return False
        return _match_multi_glob(asset, self.asset_glob)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "asset_glob": self.asset_glob,
            "class_glob": self.class_glob,
            "field_glob": self.field_glob,
            "kind": self.kind,
            "choice": self.choice,
        }
        if self.mod_pair:
            d["mod_pair"] = list(self.mod_pair)
        if self.note:
            d["note"] = self.note
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BatchRule":
        return cls(
            choice=d.get("choice", ""),
            asset_glob=str(d.get("asset_glob", "*")),
            class_glob=str(d.get("class_glob", "*")),
            field_glob=str(d.get("field_glob", "*")),
            kind=str(d.get("kind", "*")),
            mod_pair=[str(m) for m in d.get("mod_pair", [])],
            note=str(d.get("note", "")),
        )


@dataclass
class FieldConflictItem:
    """One scalar field conflict inside an EBX asset."""

    asset: str
    class_name: str
    field_name: str
    field_type: int
    base_value: Any
    candidates: dict[str, Any]
    choice: str | dict[str, Any]
    instance_index: int = 0
    instance_guid: str = ""
    status: str = "new"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "asset": self.asset.lower(),
            "class": self.class_name,
            "instance_index": self.instance_index,
            "field": self.field_name,
            "type": EbxScalarCodec.type_label(self.field_type),
            "field_type_id": self.field_type,
            "base": self.base_value,
            "candidates": dict(self.candidates),
            "choice": self.choice,
            "status": self.status,
        }
        if self.instance_guid:
            d["instance_guid"] = self.instance_guid
        if self.note:
            d["note"] = self.note
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FieldConflictItem":
        return cls(
            asset=str(d["asset"]).lower(),
            class_name=str(d.get("class", "")),
            field_name=str(d["field"]),
            field_type=int(d.get("field_type_id", 0)),
            base_value=d.get("base"),
            candidates=dict(d.get("candidates", {})),
            choice=d.get("choice", ""),
            instance_index=int(d.get("instance_index", 0)),
            instance_guid=str(d.get("instance_guid", "")),
            status=str(d.get("status", "kept")),
            note=str(d.get("note", "")),
        )


@dataclass
class RecordConflictItem:
    """One non-auto-mergeable whole-record conflict (RES, chunk, or layout-mismatched EBX)."""

    asset: str
    kind: str
    reason: str
    candidates: list[str]
    choice: str
    status: str = "new"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "asset": self.asset.lower(),
            "kind": self.kind.lower(),
            "reason": self.reason,
            "candidates": list(self.candidates),
            "choice": self.choice,
            "status": self.status,
        }
        if self.note:
            d["note"] = self.note
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RecordConflictItem":
        return cls(
            asset=str(d["asset"]).lower(),
            kind=str(d.get("kind", "ebx")).lower(),
            reason=str(d.get("reason", "")),
            candidates=[str(x) for x in d.get("candidates", [])],
            choice=str(d.get("choice", "")),
            status=str(d.get("status", "kept")),
            note=str(d.get("note", "")),
        )


@dataclass
class DecisionManifest:
    """Serializable conflict decision table exchanged with the user."""

    schema_version: int = SCHEMA_VERSION
    default_policy: str = "last_wins"
    mods: list[str] = field(default_factory=list)
    batch_rules: list[BatchRule] = field(default_factory=list)
    field_decisions: list[FieldConflictItem] = field(default_factory=list)
    record_decisions: list[RecordConflictItem] = field(default_factory=list)
    param_overrides: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tuning_suggestions: list[dict[str, Any]] = field(default_factory=list)

    def summary_by_group(self) -> list[dict[str, Any]]:
        """Group conflicts by (candidate mods, asset prefix) for compact UI/CLI overview."""
        groups: dict[tuple[tuple[str, ...], str], dict[str, Any]] = {}
        for item in self.field_decisions:
            prefix = "/".join(item.asset.split("/")[:2]) or item.asset
            key = (tuple(item.candidates.keys()), prefix)
            g = groups.setdefault(key, {
                "mods": list(key[0]),
                "group": prefix,
                "field_count": 0,
                "record_count": 0,
                "sample_fields": [],
            })
            g["field_count"] += 1
            if len(g["sample_fields"]) < 5:
                g["sample_fields"].append(f"{item.class_name}.{item.field_name}")
        for ritem in self.record_decisions:
            prefix = "/".join(ritem.asset.split("/")[:2]) or ritem.asset
            key = (tuple(ritem.candidates), prefix)
            g = groups.setdefault(key, {
                "mods": list(key[0]),
                "group": prefix,
                "field_count": 0,
                "record_count": 0,
                "sample_fields": [],
            })
            g["record_count"] += 1
        return sorted(
            groups.values(),
            key=lambda x: (-(x["field_count"] + x["record_count"]), x["group"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "default_policy": self.default_policy,
            "mods": list(self.mods),
            "instructions": (
                "Priority: explicit field/record 'choice' > 'batch_rules' (in order) > 'default_policy'. "
                "Set 'choice' to a candidate mod name, 'base' to revert to vanilla, {'custom': <value>} "
                "for a custom scalar, or '' to inherit from batch_rules."
            ),
            "groups_summary": self.summary_by_group(),
            "batch_rules": [rule.to_dict() for rule in self.batch_rules],
            "field_decisions": [item.to_dict() for item in self.field_decisions],
            "record_decisions": [item.to_dict() for item in self.record_decisions],
            "param_overrides": {k: list(v) for k, v in self.param_overrides.items() if v},
            "tuning_suggestions": list(self.tuning_suggestions),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DecisionManifest":
        version = int(data.get("schema_version", 1))
        if version > SCHEMA_VERSION:
            raise ValueError(f"unsupported decisions schema_version: {version}")
        raw_po = data.get("param_overrides") or {}
        param_overrides = {
            str(k): list(v)
            for k, v in raw_po.items()
            if isinstance(v, list) and v
        } if isinstance(raw_po, dict) else {}
        return cls(
            schema_version=version,
            default_policy=str(data.get("default_policy", "last_wins")),
            mods=[str(m) for m in data.get("mods", [])],
            batch_rules=[BatchRule.from_dict(x) for x in data.get("batch_rules", [])],
            field_decisions=[FieldConflictItem.from_dict(x) for x in data.get("field_decisions", [])],
            record_decisions=[RecordConflictItem.from_dict(x) for x in data.get("record_decisions", [])],
            param_overrides=param_overrides,
            tuning_suggestions=list(data.get("tuning_suggestions") or []),
        )

    def save(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return out

    @classmethod
    def load(cls, path: str | Path) -> "DecisionManifest":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)


class DecisionCollector:
    """Collects field- and record-level conflicts during a fusion pass to export a manifest."""

    def __init__(self, *, mods: list[str] | None = None, default_policy: str = "last_wins") -> None:
        self.mods = list(mods or [])
        self.default_policy = default_policy
        self._field_items: dict[tuple[str, str, int, str], FieldConflictItem] = {}
        self._record_items: dict[tuple[str, str], RecordConflictItem] = {}

    def _pick_default(self, candidate_names: list[str]) -> str:
        if not candidate_names:
            return "base"
        if self.default_policy == "first_wins":
            return candidate_names[0]
        return candidate_names[-1]

    def add_field_conflict(
        self,
        *,
        asset: str,
        class_name: str,
        field_name: str,
        field_type: int,
        base_raw: bytes,
        mod_raws: dict[str, bytes],
        instance_index: int = 0,
        instance_guid: str = "",
        note: str = "",
    ) -> FieldConflictItem:
        key = (asset.lower(), class_name, instance_index, field_name)
        decoded_candidates = {
            mod_name: EbxScalarCodec.decode(field_type, raw)
            for mod_name, raw in mod_raws.items()
        }
        item = FieldConflictItem(
            asset=asset.lower(),
            class_name=class_name,
            field_name=field_name,
            field_type=field_type,
            base_value=EbxScalarCodec.decode(field_type, base_raw),
            candidates=decoded_candidates,
            choice=self._pick_default(list(mod_raws.keys())),
            instance_index=instance_index,
            instance_guid=instance_guid,
            note=note,
        )
        self._field_items[key] = item
        return item

    def add_record_conflict(
        self,
        *,
        asset: str,
        kind: str,
        reason: str,
        candidates: list[str],
        note: str = "",
    ) -> RecordConflictItem:
        key = (kind.lower(), asset.lower())
        item = RecordConflictItem(
            asset=asset.lower(),
            kind=kind.lower(),
            reason=reason,
            candidates=list(candidates),
            choice=self._pick_default(candidates),
            note=note,
        )
        self._record_items[key] = item
        return item

    def build_manifest(self, *, previous: DecisionManifest | None = None) -> DecisionManifest:
        """Build a manifest, optionally preserving user choices and batch_rules from `previous`."""
        prev_resolver = FieldDecisionResolver(previous) if previous is not None else None
        prev_records = (
            {(r.kind.lower(), r.asset.lower()): r for r in previous.record_decisions}
            if previous is not None
            else {}
        )

        field_list: list[FieldConflictItem] = []
        for item in self._field_items.values():
            cloned = FieldConflictItem(
                asset=item.asset,
                class_name=item.class_name,
                field_name=item.field_name,
                field_type=item.field_type,
                base_value=item.base_value,
                candidates=dict(item.candidates),
                choice=item.choice,
                instance_index=item.instance_index,
                instance_guid=item.instance_guid,
                status="new",
                note=item.note,
            )
            if prev_resolver is not None:
                prev_item = prev_resolver._lookup_field(
                    cloned.asset,
                    cloned.class_name,
                    cloned.instance_index,
                    cloned.field_name,
                    cloned.instance_guid,
                )
                if prev_item is not None:
                    # Keep previous choice if it is still valid (base, custom, empty inherit, or present candidate)
                    pc = prev_item.choice
                    valid_prev = (
                        pc == ""
                        or (isinstance(pc, dict) and "custom" in pc)
                        or (isinstance(pc, str) and (pc.strip().lower() == "base" or pc.strip() in cloned.candidates))
                    )
                    if valid_prev:
                        cloned.choice = pc
                        cloned.status = "kept"
                        if prev_item.note and not cloned.note:
                            cloned.note = prev_item.note
            field_list.append(cloned)

        # Sort new items first so user can immediately spot new conflicts on re-export
        field_list.sort(
            key=lambda x: (0 if x.status == "new" else 1, x.asset, x.instance_index, x.class_name, x.field_name),
        )

        record_list: list[RecordConflictItem] = []
        for ritem in self._record_items.values():
            cloned_r = RecordConflictItem(
                asset=ritem.asset,
                kind=ritem.kind,
                reason=ritem.reason,
                candidates=list(ritem.candidates),
                choice=ritem.choice,
                status="new",
                note=ritem.note,
            )
            prev_r = prev_records.get((cloned_r.kind.lower(), cloned_r.asset.lower()))
            if prev_r is not None:
                pr = prev_r.choice.strip()
                if pr == "" or pr.lower() == "base" or pr in cloned_r.candidates:
                    cloned_r.choice = prev_r.choice
                    cloned_r.status = "kept"
                    if prev_r.note and not cloned_r.note:
                        cloned_r.note = prev_r.note
            record_list.append(cloned_r)

        record_list.sort(key=lambda x: (0 if x.status == "new" else 1, x.kind, x.asset))

        return DecisionManifest(
            schema_version=SCHEMA_VERSION,
            default_policy=previous.default_policy if previous is not None else self.default_policy,
            mods=list(self.mods),
            batch_rules=list(previous.batch_rules) if previous is not None else [],
            field_decisions=field_list,
            record_decisions=record_list,
            param_overrides=dict(previous.param_overrides) if previous is not None else {},
            tuning_suggestions=list(getattr(self, "tuning_suggestions", [])),
        )


class FieldDecisionResolver:
    """Applies user-approved choices from a ``DecisionManifest`` during EBX/record fusion."""

    def __init__(self, manifest: DecisionManifest) -> None:
        self.manifest = manifest
        self._exact_fields: dict[tuple[str, str, int, str], FieldConflictItem] = {}
        self._guid_fields: dict[tuple[str, str, str], FieldConflictItem] = {}
        self._broad_fields: dict[tuple[str, str, str], list[FieldConflictItem]] = {}
        self._records: dict[tuple[str, str], RecordConflictItem] = {}

        for item in manifest.field_decisions:
            a = item.asset.lower()
            self._exact_fields[(a, item.class_name, item.instance_index, item.field_name)] = item
            if item.instance_guid:
                self._guid_fields[(a, item.instance_guid.lower(), item.field_name)] = item
            self._broad_fields.setdefault((a, item.class_name, item.field_name), []).append(item)

        for ritem in manifest.record_decisions:
            self._records[(ritem.kind.lower(), ritem.asset.lower())] = ritem

        self.applied_fields: list[dict[str, Any]] = []
        self.applied_records: list[dict[str, Any]] = []
        self.warnings: list[str] = []

    def _lookup_field(
        self,
        asset: str,
        class_name: str,
        instance_index: int,
        field_name: str,
        instance_guid: str = "",
    ) -> FieldConflictItem | None:
        a = asset.lower()
        if instance_guid:
            hit = self._guid_fields.get((a, instance_guid.lower(), field_name))
            if hit is not None:
                return hit
        hit = self._exact_fields.get((a, class_name, instance_index, field_name))
        if hit is not None:
            return hit
        broad = self._broad_fields.get((a, class_name, field_name))
        if broad and len(broad) == 1:
            return broad[0]
        return None

    def _apply_choice_value(
        self,
        *,
        choice: Any,
        asset: str,
        class_name: str,
        field_name: str,
        field_type: int,
        base_raw: bytes,
        mod_raws: dict[str, bytes],
        origin: str,
    ) -> tuple[bytes | None, str]:
        if isinstance(choice, dict) and "custom" in choice:
            try:
                encoded = EbxScalarCodec.encode(field_type, choice["custom"], expected_len=len(base_raw))
            except Exception as exc:
                self.warnings.append(
                    f"invalid custom value ({origin}) for {asset}:{class_name}.{field_name}: {exc}"
                )
                return None, ""
            self.applied_fields.append({
                "asset": asset.lower(),
                "class": class_name,
                "field": field_name,
                "choice": choice,
                "source": f"{origin}:custom",
            })
            return encoded, f"{origin}:custom"

        if isinstance(choice, str):
            c_str = choice.strip()
            if not c_str:
                return None, ""
            if c_str.lower() == "base":
                self.applied_fields.append({
                    "asset": asset.lower(),
                    "class": class_name,
                    "field": field_name,
                    "choice": "base",
                    "source": f"{origin}:base",
                })
                return base_raw, f"{origin}:base"
            if c_str in mod_raws:
                self.applied_fields.append({
                    "asset": asset.lower(),
                    "class": class_name,
                    "field": field_name,
                    "choice": c_str,
                    "source": f"{origin}:{c_str}",
                })
                return mod_raws[c_str], f"{origin}:{c_str}"
            self.warnings.append(
                f"decision choice {c_str!r} ({origin}) not in candidates for {asset}:{class_name}.{field_name}"
            )
            return None, ""

        return None, ""

    def resolve_field(
        self,
        *,
        asset: str,
        class_name: str,
        field_name: str,
        field_type: int,
        base_raw: bytes,
        mod_raws: dict[str, bytes],
        instance_index: int = 0,
        instance_guid: str = "",
    ) -> tuple[bytes | None, str]:
        """Resolve a conflicting field: explicit item > batch_rules > None."""
        item = self._lookup_field(asset, class_name, instance_index, field_name, instance_guid)
        if item is not None and item.choice != "":
            raw, src = self._apply_choice_value(
                choice=item.choice,
                asset=asset,
                class_name=class_name,
                field_name=field_name,
                field_type=field_type,
                base_raw=base_raw,
                mod_raws=mod_raws,
                origin="user",
            )
            if raw is not None:
                return raw, src

        cand_list = list(mod_raws.keys())
        for rule in self.manifest.batch_rules:
            if rule.matches_field(
                asset=asset,
                class_name=class_name,
                field_name=field_name,
                candidate_mods=cand_list,
            ):
                raw, src = self._apply_choice_value(
                    choice=rule.choice,
                    asset=asset,
                    class_name=class_name,
                    field_name=field_name,
                    field_type=field_type,
                    base_raw=base_raw,
                    mod_raws=mod_raws,
                    origin="batch_rule",
                )
                if raw is not None:
                    return raw, src

        return None, ""

    def resolve_record(
        self,
        *,
        asset: str,
        kind: str,
        available_mods: list[str],
    ) -> str | None:
        item = self._records.get((kind.lower(), asset.lower()))
        if item is not None and item.choice.strip():
            choice = item.choice.strip()
            if choice.lower() == "base":
                self.applied_records.append({"asset": asset.lower(), "kind": kind.lower(), "choice": "base", "source": "user"})
                return "base"
            if choice in available_mods:
                self.applied_records.append({"asset": asset.lower(), "kind": kind.lower(), "choice": choice, "source": "user"})
                return choice
            self.warnings.append(
                f"record decision choice {choice!r} not in candidates for {kind}:{asset}"
            )

        for rule in self.manifest.batch_rules:
            if isinstance(rule.choice, str) and rule.matches_record(
                asset=asset,
                kind=kind,
                candidate_mods=available_mods,
            ):
                rc = rule.choice.strip()
                if rc.lower() == "base":
                    self.applied_records.append({"asset": asset.lower(), "kind": kind.lower(), "choice": "base", "source": "batch_rule"})
                    return "base"
                if rc in available_mods:
                    self.applied_records.append({"asset": asset.lower(), "kind": kind.lower(), "choice": rc, "source": "batch_rule"})
                    return rc

        return None
