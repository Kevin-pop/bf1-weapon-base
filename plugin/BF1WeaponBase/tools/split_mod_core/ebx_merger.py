"""Extensible EBX 3-way merge engine using Strategy + Registry + Chain-of-Responsibility.

Adding support for a new structural EBX asset type (e.g. SoundWaveAsset, WeaponModifierData)
only requires subclassing `EbxMergeStrategy` and registering it on `EBX_MERGER_REGISTRY`.
"""
from __future__ import annotations

import collections
import struct
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from .constants import _EBX_ELEM_WIDTH, _EBX_SAFE_VALUE_WIDTHS
from .ebx_codec import (
    EbxBinaryBuilder,
    _ebx_class_layout_sig,
    _ebx_inst_guid,
    parse_ebx,
    walk_ebx_instances,
)


@dataclass(frozen=True)
class EbxMergeContext:
    """Parsed stock asset and deduplicated mod payloads shared across merge strategies."""

    stock: dict
    s_classes: list[dict]
    s_insts: list[tuple[int, int, str, int, int, bool]]
    s_guids: list[bytes | None]
    uniq_raws: list[bytes]
    asset_name: str = ""
    mod_names: tuple[str, ...] = ()
    decision_resolver: Any = None
    decision_collector: Any = None

    def mod_label(self, idx: int) -> str:
        if 0 <= idx < len(self.mod_names) and self.mod_names[idx]:
            return self.mod_names[idx]
        return f"mod_{idx}"

    @property
    def root_class(self) -> str:
        return self.s_insts[0][2] if self.s_insts else ""


@dataclass(frozen=True)
class EbxMergeResult:
    """Outcome of a single strategy attempt.

    `is_terminal=True` stops fallback to lower-priority strategies (used for success or
    confirmed semantic `ebx_field_conflict`). `is_terminal=False` allows the chain to try
    the next registered strategy (used for `ebx_structural_conflict` / unsupported shape).
    """

    merged_raw: bytes | None
    stats: dict
    is_terminal: bool = True


class EbxMergeStrategy(ABC):
    """Abstract strategy for 3-way merging 2+ modified EBX payloads against a stock reference."""

    name: str = "base"
    priority: int = 100

    def can_handle(self, ctx: EbxMergeContext) -> bool:
        return True

    @abstractmethod
    def merge(self, ctx: EbxMergeContext) -> EbxMergeResult:
        ...


class EbxMergerRegistry:
    """Priority-ordered registry executing EBX merge strategies as a Chain of Responsibility."""

    def __init__(self) -> None:
        self._strategies: list[EbxMergeStrategy] = []

    def register(self, strategy: EbxMergeStrategy) -> EbxMergeStrategy:
        self._strategies = [s for s in self._strategies if s.name != strategy.name]
        self._strategies.append(strategy)
        self._strategies.sort(key=lambda s: s.priority)
        return strategy

    @property
    def strategies(self) -> tuple[EbxMergeStrategy, ...]:
        return tuple(self._strategies)

    def merge(
        self,
        stock_raw: bytes,
        mod_raws: list[bytes],
        *,
        asset_name: str = "",
        mod_names: list[str] | None = None,
        decision_resolver: Any = None,
        decision_collector: Any = None,
    ) -> tuple[bytes | None, dict]:
        if not mod_raws:
            return None, {"status": "ebx_merge_error"}
        uniq_raws: list[bytes] = []
        uniq_names: list[str] = []
        seen_raw: set[bytes] = set()
        for idx, r in enumerate(mod_raws):
            if r not in seen_raw:
                seen_raw.add(r)
                uniq_raws.append(r)
                nm = mod_names[idx] if (mod_names and idx < len(mod_names)) else f"mod_{idx}"
                uniq_names.append(nm)
        if len(uniq_raws) == 1:
            return uniq_raws[0], {"status": "identical", "edits": 0}

        try:
            stock = parse_ebx(stock_raw)
            s_classes, s_insts = walk_ebx_instances(stock)
            s_guids = [_ebx_inst_guid(stock, s_classes, inst) for inst in s_insts]
        except Exception:
            return None, {"status": "ebx_merge_error"}

        ctx = EbxMergeContext(
            stock=stock,
            s_classes=s_classes,
            s_insts=s_insts,
            s_guids=s_guids,
            uniq_raws=uniq_raws,
            asset_name=asset_name,
            mod_names=tuple(uniq_names),
            decision_resolver=decision_resolver,
            decision_collector=decision_collector,
        )
        last_stats: dict = {"status": "ebx_structural_conflict"}
        for strategy in self._strategies:
            if not strategy.can_handle(ctx):
                continue
            res = strategy.merge(ctx)
            if res.merged_raw is not None:
                return res.merged_raw, res.stats
            last_stats = res.stats
            if res.is_terminal:
                return None, res.stats
        return None, last_stats


def _ebx_is_inplace_variant(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    s_guids: list[bytes | None],
    mod: dict,
    m_classes: list[dict],
    m_insts: list[tuple[int, int, str, int, int, bool]],
) -> bool:
    if (
        mod["rep"] != stock["rep"]
        or mod["exp"] != stock["exp"]
        or len(mod["objs"]) != len(stock["objs"])
        or len(mod["body"]) != len(stock["body"])
        or mod["arrays"] != stock["arrays"]
        or mod["imports"] != stock["imports"]
        or mod["strs"] != stock["strs"]
        or m_insts != s_insts
    ):
        return False
    for idx, inst in enumerate(m_insts):
        if inst[5] and _ebx_inst_guid(mod, m_classes, inst) != s_guids[idx]:
            return False
    return True


def _ebx_map_stock_to_base(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    s_guids: list[bytes | None],
    base: dict,
    b_insts: list[tuple[int, int, str, int, int, bool]],
) -> dict[int, int]:
    """Map stock instance indices to base instance indices via GUIDs, pointer propagation, and 1-to-1 class counts."""
    if base is stock:
        return {i: i for i in range(len(s_insts))}

    s_to_b: dict[int, int] = {}
    claimed_b: set[int] = set()

    # 1. Exact exported instance matching by (class_idx, 16-byte GUID)
    b_exp_by_key: dict[tuple[int, bytes], int | None] = {}
    for b_idx, inst in enumerate(b_insts):
        if not inst[5]:
            continue
        g = _ebx_inst_guid(base, s_classes, inst)
        if g is None:
            continue
        key = (inst[1], g)
        if key in b_exp_by_key:
            b_exp_by_key[key] = None  # ambiguous duplicate
        else:
            b_exp_by_key[key] = b_idx

    queue: collections.deque[tuple[int, int]] = collections.deque()
    for s_idx, inst in enumerate(s_insts):
        if not inst[5]:
            continue
        g = s_guids[s_idx]
        if g is None:
            continue
        b_idx = b_exp_by_key.get((inst[1], g))
        if b_idx is not None and b_idx not in claimed_b:
            s_to_b[s_idx] = b_idx
            claimed_b.add(b_idx)
            queue.append((s_idx, b_idx))

    # 2. Propagate matches along internal pointer fields & pointer arrays
    def _propagate_fields(cidx: int, s_buf: bytes, b_buf: bytes, s_base: int, b_base: int, depth: int = 0) -> None:
        if depth > 32 or cidx < 0 or cidx >= len(s_classes):
            return
        for fname, ft, fcls, fdo in s_classes[cidx]["fields"]:
            ftype = (ft >> 4) & 31
            if fname == "$":
                _propagate_fields(fcls, s_buf, b_buf, s_base, b_base, depth + 1)
            elif ftype == 2:
                _propagate_fields(fcls, s_buf, b_buf, s_base + fdo, b_base + fdo, depth + 1)
            elif ftype == 3:
                so = s_base + fdo
                bo = b_base + fdo
                if 0 <= so <= len(s_buf) - 4 and 0 <= bo <= len(b_buf) - 4:
                    sp = struct.unpack_from("<I", s_buf, so)[0]
                    bp = struct.unpack_from("<I", b_buf, bo)[0]
                    if 1 <= sp <= len(s_insts) and 1 <= bp <= len(b_insts):
                        st = sp - 1
                        bt = bp - 1
                        if s_insts[st][1] == b_insts[bt][1] and st not in s_to_b and bt not in claimed_b:
                            s_to_b[st] = bt
                            claimed_b.add(bt)
                            queue.append((st, bt))
            elif ftype == 4:
                so = s_base + fdo
                bo = b_base + fdo
                if 0 <= so <= len(s_buf) - 4 and 0 <= bo <= len(b_buf) - 4:
                    sai = struct.unpack_from("<I", s_buf, so)[0]
                    bai = struct.unpack_from("<I", b_buf, bo)[0]
                    if 0 < sai < len(stock["arrays"]) and 0 < bai < len(base["arrays"]):
                        sao, sac, sacls = stock["arrays"][sai]
                        bao, bac, bacls = base["arrays"][bai]
                        if sao and bao and sac > 0 and bac >= sac and sacls == bacls and sacls < len(s_classes):
                            af = s_classes[sacls]["fields"]
                            if len(af) == 1:
                                _, eft, efcls, _ = af[0]
                                etype = (eft >> 4) & 31
                                if etype == 3:
                                    for k in range(sac):
                                        p_s = sao + k * 4
                                        p_b = bao + k * 4
                                        if p_s + 4 <= len(stock["body"]) and p_b + 4 <= len(base["body"]):
                                            sp = struct.unpack_from("<I", stock["body"], p_s)[0]
                                            bp = struct.unpack_from("<I", base["body"], p_b)[0]
                                            if 1 <= sp <= len(s_insts) and 1 <= bp <= len(b_insts):
                                                st = sp - 1
                                                bt = bp - 1
                                                if s_insts[st][1] == b_insts[bt][1] and st not in s_to_b and bt not in claimed_b:
                                                    s_to_b[st] = bt
                                                    claimed_b.add(bt)
                                                    queue.append((st, bt))
                                elif etype == 2 and efcls < len(s_classes):
                                    step = s_classes[efcls]["sz"]
                                    if step > 0 and sao + sac * step <= len(stock["body"]) and bao + sac * step <= len(base["body"]):
                                        for k in range(sac):
                                            _propagate_fields(efcls, stock["body"], base["body"], sao + k * step, bao + k * step, depth + 1)

    while queue:
        s_idx, b_idx = queue.popleft()
        _, cidx, _, s_fbase, _, _ = s_insts[s_idx]
        _, _, _, b_fbase, _, _ = b_insts[b_idx]
        _propagate_fields(cidx, stock["objs"], base["objs"], s_fbase, b_fbase, 0)

    # 3. Fallback 1-to-1 matching for remaining internal instances whose class count matches exactly
    s_rem: dict[int, list[int]] = collections.defaultdict(list)
    b_rem: dict[int, list[int]] = collections.defaultdict(list)
    for s_idx, inst in enumerate(s_insts):
        if not inst[5] and s_idx not in s_to_b:
            s_rem[inst[1]].append(s_idx)
    for b_idx, inst in enumerate(b_insts):
        if not inst[5] and b_idx not in claimed_b:
            b_rem[inst[1]].append(b_idx)
    for cidx, s_list in s_rem.items():
        b_list = b_rem.get(cidx, [])
        if len(s_list) == len(b_list):
            for si, bi in zip(s_list, b_list):
                s_to_b[si] = bi
                claimed_b.add(bi)

    return s_to_b


