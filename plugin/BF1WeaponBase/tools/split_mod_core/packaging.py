"""Shared Frosty package metadata formatting, sharding, and README generation."""
from __future__ import annotations

import collections
import re
from pathlib import Path

from .classifier import _bucket_label, _bucket_suffix, _collect_added_ebx_names, _is_added_record, _tag_to_parent
from .constants import (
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
    _HANDLER_ASCII_LABELS,
    _HANDLER_LABELS,
    _fuse_reason_label,
)

def _to_frosty_ascii(text: str | None, fallback: str = "") -> str:
    """Normalize .fbmod header metadata to pure ASCII (Frosty Mod Manager reads details as 1-byte Latin-1)."""
    if not text:
        return fallback
    cleaned_lines: list[str] = []
    for raw_line in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = raw_line.translate(_FROSTY_PUNCT_MAP)
        s = "".join(ch for ch in s if ch == "\t" or (32 <= ord(ch) < 127))
        s = re.sub(r"[ \t]{2,}", " ", s).strip()
        s = re.sub(r"\[\s*\]|\(\s*\)", "", s).strip(" \t|,:;-")
        if s and re.search(r"[A-Za-z0-9]", s):
            cleaned_lines.append(s)
    joined = "\n".join(cleaned_lines).strip()
    return joined or fallback


def _describe_specs(specs: list[dict]) -> dict:
    n_new = 0
    n_mod = 0
    n_chunk = 0
    n_bundle = 0
    added_names = {
        s["name"].casefold()
        for s in specs
        if s["kind"] == "ebx" and (s.get("flags", 0) & 0x08)
    }
    handlers: collections.Counter[int] = collections.Counter()
    for s in specs:
        k = s["kind"]
        if k == "embed":
            continue
        if k == "bundle":
            n_bundle += 1
        elif k == "chunk":
            n_chunk += 1
        elif s.get("handler", 0) != 0:
            handlers[s["handler"]] += 1
        elif _is_added_record(s, added_names):
            n_new += 1
        else:
            n_mod += 1
    return {
        "new_count": n_new,
        "modified_count": n_mod,
        "chunk_count": n_chunk,
        "bundle_count": n_bundle,
        "handlers": {f"0x{h:08x}": c for h, c in sorted(handlers.items())},
        "handler_labels": [f"{_HANDLER_LABELS.get(h, f'0x{h:08x}')}×{c}" for h, c in sorted(handlers.items())],
        "handler_ascii_labels": [f"{_HANDLER_ASCII_LABELS.get(h, f'0x{h:08x}')} x{c}" for h, c in sorted(handlers.items())],
    }


def _describe_bucket_output_ascii(
    bkt: str,
    fb_orig_title: str,
    stats: dict,
    shared_policy: str,
    hard_coupled: list[dict] | None = None,
) -> str:
    """Build ASCII description for Frosty Mod Manager's 1-byte Latin-1 ModDetails viewer."""
    suffix = _bucket_suffix(bkt)
    parts: list[str] = [f"[BF1WeaponBase Split] Source: {fb_orig_title} | Module: {suffix}"]
    counts: list[str] = []
    if stats.get("new_count"):
        counts.append(f"New {stats['new_count']}")
    if stats.get("modified_count"):
        counts.append(f"Modified {stats['modified_count']}")
    if stats.get("chunk_count"):
        counts.append(f"Chunks {stats['chunk_count']}")
    if counts:
        parts.append(", ".join(counts))
    if stats.get("handler_ascii_labels"):
        parts.append("Handlers: " + ", ".join(stats["handler_ascii_labels"]))
    if bkt == "shared":
        parts.append("Shared base pack (required when enabling split packs)")
    elif shared_policy == "shared":
        parts.append("Requires matching 0_Shared base pack")
    else:
        parts.append("Standalone in Frosty Mod Manager")
    if hard_coupled:
        coupled_from = [h for h in hard_coupled if _tag_to_parent(bkt) == h["from_module"]]
        if coupled_from:
            targets = ", ".join(sorted({_bucket_suffix(h["to_module"]) for h in coupled_from}))
            parts.append(f"Includes hard-coupled deps ({targets})")
    return " | ".join(parts) + "."