def _ebx_map_by_name(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    s_guids: list[bytes | None],
    target: dict,
    t_classes: list[dict],
    t_insts: list[tuple[int, int, str, int, int, bool]],
    t_guids: list[bytes | None],
) -> dict[int, int]:
    """Map stock instance indices to target instance indices using class/field names.

    Resilient to Frosty Editor reordering class descriptor indices, omitting
    unused fields, or re-aligning object/body buffers.
    """
    s_to_t: dict[int, int] = {}
    claimed: set[int] = set()
    t_exp: dict[tuple[str, bytes], int | None] = {}
    for idx, ins in enumerate(t_insts):
        if ins[5] and t_guids[idx] is not None:
            key = (t_classes[ins[1]]["name"], t_guids[idx])  # type: ignore[index]
            t_exp[key] = None if key in t_exp else idx

    q: collections.deque[tuple[int, int]] = collections.deque()
    for idx, ins in enumerate(s_insts):
        if ins[5] and s_guids[idx] is not None:
            key = (s_classes[ins[1]]["name"], s_guids[idx])  # type: ignore[index]
            tgt = t_exp.get(key)
            if tgt is not None and tgt not in claimed:
                s_to_t[idx] = tgt
                claimed.add(tgt)
                q.append((idx, tgt))

    def _prop(sc_idx: int, tc_idx: int, sb: bytes, tb: bytes, s_base: int, t_base: int, depth: int = 0) -> None:
        if depth > 24 or sc_idx < 0 or sc_idx >= len(s_classes) or tc_idx < 0 or tc_idx >= len(t_classes):
            return
        tf_map = {f[0]: f for f in t_classes[tc_idx]["fields"]}
        for fname, sft, sfcls, sfdo in s_classes[sc_idx]["fields"]:
            tf = tf_map.get(fname)
            if tf is None:
                continue
            _, tft, tfcls, tfdo = tf
            st = (sft >> 4) & 31
            tt = (tft >> 4) & 31
            if st != tt:
                continue
            if fname == "$":
                _prop(sfcls, tfcls, sb, tb, s_base, t_base, depth + 1)
            elif st == 2:
                _prop(sfcls, tfcls, sb, tb, s_base + sfdo, t_base + tfdo, depth + 1)
            elif st == 3:
                so, to = s_base + sfdo, t_base + tfdo
                if 0 <= so <= len(sb) - 4 and 0 <= to <= len(tb) - 4:
                    sp = struct.unpack_from("<I", sb, so)[0]
                    tp = struct.unpack_from("<I", tb, to)[0]
                    if 1 <= sp <= len(s_insts) and 1 <= tp <= len(t_insts):
                        s_t, t_t = sp - 1, tp - 1
                        if (
                            s_classes[s_insts[s_t][1]]["name"] == t_classes[t_insts[t_t][1]]["name"]
                            and s_t not in s_to_t
                            and t_t not in claimed
                        ):
                            s_to_t[s_t] = t_t
                            claimed.add(t_t)
                            q.append((s_t, t_t))
            elif st == 4:
                so, to = s_base + sfdo, t_base + tfdo
                if 0 <= so <= len(sb) - 4 and 0 <= to <= len(tb) - 4:
                    sai = struct.unpack_from("<I", sb, so)[0]
                    tai = struct.unpack_from("<I", tb, to)[0]
                    if 0 < sai < len(stock["arrays"]) and 0 < tai < len(target["arrays"]):
                        sao, sac, sacls = stock["arrays"][sai]
                        tao, tac, tacls = target["arrays"][tai]
                        if sao and tao and sac > 0 and tac >= sac and sacls < len(s_classes) and tacls < len(t_classes):
                            saf = s_classes[sacls]["fields"]
                            taf = t_classes[tacls]["fields"]
                            if len(saf) == 1 and len(taf) == 1:
                                _, sft2, sfcls2, _ = saf[0]
                                _, tft2, tfcls2, _ = taf[0]
                                et = (sft2 >> 4) & 31
                                if et != ((tft2 >> 4) & 31):
                                    continue
                                if et == 3:
                                    for k in range(sac):
                                        ps, pt = sao + k * 4, tao + k * 4
                                        if ps + 4 <= len(stock["body"]) and pt + 4 <= len(target["body"]):
                                            sp = struct.unpack_from("<I", stock["body"], ps)[0]
                                            tp = struct.unpack_from("<I", target["body"], pt)[0]
                                            if 1 <= sp <= len(s_insts) and 1 <= tp <= len(t_insts):
                                                s_t, t_t = sp - 1, tp - 1
                                                if (
                                                    s_classes[s_insts[s_t][1]]["name"] == t_classes[t_insts[t_t][1]]["name"]
                                                    and s_t not in s_to_t
                                                    and t_t not in claimed
                                                ):
                                                    s_to_t[s_t] = t_t
                                                    claimed.add(t_t)
                                                    q.append((s_t, t_t))
                                elif et == 2 and sfcls2 < len(s_classes) and tfcls2 < len(t_classes):
                                    sstep, tstep = s_classes[sfcls2]["sz"], t_classes[tfcls2]["sz"]
                                    if sstep > 0 and tstep > 0:
                                        for k in range(sac):
                                            _prop(sfcls2, tfcls2, stock["body"], target["body"], sao + k * sstep, tao + k * tstep, depth + 1)

    while q:
        sx, tx = q.popleft()
        _prop(s_insts[sx][1], t_insts[tx][1], stock["objs"], target["objs"], s_insts[sx][3], t_insts[tx][3], 0)

    s_rem: dict[str, list[int]] = collections.defaultdict(list)
    t_rem: dict[str, list[int]] = collections.defaultdict(list)
    for idx, ins in enumerate(s_insts):
        if not ins[5] and idx not in s_to_t:
            s_rem[s_classes[ins[1]]["name"]].append(idx)
    for idx, ins in enumerate(t_insts):
        if not ins[5] and idx not in claimed:
            t_rem[t_classes[ins[1]]["name"]].append(idx)
    for cname, sl in s_rem.items():
        tl = t_rem.get(cname, [])
        if len(sl) == len(tl):
            for sx, tx in zip(sl, tl):
                s_to_t[sx] = tx
                claimed.add(tx)
    return s_to_t


def _ebx_try_semantic_three_way_merge(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    s_guids: list[bytes | None],
    uniq_raws: list[bytes],
    *,
    ctx: EbxMergeContext | None = None,
) -> tuple[bytes | None, dict]:
    """Semantic (name-based) 3-way EBX merge for Frosty-resaved assets.

    Handles class descriptor reordering, omitted unused fields, and
    object/body re-alignment as long as at most one mod expands the
    exported/instance/array skeleton while the others keep stock counts.
    """
    parsed_mods: list[tuple[dict, list[dict], list[tuple[int, int, str, int, int, bool]], list[bytes | None]]] = []
    try:
        for raw in uniq_raws:
            m = parse_ebx(raw)
            m_classes, m_insts = walk_ebx_instances(m)
            m_guids = [_ebx_inst_guid(m, m_classes, ins) for ins in m_insts]
            parsed_mods.append((m, m_classes, m_insts, m_guids))
    except Exception:
        return None, {"status": "ebx_merge_error"}

    def _is_expanded(item: tuple[dict, list[dict], list[tuple[int, int, str, int, int, bool]], list[bytes | None]]) -> bool:
        m, _, m_insts, _ = item
        return m["exp"] != stock["exp"] or len(m_insts) != len(s_insts) or len(m["arrays"]) != len(stock["arrays"])

    expanded = [i for i, it in enumerate(parsed_mods) if _is_expanded(it)]
    if len(expanded) > 1:
        return None, {"status": "ebx_structural_conflict"}

    if len(expanded) == 1:
        base_idx = expanded[0]
        base, b_classes, b_insts, b_guids = parsed_mods[base_idx]
        other_indices = [i for i in range(len(parsed_mods)) if i != base_idx]
        merge_mode = "semantic:additive+inplace"
    else:
        base_idx = 0
        base, b_classes, b_insts, b_guids = parsed_mods[0]
        other_indices = list(range(1, len(parsed_mods)))
        merge_mode = "semantic:inplace+inplace"

    s_to_b = _ebx_map_by_name(stock, s_classes, s_insts, s_guids, base, b_classes, b_insts, b_guids)
    base_import_idx: dict[bytes, int] = {imp: i for i, imp in enumerate(base["imports"])}
    extra_imports: list[bytes] = []
    byte_edits: dict[tuple[str, int], int] = {}
    scalar_edits: dict[tuple[str, int, int], dict[str, Any]] = {}
    field_edit_count = 0
    decisions_applied = 0
    base_label = ctx.mod_label(base_idx) if ctx is not None else f"mod_{base_idx}"

    for o_idx in other_indices:
        m, m_classes, m_insts, m_guids = parsed_mods[o_idx]
        m_label = ctx.mod_label(o_idx) if ctx is not None else f"mod_{o_idx}"
        s_to_m = _ebx_map_by_name(stock, s_classes, s_insts, s_guids, m, m_classes, m_insts, m_guids)
        abort_reason: str | None = None
        mod_edits: list[tuple[str, int, bytes]] = []
        cur_inst_idx = 0
        cur_inst_guid = ""

        def _walk(
            sec: str,
            sc_idx: int,
            mc_idx: int,
            bc_idx: int,
            s_base: int,
            m_base: int,
            b_base: int,
            depth: int = 0,
        ) -> None:
            nonlocal abort_reason
            if abort_reason is not None or depth > 24:
                return
            if sc_idx < 0 or sc_idx >= len(s_classes) or mc_idx < 0 or mc_idx >= len(m_classes) or bc_idx < 0 or bc_idx >= len(b_classes):
                return
            s_buf = stock["objs"] if sec == "objs" else stock["body"]
            m_buf = m["objs"] if sec == "objs" else m["body"]
            b_buf = base["objs"] if sec == "objs" else base["body"]
            mf_map = {f[0]: f for f in m_classes[mc_idx]["fields"]}
            bf_map = {f[0]: f for f in b_classes[bc_idx]["fields"]}
            cname = s_classes[sc_idx]["name"]

            for fname, sft, sfcls, sfdo in s_classes[sc_idx]["fields"]:
                if abort_reason is not None:
                    return
                mf = mf_map.get(fname)
                bf = bf_map.get(fname)
                if mf is None or bf is None:
                    continue
                _, mft, mfcls, mfdo = mf
                _, bft, bfcls, bfdo = bf
                st, mt, bt = (sft >> 4) & 31, (mft >> 4) & 31, (bft >> 4) & 31
                if st != mt or st != bt:
                    continue
                if fname == "$":
                    _walk(sec, sfcls, mfcls, bfcls, s_base, m_base, b_base, depth + 1)
                    continue
                so, mo, bo = s_base + sfdo, m_base + mfdo, b_base + bfdo
                if st == 2:
                    _walk(sec, sfcls, mfcls, bfcls, so, mo, bo, depth + 1)
                elif st in _EBX_SAFE_VALUE_WIDTHS:
                    w = _EBX_SAFE_VALUE_WIDTHS[st]
                    if 0 <= so <= len(s_buf) - w and 0 <= mo <= len(m_buf) - w and 0 <= bo <= len(b_buf) - w:
                        sv = s_buf[so:so + w]
                        mv = m_buf[mo:mo + w]
                        bv = b_buf[bo:bo + w]
                        if mv != sv:
                            skey = (sec, bo, w)
                            entry = scalar_edits.get(skey)
                            if entry is None:
                                entry = {
                                    "class_name": cname,
                                    "instance_index": cur_inst_idx,
                                    "instance_guid": cur_inst_guid,
                                    "field_name": fname,
                                    "field_type": st,
                                    "sv": sv,
                                    "candidates": {},
                                }
                                if bv != sv:
                                    entry["candidates"][base_label] = bv
                                scalar_edits[skey] = entry
                            entry["candidates"][m_label] = mv
                elif st == 3:
                    if 0 <= so <= len(s_buf) - 4 and 0 <= mo <= len(m_buf) - 4 and 0 <= bo <= len(b_buf) - 4:
                        sp = struct.unpack_from("<I", s_buf, so)[0]
                        mp = struct.unpack_from("<I", m_buf, mo)[0]
                        bp = struct.unpack_from("<I", b_buf, bo)[0]
                        # Normalize import pointers by 32-byte import hash
                        def _norm_imp(ptr: int, imps: list[bytes]) -> bytes | None:
                            if ptr == 0:
                                return b""
                            if ptr & 0x80000000:
                                idx_i = ptr & 0x7FFFFFFF
                                return imps[idx_i] if idx_i < len(imps) else None
                            return None

                        s_imp = _norm_imp(sp, stock["imports"])
                        m_imp = _norm_imp(mp, m["imports"])
                        b_imp = _norm_imp(bp, base["imports"])
                        if s_imp is not None and m_imp is not None and m_imp != s_imp:
                            if b_imp != s_imp and b_imp != m_imp:
                                abort_reason = "ebx_field_conflict"
                                return
                            if m_imp == b"":
                                new_bp = 0
                            else:
                                bi_t = base_import_idx.get(m_imp)
                                if bi_t is None:
                                    if len(m_imp) != 32:
                                        abort_reason = "ebx_structural_conflict"
                                        return
                                    bi_t = len(base["imports"]) + len(extra_imports)
                                    extra_imports.append(m_imp)
                                    base_import_idx[m_imp] = bi_t
                                new_bp = 0x80000000 | bi_t
                            mod_edits.append((sec, bo, struct.pack("<I", new_bp)))
                elif st == 4:
                    if 0 <= so <= len(s_buf) - 4 and 0 <= mo <= len(m_buf) - 4 and 0 <= bo <= len(b_buf) - 4:
                        sai = struct.unpack_from("<I", s_buf, so)[0]
                        mai = struct.unpack_from("<I", m_buf, mo)[0]
                        bai = struct.unpack_from("<I", b_buf, bo)[0]
                        if 0 < sai < len(stock["arrays"]) and 0 < mai < len(m["arrays"]) and 0 < bai < len(base["arrays"]):
                            sao, sac, sacls = stock["arrays"][sai]
                            mao, mac, macls = m["arrays"][mai]
                            bao, bac, bacls = base["arrays"][bai]
                            if sao and mao and bao and sac == mac and bac >= sac:
                                if sacls < len(s_classes) and macls < len(m_classes) and bacls < len(b_classes):
                                    saf = s_classes[sacls]["fields"]
                                    maf = m_classes[macls]["fields"]
                                    baf = b_classes[bacls]["fields"]
                                    if len(saf) == 1 and len(maf) == 1 and len(baf) == 1:
                                        _, sft2, sfcls2, _ = saf[0]
                                        _, mft2, mfcls2, _ = maf[0]
                                        _, bft2, bfcls2, _ = baf[0]
                                        et = (sft2 >> 4) & 31
                                        if et == ((mft2 >> 4) & 31) == ((bft2 >> 4) & 31):
                                            if et == 2 and sfcls2 < len(s_classes) and mfcls2 < len(m_classes) and bfcls2 < len(b_classes):
                                                ss = s_classes[sfcls2]["sz"]
                                                ms = m_classes[mfcls2]["sz"]
                                                bs = b_classes[bfcls2]["sz"]
                                                if ss > 0 and ms > 0 and bs > 0:
                                                    for k in range(sac):
                                                        _walk("body", sfcls2, mfcls2, bfcls2, sao + k * ss, mao + k * ms, bao + k * bs, depth + 1)
                                            elif et in _EBX_SAFE_VALUE_WIDTHS:
                                                w = _EBX_SAFE_VALUE_WIDTHS[et]
                                                for k in range(sac):
                                                    so_k, mo_k, bo_k = sao + k * w, mao + k * w, bao + k * w
                                                    if so_k + w <= len(stock["body"]) and mo_k + w <= len(m["body"]) and bo_k + w <= len(base["body"]):
                                                        sv = stock["body"][so_k:so_k + w]
                                                        mv = m["body"][mo_k:mo_k + w]
                                                        bv = base["body"][bo_k:bo_k + w]
                                                        if mv != sv:
                                                            if bv != sv and bv != mv:
                                                                abort_reason = "ebx_field_conflict"
                                                                return
                                                            mod_edits.append(("body", bo_k, mv))

        for sx, ins in enumerate(s_insts):
            mx = s_to_m.get(sx)
            bx = s_to_b.get(sx)
            if mx is not None and bx is not None:
                cur_inst_idx = sx
                g_b = s_guids[sx]
                cur_inst_guid = str(uuid.UUID(bytes_le=g_b)) if g_b else ""
                _walk("objs", ins[1], m_insts[mx][1], b_insts[bx][1], ins[3], m_insts[mx][3], b_insts[bx][3], 0)
                if abort_reason is not None:
                    return None, {"status": abort_reason}

        for sec, b_off, new_bytes in mod_edits:
            field_edit_count += 1
            for i, bv in enumerate(new_bytes):
                key = (sec, b_off + i)
                prev = byte_edits.get(key)
                if prev is not None and prev != bv:
                    return None, {"status": "ebx_field_conflict"}
                byte_edits[key] = bv

    unresolved_conflicts = 0
    for (sec, bo, _w), entry in scalar_edits.items():
        cands: dict[str, bytes] = entry["candidates"]
        uniq_vals = list(dict.fromkeys(cands.values()))
        if len(uniq_vals) == 1:
            chosen = uniq_vals[0]
        else:
            if ctx is not None and ctx.decision_collector is not None:
                ctx.decision_collector.add_field_conflict(
                    asset=ctx.asset_name,
                    class_name=entry["class_name"],
                    field_name=entry["field_name"],
                    field_type=entry["field_type"],
                    base_raw=entry["sv"],
                    mod_raws=cands,
                    instance_index=entry["instance_index"],
                    instance_guid=entry["instance_guid"],
                )
            chosen = None
            if ctx is not None and ctx.decision_resolver is not None:
                chosen, _src = ctx.decision_resolver.resolve_field(
                    asset=ctx.asset_name,
                    class_name=entry["class_name"],
                    field_name=entry["field_name"],
                    field_type=entry["field_type"],
                    base_raw=entry["sv"],
                    mod_raws=cands,
                    instance_index=entry["instance_index"],
                    instance_guid=entry["instance_guid"],
                )
                if chosen is not None:
                    decisions_applied += 1
            if chosen is None:
                unresolved_conflicts += 1
                continue
        field_edit_count += 1
        for i, bv in enumerate(chosen):
            byte_edits[(sec, bo + i)] = bv

    if unresolved_conflicts > 0:
        return None, {"status": "ebx_field_conflict", "field_conflicts": unresolved_conflicts}

    merged_objs = bytearray(base["objs"])
    merged_body = bytearray(base["body"])
    for (sec, pos), bv in byte_edits.items():
        if sec == "objs":
            merged_objs[pos] = bv
        else:
            merged_body[pos] = bv

    start = struct.unpack_from("<I", base["raw"], 4)[0]
    objs_start = start + len(base["strs"])
    if extra_imports:
        hdr = bytearray(base["raw"][:64])
        imp_cnt = struct.unpack_from("<I", hdr, 12)[0]
        struct.pack_into("<I", hdr, 4, start + 32 * len(extra_imports))
        struct.pack_into("<I", hdr, 12, imp_cnt + len(extra_imports))
        imp_end = 64 + 32 * imp_cnt
        prefix = (
            bytes(hdr)
            + base["raw"][64:imp_end]
            + b"".join(extra_imports)
            + base["raw"][imp_end:objs_start]
        )
    else:
        prefix = base["raw"][:objs_start]
    merged_raw = prefix + bytes(merged_objs) + bytes(merged_body)
    try:
        parse_ebx(merged_raw)
    except Exception:
        return None, {"status": "ebx_merge_error"}

    stats = {
        "status": "merged",
        "mode": merge_mode,
        "edits": field_edit_count,
        "bytes_patched": len(byte_edits),
    }
    if decisions_applied:
        stats["decisions_applied"] = decisions_applied
    if extra_imports:
        stats["imports_added"] = len(extra_imports)
    return merged_raw, stats