def _describe_bucket_output(
    bkt: str,
    orig_display: str,
    specs: list[dict],
    shared_policy: str,
    hard_coupled: list[dict] | None = None,
) -> tuple[str, dict]:
    """Generate a clear human-readable Chinese description for one exported module package."""
    stats = _describe_specs(specs)
    label = _bucket_label(bkt)
    parts: list[str] = [f"源自「{orig_display}」的「{label}」拆分包"]

    counts: list[str] = []
    if stats["new_count"]:
        counts.append(f"新增资产 {stats['new_count']} 条")
    if stats["modified_count"]:
        counts.append(f"已有资产改动 {stats['modified_count']} 条")
    if stats["chunk_count"]:
        counts.append(f"数据块 {stats['chunk_count']} 个")
    if counts:
        parts.append("，".join(counts))

    if stats["handler_labels"]:
        parts.append("内置自动合并处理器：" + "、".join(stats["handler_labels"]))

    if bkt == "shared":
        parts.append("此为多模块共享依赖底座，启用其它拆分包时请一并勾选")
    elif shared_policy == "shared":
        parts.append("需配合同批次导出的 0_Shared 共享底座包一起启用")
    else:
        parts.append("支持在 Frosty Mod Manager 中独立启用，未勾选项不会生效")

    if hard_coupled:
        coupled_from = [h for h in hard_coupled if _tag_to_parent(bkt) == h["from_module"]]
        if coupled_from:
            targets = "、".join(sorted({h["to_label"] for h in coupled_from}))
            parts.append(f"已自动保留硬耦合新增依赖（{targets}）以防报错")

    return "；".join(parts) + "。", stats


def _shard_bucket_specs(
    embed_specs: list[dict],
    bundle_specs: list[dict],
    regular_specs: list[dict],
    handler_specs: list[dict],
    max_bytes: int,
) -> list[list[dict]]:
    """Split a fused bucket into shards <= max_bytes (bundles + merged handlers stay in part 1)."""
    def _spec_bytes(s: dict) -> int:
        if "payload_bytes" in s and s["payload_bytes"] is not None:
            return len(s["payload_bytes"])
        if s.get("payload_slice") is not None:
            return int(s["payload_slice"][2])
        return 0

    total = sum(_spec_bytes(s) for s in regular_specs) + sum(_spec_bytes(s) for s in handler_specs)
    if max_bytes <= 0 or total <= max_bytes:
        all_non_embed = handler_specs + regular_specs
        out = list(embed_specs)
        if bundle_specs and any(bool(s.get("bundles")) for s in all_non_embed):
            out.extend(bundle_specs)
        out.extend(all_non_embed)
        return [out]

    parts: list[list[dict]] = []
    cur_body: list[dict] = list(handler_specs)
    cur_bytes = sum(_spec_bytes(s) for s in cur_body)

    for s in regular_specs:
        sz = _spec_bytes(s)
        if cur_body and cur_bytes + sz > max_bytes:
            parts.append(cur_body)
            cur_body = [s]
            cur_bytes = sz
        else:
            cur_body.append(s)
            cur_bytes += sz
    if cur_body:
        parts.append(cur_body)

    final_parts: list[list[dict]] = []
    for body in parts:
        out = list(embed_specs)
        if bundle_specs and any(bool(s.get("bundles")) for s in body):
            out.extend(bundle_specs)
        out.extend(body)
        final_parts.append(out)
    return final_parts