def _try_three_way_merge_material_grid(
    stock: dict,
    s_classes: list[dict],
    s_insts: list[tuple[int, int, str, int, int, bool]],
    uniq_raws: list[bytes],
) -> tuple[bytes | None, dict]:
    """Structural 3-way merge for BF1 MaterialGridData (*/materialgrid_win32) EBX assets.

    Merges 2+ mods that each append new material entries to MaterialIndexMap,
    MaterialProperties, and InteractionGrid (plus new internal MaterialRelation*Data
    instances and external imports) on top of the same stock MaterialGridData asset.
    """
    if not s_insts or s_insts[0][2] != "MaterialGridData":
        return None, {"status": "ebx_structural_conflict"}
    if stock["raw"][56:64] != b"\x00" * 8:
        return None, {"status": "ebx_structural_conflict"}

    s_n_inst = len(s_insts)
    parsed_mods: list[tuple[dict, list[dict], list[tuple[int, int, str, int, int, bool]]]] = []
    for raw in uniq_raws:
        try:
            m = parse_ebx(raw)
            mc, mi = walk_ebx_instances(m)
        except Exception:
            return None, {"status": "ebx_merge_error"}
        if not mi or mi[0][2] != "MaterialGridData":
            return None, {"status": "ebx_structural_conflict"}
        if m["strs"] != stock["strs"] or m["raw"][40:64] != stock["raw"][40:64]:
            return None, {"status": "ebx_structural_conflict"}
        if m["exp"] != stock["exp"] or len(mi) < s_n_inst:
            return None, {"status": "ebx_structural_conflict"}
        # Stock instance prefix must match in class name & exported flag; extra instances must be internal
        for k in range(s_n_inst):
            if mi[k][2] != s_insts[k][2] or mi[k][5] != s_insts[k][5]:
                return None, {"status": "ebx_structural_conflict"}
        for k in range(s_n_inst, len(mi)):
            if mi[k][5]:
                return None, {"status": "ebx_structural_conflict"}
        parsed_mods.append((m, mc, mi))

    # Pick a base mod whose class table contains all extra-instance classes across all mods
    needed_extra_classes: set[str] = set()
    for _, _, mi in parsed_mods:
        for k in range(s_n_inst, len(mi)):
            needed_extra_classes.add(mi[k][2])
    base_idx: int | None = None
    for idx, (_, mc, _) in enumerate(parsed_mods):
        cnames = {c["name"] for c in mc}
        if needed_extra_classes.issubset(cnames):
            base_idx = idx
            break
    if base_idx is None:
        return None, {"status": "ebx_structural_conflict"}

    # Reorder so base_idx is index 0
    if base_idx != 0:
        parsed_mods[0], parsed_mods[base_idx] = parsed_mods[base_idx], parsed_mods[0]

    base, b_classes, b_insts = parsed_mods[0]
    b_cls_by_name: dict[str, int] = {c["name"]: i for i, c in enumerate(b_classes)}

    # Verify stock instances 1..s_n_inst-1 are semantically unchanged vs stock in all mods
    # (ignoring Frosty's import-table and array-index renumbering)
    def _canon_field(ebx: dict, classes: list[dict], sec: str, ft: int, fcls: int, off: int, depth: int):
        if depth > 16:
            return None
        buf = ebx["objs"] if sec == "objs" else ebx["body"]
        ftype = (ft >> 4) & 31
        if ftype == 2:
            return _canon_struct(ebx, classes, sec, fcls, off, depth + 1)
        if ftype == 3:
            if off < 0 or off + 4 > len(buf):
                return None
            ptr = struct.unpack_from("<I", buf, off)[0]
            if ptr == 0:
                return ("null",)
            if ptr & 0x80000000:
                ii = ptr & 0x7FFFFFFF
                return ("ext", ebx["imports"][ii]) if ii < len(ebx["imports"]) else None
            return ("int", ptr)
        if ftype == 4:
            if off < 0 or off + 4 > len(buf):
                return None
            ai = struct.unpack_from("<I", buf, off)[0]
            if ai == 0:
                return ()
            if ai >= len(ebx["arrays"]):
                return None
            ao, ac, acls = ebx["arrays"][ai]
            if ac == 0:
                return ()
            if acls >= len(classes) or len(classes[acls]["fields"]) != 1:
                return None
            _, eft, efcls, _ = classes[acls]["fields"][0]
            et = (eft >> 4) & 31
            step = classes[efcls]["sz"] if (et == 2 and efcls < len(classes)) else _EBX_ELEM_WIDTH.get(et, 0)
            if step <= 0 or ao + ac * step > len(ebx["body"]):
                return None
            return tuple(_canon_field(ebx, classes, "body", eft, efcls, ao + j * step, depth + 1) for j in range(ac))
        w = _EBX_ELEM_WIDTH.get(ftype, 0)
        if w <= 0 or off < 0 or off + w > len(buf):
            return None
        return buf[off:off + w]

    def _canon_struct(ebx: dict, classes: list[dict], sec: str, cidx: int, base_off: int, depth: int):
        if depth > 16 or cidx < 0 or cidx >= len(classes):
            return None
        out = []
        for fn, ft, fcls, fdo in classes[cidx]["fields"]:
            if fn == "$":
                out.append(_canon_struct(ebx, classes, sec, fcls, base_off, depth + 1))
            else:
                out.append(_canon_field(ebx, classes, sec, ft, fcls, base_off + fdo, depth))
        return tuple(out)

    def _has_ref_fields(classes: list[dict], cidx: int, seen: set[int] | None = None) -> bool:
        if seen is None:
            seen = set()
        if cidx in seen or cidx < 0 or cidx >= len(classes):
            return False
        seen.add(cidx)
        for fn, ft, fcls, _ in classes[cidx]["fields"]:
            if fn == "$":
                if _has_ref_fields(classes, fcls, seen):
                    return True
            else:
                ftype = (ft >> 4) & 31
                if ftype in (3, 4):
                    return True
                if ftype == 2 and _has_ref_fields(classes, fcls, seen):
                    return True
        return False

    s_has_ref_cache = {i: _has_ref_fields(s_classes, i) for i in range(len(s_classes))}
    for m, mc, mi in parsed_mods:
        for k in range(1, s_n_inst):
            _, scidx, _, sfbase, ssz, _ = s_insts[k]
            _, mcidx, _, mfbase, msz, _ = mi[k]
            if ssz != msz:
                return None, {"status": "ebx_structural_conflict"}
            if not s_has_ref_cache[scidx]:
                if stock["objs"][sfbase + 8:sfbase + ssz] != m["objs"][mfbase + 8:mfbase + msz]:
                    return None, {"status": "ebx_structural_conflict"}
            else:
                if _canon_struct(stock, s_classes, "objs", scidx, sfbase, 0) != _canon_struct(m, mc, "objs", mcidx, mfbase, 0):
                    return None, {"status": "ebx_structural_conflict"}

    # Decode MaterialGridData root instance for stock and every mod
    def _decode_grid(ebx: dict, classes: list[dict], insts: list[tuple[int, int, str, int, int, bool]], mod_tag: int | None):
        _, cidx0, _, off0, _, _ = insts[0]
        fmap = {f[0]: f for f in classes[cidx0]["fields"]}
        for req in ("DefaultMaterial", "DefaultMaterialIndex", "MaterialPairs", "MaterialIndexMap", "MaterialProperties", "InteractionGrid"):
            if req not in fmap:
                return None
        def_mat_off = fmap["DefaultMaterial"][3]
        def_mat_cls = fmap["DefaultMaterial"][2]
        def_mat_sz = classes[def_mat_cls]["sz"]
        def_mat_bytes = ebx["objs"][off0 + def_mat_off:off0 + def_mat_off + def_mat_sz]
        def_idx = struct.unpack_from("<I", ebx["objs"], off0 + fmap["DefaultMaterialIndex"][3])[0]
        pairs_ai = struct.unpack_from("<I", ebx["objs"], off0 + fmap["MaterialPairs"][3])[0]
        if pairs_ai != 0 and ebx["arrays"][pairs_ai][1] != 0:
            return None

        mim_ai = struct.unpack_from("<I", ebx["objs"], off0 + fmap["MaterialIndexMap"][3])[0]
        mp_ai = struct.unpack_from("<I", ebx["objs"], off0 + fmap["MaterialProperties"][3])[0]
        ig_ai = struct.unpack_from("<I", ebx["objs"], off0 + fmap["InteractionGrid"][3])[0]
        if mim_ai == 0 or mp_ai == 0 or ig_ai == 0:
            return None

        mimo, mimc, _ = ebx["arrays"][mim_ai]
        mim = list(struct.unpack_from(f"<{mimc}I", ebx["body"], mimo))

        def _canon_ptr(ptr: int):
            if ptr == 0:
                return ("null",)
            if ptr & 0x80000000:
                ii = ptr & 0x7FFFFFFF
                if ii >= len(ebx["imports"]):
                    return None
                return ("ext", ebx["imports"][ii])
            if 1 <= ptr <= s_n_inst:
                return ("stock", ptr)
            if mod_tag is not None and s_n_inst < ptr <= len(insts):
                return ("new", mod_tag, ptr)
            return None

        def _read_ptr_arr(ai: int):
            if ai == 0:
                return ()
            ao, ac, _ = ebx["arrays"][ai]
            if ac == 0:
                return ()
            raw_ptrs = struct.unpack_from(f"<{ac}I", ebx["body"], ao)
            res = []
            for p in raw_ptrs:
                cp = _canon_ptr(p)
                if cp is None:
                    return None
                res.append(cp)
            return tuple(res)

        mpo, mpc, _ = ebx["arrays"][mp_ai]
        mprops: list[tuple[tuple, tuple]] = []
        mprops_raw_ais: list[tuple[int, int]] = []
        for i in range(mpc):
            a1, a2 = struct.unpack_from("<II", ebx["body"], mpo + i * 8)
            p1 = _read_ptr_arr(a1)
            p2 = _read_ptr_arr(a2)
            if p1 is None or p2 is None:
                return None
            mprops.append((p1, p2))
            mprops_raw_ais.append((a1, a2))

        igo, igc, _ = ebx["arrays"][ig_ai]
        if igc != mpc:
            return None
        grid: list[list[tuple[tuple, tuple]]] = []
        grid_raw_ais: list[list[tuple[int, int]]] = []
        for r in range(igc):
            row_ai = struct.unpack_from("<I", ebx["body"], igo + r * 4)[0]
            if row_ai == 0:
                return None
            ro, rc, _ = ebx["arrays"][row_ai]
            if rc != igc:
                return None
            row_cells: list[tuple[tuple, tuple]] = []
            row_ais: list[tuple[int, int]] = []
            for c in range(rc):
                a1, a2 = struct.unpack_from("<II", ebx["body"], ro + c * 8)
                p1 = _read_ptr_arr(a1)
                p2 = _read_ptr_arr(a2)
                if p1 is None or p2 is None:
                    return None
                row_cells.append((p1, p2))
                row_ais.append((a1, a2))
            grid.append(row_cells)
            grid_raw_ais.append(row_ais)

        return {
            "def_mat": def_mat_bytes,
            "def_idx": def_idx,
            "mim": mim,
            "mim_ai": mim_ai,
            "mp_ai": mp_ai,
            "ig_ai": ig_ai,
            "mprops": mprops,
            "mprops_raw_ais": mprops_raw_ais,
            "grid": grid,
            "grid_raw_ais": grid_raw_ais,
            "n": igc,
        }

    s_grid = _decode_grid(stock, s_classes, s_insts, None)
    if s_grid is None:
        return None, {"status": "ebx_structural_conflict"}
    n_stock = s_grid["n"]
    s_mim = s_grid["mim"]

    m_grids: list[dict] = []
    for m_idx, (m, mc, mi) in enumerate(parsed_mods):
        mg = _decode_grid(m, mc, mi, m_idx)
        if mg is None:
            return None, {"status": "ebx_structural_conflict"}
        if mg["def_mat"] != s_grid["def_mat"] or mg["def_idx"] != s_grid["def_idx"]:
            return None, {"status": "ebx_structural_conflict"}
        if len(mg["mim"]) != len(s_mim) or mg["n"] < n_stock:
            return None, {"status": "ebx_structural_conflict"}
        m_grids.append(mg)

    # 1) Merge MaterialIndexMap and assign new grid indices for each mod's appended materials
    merged_mim = list(s_mim)
    n_merged = n_stock
    grid_maps: list[dict[int, int]] = []
    for m_idx, mg in enumerate(m_grids):
        gmap = {i: i for i in range(n_stock)}
        for old_g in range(n_stock, mg["n"]):
            gmap[old_g] = n_merged
            n_merged += 1
        grid_maps.append(gmap)
        for mat_id, m_val in enumerate(mg["mim"]):
            s_val = s_mim[mat_id]
            if m_val != s_val:
                if m_val not in gmap:
                    return None, {"status": "ebx_structural_conflict"}
                mapped = gmap[m_val]
                if merged_mim[mat_id] != s_val and merged_mim[mat_id] != mapped:
                    return None, {"status": "ebx_field_conflict"}
                merged_mim[mat_id] = mapped

    # 2) Helper for 3-way merging a pointer tuple across stock + mods
    def _merge_ptr_tuple(s_tup: tuple, mod_tups: list[tuple]) -> tuple[tuple | None, bool]:
        """Returns (merged_tuple, changed_from_base). None on conflict."""
        changed_mods = [t for t in mod_tups if t != s_tup]
        if not changed_mods:
            return mod_tups[0], False
        if len(changed_mods) == 1:
            return changed_mods[0], (changed_mods[0] != mod_tups[0])
        # Multiple mods changed this cell: allow clean additive union if all preserved stock items
        s_set = set(s_tup)
        if all(s_set.issubset(set(t)) for t in changed_mods):
            out = list(s_tup)
            seen = set(out)
            for t in changed_mods:
                for item in t:
                    if item not in seen:
                        seen.add(item)
                        out.append(item)
            res = tuple(out)
            return res, (res != mod_tups[0])
        # Check if all changed_mods produced identical tuple
        if all(t == changed_mods[0] for t in changed_mods[1:]):
            return changed_mods[0], (changed_mods[0] != mod_tups[0])
        return None, False

    # 3) Merge MaterialProperties (length n_merged)
    merged_mprops: list[tuple[tuple, tuple]] = [((), ()) for _ in range(n_merged)]
    merged_mprops_reuse: list[tuple[int | None, int | None]] = [(None, None) for _ in range(n_merged)]
    for i in range(n_stock):
        p1, ch1 = _merge_ptr_tuple(s_grid["mprops"][i][0], [mg["mprops"][i][0] for mg in m_grids])
        p2, ch2 = _merge_ptr_tuple(s_grid["mprops"][i][1], [mg["mprops"][i][1] for mg in m_grids])
        if p1 is None or p2 is None:
            return None, {"status": "ebx_field_conflict"}
        merged_mprops[i] = (p1, p2)
        b_a1, b_a2 = m_grids[0]["mprops_raw_ais"][i]
        merged_mprops_reuse[i] = (None if ch1 else b_a1, None if ch2 else b_a2)
    for m_idx, mg in enumerate(m_grids):
        gmap = grid_maps[m_idx]
        for old_g in range(n_stock, mg["n"]):
            ng = gmap[old_g]
            merged_mprops[ng] = mg["mprops"][old_g]
            if m_idx == 0:
                merged_mprops_reuse[ng] = mg["mprops_raw_ais"][old_g]

    # 4) Merge InteractionGrid (n_merged x n_merged)
    merged_grid: list[list[tuple[tuple, tuple]]] = [[((), ()) for _ in range(n_merged)] for _ in range(n_merged)]
    merged_grid_reuse: list[list[tuple[int | None, int | None]]] = [[(None, None) for _ in range(n_merged)] for _ in range(n_merged)]
    for r in range(n_stock):
        for c in range(n_stock):
            p1, ch1 = _merge_ptr_tuple(s_grid["grid"][r][c][0], [mg["grid"][r][c][0] for mg in m_grids])
            p2, ch2 = _merge_ptr_tuple(s_grid["grid"][r][c][1], [mg["grid"][r][c][1] for mg in m_grids])
            if p1 is None or p2 is None:
                return None, {"status": "ebx_field_conflict"}
            merged_grid[r][c] = (p1, p2)
            b_a1, b_a2 = m_grids[0]["grid_raw_ais"][r][c]
            merged_grid_reuse[r][c] = (None if ch1 else b_a1, None if ch2 else b_a2)
    for m_idx, mg in enumerate(m_grids):
        gmap = grid_maps[m_idx]
        for r in range(mg["n"]):
            for c in range(mg["n"]):
                if r < n_stock and c < n_stock:
                    continue
                nr, nc = gmap[r], gmap[c]
                merged_grid[nr][nc] = mg["grid"][r][c]
                if m_idx == 0:
                    merged_grid_reuse[nr][nc] = mg["grid_raw_ais"][r][c]

    # 5) Assemble merged EBX via EbxBinaryBuilder (dedup imports, aligned arrays & internal instances)
    builder = EbxBinaryBuilder(base, b_classes, b_insts)
    for m_idx in range(1, len(parsed_mods)):
        for imp in parsed_mods[m_idx][0]["imports"]:
            builder.add_import(imp)

    # Assign merged 1-based instance indices for extra instances of mods 1..M-1
    next_inst_1based = len(b_insts) + 1
    new_inst_map: dict[tuple[int, int], int] = {}
    for k in range(s_n_inst, len(b_insts)):
        new_inst_map[(0, k + 1)] = k + 1
    for m_idx in range(1, len(parsed_mods)):
        _, _, mi = parsed_mods[m_idx]
        for k in range(s_n_inst, len(mi)):
            new_inst_map[(m_idx, k + 1)] = next_inst_1based
            next_inst_1based += 1

    def _resolve_ptr_to_u32(canon_ptr: tuple) -> int:
        tag = canon_ptr[0]
        if tag == "null":
            return 0
        if tag == "ext":
            return 0x80000000 | builder.import_index[canon_ptr[1]]
        if tag == "stock":
            return canon_ptr[1]
        if tag == "new":
            return new_inst_map[(canon_ptr[1], canon_ptr[2])]
        raise ValueError("unknown pointer tag")

    # 6) Append extra internal instances from mods 1..M-1 (remapping pointers & deep-copying arrays)
    for m_idx in range(1, len(parsed_mods)):
        m, mc, mi = parsed_mods[m_idx]
        if len(mi) <= s_n_inst:
            continue
        m_imp_map = {i: builder.import_index[imp] for i, imp in enumerate(m["imports"])}

        def _remap_raw_ptr(ptr: int) -> int | None:
            if ptr == 0:
                return 0
            if ptr & 0x80000000:
                ii = ptr & 0x7FFFFFFF
                if ii not in m_imp_map:
                    return None
                return 0x80000000 | m_imp_map[ii]
            if 1 <= ptr <= s_n_inst:
                return ptr
            return new_inst_map.get((m_idx, ptr))

        def _copy_remap_struct(m_sec: str, m_cidx: int, m_base_off: int, dst: bytearray, dst_base_off: int, b_cidx: int, depth: int) -> bool:
            if depth > 16:
                return False
            m_buf = m["objs"] if m_sec == "objs" else m["body"]
            for (mfn, mft, mfcls, mfdo), (bfn, bft, bfcls, bfdo) in zip(mc[m_cidx]["fields"], b_classes[b_cidx]["fields"]):
                if mfn != bfn or mft != bft or mfdo != bfdo:
                    return False
                if bfn == "$":
                    if not _copy_remap_struct(m_sec, mfcls, m_base_off, dst, dst_base_off, bfcls, depth + 1):
                        return False
                    continue
                ftype = (bft >> 4) & 31
                if ftype == 2:
                    if not _copy_remap_struct(m_sec, mfcls, m_base_off + mfdo, dst, dst_base_off + bfdo, bfcls, depth + 1):
                        return False
                elif ftype == 3:
                    raw_p = struct.unpack_from("<I", m_buf, m_base_off + mfdo)[0]
                    new_p = _remap_raw_ptr(raw_p)
                    if new_p is None:
                        return False
                    struct.pack_into("<I", dst, dst_base_off + bfdo, new_p)
                elif ftype == 4:
                    m_ai = struct.unpack_from("<I", m_buf, m_base_off + mfdo)[0]
                    if m_ai == 0:
                        struct.pack_into("<I", dst, dst_base_off + bfdo, 0)
                        continue
                    if m_ai >= len(m["arrays"]):
                        return False
                    m_ao, m_ac, m_acls = m["arrays"][m_ai]
                    if m_ac == 0:
                        struct.pack_into("<I", dst, dst_base_off + bfdo, 0)
                        continue
                    if m_acls >= len(mc) or len(mc[m_acls]["fields"]) != 1:
                        return False
                    _, eft, efcls, _ = mc[m_acls]["fields"][0]
                    et = (eft >> 4) & 31
                    ename = mc[efcls]["name"] if 0 <= efcls < len(mc) else ""
                    b_acls = builder.array_cls_by_elem.get((et, ename))
                    if b_acls is None:
                        return False
                    if et == 2:
                        b_ecls = builder.cls_by_name.get(ename)
                        if b_ecls is None or _ebx_class_layout_sig(mc, efcls) != _ebx_class_layout_sig(b_classes, b_ecls):
                            return False
                        step = b_classes[b_ecls]["sz"]
                        arr_buf = bytearray(m["body"][m_ao:m_ao + m_ac * step])
                        for j in range(m_ac):
                            if not _copy_remap_struct("body", efcls, m_ao + j * step, arr_buf, j * step, b_ecls, depth + 1):
                                return False
                        new_ai = builder.append_array(b_acls, m_ac, bytes(arr_buf))
                    elif et == 3:
                        raw_ptrs = struct.unpack_from(f"<{m_ac}I", m["body"], m_ao)
                        remapped = []
                        for rp in raw_ptrs:
                            np = _remap_raw_ptr(rp)
                            if np is None:
                                return False
                            remapped.append(np)
                        new_ai = builder.append_array(b_acls, m_ac, struct.pack(f"<{m_ac}I", *remapped))
                    else:
                        step = _EBX_ELEM_WIDTH.get(et, 0)
                        if step <= 0 or m_ao + m_ac * step > len(m["body"]):
                            return False
                        new_ai = builder.append_array(b_acls, m_ac, m["body"][m_ao:m_ao + m_ac * step])
                    struct.pack_into("<I", dst, dst_base_off + bfdo, new_ai)
            return True

        for k in range(s_n_inst, len(mi)):
            _, m_cidx, m_cname, m_fbase, m_sz, _ = mi[k]
            b_cidx = builder.cls_by_name.get(m_cname)
            if b_cidx is None or _ebx_class_layout_sig(mc, m_cidx) != _ebx_class_layout_sig(b_classes, b_cidx):
                return None, {"status": "ebx_structural_conflict"}
            inst_payload = bytearray(m["objs"][m_fbase + 8:m_fbase + m_sz])
            if not _copy_remap_struct("objs", m_cidx, m_fbase, inst_payload, -8, b_cidx, 0):
                return None, {"status": "ebx_structural_conflict"}
            builder.append_internal_instance(b_cidx, bytes(inst_payload))

    # 7) Serialize MaterialIndexMap, MaterialProperties, and InteractionGrid
    _, b_cidx0, _, b_off0, _, _ = b_insts[0]
    b_fmap0 = {f[0]: f for f in b_classes[b_cidx0]["fields"]}
    b_mp_acls = b_fmap0["MaterialProperties"][2]
    b_ig_acls = b_fmap0["InteractionGrid"][2]
    b_pair_cls = builder.cls_by_name.get("MaterialRelationPropertyPair")
    b_row_cls = builder.cls_by_name.get("MaterialInteractionGridRow")
    if b_pair_cls is None or b_row_cls is None:
        return None, {"status": "ebx_structural_conflict"}
    b_pair_fmap = {f[0]: f for f in b_classes[b_pair_cls]["fields"]}
    b_row_fmap = {f[0]: f for f in b_classes[b_row_cls]["fields"]}
    b_ptr_acls_1 = b_pair_fmap["PhysicsMaterialProperties"][2]
    b_ptr_acls_2 = b_pair_fmap["PhysicsPropertyProperties"][2]
    b_items_acls = b_row_fmap["Items"][2]

    # Patch MaterialIndexMap in-place in builder.body (length is identical to base)
    b_mim_o, b_mim_c, _ = builder.arrays[m_grids[0]["mim_ai"]]
    if b_mim_c != len(merged_mim):
        return None, {"status": "ebx_structural_conflict"}
    struct.pack_into(f"<{len(merged_mim)}I", builder.body, b_mim_o, *merged_mim)

    # Deduplicated pointer-array allocator
    ptr_arr_cache: dict[tuple[int, tuple[int, ...]], int] = {}

    def _emit_ptr_arr(ptrs_canon: tuple, reuse_ai: int | None, acls: int) -> int:
        if not ptrs_canon:
            return 0
        if reuse_ai is not None:
            return reuse_ai
        u32s = tuple(_resolve_ptr_to_u32(p) for p in ptrs_canon)
        ckey = (acls, u32s)
        cached = ptr_arr_cache.get(ckey)
        if cached is not None:
            return cached
        ai = builder.append_array(acls, len(u32s), struct.pack(f"<{len(u32s)}I", *u32s))
        ptr_arr_cache[ckey] = ai
        return ai

    # Write new MaterialProperties array
    mp_buf = bytearray(n_merged * 8)
    for i in range(n_merged):
        a1 = _emit_ptr_arr(merged_mprops[i][0], merged_mprops_reuse[i][0], b_ptr_acls_1)
        a2 = _emit_ptr_arr(merged_mprops[i][1], merged_mprops_reuse[i][1], b_ptr_acls_2)
        struct.pack_into("<II", mp_buf, i * 8, a1, a2)
    new_mp_ai = builder.append_array(b_mp_acls, n_merged, bytes(mp_buf))

    # Write new InteractionGrid rows & outer array
    row_ais: list[int] = []
    for r in range(n_merged):
        rbuf = bytearray(n_merged * 8)
        for c in range(n_merged):
            a1 = _emit_ptr_arr(merged_grid[r][c][0], merged_grid_reuse[r][c][0], b_ptr_acls_1)
            a2 = _emit_ptr_arr(merged_grid[r][c][1], merged_grid_reuse[r][c][1], b_ptr_acls_2)
            struct.pack_into("<II", rbuf, c * 8, a1, a2)
        row_ais.append(builder.append_array(b_items_acls, n_merged, bytes(rbuf)))
    new_ig_ai = builder.append_array(b_ig_acls, n_merged, struct.pack(f"<{n_merged}I", *row_ais))

    # Patch MaterialProperties and InteractionGrid array indices on root instance 0
    struct.pack_into("<I", builder.objs, b_off0 + b_fmap0["MaterialProperties"][3], new_mp_ai)
    struct.pack_into("<I", builder.objs, b_off0 + b_fmap0["InteractionGrid"][3], new_ig_ai)

    try:
        merged_raw = builder.build()
    except Exception:
        return None, {"status": "ebx_merge_error"}

    stats = {
        "status": "merged",
        "mode": "material_grid",
        "edits": n_merged - n_stock,
        "materials_stock": n_stock,
        "materials_merged": n_merged,
        "instances_added": (next_inst_1based - 1) - s_n_inst,
        "imports_added": len(builder.imports) - len(stock["imports"]),
    }
    return merged_raw, stats