def write_output_readme(out_dir: Path, reports: list[dict]) -> Path:
    """Write a UTF-8 README.md in out_dir describing every exported .fbmod output."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    readme_path = out_dir / "README.md"

    all_entries: list[dict] = []
    orig_sources: list[str] = []
    fused_sources_list: list[str] = []
    conflicting_sources_list: list[str] = []
    fuse_conflicts: list[dict] = []
    is_fuse_mode = False
    fuse_conflict_policy = "asset"
    for rep in reports:
        if rep.get("mode") == "fuse":
            is_fuse_mode = True
            if rep.get("conflict_policy") == "whole_mod":
                fuse_conflict_policy = "whole_mod"
            for s in rep.get("source_mods", []):
                if s not in orig_sources:
                    orig_sources.append(s)
            for s in rep.get("fused_sources", []):
                if s not in fused_sources_list:
                    fused_sources_list.append(s)
            for s in rep.get("conflicting_sources", []):
                if s not in conflicting_sources_list:
                    conflicting_sources_list.append(s)
            fuse_conflicts.extend(rep.get("fuse_conflicts", []))
            for m in rep.get("modules_output", []):
                if m.get("is_conflict_pack"):
                    standalone_txt = "冲突独立包（按需自选）"
                elif m.get("requires_base_shard"):
                    if rep.get("shared_policy") == "shared" and m.get("bucket") != "shared":
                        standalone_txt = f"否（需配合 0_Shared 与 {m['requires_base_shard']}）"
                    else:
                        standalone_txt = f"否（需配合 {m['requires_base_shard']} 基座）"
                else:
                    standalone_txt = "是" if m.get("standalone", True) else "否（需配 0_Shared）"
                all_entries.append({
                    "source": "、".join(m.get("source_mods", [])),
                    "filename": m["filename"],
                    "subdir": m.get("subdir", ""),
                    "title": m.get("title", ""),
                    "label": m.get("label", m["bucket"]),
                    "bytes": m.get("bytes", 0),
                    "records": m.get("non_embed_records", m.get("records", 0)),
                    "standalone": standalone_txt,
                    "description": m.get("description", ""),
                    "stats": m.get("stats", {}),
                    "is_conflict_pack": bool(m.get("is_conflict_pack")),
                })
            continue

        in_name = Path(rep.get("input", "")).name
        in_title = rep.get("title") or Path(rep.get("input", "")).stem
        src_disp = f"{in_name} ({in_title})" if in_title else in_name
        if src_disp not in orig_sources:
            orig_sources.append(src_disp)

        if rep.get("mode") == "multi":
            for m in rep.get("modules_output", []):
                all_entries.append({
                    "source": src_disp,
                    "filename": m["filename"],
                    "subdir": m.get("subdir", ""),
                    "title": m.get("title", ""),
                    "label": m.get("label", m["bucket"]),
                    "bytes": m.get("bytes", 0),
                    "records": m.get("non_embed_records", m.get("records", 0)),
                    "standalone": "是" if m.get("standalone", True) else "否（需配 0_Shared）",
                    "description": m.get("description", ""),
                    "stats": m.get("stats", {}),
                    "is_conflict_pack": False,
                })
        else:
            if rep.get("weapons_output"):
                w_name = Path(rep["weapons_output"]).name
                all_entries.append({
                    "source": src_disp,
                    "filename": w_name,
                    "title": rep.get("weapons_title", ""),
                    "label": "武器与增量资源",
                    "bytes": rep.get("weapons_bytes", 0),
                    "records": rep.get("weapons_records", 0),
                    "standalone": "是",
                    "description": rep.get("weapons_description", "包含转换后的自动合并处理器与新增资源。"),
                    "stats": {},
                    "is_conflict_pack": False,
                })
            if rep.get("features_output"):
                f_name = Path(rep["features_output"]).name
                all_entries.append({
                    "source": src_disp,
                    "filename": f_name,
                    "title": rep.get("features_title", ""),
                    "label": "功能配套",
                    "bytes": rep.get("features_bytes", 0),
                    "records": rep.get("features_non_embed", rep.get("features_records", 0)),
                    "standalone": "建议配合对应主包启用",
                    "description": rep.get("features_description", "包含其余非增量功能改动。"),
                    "stats": {},
                    "is_conflict_pack": False,
                })

    heading = "# 融合与拆分输出结果说明" if is_fuse_mode else "# 拆分输出结果说明"
    lines: list[str] = [
        heading,
        "",
        f"> **重要提醒**：请在 Frosty Mod Manager 中**移除或取消勾选**以下原始 Mod，再启用本目录内的新包，避免原包与新包同时启用造成冲突：",
    ]
    for s in orig_sources:
        lines.append(f"> - `{s}`")
    if is_fuse_mode:
        is_whole_iso = fuse_conflict_policy == "whole_mod"
        lines.extend([
            "",
            "## 一、无冲突与冲突隔离清单（当前模式：" + ("整包隔离" if is_whole_iso else "尝试强行融合 · 仅隔离冲突资产") + "）",
            "",
            "### ✅ " + ("无冲突（已并入融合包）" if is_whole_iso else "已并入融合包（包含无冲突及部分冲突 Mod 的不冲突部分）"),
            "",
        ])
        if fused_sources_list:
            for s in fused_sources_list:
                lines.append(f"- `{s}`")
        else:
            lines.append("- （无：本次输入 Mod 均存在直接覆盖冲突，已全部按冲突独立包输出）")
        lines.extend([
            "",
            "### ⚠️ " + ("存在冲突（已整包隔离，未进入融合包）" if is_whole_iso else "含硬冲突资产（仅冲突资产及强关联数据块已单独隔离）"),
            "",
        ])
        if conflicting_sources_list:
            for s in conflicting_sources_list:
                lines.append(f"- `{s}`")
        else:
            lines.append("- （无冲突：所有输入 Mod 均已无损融合）")
        sec_overview = "## 二、输出文件总览"
    else:
        sec_overview = "## 一、输出文件总览"

    lines.extend([
        "",
        sec_overview,
        "",
        "| 导出文件名 | Mod Manager 显示标题（ModTitle） | 模块类型 | 体积 | 记录数 | 独立启用 | 简要说明 |",
        "| --- | --- | --- | ---: | ---: | --- | --- |",
    ])
    for e in all_entries:
        mb = f"{e['bytes'] / (1024 * 1024):.2f} MB"
        fpath = f"{e['subdir']}/{e['filename']}" if e.get("subdir") else e["filename"]
        lines.append(
            f"| `{fpath}` | {e['title']} | {e['label']} | {mb} | {e['records']} | {e['standalone']} | {e['description']} |"
        )

    if fuse_conflicts:
        conflict_detail_note = (
            "以下资源在多个 Mod 间存在无法自动合并的直接覆盖冲突。当前为**整包隔离**模式，涉及 Mod 的全部功能均未写入融合包，请按需在 Mod Manager 自行决定启用哪一方："
            if fuse_conflict_policy == "whole_mod"
            else "以下资源在多个 Mod 间存在无法自动合并的直接覆盖冲突。当前为**尝试强行融合**模式：**不冲突部分仍已并入融合包**，仅将下列冲突资产及强关联数据块单独隔离到各自的冲突独立包中，请放在融合包之后按需启用："
        )
        lines.extend([
            "",
            "## 三、冲突位置明细（哪里冲突了）",
            "",
            conflict_detail_note,
            "",
            "| 资源类型 | 冲突资源路径 | 冲突原因 | 涉及 Mod |",
            "| --- | --- | --- | --- |",
        ])
        for c in fuse_conflicts[:500]:
            rl = c.get("reason_label") or _fuse_reason_label(c.get("reason", ""))
            lines.append(f"| `{c['kind']}` | `{c['name']}` | {rl} | {'、'.join(c['sources'])} |")
        if len(fuse_conflicts) > 500:
            lines.append(f"\n> 共 {len(fuse_conflicts)} 处冲突，此处仅展示前 500 条。")

    if is_fuse_mode:
        sec_detail = "## 四、各文件详细说明" if fuse_conflicts else "## 三、各文件详细说明"
        sec_order = "## 五、推荐加载顺序（Frosty Mod Manager 从上到下）" if fuse_conflicts else "## 四、推荐加载顺序（Frosty Mod Manager 从上到下）"
    else:
        sec_detail = "## 二、各文件详细说明"
        sec_order = "## 三、推荐加载顺序（Frosty Mod Manager 从上到下）"

    lines.extend(["", sec_detail, ""])
    for e in all_entries:
        mb = f"{e['bytes'] / (1024 * 1024):.2f} MB"
        fpath = f"{e['subdir']}/{e['filename']}" if e.get("subdir") else e["filename"]
        lines.append(f"### `{fpath}`")
        lines.append(f"- **来源 Mod**：`{e['source']}`")
        lines.append(f"- **Mod Manager 显示标题**：`{e['title']}`")
        lines.append(f"- **模块分类**：{e['label']}")
        lines.append(f"- **体积 / 记录数**：{mb} / {e['records']} 条")
        lines.append(f"- **独立启用**：{e['standalone']}")
        lines.append(f"- **具体说明**：{e['description']}")
        st = e.get("stats") or {}
        if st.get("handler_labels"):
            lines.append(f"- **自动合并处理器**：{'、'.join(st['handler_labels'])}")
        lines.append("")

    lines.extend([
        sec_order,
        "",
        "1. 若本次包含 `0_Shared` 共享底座包，请先勾选并置于最上方。",
        "2. 启用你需要的各功能模块融合/拆分包（`1_Weapons` / `2_Maps` / `3_Characters` / `4_Voices` / `5_Vehicles` / `6_AudioUI`）；若某类被自动分片为 `_1` / `_2`，`_1` 为融合基座（可单独启用），启用 `_2` / `_3` 等扩展分片时请同时勾选对应的 `_1` 基座。",
        "3. 如需要未拆出的全局规则、平衡或其余功能，再启用 `7_Features`（不启用则完全不生效）。",
        "4. 若本次生成了「冲突独立包」，请放在融合包之后并按需自行决定启用哪一方。",
        "",
    ])
    readme_path.write_text("\n".join(lines), encoding="utf-8")
    return readme_path