def _try_inplace_additive_merge(ctx: EbxMergeContext) -> tuple[bytes | None, dict]:
    stock, s_classes, s_insts, s_guids, uniq_raws = (
        ctx.stock, ctx.s_classes, ctx.s_insts, ctx.s_guids, ctx.uniq_raws
    )
    try:
        parsed_mods: list[tuple[dict, list[dict], list[tuple[int, int, str, int, int, bool]]]] = []
        for raw in uniq_raws:
            m = parse_ebx(raw)
            if m["nc"] != stock["nc"] or m["nf"] != stock["nf"]:
                return None, {"status": "ebx_structural_conflict"}
            m_classes, m_insts = walk_ebx_instances(m)
            if m_classes != s_classes:
                return None, {"status": "ebx_structural_conflict"}
            parsed_mods.append((m, m_classes, m_insts))
    except Exception:
        return None, {"status": "ebx_merge_error"}

    structural_indices: list[int] = []
    inplace_indices: list[int] = []
    for idx, (m, m_classes, m_insts) in enumerate(parsed_mods):
        if _ebx_is_inplace_variant(stock, s_classes, s_insts, s_guids, m, m_classes, m_insts):
            inplace_indices.append(idx)
        else:
            structural_indices.append(idx)

    if len(structural_indices) > 1:
        return None, {"status": "ebx_structural_conflict"}

    if len(structural_indices) == 1:
        base_mod_idx: int | None = structural_indices[0]
        base, _, b_insts = parsed_mods[base_mod_idx]
        merge_mode = "additive+inplace"
    else:
        base_mod_idx = None
        base, b_insts = stock, s_insts
        merge_mode = "inplace+inplace"

    s_to_b = _ebx_map_stock_to_base(stock, s_classes, s_insts, s_guids, base, b_insts)
    base_import_idx: dict[bytes, int] = {imp: i for i, imp in enumerate(base["imports"])}
    same_strs = (base["strs"] == stock["strs"])

    # Collected merged byte edits on base["objs"] and base["body"]
    byte_edits: dict[tuple[str, int], int] = {}
    scalar_edits: dict[tuple[str, int, int], dict[str, Any]] = {}
    field_edit_count = 0
    decisions_applied = 0
    base_mod_label = ctx.mod_label(base_mod_idx) if base_mod_idx is not None else ""

    for m_idx in inplace_indices:
        m = parsed_mods[m_idx][0]
        m_label = ctx.mod_label(m_idx)
        if m["raw"] == stock["raw"]:
            continue

        s_objs, m_objs, b_objs = stock["objs"], m["objs"], base["objs"]
        s_body, m_body, b_body = stock["body"], m["body"], base["body"]
        diff_objs = {i for i in range(len(s_objs)) if m_objs[i] != s_objs[i]}
        diff_body = {i for i in range(len(s_body)) if m_body[i] != s_body[i]}
        if not diff_objs and not diff_body:
            continue

        explained_objs: set[int] = set()
        explained_body: set[int] = set()
        mod_edits: list[tuple[str, int, bytes]] = []
        abort_reason: str | None = None
        cur_inst_idx = 0
        cur_inst_guid = ""
        cur_class_name = ""

        def _record_edit(sec: str, s_off: int, b_off: int, new_bytes: bytes) -> None:
            w = len(new_bytes)
            if sec == "objs":
                explained_objs.update(range(s_off, s_off + w))
            else:
                explained_body.update(range(s_off, s_off + w))
            mod_edits.append((sec, b_off, new_bytes))

        def _walk_field(
            sec: str,
            fname: str,
            ft: int,
            fcls: int,
            s_off: int,
            b_off: int | None,
            depth: int,
        ) -> None:
            nonlocal abort_reason
            if abort_reason is not None or depth > 32:
                return
            s_buf = s_objs if sec == "objs" else s_body
            m_buf = m_objs if sec == "objs" else m_body
            b_buf = b_objs if sec == "objs" else b_body
            ftype = (ft >> 4) & 31

            if fname == "$":
                _walk_struct(sec, fcls, s_off, b_off, depth + 1)
                return
            if ftype == 2:
                _walk_struct(sec, fcls, s_off, b_off, depth + 1)
                return

            if ftype in _EBX_SAFE_VALUE_WIDTHS:
                w = _EBX_SAFE_VALUE_WIDTHS[ftype]
                if s_off < 0 or s_off + w > len(s_buf):
                    return
                sv = s_buf[s_off:s_off + w]
                mv = m_buf[s_off:s_off + w]
                if mv == sv:
                    return
                if b_off is None or b_off < 0 or b_off + w > len(b_buf):
                    abort_reason = "ebx_structural_conflict"
                    return
                if sec == "objs":
                    explained_objs.update(range(s_off, s_off + w))
                else:
                    explained_body.update(range(s_off, s_off + w))
                bv = b_buf[b_off:b_off + w]
                skey = (sec, b_off, w)
                entry = scalar_edits.get(skey)
                if entry is None:
                    entry = {
                        "class_name": cur_class_name,
                        "instance_index": cur_inst_idx,
                        "instance_guid": cur_inst_guid,
                        "field_name": fname,
                        "field_type": ftype,
                        "sv": sv,
                        "candidates": {},
                    }
                    if base_mod_idx is not None and bv != sv:
                        entry["candidates"][base_mod_label] = bv
                    scalar_edits[skey] = entry
                entry["candidates"][m_label] = mv
                return

            if ftype == 3:  # Pointer (4B)
                if s_off < 0 or s_off + 4 > len(s_buf):
                    return
                sp = struct.unpack_from("<I", s_buf, s_off)[0]
                mp = struct.unpack_from("<I", m_buf, s_off)[0]
                if mp == sp:
                    return
                if b_off is None or b_off < 0 or b_off + 4 > len(b_buf):
                    abort_reason = "ebx_structural_conflict"
                    return
                # Only allow null or external-import pointer edits from in-place mods
                if mp != 0 and not (mp & 0x80000000):
                    abort_reason = "ebx_structural_conflict"
                    return
                bp = struct.unpack_from("<I", b_buf, b_off)[0]

                def _same_ptr_s_b() -> bool:
                    if sp == 0 and bp == 0:
                        return True
                    if (sp & 0x80000000) and (bp & 0x80000000):
                        si = sp & 0x7FFFFFFF
                        bi = bp & 0x7FFFFFFF
                        return si < len(stock["imports"]) and bi < len(base["imports"]) and stock["imports"][si] == base["imports"][bi]
                    if 1 <= sp <= len(s_insts) and 1 <= bp <= len(b_insts):
                        return s_to_b.get(sp - 1) == (bp - 1)
                    return False

                if mp == 0:
                    new_bp = 0
                    b_matches_m = (bp == 0)
                else:
                    mi = mp & 0x7FFFFFFF
                    if mi >= len(stock["imports"]):
                        abort_reason = "ebx_structural_conflict"
                        return
                    imp32 = stock["imports"][mi]
                    bi_target = base_import_idx.get(imp32)
                    if bi_target is None:
                        abort_reason = "ebx_structural_conflict"
                        return
                    new_bp = 0x80000000 | bi_target
                    b_matches_m = (bp == new_bp)

                if not _same_ptr_s_b() and not b_matches_m:
                    abort_reason = "ebx_field_conflict"
                    return
                _record_edit(sec, s_off, b_off, struct.pack("<I", new_bp))
                return

            if ftype in (7, 9):  # CString (4B) / FileRef (8B)
                w = 4 if ftype == 7 else 8
                if s_off < 0 or s_off + w > len(s_buf):
                    return
                sv = s_buf[s_off:s_off + w]
                mv = m_buf[s_off:s_off + w]
                if mv == sv:
                    return
                if not same_strs or b_off is None or b_off < 0 or b_off + w > len(b_buf):
                    abort_reason = "ebx_structural_conflict"
                    return
                bv = b_buf[b_off:b_off + w]
                if bv != sv and bv != mv:
                    abort_reason = "ebx_field_conflict"
                    return
                _record_edit(sec, s_off, b_off, mv)
                return

            if ftype == 4:  # Array (4B index)
                if s_off < 0 or s_off + 4 > len(s_buf):
                    return
                sai = struct.unpack_from("<I", s_buf, s_off)[0]
                mai = struct.unpack_from("<I", m_buf, s_off)[0]
                if mai != sai:
                    abort_reason = "ebx_structural_conflict"
                    return
                if sai == 0 or sai >= len(stock["arrays"]):
                    return
                sao, sac, sacls = stock["arrays"][sai]
                if sao == 0 or sac == 0 or sacls >= len(s_classes):
                    return
                af = s_classes[sacls]["fields"]
                if len(af) != 1:
                    return
                e_name, e_ft, e_fcls, _ = af[0]
                e_type = (e_ft >> 4) & 31
                step = s_classes[e_fcls]["sz"] if (e_type == 2 and e_fcls < len(s_classes)) else _EBX_ELEM_WIDTH.get(e_type, 0)
                if step <= 0 or sao + sac * step > len(s_body):
                    return
                if m_body[sao:sao + sac * step] == s_body[sao:sao + sac * step]:
                    return
                if b_off is None or b_off < 0 or b_off + 4 > len(b_buf):
                    abort_reason = "ebx_structural_conflict"
                    return
                bai = struct.unpack_from("<I", b_buf, b_off)[0]
                if bai == 0 or bai >= len(base["arrays"]):
                    abort_reason = "ebx_structural_conflict"
                    return
                bao, bac, bacls = base["arrays"][bai]
                if bao == 0 or bac < sac or bacls != sacls or bao + sac * step > len(b_body):
                    abort_reason = "ebx_structural_conflict"
                    return
                for k in range(sac):
                    _walk_field("body", e_name, e_ft, e_fcls, sao + k * step, bao + k * step, depth + 1)
                    if abort_reason is not None:
                        return

        def _walk_struct(sec: str, cidx: int, s_base: int, b_base: int | None, depth: int) -> None:
            nonlocal cur_class_name
            if abort_reason is not None or depth > 32 or cidx < 0 or cidx >= len(s_classes):
                return
            prev_cname = cur_class_name
            cur_class_name = s_classes[cidx]["name"]
            for fname, ft, fcls, fdo in s_classes[cidx]["fields"]:
                if fname == "$":
                    _walk_struct(sec, fcls, s_base, b_base, depth + 1)
                else:
                    _walk_field(sec, fname, ft, fcls, s_base + fdo, (b_base + fdo) if b_base is not None else None, depth)
                if abort_reason is not None:
                    cur_class_name = prev_cname
                    return
            cur_class_name = prev_cname

        for s_idx, inst in enumerate(s_insts):
            _, cidx, _, s_fbase, _, _ = inst
            b_idx = s_to_b.get(s_idx)
            b_fbase = b_insts[b_idx][3] if b_idx is not None else None
            cur_inst_idx = s_idx
            g_b = s_guids[s_idx]
            cur_inst_guid = str(uuid.UUID(bytes_le=g_b)) if g_b else ""
            _walk_struct("objs", cidx, s_fbase, b_fbase, 0)
            if abort_reason is not None:
                return None, {"status": abort_reason}

        # Strict completeness check: refuse to silently drop any unexplained byte change
        if not diff_objs.issubset(explained_objs) or not diff_body.issubset(explained_body):
            return None, {"status": "ebx_structural_conflict"}

        for sec, b_off, new_bytes in mod_edits:
            field_edit_count += 1
            for i, bv in enumerate(new_bytes):
                key = (sec, b_off + i)
                prev = byte_edits.get(key)
                if prev is not None and prev != bv:
                    return None, {"status": "ebx_field_conflict"}
                byte_edits[key] = bv

    unresolved_conflicts = 0
    for (sec, bo, _w), entry in scalar_edits.items():
        cands: dict[str, bytes] = entry["candidates"]
        uniq_vals = list(dict.fromkeys(cands.values()))
        if len(uniq_vals) == 1:
            chosen = uniq_vals[0]
        else:
            if ctx.decision_collector is not None:
                ctx.decision_collector.add_field_conflict(
                    asset=ctx.asset_name,
                    class_name=entry["class_name"],
                    field_name=entry["field_name"],
                    field_type=entry["field_type"],
                    base_raw=entry["sv"],
                    mod_raws=cands,
                    instance_index=entry["instance_index"],
                    instance_guid=entry["instance_guid"],
                )
            chosen = None
            if ctx.decision_resolver is not None:
                chosen, _src = ctx.decision_resolver.resolve_field(
                    asset=ctx.asset_name,
                    class_name=entry["class_name"],
                    field_name=entry["field_name"],
                    field_type=entry["field_type"],
                    base_raw=entry["sv"],
                    mod_raws=cands,
                    instance_index=entry["instance_index"],
                    instance_guid=entry["instance_guid"],
                )
                if chosen is not None:
                    decisions_applied += 1
            if chosen is None:
                unresolved_conflicts += 1
                continue
        field_edit_count += 1
        for i, bv in enumerate(chosen):
            byte_edits[(sec, bo + i)] = bv

    if unresolved_conflicts > 0:
        return None, {"status": "ebx_field_conflict", "field_conflicts": unresolved_conflicts}

    merged_objs = bytearray(base["objs"])
    merged_body = bytearray(base["body"])
    for (sec, pos), bv in byte_edits.items():
        if sec == "objs":
            merged_objs[pos] = bv
        else:
            merged_body[pos] = bv

    start = struct.unpack_from("<I", base["raw"], 4)[0]
    objs_start = start + len(base["strs"])
    merged_raw = base["raw"][:objs_start] + bytes(merged_objs) + bytes(merged_body)
    try:
        parse_ebx(merged_raw)
    except Exception:
        return None, {"status": "ebx_merge_error"}

    out_stats: dict[str, Any] = {
        "status": "merged",
        "mode": merge_mode,
        "edits": field_edit_count,
        "bytes_patched": len(byte_edits),
    }
    if decisions_applied:
        out_stats["decisions_applied"] = decisions_applied
    return merged_raw, out_stats



class MaterialGridMergeStrategy(EbxMergeStrategy):
    """Structural 3-way merge for BF1 MaterialGridData (*/materialgrid_win32) EBX assets."""

    name = "material_grid"
    priority = 10

    def can_handle(self, ctx: EbxMergeContext) -> bool:
        return ctx.root_class == "MaterialGridData" and ctx.stock["raw"][56:64] == b"\x00" * 8

    def merge(self, ctx: EbxMergeContext) -> EbxMergeResult:
        merged, stats = _try_three_way_merge_material_grid(
            ctx.stock, ctx.s_classes, ctx.s_insts, ctx.uniq_raws
        )
        if merged is not None:
            return EbxMergeResult(merged, stats, is_terminal=True)
        is_terminal = stats.get("status") == "ebx_field_conflict"
        return EbxMergeResult(None, stats, is_terminal=is_terminal)


class InplaceAdditiveMergeStrategy(EbxMergeStrategy):
    """Fast-path 3-way merge for N in-place + up to 1 additive mod with matching class table."""

    name = "inplace_additive"
    priority = 20

    def merge(self, ctx: EbxMergeContext) -> EbxMergeResult:
        merged, stats = _try_inplace_additive_merge(ctx)
        if merged is not None:
            return EbxMergeResult(merged, stats, is_terminal=True)
        is_terminal = stats.get("status") in ("ebx_field_conflict", "ebx_merge_error")
        return EbxMergeResult(None, stats, is_terminal=is_terminal)


class SemanticFallbackMergeStrategy(EbxMergeStrategy):
    """Semantic name-based 3-way merge for Frosty-resaved / reordered class-table EBX assets."""

    name = "semantic_fallback"
    priority = 30

    def merge(self, ctx: EbxMergeContext) -> EbxMergeResult:
        merged, stats = _ebx_try_semantic_three_way_merge(
            ctx.stock, ctx.s_classes, ctx.s_insts, ctx.s_guids, ctx.uniq_raws, ctx=ctx
        )
        return EbxMergeResult(merged, stats, is_terminal=True)


EBX_MERGER_REGISTRY = EbxMergerRegistry()
EBX_MERGER_REGISTRY.register(MaterialGridMergeStrategy())
EBX_MERGER_REGISTRY.register(InplaceAdditiveMergeStrategy())
EBX_MERGER_REGISTRY.register(SemanticFallbackMergeStrategy())


def try_three_way_merge_ebx(
    stock_raw: bytes,
    mod_raws: list[bytes],
    *,
    asset_name: str = "",
    mod_names: list[str] | None = None,
    decision_resolver: Any = None,
    decision_collector: Any = None,
) -> tuple[bytes | None, dict]:
    """3-way merge 2+ modified EBX payloads against a stock EBX reference via `EBX_MERGER_REGISTRY`."""
    return EBX_MERGER_REGISTRY.merge(
        stock_raw,
        mod_raws,
        asset_name=asset_name,
        mod_names=mod_names,
        decision_resolver=decision_resolver,
        decision_collector=decision_collector,
    )
