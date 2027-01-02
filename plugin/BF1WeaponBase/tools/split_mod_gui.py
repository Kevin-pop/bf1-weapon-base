"""Zero-dependency local Web UI for BF1WeaponBase split_mod.py.

Supports single-file or folder batch processing for both .fbmod and .fbproject.

Usage:
  python split_mod_gui.py [--port 0] [--no-browser]
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import split_mod  # noqa: E402
import export_base_assets  # noqa: E402


_KNOWN_BF1_FACTIONS: list[tuple[str, str]] = [
    ("ger", "德军 (GER)"),
    ("gbr", "英军 (GBR)"),
    ("fra", "法军 (FRA)"),
    ("ahu", "奥匈 (AHU)"),
    ("ita", "意军 (ITA)"),
    ("ott", "奥斯曼 (OTT)"),
    ("usa", "美军 (USA)"),
    ("rus", "俄军 (RUS)"),
    ("rm", "皇家海军 (RM)"),
    ("red", "红军 (RED)"),
    ("whi", "白军 (WHI)"),
]
_KNOWN_FACTION_LABEL: dict[str, str] = dict(_KNOWN_BF1_FACTIONS)
_TEAM_PATH_RE = re.compile(r"^gameplay/teams/([a-z0-9_-]+)", re.IGNORECASE)
_FACTION_TOKEN_RE = re.compile(r"^[a-z0-9_-]{2,20}$")


def _faction_entry(code: str) -> dict[str, object]:
    c = code.strip().lower()
    if c in _KNOWN_FACTION_LABEL:
        return {"code": c, "label": _KNOWN_FACTION_LABEL[c], "is_custom": False}
    return {"code": c, "label": f"{c} (新阵营)", "is_custom": True}


def _detect_mod_factions(reader: object, subgraphs: list | None = None, kind: str = "vehicle") -> dict[str, object]:
    """Detect stock & custom factions referenced by a mod (.fbmod).

    - Scans EBX paths under ``gameplay/teams/<key>`` to capture both vanilla and
      custom/new factions introduced by the mod itself.
    - For vehicles, collects faction prefixes across all scanned subgraphs sharing
      the same archetype so folded faction reuse shells (e.g. A10_AllFactions) never
      drop their faction coverage from the primary vehicle's default option.
    """
    detected_order: list[str] = []
    seen: set[str] = set()

    def _add(code: str) -> None:
        c = code.strip().lower()
        if not c or c in seen or not _FACTION_TOKEN_RE.match(c):
            return
        if c in ("team", "teams", "generic", "neutral", "default", "common", "all", "shared"):
            return
        seen.add(c)
        detected_order.append(c)

    ebx_recs = getattr(reader, "ebx", None) or getattr(reader, "ebx_records", None) or []
    for rec in ebx_recs:
        name = (rec.get("name") if isinstance(rec, dict) else getattr(rec, "name", "")) or ""
        m = _TEAM_PATH_RE.match(str(name).strip().replace("\\", "/").lower())
        if m:
            _add(m.group(1))

    if kind == "vehicle" and subgraphs:
        for sg in subgraphs:
            vk = str(getattr(sg, "vehicle_key", "") or "").lower()
            if "_" in vk:
                pref = vk.split("_", 1)[0]
                if pref in _KNOWN_FACTION_LABEL or len(pref) >= 2:
                    _add(pref)

    detected_entries = [_faction_entry(c) for c in detected_order]
    custom_entries = [e for e in detected_entries if e["is_custom"]]
    known_entries = [{"code": c, "label": lbl, "is_custom": False} for c, lbl in _KNOWN_BF1_FACTIONS]
    return {
        "known_factions": known_entries,
        "detected_factions": detected_entries,
        "custom_factions": custom_entries,
        "default_faction_mode": "follow_mod" if detected_entries else "all",
    }


def _normalize_target_factions(raw_mode: str, raw_list: object, fallback_detected: list[str]) -> tuple[str, list[str]]:
    mode = str(raw_mode or "follow_mod").strip().lower()
    if mode not in ("follow_mod", "all", "custom"):
        mode = "follow_mod"
    if mode == "all":
        return "all", ["all"]
    if mode == "follow_mod":
        cleaned = [str(x).strip().lower() for x in (fallback_detected or []) if str(x).strip()]
        return ("follow_mod", cleaned) if cleaned else ("all", ["all"])
    items: list[str] = []
    if isinstance(raw_list, str):
        parts = re.split(r"[,，\s;]+", raw_list)
    elif isinstance(raw_list, (list, tuple)):
        parts = [str(x) for x in raw_list]
    else:
        parts = []
    seen: set[str] = set()
    for p in parts:
        c = p.strip().lower()
        if c and c not in seen and _FACTION_TOKEN_RE.match(c):
            seen.add(c)
            items.append(c)
    if not items:
        return "all", ["all"]
    return "custom", items


_KNOWN_BF1_CLASSES: list[tuple[str, str]] = [
    ("assault", "突击兵"),
    ("medic", "医疗兵"),
    ("support", "支援兵"),
    ("scout", "侦察兵"),
    ("pilot", "飞行员"),
    ("tanker", "坦克手"),
    ("cavalry", "骑兵"),
]
_KNOWN_CLASS_LABEL: dict[str, str] = dict(_KNOWN_BF1_CLASSES)
_KIT_PATH_RE = re.compile(r"^gameplay/kits/([a-z0-9_-]+)", re.IGNORECASE)
_WEAPON_CLASS_TO_KITS: dict[str, list[str]] = {
    "smg": ["assault"],
    "shotgun": ["assault"],
    "shotguns": ["assault"],
    "slr": ["medic"],
    "semiauto": ["medic"],
    "lmg": ["support"],
    "lmgs": ["support"],
    "sniper": ["scout"],
    "ba": ["scout"],
    "singleaction": ["scout"],
    "carbine": ["pilot", "tanker"],
    "vehiclekits": ["pilot", "tanker"],
    "pistol": ["assault", "medic", "support", "scout", "pilot", "tanker"],
    "sidearm": ["assault", "medic", "support", "scout", "pilot", "tanker"],
    "sidearms": ["assault", "medic", "support", "scout", "pilot", "tanker"],
    "melee": ["assault", "medic", "support", "scout", "pilot", "tanker"],
}


def _class_entry(code: str) -> dict[str, object]:
    c = code.strip().lower()
    if c in _KNOWN_CLASS_LABEL:
        return {"code": c, "label": _KNOWN_CLASS_LABEL[c], "is_custom": False}
    return {"code": c, "label": f"{c} (新兵种)", "is_custom": True}


def _detect_weapon_classes(reader: object, weapon_class: str) -> dict[str, object]:
    detected_order: list[str] = []
    seen: set[str] = set()

    def _add(code: str) -> None:
        c = code.strip().lower()
        if not c or c in seen or not _FACTION_TOKEN_RE.match(c):
            return
        if c in ("kit", "kits", "soldier", "generic", "default", "common", "all"):
            return
        seen.add(c)
        detected_order.append(c)

    ebx_recs = getattr(reader, "ebx", None) or getattr(reader, "ebx_records", None) or []
    for rec in ebx_recs:
        name = (rec.get("name") if isinstance(rec, dict) else getattr(rec, "name", "")) or ""
        m = _KIT_PATH_RE.match(str(name).strip().replace("\\", "/").lower())
        if m:
            raw_k = m.group(1)
            for k_code in _KNOWN_CLASS_LABEL:
                if k_code in raw_k:
                    _add(k_code)
                    break
            else:
                _add(raw_k)

    if not detected_order:
        for k_code in _WEAPON_CLASS_TO_KITS.get(str(weapon_class or "").lower(), []):
            _add(k_code)

    detected_entries = [_class_entry(c) for c in detected_order]
    known_entries = [{"code": c, "label": lbl, "is_custom": False} for c, lbl in _KNOWN_BF1_CLASSES]
    return {
        "known_classes": known_entries,
        "detected_classes": detected_entries,
        "custom_classes": [e for e in detected_entries if e["is_custom"]],
        "default_class_mode": "follow_mod" if detected_entries else "all",
    }


def _build_suggested_slugs(mod_stem: str, keys: list[str], fallback_prefix: str) -> list[str]:
    """Generate readable, guaranteed-unique default standalone slugs for all scanned keys."""
    stem_slug = re.sub(r"[^a-z0-9_]+", "_", mod_stem.lower()).strip("_")
    stem_slug = re.sub(r"_v?\d+(?:_\d+)*$", "", stem_slug).strip("_") or fallback_prefix
    if len(stem_slug) > 20:
        stem_slug = stem_slug[:20].rstrip("_") or fallback_prefix

    used: set[str] = set()
    out: list[str] = []
    for raw_key in keys:
        k_clean = re.sub(r"[^a-z0-9_]+", "_", str(raw_key or "").lower()).strip("_") or fallback_prefix
        if len(keys) == 1:
            base = stem_slug if stem_slug != k_clean else f"{stem_slug}_standalone"
        else:
            if k_clean == stem_slug or k_clean.startswith(stem_slug + "_"):
                base = k_clean
            else:
                base = f"{stem_slug}_{k_clean}"
            if len(base) > 48:
                # Preserve trailing distinctive segment of k_clean instead of truncating the suffix
                tail = k_clean[-28:].lstrip("_") or k_clean[-28:]
                head = stem_slug[:16].rstrip("_") or stem_slug[:16]
                base = f"{head}_{tail}"
        base = re.sub(r"[^a-z0-9_]+", "_", base).strip("_") or f"{k_clean}_standalone"
        cand = base
        seq = 2
        while cand in used:
            cand = f"{base}_{seq}"
            seq += 1
        used.add(cand)
        out.append(cand)
    return out


def _write_spawn_hook_sidecar(out_file: Path, payload: dict[str, object]) -> Path:
    sidecar = out_file.with_suffix(".spawn_hook.json")
    sidecar.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return sidecar


def _prefs_path() -> Path:
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "BF1WeaponBase" / "gui_prefs.json"
    return Path(tempfile.gettempdir()) / "bf1_weapon_base_gui_prefs.json"


def _find_qa_path() -> Path | None:
    """Locate standalone QA.md (prefers external file next to exe/script for hot-reload)."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "QA.md")
    candidates.append(TOOLS_DIR / "QA.md")
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "QA.md")
    for p in candidates:
        if p.is_file():
            return p
    return None


def _render_qa_inline(text: str) -> str:
    """Escape HTML and format inline `code` and **bold** spans safely."""
    escaped = html.escape(text)
    escaped = re.sub(r"`([^`]+)`", lambda m: f"<code>{m.group(1)}</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", lambda m: f"<strong>{m.group(1)}</strong>", escaped)
    return escaped


def _parse_qa_markdown(raw_md: str) -> tuple[str, list[dict]]:
    """Parse QA.md headings (`## Q1 | ...`) and blocks into structured HTML items."""
    intro_lines: list[str] = []
    items: list[dict] = []
    cur_num = ""
    cur_q = ""
    cur_lines: list[str] = []

    def _flush() -> None:
        if not cur_q:
            return
        body_parts: list[str] = []
        list_buf: list[str] = []
        para_buf: list[str] = []

        def _flush_para() -> None:
            if para_buf:
                body_parts.append("<p style='margin:0 0 6px;'>" + "<br>".join(_render_qa_inline(x) for x in para_buf) + "</p>")
                para_buf.clear()

        def _flush_list() -> None:
            if list_buf:
                body_parts.append("<ul>" + "".join(f"<li>{_render_qa_inline(x)}</li>" for x in list_buf) + "</ul>")
                list_buf.clear()

        for line in cur_lines:
            st = line.strip()
            if not st:
                _flush_para()
                _flush_list()
                continue
            if st.startswith("- ") or st.startswith("* "):
                _flush_para()
                list_buf.append(st[2:].strip())
            else:
                _flush_list()
                para_buf.append(st)
        _flush_para()
        _flush_list()
        items.append({
            "num": cur_num or f"Q{len(items) + 1}",
            "question": cur_q,
            "body_html": "".join(body_parts),
            "default_open": len(items) < 3,
        })

    for raw_line in raw_md.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw_line.startswith("## "):
            _flush()
            head = raw_line[3:].strip()
            m_q = re.match(r"^(Q\d+)\s*[|｜:\-]\s*(.+)$", head, re.I)
            if m_q:
                cur_num = m_q.group(1).upper()
                cur_q = m_q.group(2).strip()
            else:
                cur_num = f"Q{len(items) + 1}"
                cur_q = head
            cur_lines = []
        elif not cur_q:
            st = raw_line.strip()
            if st.startswith(">"):
                intro_lines.append(st.lstrip(">").strip())
        else:
            cur_lines.append(raw_line)
    _flush()
    intro_html = "<br>".join(_render_qa_inline(x) for x in intro_lines if x)
    return intro_html, items


def load_qa_doc() -> dict:
    """Read QA.md freshly from disk (supports hot-reload on every request)."""
    qa_path = _find_qa_path()
    if qa_path is None:
        return {
            "ok": False,
            "path": str(TOOLS_DIR / "QA.md"),
            "mtime_str": "",
            "intro_html": "未找到独立的 <code>QA.md</code> 文档，请将 <code>QA.md</code> 放在工具同级目录下后点击「热刷新」。",
            "items": [],
        }
    stat = qa_path.stat()
    raw_md = qa_path.read_text(encoding="utf-8", errors="replace")
    intro_html, items = _parse_qa_markdown(raw_md)
    mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime))
    return {
        "ok": True,
        "path": str(qa_path),
        "mtime": stat.st_mtime,
        "mtime_str": mtime_str,
        "intro_html": intro_html,
        "items": items,
    }


_PREF_KEYS = (
    "manager_dir",
    "mods_dir",
    "moddata_dir",
    "input_dir",
    "input_mod",
    "base_dir",
    "out_dir",
    "compare_dir",
    "frosty_dir",
    "game_dir",
    "fuse_name",
    "decisions_path",
    "vehicle_mod_path",
)

_PREF_BOOL_KEYS = ("input_recursive", "no_features", "split_categories")
_PREF_LIST_KEYS = ("selected_input_paths", "selected_compare_paths")
_PREF_CHOICE_KEYS = {
    "cmp_mode": ("all", "default", "custom", "selected"),
    "shared_policy": ("duplicate", "shared"),
    "conflict_policy": ("asset", "whole_mod"),
    "output_mode": ("split", "fuse"),
    "active_view": ("check", "split", "fuse", "tools"),
    "active_tool": ("vehicle", "decisions", "env"),
    "max_part_mb": ("0", "1024", "2048", "3072", "4096", "5120", "6144", "7168", "8192"),
    "input_sort": ("name_asc", "name_desc", "size_desc", "size_asc"),
    "mod_sort": ("name_asc", "name_desc", "size_desc", "size_asc"),
}


def _detect_frosty_dir(manager_dir: str) -> str:
    raw = (manager_dir or "").strip()
    if not raw:
        return ""
    md = Path(raw)
    for cand in (md.parent / "FrostyEditor", md / "FrostyEditor"):
        try:
            if (cand / "FrostySdk.dll").exists():
                return str(cand)
        except OSError:
            continue
    return ""


def load_prefs() -> dict:
    p = _prefs_path()
    defaults: dict = {k: "" for k in _PREF_KEYS}
    defaults["input_recursive"] = False
    defaults["no_features"] = False
    defaults["split_categories"] = False
    defaults["cmp_mode"] = "all"
    defaults["shared_policy"] = "duplicate"
    defaults["conflict_policy"] = "asset"
    defaults["output_mode"] = "split"
    defaults["active_view"] = "split"
    defaults["active_tool"] = "vehicle"
    defaults["max_part_mb"] = "0"
    defaults["input_sort"] = "name_asc"
    defaults["mod_sort"] = "name_asc"
    defaults["fuse_name"] = "Fused"
    for k in _PREF_LIST_KEYS:
        defaults[k] = None
    if not p.exists():
        return defaults
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for k in _PREF_KEYS:
                if k in data and data[k] is not None:
                    defaults[k] = str(data[k])
            for k in _PREF_BOOL_KEYS:
                if k in data:
                    defaults[k] = bool(data[k])
            for k, allowed in _PREF_CHOICE_KEYS.items():
                val = str(data.get(k, defaults[k]))
                if val in allowed:
                    defaults[k] = val
            for k in _PREF_LIST_KEYS:
                if isinstance(data.get(k), list):
                    defaults[k] = [str(x).strip() for x in data[k] if str(x).strip()]
    except Exception:
        pass
    if not defaults["frosty_dir"] and defaults["manager_dir"]:
        detected = _detect_frosty_dir(defaults["manager_dir"])
        if detected:
            defaults["frosty_dir"] = detected
    return defaults


def save_prefs(updates: dict) -> dict:
    cur = load_prefs()
    for k in _PREF_KEYS:
        if k in updates and updates[k] is not None:
            cur[k] = str(updates[k]).strip()
    for k in _PREF_BOOL_KEYS:
        if k in updates:
            cur[k] = bool(updates[k])
    for k, allowed in _PREF_CHOICE_KEYS.items():
        if k in updates:
            val = str(updates[k])
            if val in allowed:
                cur[k] = val
    for k in _PREF_LIST_KEYS:
        if k in updates:
            if updates[k] is None:
                cur[k] = None
            elif isinstance(updates[k], list):
                cur[k] = [str(x).strip() for x in updates[k] if str(x).strip()]
    p = _prefs_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return cur


def _list_drives() -> list[str]:
    if os.name == "nt":
        drives = []
        for code in range(ord("A"), ord("Z") + 1):
            d = f"{chr(code)}:\\"
            if os.path.exists(d):
                drives.append(d)
        return drives or ["C:\\"]
    return ["/"]


def _fs_list(raw_path: str, kind: str = "dir") -> dict:
    drives = _list_drives()
    p = Path(raw_path.strip()) if raw_path and raw_path.strip() else None
    if p is not None and p.is_file():
        p = p.parent
    while p is not None and not p.exists():
        if p.parent == p:
            p = None
            break
        p = p.parent
    if p is None:
        preferred = "D:\\" if "D:\\" in drives else drives[0]
        p = Path(preferred)
    try:
        p = p.resolve()
    except Exception:
        pass
    parent = str(p.parent) if p.parent != p else ""
    dirs: list[dict] = []
    files: list[dict] = []
    try:
        with os.scandir(str(p)) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append({"name": entry.name, "path": entry.path})
                    elif kind in ("file", "json") and entry.is_file(follow_symlinks=False):
                        ext = Path(entry.name).suffix.casefold()
                        allowed_exts = (".json",) if kind == "json" else (".fbmod", ".fbproject")
                        if ext in allowed_exts:
                            try:
                                sz = entry.stat(follow_symlinks=False).st_size
                            except Exception:
                                sz = 0
                            files.append({"name": entry.name, "path": entry.path, "size": sz, "ext": ext})
                except OSError:
                    continue
    except OSError:
        pass
    dirs.sort(key=lambda x: x["name"].casefold())
    files.sort(key=lambda x: x["name"].casefold())
    return {
        "drives": drives,
        "path": str(p),
        "parent": parent,
        "dirs": dirs,
        "files": files,
    }


def _fs_mkdir(parent: str, name: str) -> str:
    clean = (name or "").strip()
    if not clean or any(ch in clean for ch in '\\/:*?"<>|') or clean in (".", ".."):
        raise ValueError("文件夹名称无效（不能包含 \\ / : * ? \" < > |）")
    base = Path(parent)
    if not base.exists() or not base.is_dir():
        raise FileNotFoundError(f"父目录不存在：{base}")
    target = base / clean
    target.mkdir(parents=False, exist_ok=True)
    return str(target)


def _browse_windows(kind: str, initial: str = "", title: str = "") -> str:
    if os.name != "nt":
        return ""
    init_escaped = (initial or "").replace("'", "''")
    title_escaped = (title or ("选择 .fbmod / .fbproject 文件" if kind == "file" else "选择目录")).replace("'", "''")
    if kind == "file":
        ps_body = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.OpenFileDialog; "
            f"$d.Title = '{title_escaped}'; "
            "$d.Filter = 'Frosty Mod / Project (*.fbmod;*.fbproject)|*.fbmod;*.fbproject|所有文件 (*.*)|*.*'; "
            f"if ('{init_escaped}' -and (Test-Path '{init_escaped}')) {{ $d.InitialDirectory = '{init_escaped}' }}; "
            "if ($d.ShowDialog() -eq 'OK') { [Console]::Write($d.FileName) }"
        )
    else:
        ps_body = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            f"$d.Description = '{title_escaped}'; "
            "$d.ShowNewFolderButton = $true; "
            f"if ('{init_escaped}' -and (Test-Path '{init_escaped}')) {{ $d.SelectedPath = '{init_escaped}' }}; "
            "if ($d.ShowDialog() -eq 'OK') { [Console]::Write($d.SelectedPath) }"
        )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-Command", ps_body],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    return proc.stdout.strip()


class JobCancelled(Exception):
    """Raised inside worker threads when the user stops the active job."""


class JobState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.status = "idle"
        self.logs: list[str] = []
        self.report: dict | None = None
        self.error: str | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self._run_id = 0
        self._cancel_event = threading.Event()
        self._active_proc = None

    def start(self, initial_msg: str) -> bool:
        with self._lock:
            if self.running:
                return False
            self._run_id += 1
            self._cancel_event = threading.Event()
            self._active_proc = None
            self.running = True
            self.status = "running"
            self.logs = [initial_msg]
            self.report = None
            self.error = None
            self.started_at = time.time()
            self.finished_at = None
            return True

    def current_run(self) -> tuple[int, threading.Event]:
        with self._lock:
            return self._run_id, self._cancel_event

    def set_proc(self, proc, run_id: int | None = None) -> None:
        with self._lock:
            if run_id is not None and run_id != self._run_id:
                return
            self._active_proc = proc

    def request_stop(self) -> dict:
        with self._lock:
            if not self.running:
                return {"ok": True, "was_running": False, "status": self.status}
            proc = self._active_proc
            self._active_proc = None
            self._cancel_event.set()
            self.running = False
            self.status = "stopped"
            self.finished_at = time.time()
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] 已停止当前任务，可以重新操作。")
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
        return {"ok": True, "was_running": True, "status": "stopped"}

    def mark_stopped(self, run_id: int | None = None) -> None:
        with self._lock:
            if run_id is not None and run_id != self._run_id:
                return
            if self.status == "stopped":
                return
            self.running = False
            self.status = "stopped"
            self.finished_at = time.time()
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] 已停止当前任务，可以重新操作。")

    def log(self, msg: str, run_id: int | None = None) -> None:
        with self._lock:
            if run_id is not None and run_id != self._run_id:
                return
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def finish(self, report: dict, run_id: int | None = None) -> None:
        with self._lock:
            if run_id is not None and run_id != self._run_id:
                return
            if self._cancel_event.is_set() or self.status == "stopped":
                return
            self.running = False
            self.status = "done"
            self.report = report
            self.finished_at = time.time()
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] 拆包任务完成。")

    def fail(self, err: str, run_id: int | None = None) -> None:
        with self._lock:
            if run_id is not None and run_id != self._run_id:
                return
            if self._cancel_event.is_set() or self.status == "stopped":
                return
            self.running = False
            self.status = "error"
            self.error = err
            self.finished_at = time.time()
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] 拆包失败：{err}")

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "running": self.running,
                "status": self.status,
                "logs": list(self.logs),
                "report": self.report,
                "error": self.error,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
            }


GUI_STATIC_DIR = Path(__file__).resolve().parent / "gui_static"


def _extract_inputs(body: dict) -> list[Path]:
    raw = body.get("inputs")
    if isinstance(raw, list) and raw:
        return [Path(x) for x in raw if str(x).strip()]
    single = body.get("input")
    if single and str(single).strip():
        return [Path(str(single).strip())]
    return []


def _merge_unique_paths(primary: list[Path], extra: list[Path]) -> list[Path]:
    seen: set[str] = set()
    merged: list[Path] = []
    for p in (*primary, *extra):
        try:
            key = str(p.resolve()).casefold()
        except OSError:
            key = str(p).casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(p)
    return merged


def _aggregate_inspections(items: list[dict]) -> dict:
    if len(items) == 1:
        out = dict(items[0])
        out["item_count"] = 1
        out["items"] = items
        return out
    by_key: dict[str, dict] = {}
    conv = {"kits_netreg": 0, "uiweaponmetadata": 0, "mvdb": 0, "level": 0, "loc": 0, "ant": 0, "tex_candidates": 0}
    hard: list[dict] = []
    total_bytes = 0
    total_records = 0
    for item in items:
        total_bytes += item["total_bytes"]
        total_records += item["total_records"]
        for ck in conv:
            conv[ck] += item["convertible_tables"].get(ck, 0)
        hard.extend(item.get("hard_coupled_dependencies", []))
        for m in item["modules"]:
            k = m["key"]
            if k not in by_key:
                by_key[k] = {
                    "num": m["num"],
                    "key": k,
                    "label": m["label"],
                    "suffix": m["suffix"],
                    "desc": m["desc"],
                    "count": 0,
                    "stored_bytes": 0,
                    "new_count": 0,
                    "modified_count": 0,
                    "subtags": {sk: dict(sv) for sk, sv in m["subtags"].items()},
                }
            agg = by_key[k]
            agg["count"] += m["count"]
            agg["stored_bytes"] += m["stored_bytes"]
            agg["new_count"] += m["new_count"]
            agg["modified_count"] += m["modified_count"]
            for sk, sv in m["subtags"].items():
                agg["subtags"][sk]["count"] += sv["count"]
                agg["subtags"][sk]["stored_bytes"] += sv["stored_bytes"]
    return {
        "input": items[0]["input"],
        "filename": f"{len(items)} 个文件",
        "title": "",
        "file_type": "batch",
        "total_bytes": total_bytes,
        "total_records": total_records,
        "modules": [by_key[mk] for mk in split_mod.MODULE_ORDER if mk in by_key],
        "convertible_tables": conv,
        "hard_coupled_dependencies": hard,
        "item_count": len(items),
        "items": items,
    }


def make_handler(job: JobState):
    tuner_scan_lock = threading.Lock()
    tuner_scan_state: dict = {
        "job_id": "",
        "status": "idle",
        "percent": 0,
        "stage": "",
        "message": "",
        "started_at": 0.0,
        "result": None,
        "items": [],
        "error": "",
    }

    class GuiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            pass

        def _send_json(self, code: int, payload: dict) -> None:
            def _clean_json(v):
                if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
                    return None
                if isinstance(v, dict):
                    return {k: _clean_json(val) for k, val in v.items()}
                if isinstance(v, list):
                    return [_clean_json(val) for val in v]
                return v
            try:
                raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except ValueError:
                raw = json.dumps(_clean_json(payload), ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/":
                raw = (GUI_STATIC_DIR / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path.startswith("/static/"):
                rel = path[len("/static/"):].lstrip("/")
                target = (GUI_STATIC_DIR / rel).resolve()
                if target.parent != GUI_STATIC_DIR.resolve() or not target.is_file():
                    self.send_error(404, "Not Found")
                    return
                ctype = {
                    ".css": "text/css; charset=utf-8",
                    ".js": "application/javascript; charset=utf-8",
                    ".html": "text/html; charset=utf-8",
                    ".svg": "image/svg+xml",
                }.get(target.suffix.lower(), "application/octet-stream")
                raw = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/prefs":
                self._send_json(200, load_prefs())
                return
            if path == "/api/status":
                self._send_json(200, job.snapshot())
                return
            if path == "/api/qa":
                self._send_json(200, load_qa_doc())
                return
            if path == "/api/tuner/assets_status":
                with tuner_scan_lock:
                    st = dict(tuner_scan_state)
                elapsed_ms = int((time.time() - float(st.get("started_at") or time.time())) * 1000) if st.get("started_at") else 0
                payload = {
                    "job_id": st.get("job_id", ""),
                    "status": st.get("status", "idle"),
                    "percent": int(st.get("percent", 0)),
                    "stage": st.get("stage", ""),
                    "message": st.get("message", ""),
                    "elapsed_ms": max(0, elapsed_ms),
                    "error": st.get("error", ""),
                }
                if st.get("status") == "done":
                    payload["result"] = st.get("result")
                self._send_json(200, payload)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json()
            except Exception as e:
                self._send_json(400, {"error": f"bad json: {e}"})
                return

            try:
                if path == "/api/prefs":
                    self._send_json(200, save_prefs(body))
                    return

                if path == "/api/browse":
                    selected = _browse_windows(body.get("kind", "dir"), body.get("initial", ""), body.get("title", ""))
                    self._send_json(200, {"path": selected})
                    return

                if path == "/api/fs_list":
                    res = _fs_list(str(body.get("path", "")), str(body.get("kind", "dir")))
                    self._send_json(200, res)
                    return

                if path == "/api/fs_mkdir":
                    created = _fs_mkdir(str(body.get("parent", "")), str(body.get("name", "")))
                    self._send_json(200, {"path": created})
                    return

                if path == "/api/list_inputs":
                    input_dir = Path(body.get("input_dir", ""))
                    recursive = bool(body.get("recursive", False))
                    files = split_mod.list_input_files(input_dir, recursive=recursive)
                    self._send_json(200, {"files": files})
                    return

                if path == "/api/list_packs":
                    manager_dir = Path(body["manager_dir"]) if body.get("manager_dir") else None
                    moddata_dir = Path(body["moddata_dir"]) if body.get("moddata_dir") else None
                    packs = split_mod.list_frosty_packs(manager_dir=manager_dir, moddata_dir=moddata_dir)
                    self._send_json(200, {"packs": packs})
                    return

                if path == "/api/list_mods":
                    manager_dir = Path(body["manager_dir"]) if body.get("manager_dir") else None
                    raw_mods_dir = body.get("mods_dir", "")
                    mods_dir = Path(raw_mods_dir) if raw_mods_dir else (manager_dir / "Mods" / "bf1" if manager_dir else Path(""))
                    mods = split_mod.list_manager_mods(mods_dir, manager_dir=manager_dir, pack=body.get("pack", "Default"))
                    self._send_json(200, {"mods": mods})
                    return

                if path == "/api/check_conflicts":
                    inputs = _extract_inputs(body)
                    if not inputs:
                        self._send_json(400, {"error": "未提供待检查的文件"})
                        return
                    mods_dir = Path(body["mods_dir"]) if body.get("mods_dir") else None
                    moddata_dir = Path(body["moddata_dir"]) if body.get("moddata_dir") else None
                    manager_dir = Path(body["manager_dir"]) if body.get("manager_dir") else None
                    compare_dir = Path(body["compare_dir"]) if body.get("compare_dir") else None
                    base_dir = Path(body["base_dir"]) if body.get("base_dir") else None
                    try:
                        targets = split_mod.resolve_compare_targets(
                            compare_mode=body.get("compare_mode", "all"),
                            mods_dir=mods_dir,
                            manager_dir=manager_dir,
                            compare_dir=compare_dir,
                            compare_files=body.get("compare_files"),
                            moddata_dir=moddata_dir,
                            pack=body.get("pack", "Default"),
                        )
                    except ValueError:
                        if len(inputs) >= 2:
                            targets = []
                        else:
                            raise
                    all_targets = _merge_unique_paths(targets, inputs)
                    existing_norm: set[str] = set()
                    for tp in targets:
                        try:
                            existing_norm.add(str(Path(tp).resolve()).casefold())
                        except Exception:
                            existing_norm.add(str(tp).casefold())
                    pending_only_norm: set[str] = set()
                    for ip in inputs:
                        try:
                            pk = str(Path(ip).resolve()).casefold()
                        except Exception:
                            pk = str(ip).casefold()
                        if pk not in existing_norm:
                            pending_only_norm.add(pk)
                    reader_cache: dict[str, object] = {}
                    if len(all_targets) >= 4:
                        from concurrent.futures import ThreadPoolExecutor

                        def _open_one(tp: Path) -> tuple[str, object | None]:
                            try:
                                k = str(Path(tp).resolve()).casefold()
                                if Path(tp).exists():
                                    return k, split_mod._open_input_reader(Path(tp))
                            except Exception:
                                pass
                            return "", None

                        w_open = min(8, os.cpu_count() or 4, len(all_targets))
                        with ThreadPoolExecutor(max_workers=w_open) as ex:
                            for k, rdr in ex.map(_open_one, all_targets):
                                if k and rdr is not None:
                                    reader_cache[k] = rdr
                    if len(inputs) >= 2:
                        from concurrent.futures import ThreadPoolExecutor

                        w_chk = min(8, os.cpu_count() or 4, len(inputs))
                        with ThreadPoolExecutor(max_workers=w_chk) as ex:
                            results = list(
                                ex.map(
                                    lambda ip: split_mod.check_mod_conflicts(
                                        ip,
                                        all_targets,
                                        base_dir=base_dir,
                                        pending_target_paths=pending_only_norm,
                                        reader_cache=reader_cache,
                                    ),
                                    inputs,
                                )
                            )
                    else:
                        results = [
                            split_mod.check_mod_conflicts(
                                ip,
                                all_targets,
                                base_dir=base_dir,
                                pending_target_paths=pending_only_norm,
                                reader_cache=reader_cache,
                            )
                            for ip in inputs
                        ]
                    clean_files = [r["input"] for r in results if r["is_clean"]]
                    pending_meta = [
                        {"path": r["input"], "filename": r["input_filename"], "title": r.get("input_title", ""), "source": "pending"}
                        for r in results
                    ]
                    existing_meta = [
                        {"path": m["path"], "filename": m["filename"], "title": m.get("title", ""), "source": "existing"}
                        for m in (results[0].get("checked_mods", []) if results else [])
                        if m.get("source") != "pending"
                    ]
                    if not existing_meta and targets:
                        existing_meta = [{"path": str(tp), "filename": tp.name, "title": "", "source": "existing"} for tp in targets]
                    dup_groups = split_mod.detect_mod_version_duplicates(pending_meta, existing_meta)
                    if len(results) == 1:
                        payload = dict(results[0])
                        payload["results"] = results
                        payload["clean_files"] = clean_files
                        payload["duplicate_version_groups"] = dup_groups
                        self._send_json(200, payload)
                    else:
                        self._send_json(200, {
                            "is_clean": len(clean_files) == len(results),
                            "results": results,
                            "clean_files": clean_files,
                            "duplicate_version_groups": dup_groups,
                        })
                    return

                if path == "/api/copy_to_manager":
                    inputs = _extract_inputs(body)
                    mods_dir = Path(body["mods_dir"])
                    frosty_dir = Path(body["frosty_dir"]) if body.get("frosty_dir") else None
                    game_dir = Path(body["game_dir"]) if body.get("game_dir") else None
                    if not inputs:
                        self._send_json(400, {"error": "未提供要复制的文件"})
                        return
                    mods_dir.mkdir(parents=True, exist_ok=True)
                    copied: list[str] = []
                    skipped_projects: list[str] = []
                    for ip in inputs:
                        if not ip.exists():
                            self._send_json(404, {"error": f"文件不存在：{ip}"})
                            return
                        if ip.suffix.casefold() == ".fbproject":
                            if not (frosty_dir and game_dir):
                                skipped_projects.append(ip.name)
                                continue
                            dest = mods_dir / (ip.stem + ".fbmod")
                            split_mod.export_fbproject_to_fbmod(ip, dest, frosty_dir, game_dir)
                            copied.append(str(dest))
                        else:
                            dest = mods_dir / ip.name
                            if ip.resolve() != dest.resolve():
                                shutil.copy2(ip, dest)
                            copied.append(str(dest))
                    self._send_json(200, {
                        "dest": copied[0] if copied else "",
                        "copied": copied,
                        "skipped_projects": skipped_projects,
                    })
                    return

                if path == "/api/inspect":
                    inputs = _extract_inputs(body)
                    if not inputs:
                        self._send_json(400, {"error": "未提供要扫描的文件"})
                        return
                    items = [split_mod.inspect_mod(ip) for ip in inputs]
                    self._send_json(200, _aggregate_inspections(items))
                    return

                if path == "/api/export_base":
                    inputs = _extract_inputs(body)
                    fbmods = [p for p in inputs if p.suffix.casefold() == ".fbmod"]
                    if body.get("compare_mode") or body.get("compare_files") or body.get("mods_dir"):
                        try:
                            cmp_targets = split_mod.resolve_compare_targets(
                                compare_mode=body.get("compare_mode", "all"),
                                mods_dir=Path(body["mods_dir"]) if body.get("mods_dir") else None,
                                manager_dir=Path(body["manager_dir"]) if body.get("manager_dir") else None,
                                compare_dir=Path(body["compare_dir"]) if body.get("compare_dir") else None,
                                compare_files=body.get("compare_files"),
                                moddata_dir=Path(body["moddata_dir"]) if body.get("moddata_dir") else None,
                                pack=body.get("pack", "Default"),
                            )
                        except Exception:
                            cmp_targets = []
                        seen_fp = {str(p.resolve()).casefold() for p in fbmods if p.exists()}
                        for tp in cmp_targets:
                            if tp.suffix.casefold() != ".fbmod" or not tp.exists():
                                continue
                            key = str(tp.resolve()).casefold()
                            if key not in seen_fp:
                                seen_fp.add(key)
                                fbmods.append(tp)
                    raw_base_dir = str(body.get("base_dir", "")).strip()
                    frosty_dir = Path(body["frosty_dir"]) if body.get("frosty_dir") else None
                    detected_frosty = ""
                    if frosty_dir is None:
                        detected_frosty = _detect_frosty_dir(str(body.get("manager_dir", "")))
                        if detected_frosty:
                            frosty_dir = Path(detected_frosty)
                    game_dir = Path(body["game_dir"]) if body.get("game_dir") else None
                    force = bool(body.get("force", False))
                    if not fbmods:
                        self._send_json(400, {"error": "请先选择至少一个 .fbmod 文件（纯 .fbproject 需先导出为 .fbmod）"})
                        return
                    if not raw_base_dir:
                        self._send_json(400, {"error": "请先选择「原版资产对照缓存目录」"})
                        return
                    base_dir = Path(raw_base_dir)
                    if not job.start(f"开始检查原版资产需求：{len(fbmods)} 个 .fbmod -> {base_dir}"):
                        self._send_json(409, {"error": "已有任务正在运行"})
                        return
                    run_id, cancel_ev = job.current_run()

                    def _run_export() -> None:
                        def _check_cancel() -> None:
                            if cancel_ev.is_set():
                                raise JobCancelled()

                        def _emit(msg: str) -> None:
                            _check_cancel()
                            job.log(msg, run_id=run_id)

                        try:
                            if detected_frosty:
                                _emit(f"已自动检测到 Frosty Editor 目录：{detected_frosty}")
                                save_prefs({"frosty_dir": detected_frosty})
                            _check_cancel()
                            scan = export_base_assets.scan_mods(fbmods)
                            _check_cancel()
                            missing, counts = export_base_assets.filter_missing(scan, base_dir)
                            _emit(
                                f"扫描完成：EBX 已存在 {counts['ebx_existing']} / 缺失 {counts['ebx_missing']}，"
                                f"ANT 已存在 {counts['ant_existing']} / 缺失 {counts['ant_missing']}，"
                                f"贴图块 已存在 {counts['tex_existing']} / 缺失 {counts['tex_missing']}"
                            )
                            need_total = len(missing["ebx"]) + len(missing["ant"]) + len(missing["tex"])
                            if not force and need_total == 0:
                                _emit("所有必需的原版对照资产已存在，已自动复用，跳过重复导出。")
                                save_prefs({"base_dir": str(base_dir)})
                                job.finish({
                                    "action": "export_base",
                                    "base_dir": str(base_dir),
                                    "frosty_dir": str(frosty_dir) if frosty_dir else "",
                                    "reused_all": True,
                                    "counts": counts,
                                }, run_id=run_id)
                                return
                            if not (frosty_dir and frosty_dir.exists()):
                                job.fail("缺少有效的 Frosty Editor 目录，无法导出缺失的原版资产。", run_id=run_id)
                                return
                            if not (game_dir and game_dir.exists()):
                                job.fail("缺少有效的《战地 1》游戏目录，无法导出缺失的原版资产。", run_id=run_id)
                                return
                            _emit("正在调用 export_base_assets.run_dump 导出缺失的原版资产...")
                            export_base_assets.run_dump(
                                missing,
                                base_dir,
                                frosty_dir,
                                game_dir,
                                force=force,
                                log_cb=_emit,
                                cancel_event=cancel_ev,
                                proc_cb=lambda p: job.set_proc(p, run_id=run_id),
                            )
                            _check_cancel()
                            save_prefs({"base_dir": str(base_dir)})
                            job.finish({
                                "action": "export_base",
                                "base_dir": str(base_dir),
                                "frosty_dir": str(frosty_dir),
                                "reused_all": False,
                                "counts": counts,
                            }, run_id=run_id)
                        except JobCancelled:
                            job.mark_stopped(run_id=run_id)
                        except Exception as exc:
                            if cancel_ev.is_set():
                                job.mark_stopped(run_id=run_id)
                            else:
                                job.fail(str(exc), run_id=run_id)

                    threading.Thread(target=_run_export, daemon=True).start()
                    self._send_json(202, {"status": "started"})
                    return

                if path == "/api/split":
                    inputs = _extract_inputs(body)
                    compare_files = [Path(x) for x in (body.get("compare_files") or []) if str(x).strip()]
                    raw_base_dir = str(body.get("base_dir", "")).strip()
                    raw_out_dir = str(body.get("out_dir", "")).strip()
                    if not raw_base_dir:
                        self._send_json(400, {"error": "请先选择「原版资产对照缓存目录」"})
                        return
                    if not raw_out_dir:
                        self._send_json(400, {"error": "请先选择「输出保存目录」"})
                        return
                    base_dir = Path(raw_base_dir)
                    out_dir = Path(raw_out_dir)
                    frosty_dir = Path(body["frosty_dir"]) if body.get("frosty_dir") else None
                    game_dir = Path(body["game_dir"]) if body.get("game_dir") else None
                    modules = body.get("modules")
                    no_features = bool(body.get("no_features", False))
                    shared_policy = "shared" if str(body.get("shared_policy", "duplicate")) == "shared" else "duplicate"
                    output_mode = "fuse" if (body.get("output_mode") == "fuse" or body.get("fuse")) else "split"
                    fuse_name = str(body.get("fuse_name", "Fused")).strip() or "Fused"
                    split_categories = bool(body.get("split_categories", False))
                    conflict_policy = str(body.get("conflict_policy") or "asset").strip().casefold()
                    if conflict_policy not in ("asset", "whole_mod"):
                        conflict_policy = "asset"
                    auto_convert_texture_skins = bool(body.get("auto_convert_texture_skins", False))
                    raw_decisions_path = str(body.get("decisions_path") or "").strip()
                    decisions_path_obj = Path(raw_decisions_path) if raw_decisions_path and Path(raw_decisions_path).is_file() else None
                    try:
                        max_part_mb = max(0, int(body.get("max_part_mb", 0) or 0))
                    except (TypeError, ValueError):
                        max_part_mb = 0
                    fuse_targets = _merge_unique_paths(inputs, compare_files) if output_mode == "fuse" else []
                    if output_mode == "fuse" and not fuse_targets:
                        self._send_json(400, {"error": "未选择任何要融合的 Mod（请在「待处理 Mod」或「已启用 Mod」中至少勾选 1 个）"})
                        return
                    if output_mode != "fuse" and not inputs:
                        self._send_json(400, {"error": "未选择任何待处理的 Mod"})
                        return
                    if output_mode == "fuse" and not modules:
                        modules = ["all"]
                    if not modules:
                        self._send_json(400, {"error": "未选择任何模块"})
                        return
                    parsed_mods = split_mod.parse_module_selection(modules)
                    fuse_mode_desc = ("7 类分包" if split_categories else "直合总包") + " / " + ("整包隔离" if conflict_policy == "whole_mod" else "尝试强行融合")
                    start_label = (
                        f"开始 Mod 融合：待处理 {len(inputs)} 个 + 选中已有 {len(compare_files)} 个（去重后共 {len(fuse_targets)} 个） -> {fuse_mode_desc} ({fuse_name})"
                        if output_mode == "fuse"
                        else f"开始 Mod 拆分：{len(inputs)} 个文件 -> 模块 {','.join(parsed_mods)}"
                    )
                    if not job.start(start_label):
                        self._send_json(409, {"error": "已有拆包任务正在运行"})
                        return
                    run_id, cancel_ev = job.current_run()

                    def _run() -> None:
                        def _check_cancel() -> None:
                            if cancel_ev.is_set():
                                raise JobCancelled()

                        def _emit(msg: str) -> None:
                            _check_cancel()
                            job.log(msg, run_id=run_id)

                        try:
                            _emit(f"共享策略：{shared_policy}" + ("，不生成 7_Features" if no_features else ""))
                            if output_mode == "fuse":
                                _emit(f"融合模式：{fuse_mode_desc}，前缀={fuse_name}，单包上限={max_part_mb} MB（0=不限制）")
                                _emit(f"融合范围：待处理 {len(inputs)} 个 + 已启用 {len(compare_files)} 个，去重后共 {len(fuse_targets)} 个 Mod")
                                dup_fuse = split_mod.detect_mod_version_duplicates(
                                    [{"path": str(p), "filename": p.name, "title": "", "source": "pending"} for p in inputs],
                                    [{"path": str(p), "filename": p.name, "title": "", "source": "existing"} for p in compare_files],
                                )
                                for dg in dup_fuse:
                                    names = " / ".join(f"[{it['source_label']}] {it['filename']}" for it in dg["items"])
                                    _emit(f"[提示] 检测到同一 Mod 的多个版本（{dg['scope_label']}）：{names}，建议只保留其中 1 个版本。")
                                skipped_projects: list[str] = []
                                fbmod_inputs: list[Path] = []
                                with tempfile.TemporaryDirectory(prefix="bf1_proj_fuse_") as td:
                                    for idx, ip in enumerate(fuse_targets, 1):
                                        _check_cancel()
                                        if ip.suffix.casefold() == ".fbproject":
                                            if not (frosty_dir and game_dir):
                                                _emit(f"[{idx}/{len(fuse_targets)}] 跳过工程 {ip.name}：请填写 Frosty Editor 目录与游戏目录以自动导出。")
                                                skipped_projects.append(ip.name)
                                                continue
                                            _emit(f"[{idx}/{len(fuse_targets)}] 正在编译导出工程 {ip.name} -> .fbmod ...")
                                            proj_td = Path(td) / f"proj_{idx}"
                                            proj_td.mkdir(parents=True, exist_ok=True)
                                            tmp_fbmod = proj_td / (ip.stem + ".fbmod")
                                            fbmod_inputs.append(split_mod.export_fbproject_to_fbmod(ip, tmp_fbmod, frosty_dir, game_dir))
                                        else:
                                            fbmod_inputs.append(ip)
                                    _check_cancel()
                                    if not fbmod_inputs:
                                        job.fail("没有可用于融合的 .fbmod 文件。", run_id=run_id)
                                        return
                                    safe_fuse = re.sub(r'[\\/:*?"<>|]+', "_", (fuse_name or "Fused").strip()) or "Fused"
                                    fuse_out_dir = out_dir / safe_fuse
                                    rep = split_mod.fuse_mods(
                                        input_paths=fbmod_inputs,
                                        base_dir=base_dir,
                                        out_dir=fuse_out_dir,
                                        modules=parsed_mods,
                                        fuse_name=fuse_name,
                                        no_features=no_features,
                                        shared_policy=shared_policy,
                                        max_part_mb=max_part_mb,
                                        log_cb=_emit,
                                        split_categories=split_categories,
                                        conflict_policy=conflict_policy,
                                        decisions_path=decisions_path_obj,
                                        auto_convert_texture_skins=auto_convert_texture_skins,
                                    )
                                _check_cancel()
                                for m in rep.get("modules_output", []):
                                    m["subdir"] = safe_fuse
                                rep["skipped_projects"] = skipped_projects
                                job.finish(rep, run_id=run_id)
                                return

                            all_outputs: list[dict] = []
                            skipped_projects: list[str] = []
                            reminders: list[str] = []
                            warnings: list[str] = []
                            int_handler = 0
                            int_identical = 0
                            int_conflict = 0
                            split_orig_names: list[str] = []
                            sub_reports: list[dict] = []
                            used_subdirs: set[str] = set()
                            with tempfile.TemporaryDirectory(prefix="bf1_proj_export_") as td:
                                for idx, ip in enumerate(inputs, 1):
                                    _check_cancel()
                                    src_fbmod = ip
                                    if ip.suffix.casefold() == ".fbproject":
                                        if not (frosty_dir and game_dir):
                                            msg = f"[{idx}/{len(inputs)}] 跳过工程 {ip.name}：请填写 Frosty Editor 目录与游戏目录以自动导出。"
                                            _emit(msg)
                                            skipped_projects.append(ip.name)
                                            continue
                                        _emit(f"[{idx}/{len(inputs)}] 正在编译导出工程 {ip.name} -> .fbmod ...")
                                        tmp_fbmod = Path(td) / (ip.stem + ".fbmod")
                                        src_fbmod = split_mod.export_fbproject_to_fbmod(ip, tmp_fbmod, frosty_dir, game_dir)
                                    _check_cancel()
                                    raw_stem = re.sub(r'[\\/:*?"<>|]+', "_", ip.stem.strip()) or f"mod_{idx}"
                                    sub_name = raw_stem
                                    suffix_n = 2
                                    while sub_name.casefold() in used_subdirs:
                                        sub_name = f"{raw_stem}_{suffix_n}"
                                        suffix_n += 1
                                    used_subdirs.add(sub_name.casefold())
                                    mod_out_dir = out_dir / sub_name
                                    _emit(f"[{idx}/{len(inputs)}] 正在拆包 {ip.name} -> {sub_name}/ ...")
                                    rep = split_mod.split_mod(
                                        input_path=src_fbmod,
                                        base_dir=base_dir,
                                        out_dir=mod_out_dir,
                                        modules=parsed_mods,
                                        no_features=no_features,
                                        shared_policy=shared_policy,
                                    )
                                    _check_cancel()
                                    sub_reports.append(rep)
                                    split_orig_names.append(ip.name)
                                    for m in rep.get("modules_output", []):
                                        m["subdir"] = sub_name
                                        all_outputs.append(m)
                                        _emit(f"  已导出：{sub_name}/{m['filename']} | 标题：{m.get('title','')} | {m['bytes'] / (1024 * 1024):.2f} MB")
                                    if rep.get("shared_size_warning"):
                                        warnings.append(f"{ip.name}: {rep['shared_size_warning']}")
                                    if rep.get("post_split_reminder"):
                                        reminders.append(rep["post_split_reminder"])
                                    ov = rep.get("internal_overlap_summary", {})
                                    int_handler += ov.get("handler_overlap_count", 0)
                                    int_identical += ov.get("identical_overlap_count", 0)
                                    int_conflict += ov.get("conflict_count", 0)

                            _check_cancel()
                            readme_out = None
                            if len(sub_reports) == 1:
                                readme_out = sub_reports[0].get("readme_output")
                                if readme_out:
                                    _emit(f"已生成说明文件：{readme_out}")
                            elif len(sub_reports) > 1:
                                readme_out = str(split_mod.write_output_readme(out_dir, sub_reports))
                                _emit(f"已生成本批总览说明文件：{readme_out}（各 Mod 子目录内也已单独保留 README.md）")

                            if len(split_orig_names) == 1 and reminders:
                                combined_reminder = reminders[0]
                            elif split_orig_names:
                                combined_reminder = (
                                    f"批量拆分完成！请在 Frosty Mod Manager 中移除或取消勾选以下原始 Mod：{', '.join(split_orig_names)}，"
                                    f"再启用本次导出的拆分包，避免原包与拆分包同时启用造成冲突。"
                                )
                            else:
                                combined_reminder = "没有实际完成拆包的文件（请检查是否缺少 Frosty Editor 目录或游戏目录）。"

                            job.finish({
                                "no_features": no_features,
                                "modules_output": all_outputs,
                                "skipped_projects": skipped_projects,
                                "shared_size_warning": "；".join(warnings) if warnings else None,
                                "post_split_reminder": combined_reminder,
                                "readme_output": readme_out,
                                "internal_overlap_summary": {
                                    "handler_overlap_count": int_handler,
                                    "identical_overlap_count": int_identical,
                                    "conflict_count": int_conflict,
                                },
                            }, run_id=run_id)
                        except JobCancelled:
                            job.mark_stopped(run_id=run_id)
                        except Exception as exc:
                            if cancel_ev.is_set():
                                job.mark_stopped(run_id=run_id)
                            else:
                                job.fail(str(exc), run_id=run_id)

                    threading.Thread(target=_run, daemon=True).start()
                    self._send_json(202, {"status": "started"})
                    return

                if path == "/api/decisions/load":
                    raw_p = str(body.get("path") or "").strip()
                    if not raw_p or not Path(raw_p).is_file():
                        self._send_json(404, {"error": f"未找到决策表文件：{raw_p}"})
                        return
                    manifest = split_mod.DecisionManifest.load(Path(raw_p))
                    self._send_json(200, {"ok": True, "path": raw_p, "manifest": manifest.to_dict()})
                    return

                if path == "/api/decisions/save":
                    raw_p = str(body.get("path") or "").strip()
                    raw_m = body.get("manifest")
                    if not raw_p or not isinstance(raw_m, dict):
                        self._send_json(400, {"error": "缺少 path 或 manifest"})
                        return
                    manifest = split_mod.DecisionManifest.from_dict(raw_m)
                    saved = manifest.save(Path(raw_p))
                    self._send_json(200, {"ok": True, "path": str(saved)})
                    return

                if path == "/api/decisions/scan":
                    inputs = [Path(x) for x in (body.get("inputs") or []) if str(x).strip()]
                    compare_files = [Path(x) for x in (body.get("compare_files") or []) if str(x).strip()]
                    fuse_targets = _merge_unique_paths(inputs, compare_files)
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    raw_out_dir = str(body.get("out_dir") or "").strip()
                    if len(fuse_targets) < 2:
                        self._send_json(400, {"error": "请至少选择 2 个要融合的 Mod 再扫描冲突"})
                        return
                    if not raw_base_dir or not raw_out_dir:
                        self._send_json(400, {"error": "请先配置原版资产目录和输出目录"})
                        return
                    fuse_name = str(body.get("fuse_name") or "Fused").strip() or "Fused"
                    safe_fuse = re.sub(r'[\\/:*?"<>|]+', "_", fuse_name) or "Fused"
                    shared_policy = "shared" if str(body.get("shared_policy", "duplicate")) == "shared" else "duplicate"
                    parsed_mods = split_mod.parse_module_selection(body.get("modules") or ["all"])
                    raw_prev = str(body.get("decisions_path") or "").strip()
                    prev_path = Path(raw_prev) if raw_prev and Path(raw_prev).is_file() else None
                    auto_path = Path(raw_out_dir) / safe_fuse / f"{safe_fuse}_decisions.json"
                    if prev_path is None and auto_path.is_file():
                        prev_path = auto_path
                    fbmods = [p for p in fuse_targets if p.suffix.casefold() != ".fbproject"]
                    if len(fbmods) < 2:
                        self._send_json(400, {"error": "扫描冲突至少需要 2 个 .fbmod 文件"})
                        return
                    manifest = split_mod.scan_fuse_decisions(
                        input_paths=fbmods,
                        base_dir=Path(raw_base_dir),
                        modules=parsed_mods,
                        decisions_path=prev_path,
                    )
                    self._send_json(200, {
                        "ok": True,
                        "auto_path": str(auto_path),
                        "manifest": manifest.to_dict(),
                    })
                    return

                if path == "/api/tuner/assets_start":
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    include_base = bool(body.get("include_base", True))
                    mod_paths = [str(x).strip() for x in (body.get("mod_paths") or []) if str(x).strip()]
                    single_mp = str(body.get("mod_path") or "").strip()
                    if single_mp and single_mp not in mod_paths:
                        mod_paths.append(single_mp)
                    jid = f"tuner_{int(time.time() * 1000)}"
                    now_ts = time.time()
                    with tuner_scan_lock:
                        tuner_scan_state.update({
                            "job_id": jid,
                            "status": "running",
                            "percent": 2,
                            "stage": "init",
                            "message": "正在启动资产扫描…",
                            "started_at": now_ts,
                            "result": None,
                            "items": [],
                            "error": "",
                        })

                    def _run_tuner_scan(my_jid: str = jid) -> None:
                        def _cb(pct: int, stage: str, msg: str) -> None:
                            with tuner_scan_lock:
                                if tuner_scan_state.get("job_id") == my_jid:
                                    tuner_scan_state["percent"] = pct
                                    tuner_scan_state["stage"] = stage
                                    tuner_scan_state["message"] = msg
                        try:
                            res = split_mod.list_tunable_assets_combined(
                                base_dir=Path(raw_base_dir) if raw_base_dir else None,
                                mod_paths=mod_paths,
                                include_base=include_base,
                                progress_cb=_cb,
                            )
                            all_items = res.pop("items", [])
                            with tuner_scan_lock:
                                if tuner_scan_state.get("job_id") == my_jid:
                                    tuner_scan_state["status"] = "done"
                                    tuner_scan_state["percent"] = 100
                                    tuner_scan_state["stage"] = "done"
                                    tuner_scan_state["message"] = f"加载完成：共 {res.get('total_ebx', 0):,} 条可调资产"
                                    tuner_scan_state["items"] = all_items
                                    tuner_scan_state["result"] = res
                        except Exception as exc:
                            with tuner_scan_lock:
                                if tuner_scan_state.get("job_id") == my_jid:
                                    tuner_scan_state["status"] = "error"
                                    tuner_scan_state["error"] = str(exc)

                    threading.Thread(target=_run_tuner_scan, daemon=True).start()
                    self._send_json(202, {"job_id": jid, "status": "running"})
                    return

                if path == "/api/tuner/query":
                    cat = str(body.get("category") or "all").strip().lower()
                    sub_group = str(body.get("sub_group") or "all").strip().lower()
                    src_filter = str(body.get("source") or "all").strip().lower()
                    sort_by = str(body.get("sort") or "mod_first").strip().lower()
                    lang = str(body.get("lang") or "zh_cn").strip().lower()
                    q_raw = str(body.get("q") or "").strip().lower()
                    try:
                        from split_mod_core.param_tuner import to_zh_cn as _t2s
                        q_cn = _t2s(q_raw)
                    except Exception:
                        q_cn = q_raw
                    limit = max(1, min(1000, int(body.get("limit") or 300)))
                    with tuner_scan_lock:
                        cached_items = list(tuner_scan_state.get("items") or [])
                        is_cache_empty = (tuner_scan_state.get("status") != "done" and not cached_items)
                    if is_cache_empty:
                        self._send_json(200, {"cache_empty": True, "total_matched": 0, "items": []})
                        return
                    sub_counts = {"all": 0, "land": 0, "air": 0, "behemoth_static": 0, "map": 0}
                    filtered = []
                    for it in cached_items:
                        if cat != "all" and it.get("category") != cat:
                            continue
                        if src_filter == "mod" and it.get("source") == "vanilla":
                            continue
                        if src_filter == "vanilla" and it.get("source") != "vanilla":
                            continue
                        if q_raw:
                            lbl_cn = it.get("label", "").lower()
                            lbl_tw = (it.get("label_tw") or "").lower()
                            lbl_en = (it.get("label_en") or "").lower()
                            comp_hit = any(
                                q_raw in str(c.get("asset") or "").lower()
                                or q_raw in str(c.get("label") or "").lower()
                                for c in (it.get("companion_assets") or [])
                            )
                            if (
                                not comp_hit
                                and q_raw not in it.get("asset", "").lower()
                                and q_raw not in lbl_cn
                                and q_cn not in lbl_cn
                                and q_raw not in lbl_tw
                                and q_raw not in lbl_en
                                and q_raw not in (it.get("role_desc") or "").lower()
                                and q_cn not in (it.get("role_desc") or "").lower()
                                and q_raw not in (it.get("role_desc_en") or "").lower()
                                and q_raw not in (it.get("source_mod") or "").lower()
                            ):
                                continue
                        if cat == "maps_vehicles":
                            sg = str(it.get("sub_group") or "vehicle_other")
                            sub_counts["all"] += 1
                            if sg in sub_counts:
                                sub_counts[sg] += 1
                            if sub_group != "all" and sg != sub_group:
                                continue
                        filtered.append(it)
                    lbl_key = "label_en" if lang == "en" else ("label_tw" if lang == "zh_tw" else "label")
                    if sort_by == "name_asc":
                        filtered.sort(key=lambda x: ((x.get(lbl_key) or x.get("label", "")).lower(), x.get("asset", "").lower()))
                    elif sort_by == "name_desc":
                        filtered.sort(key=lambda x: ((x.get(lbl_key) or x.get("label", "")).lower(), x.get("asset", "").lower()), reverse=True)
                    elif sort_by == "mod_name":
                        filtered.sort(key=lambda x: (0 if x.get("source") != "vanilla" else 1, (x.get("source_mod") or "").lower(), (x.get(lbl_key) or x.get("label", "")).lower()))
                    elif sort_by == "role":
                        def _role_rank(it: dict) -> int:
                            lbl = it.get("label", "")
                            rd = it.get("role_desc", "")
                            if lbl.startswith("弹药 ·") or "弹体初速" in rd:
                                return 2
                            if "后座" in lbl or "后坐力" in rd:
                                return 1
                            return 0
                        filtered.sort(key=lambda x: (_role_rank(x), 0 if x.get("source") != "vanilla" else 1, (x.get(lbl_key) or x.get("label", "")).lower()))
                    out_items = []
                    for it in filtered[:limit]:
                        row = dict(it)
                        if lang == "en":
                            if row.get("label_en"):
                                row["label"] = row["label_en"]
                            if row.get("role_desc_en"):
                                row["role_desc"] = row["role_desc_en"]
                        elif lang == "zh_tw" and row.get("label_tw"):
                            row["label"] = row["label_tw"]
                        out_items.append(row)
                    self._send_json(200, {"total_matched": len(filtered), "items": out_items, "sub_counts": sub_counts})
                    return

                if path == "/api/tuner/assets":
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    include_base = bool(body.get("include_base", True))
                    mod_paths = [str(x).strip() for x in (body.get("mod_paths") or []) if str(x).strip()]
                    single_mp = str(body.get("mod_path") or "").strip()
                    if single_mp and single_mp not in mod_paths:
                        mod_paths.append(single_mp)
                    res = split_mod.list_tunable_assets_combined(
                        base_dir=Path(raw_base_dir) if raw_base_dir else None,
                        mod_paths=mod_paths,
                        include_base=include_base,
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/tuner/inspect":
                    asset = str(body.get("asset") or "").strip()
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    mod_paths = [str(x).strip() for x in (body.get("mod_paths") or []) if str(x).strip()]
                    single_mp = str(body.get("mod_path") or "").strip()
                    if single_mp and single_mp not in mod_paths:
                        mod_paths.append(single_mp)
                    if not asset:
                        self._send_json(400, {"error": "缺少 asset"})
                        return
                    companion_assets = body.get("companion_assets")
                    if not isinstance(companion_assets, list):
                        with tuner_scan_lock:
                            cached_items = list(tuner_scan_state.get("items") or [])
                        low_a = asset.lower()
                        for it in cached_items:
                            if str(it.get("asset") or "").lower() == low_a:
                                companion_assets = it.get("companion_assets") or []
                                break
                    try:
                        info = split_mod.inspect_combined_ebx_params(
                            asset,
                            base_dir=Path(raw_base_dir) if raw_base_dir else None,
                            mod_paths=mod_paths,
                            include_all_scalars=True,
                            companion_assets=companion_assets or None,
                        )
                    except FileNotFoundError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    self._send_json(200, info)
                    return

                if path == "/api/tuner/batch_shake":
                    raw_p = str(body.get("mod_path") or "").strip()
                    if not raw_p or not Path(raw_p).is_file():
                        self._send_json(404, {"error": f"请先在上方指定一个 .fbmod 文件再运行批量防晃：{raw_p}"})
                        return
                    res = split_mod.batch_dampen_high_rof_shake_in_fbmod(
                        Path(raw_p),
                        rof_threshold=float(body.get("rof_threshold", 600.0)),
                        target_shake=float(body.get("target_shake", 0.5)),
                        only_custom_optics=bool(body.get("only_custom_optics", False)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/tuner/batch_filter":
                    from split_mod_core.param_tuner import batch_filter_weapons
                    with tuner_scan_lock:
                        cached_items = list(tuner_scan_state.get("items") or [])
                    if not cached_items:
                        self._send_json(200, {"cache_empty": True, "items": [], "count": 0})
                        return
                    raw_min = body.get("min_rof")
                    raw_max = body.get("max_rof")
                    min_rof = float(raw_min) if raw_min not in (None, "") else None
                    max_rof = float(raw_max) if raw_max not in (None, "") else None
                    matched = batch_filter_weapons(
                        cached_items,
                        base_dir=str(body.get("base_dir") or "").strip() or None,
                        mod_paths=[str(x).strip() for x in (body.get("mod_paths") or []) if str(x).strip()],
                        min_rof=min_rof,
                        max_rof=max_rof,
                        source=str(body.get("source") or "all").strip().lower(),
                        keyword=str(body.get("keyword") or "").strip(),
                        lang=str(body.get("lang") or "zh_cn").strip().lower(),
                    )
                    self._send_json(200, {"items": matched, "count": len(matched)})
                    return

                if path == "/api/tuner/batch_apply_param":
                    from split_mod_core.param_tuner import batch_build_field_patches
                    assets = [str(x).strip() for x in (body.get("assets") or []) if str(x).strip()]
                    if not assets:
                        self._send_json(400, {"error": "请先筛选并勾选至少 1 把武器"})
                        return
                    fp_req = str(body.get("field_path") or "").strip()
                    # If batch-modifying recoil/dispersion/sway, also include folded gunsway companions for each selected weapon
                    if any(k in fp_req.lower() for k in ("recoil", "dispersion", "sway", "deviation", "basevalue", "decreasepersecond", "increasepershot")):
                        with tuner_scan_lock:
                            cached_items = list(tuner_scan_state.get("items") or [])
                        comp_by_parent = {
                            str(it.get("asset") or "").lower(): [
                                str(c.get("asset") or "")
                                for c in (it.get("companion_assets") or [])
                                if c.get("kind") == "gunsway" and c.get("asset")
                            ]
                            for it in cached_items
                        }
                        expanded_assets: list[str] = []
                        seen_a: set[str] = set()
                        for a in assets:
                            if a.lower() not in seen_a:
                                seen_a.add(a.lower())
                                expanded_assets.append(a)
                            for ca in comp_by_parent.get(a.lower(), []):
                                if ca.lower() not in seen_a:
                                    seen_a.add(ca.lower())
                                    expanded_assets.append(ca)
                        assets = expanded_assets
                    res = batch_build_field_patches(
                        assets,
                        base_dir=str(body.get("base_dir") or "").strip() or None,
                        mod_paths=[str(x).strip() for x in (body.get("mod_paths") or []) if str(x).strip()],
                        field_path=fp_req,
                        op=str(body.get("op") or "set").strip().lower(),
                        value=float(body.get("value", 0.5)),
                        only_ads=bool(body.get("only_ads", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/tuner/apply":
                    mode = str(body.get("mode") or "export").strip().lower()
                    patches = body.get("asset_patches")
                    if not isinstance(patches, dict):
                        self._send_json(400, {"error": "缺少有效的 asset_patches"})
                        return
                    if mode == "inplace":
                        raw_p = str(body.get("mod_path") or "").strip()
                        out_p = str(body.get("output_path") or raw_p).strip()
                        if not raw_p or not Path(raw_p).is_file():
                            self._send_json(400, {"error": "原位写回缺少有效的 mod_path"})
                            return
                        res = split_mod.patch_fbmod_params(
                            Path(raw_p),
                            Path(out_p),
                            patches,
                            make_backup=bool(body.get("make_backup", True)),
                        )
                    else:
                        out_p = str(body.get("output_path") or "").strip()
                        raw_base_dir = str(body.get("base_dir") or "").strip()
                        mod_paths = [str(x).strip() for x in (body.get("mod_paths") or []) if str(x).strip()]
                        if not out_p:
                            self._send_json(400, {"error": "缺少 output_path"})
                            return
                        res = split_mod.export_tuned_fbmod(
                            Path(out_p),
                            patches,
                            base_dir=Path(raw_base_dir) if raw_base_dir else None,
                            mod_paths=mod_paths,
                            mod_title=str(body.get("mod_title") or "BF1 Param Tune"),
                        )
                    if not res.get("ok"):
                        self._send_json(400, {"error": res.get("error", "写回失败"), "warnings": res.get("warnings", [])})
                        return
                    self._send_json(200, res)
                    return

                if path == "/api/vehicle/analyze":
                    raw_p = str(body.get("path") or "").strip()
                    if not raw_p or not Path(raw_p).is_file():
                        self._send_json(404, {"error": f"未找到载具 Mod 文件：{raw_p}"})
                        return
                    mod_p = Path(raw_p)
                    if mod_p.suffix.casefold() != ".fbmod":
                        self._send_json(400, {"error": "载具转独立包目前仅支持 .fbmod 文件"})
                        return
                    reader = split_mod.FbmodReader(mod_p)
                    rel = split_mod.VehicleRelocator()
                    subgraphs = rel.analyze(reader, fast_scan=True)
                    faction_info = _detect_mod_factions(reader, subgraphs=subgraphs, kind="vehicle")
                    arch_factions: dict[str, list[dict[str, object]]] = {}
                    for sg in subgraphs:
                        a = sg.archetype or "generic_vehicle"
                        vk = sg.vehicle_key.lower()
                        if "_" in vk:
                            pref = vk.split("_", 1)[0]
                            lst = arch_factions.setdefault(a, [])
                            if not any(x["code"] == pref for x in lst):
                                lst.append(_faction_entry(pref))
                    raw_title = (reader.details[0] if getattr(reader, "details", None) else "") or mod_p.stem
                    slugs = _build_suggested_slugs(mod_p.stem, [sg.vehicle_key for sg in subgraphs], "standalone_veh")
                    vehicles = []
                    for sg, s_slug in zip(subgraphs, slugs):
                        s_title = f"{raw_title} ({sg.vehicle_key} Standalone)" if len(subgraphs) > 1 else f"{raw_title} (Standalone)"
                        sg_factions = list(arch_factions.get(sg.archetype or "generic_vehicle", []))
                        for fe in faction_info["detected_factions"]:
                            if not any(x["code"] == fe["code"] for x in sg_factions):
                                sg_factions.append(fe)
                        vehicles.append({
                            "vehicle_key": sg.vehicle_key,
                            "archetype": sg.archetype,
                            "blueprint_name": sg.blueprint_name,
                            "bundle_name": sg.bundle_name,
                            "ebx_count": len(sg.ebx_records),
                            "res_count": len(sg.res_records),
                            "chunk_count": len(sg.chunk_records),
                            "shared_non_relocated": list(sg.shared_non_relocated),
                            "warnings": list(sg.warnings),
                            "suggested_slug": s_slug,
                            "suggested_title": s_title,
                            "detected_factions": sg_factions,
                        })
                    self._send_json(200, {
                        "ok": True,
                        "path": str(mod_p),
                        "filename": mod_p.name,
                        "title": raw_title,
                        "vehicles": vehicles,
                        **faction_info,
                    })
                    return

                if path == "/api/vehicle/relocate":
                    raw_p = str(body.get("path") or "").strip()
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    raw_out_dir = str(body.get("out_dir") or "").strip()
                    targets = body.get("targets") or []
                    if not raw_p or not Path(raw_p).is_file():
                        self._send_json(404, {"error": f"未找到载具 Mod 文件：{raw_p}"})
                        return
                    if not raw_base_dir or not raw_out_dir:
                        self._send_json(400, {"error": "请先在「环境依赖设置」配置原版资产对照缓存目录和输出保存目录"})
                        return
                    if not isinstance(targets, list) or not targets:
                        self._send_json(400, {"error": "请至少勾选 1 辆要转独立包的载具"})
                        return
                    mod_p = Path(raw_p)
                    base_dir = Path(raw_base_dir)
                    veh_out_dir = Path(raw_out_dir) / "StandaloneVehicles"
                    namespace = str(body.get("namespace") or "gameplay/vehicles/standalone").strip() or "gameplay/vehicles/standalone"
                    combine_pack = bool(body.get("combine_pack", True))
                    pack_name_raw = str(body.get("pack_name") or "").strip()
                    seen_slugs: set[str] = set()
                    dup_slugs: list[str] = []
                    for t in targets:
                        sl = re.sub(r"[^a-z0-9_]+", "_", str(t.get("new_slug") or f"{t.get('vehicle_key')}_standalone").strip().lower()).strip("_")
                        if sl in seen_slugs and sl not in dup_slugs:
                            dup_slugs.append(sl)
                        seen_slugs.add(sl)
                    if dup_slugs:
                        self._send_json(400, {"error": f"存在重复的新独立代号：{', '.join(dup_slugs)}，请修改为互不相同的代号后再导出"})
                        return
                    if not job.start(f"开始载具转新增 Mod：{mod_p.name}（共 {len(targets)} 辆{'，合并单包' if combine_pack and len(targets) > 1 else ''}）"):
                        self._send_json(409, {"error": "已有任务正在运行"})
                        return
                    run_id, cancel_ev = job.current_run()

                    def _run_vehicle_relocate() -> None:
                        def _check_cancel() -> None:
                            if cancel_ev.is_set():
                                raise JobCancelled()

                        def _emit(msg: str) -> None:
                            _check_cancel()
                            job.log(msg, run_id=run_id)

                        try:
                            _emit(f"正在读取源包：{mod_p.name} ...")
                            reader = split_mod.FbmodReader(mod_p)
                            rel = split_mod.VehicleRelocator()
                            mounter = split_mod.VehicleRegistryMounter()
                            req_vkeys = {
                                str(t.get("vehicle_key") or "").strip().lower()
                                for t in targets
                                if str(t.get("vehicle_key") or "").strip()
                            }
                            subgraphs = rel.analyze(reader, target_keys=req_vkeys or None)
                            sg_by_key = {sg.vehicle_key.lower(): sg for sg in subgraphs}
                            mod_finfo = _detect_mod_factions(reader, subgraphs=subgraphs, kind="vehicle")
                            fallback_f = [x["code"] for x in mod_finfo["detected_factions"]]
                            veh_out_dir.mkdir(parents=True, exist_ok=True)
                            outputs = []
                            relocated_batch = []
                            prepared_veh: list[dict] = []
                            for idx, t in enumerate(targets, 1):
                                _check_cancel()
                                vkey = str(t.get("vehicle_key") or "").strip().lower()
                                sg = sg_by_key.get(vkey)
                                if sg is None:
                                    _emit(f"[{idx}/{len(targets)}] 跳过未知载具键：{vkey}")
                                    continue
                                new_slug = str(t.get("new_slug") or f"{vkey}_standalone").strip()
                                title = str(t.get("title") or "").strip()
                                fac_mode, fac_targets = _normalize_target_factions(
                                    str(t.get("faction_mode") or "follow_mod"),
                                    t.get("target_factions"),
                                    fallback_f,
                                )
                                prepared_veh.append({
                                    "order": idx,
                                    "sg": sg,
                                    "new_slug": new_slug,
                                    "title": title,
                                    "faction_mode": fac_mode,
                                    "target_factions": fac_targets,
                                })

                            if len(prepared_veh) >= 2:
                                from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
                                from split_mod_core.vehicle_relocator import _relocate_vehicle_worker

                                workers = min(8, os.cpu_count() or 4, len(prepared_veh))
                                use_proc = len(prepared_veh) >= 3
                                _emit(f"正在并行重定位 {len(prepared_veh)} 辆载具（{workers} {'进程' if use_proc else '线程'}）...")
                                done_map: dict[int, dict] = {}
                                done_cnt = 0
                                try:
                                    if use_proc:
                                        with ProcessPoolExecutor(max_workers=workers) as ex:
                                            futs = {
                                                ex.submit(_relocate_vehicle_worker, (str(mod_p), it["sg"], it["new_slug"], namespace)): it
                                                for it in prepared_veh
                                            }
                                            for fut in as_completed(futs):
                                                _check_cancel()
                                                it = futs[fut]
                                                plan, res = fut.result()
                                                done_cnt += 1
                                                sg = it["sg"]
                                                _emit(f"[{done_cnt}/{len(prepared_veh)}] 已重定位 {sg.vehicle_key} -> {it['new_slug']}（EBX={len(sg.ebx_records)}, RES={len(sg.res_records)}, Chunk={len(sg.chunk_records)}）")
                                                done_map[it["order"]] = {
                                                    "sg": sg,
                                                    "plan": plan,
                                                    "result": res,
                                                    "title": it["title"],
                                                    "faction_mode": it["faction_mode"],
                                                    "target_factions": it["target_factions"],
                                                }
                                    else:
                                        raise RuntimeError("use_thread")
                                except JobCancelled:
                                    raise
                                except Exception:
                                    done_map.clear()
                                    done_cnt = 0
                                    def _veh_t(it: dict) -> tuple:
                                        pl = rel.build_plan(reader, it["sg"], it["new_slug"], namespace=namespace)
                                        rs = rel.relocate(reader, it["sg"], pl)
                                        return pl, rs
                                    with ThreadPoolExecutor(max_workers=workers) as ex:
                                        futs = {ex.submit(_veh_t, it): it for it in prepared_veh}
                                        for fut in as_completed(futs):
                                            _check_cancel()
                                            it = futs[fut]
                                            plan, res = fut.result()
                                            done_cnt += 1
                                            sg = it["sg"]
                                            _emit(f"[{done_cnt}/{len(prepared_veh)}] 已重定位 {sg.vehicle_key} -> {it['new_slug']}（EBX={len(sg.ebx_records)}, RES={len(sg.res_records)}, Chunk={len(sg.chunk_records)}）")
                                            done_map[it["order"]] = {
                                                "sg": sg,
                                                "plan": plan,
                                                "result": res,
                                                "title": it["title"],
                                                "faction_mode": it["faction_mode"],
                                                "target_factions": it["target_factions"],
                                            }
                                relocated_batch = [done_map[it["order"]] for it in prepared_veh]
                            else:
                                for it in prepared_veh:
                                    _check_cancel()
                                    sg = it["sg"]
                                    _emit(f"[1/1] 正在重定位 {sg.vehicle_key} -> {it['new_slug']}（阵营策略={it['faction_mode']}: {','.join(it['target_factions'])}，EBX={len(sg.ebx_records)}, RES={len(sg.res_records)}, Chunk={len(sg.chunk_records)}）...")
                                    plan = rel.build_plan(reader, sg, it["new_slug"], namespace=namespace)
                                    res = rel.relocate(reader, sg, plan)
                                    _check_cancel()
                                    relocated_batch.append({
                                        "sg": sg,
                                        "plan": plan,
                                        "result": res,
                                        "title": it["title"],
                                        "faction_mode": it["faction_mode"],
                                        "target_factions": it["target_factions"],
                                    })

                            if combine_pack and len(relocated_batch) > 1:
                                raw_mod_title = (reader.details[0] if getattr(reader, "details", None) else "") or mod_p.stem
                                pack_slug = re.sub(r"[^a-z0-9_]+", "_", (pack_name_raw or f"{mod_p.stem}_vehicles_pack").lower()).strip("_") or "combined_vehicles"
                                out_file = veh_out_dir / f"{pack_slug}.fbmod"
                                pack_title = pack_name_raw or f"{raw_mod_title} (Standalone Pack x{len(relocated_batch)})"
                                _emit(f"正在合并 {len(relocated_batch)} 辆新增载具到单个 Mod：{out_file.name} ...")
                                info = mounter.write_combined_fbmod(
                                    relocated_batch,
                                    out_file,
                                    base_dir=base_dir,
                                    pack_slug=pack_slug,
                                    title=pack_title,
                                    version="1.0",
                                )
                                mounted_cols = info.get("mounted_collections") or []
                                custom_unm = info.get("unmounted_custom_factions") or []
                                hook_name = ""
                                if custom_unm:
                                    hook_path = _write_spawn_hook_sidecar(out_file, {
                                        "kind": "vehicle_pack",
                                        "source_mod": mod_p.name,
                                        "items": [
                                            {
                                                "vehicle_key": it["sg"].vehicle_key,
                                                "new_slug": it["plan"].new_slug,
                                                "faction_mode": it["faction_mode"],
                                                "target_factions": it["target_factions"],
                                            }
                                            for it in relocated_batch
                                        ],
                                        "mounted_collections": mounted_cols,
                                        "unmounted_custom_factions": custom_unm,
                                        "note": "原版载具池已通过 TableHandler 自动追加；以下第三方自定义阵营请交给 AI 识别对应 Mod 后补充挂载。",
                                    })
                                    hook_name = hook_path.name
                                _emit(
                                    f"  已生成合并包：{out_file.name}（含 {len(relocated_batch)} 辆载具，{info['records']} 条记录，{info['bytes'] / (1024 * 1024):.2f} MB，"
                                    f"自动挂载集合={len(mounted_cols)} 处，审计={'通过' if info['audit_passed'] else '异常'}）"
                                )
                                outputs.append({
                                    "combined": True,
                                    "item_count": len(relocated_batch),
                                    "vehicle_key": ", ".join(it["sg"].vehicle_key for it in relocated_batch),
                                    "new_slug": ", ".join(it["plan"].new_slug for it in relocated_batch),
                                    "filename": out_file.name,
                                    "output": str(out_file),
                                    "records": info["records"],
                                    "bytes": info["bytes"],
                                    "bundle_name": info["bundle_name"],
                                    "blueprint_bundle_synthesized": info["blueprint_bundle_synthesized"],
                                    "audit_passed": info["audit_passed"],
                                    "shuffled_ebx": info["shuffled_ebx"],
                                    "mounted_collections": mounted_cols,
                                    "unmounted_custom_factions": custom_unm,
                                    "spawn_hook_file": hook_name,
                                })
                            else:
                                for it in relocated_batch:
                                    sg = it["sg"]
                                    plan = it["plan"]
                                    res = it["result"]
                                    title = it["title"]
                                    fac_mode = it["faction_mode"]
                                    fac_targets = it["target_factions"]
                                    out_file = veh_out_dir / f"{plan.new_slug}.fbmod"
                                    info = mounter.write_standalone_fbmod(
                                        res,
                                        out_file,
                                        base_dir=base_dir,
                                        faction_mode=fac_mode,
                                        target_factions=fac_targets,
                                        title=title or f"Standalone Vehicle - {plan.new_slug}",
                                        version="1.0",
                                    )
                                    mounted_cols = info.get("mounted_collections") or []
                                    custom_unm = info.get("unmounted_custom_factions") or []
                                    hook_name = ""
                                    if custom_unm:
                                        hook_path = _write_spawn_hook_sidecar(out_file, {
                                            "kind": "vehicle",
                                            "source_mod": mod_p.name,
                                            "vehicle_key": sg.vehicle_key,
                                            "new_slug": plan.new_slug,
                                            "bundle_name": info["bundle_name"],
                                            "faction_mode": fac_mode,
                                            "target_factions": fac_targets,
                                            "mounted_collections": mounted_cols,
                                            "unmounted_custom_factions": custom_unm,
                                            "note": "原版载具池已通过 TableHandler 自动追加；以下第三方自定义阵营请交给 AI 识别对应 Mod 后补充挂载。",
                                        })
                                        hook_name = hook_path.name
                                    _emit(
                                        f"  已生成：{out_file.name}（{info['records']} 条记录，{info['bytes'] / (1024 * 1024):.2f} MB，"
                                        f"BlueprintBundle={'已合成' if info['blueprint_bundle_synthesized'] else '未合成'}，"
                                        f"自动挂载集合={len(mounted_cols)} 处，"
                                        f"审计={'通过' if info['audit_passed'] else '异常'}）"
                                    )
                                    outputs.append({
                                        "vehicle_key": sg.vehicle_key,
                                        "new_slug": plan.new_slug,
                                        "filename": out_file.name,
                                        "output": str(out_file),
                                        "records": info["records"],
                                        "bytes": info["bytes"],
                                        "bundle_name": info["bundle_name"],
                                        "blueprint_bundle_synthesized": info["blueprint_bundle_synthesized"],
                                        "audit_passed": info["audit_passed"],
                                        "shuffled_ebx": info["shuffled_ebx"],
                                        "faction_mode": fac_mode,
                                        "target_factions": fac_targets,
                                        "mounted_collections": mounted_cols,
                                        "unmounted_custom_factions": custom_unm,
                                        "spawn_hook_file": hook_name,
                                    })
                            job.finish({
                                "action": "vehicle_relocate",
                                "out_dir": str(veh_out_dir),
                                "outputs": outputs,
                            }, run_id=run_id)
                        except JobCancelled:
                            job.mark_stopped(run_id=run_id)
                        except Exception as exc:
                            if cancel_ev.is_set():
                                job.mark_stopped(run_id=run_id)
                            else:
                                job.fail(str(exc), run_id=run_id)

                    threading.Thread(target=_run_vehicle_relocate, daemon=True).start()
                    self._send_json(202, {"status": "started"})
                    return

                if path == "/api/skin/analyze":
                    raw_p = str(body.get("path") or "").strip()
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    if not raw_p or not Path(raw_p).is_file():
                        self._send_json(404, {"error": f"未找到 Mod 文件：{raw_p}"})
                        return
                    if not raw_base_dir or not Path(raw_base_dir).is_dir():
                        self._send_json(400, {"error": "请先在「环境依赖设置」配置原版资产对照缓存目录（BF1Resource）"})
                        return
                    mod_p = Path(raw_p)
                    if mod_p.suffix.casefold() != ".fbmod":
                        self._send_json(400, {"error": "皮肤转新增目前仅支持 .fbmod 文件"})
                        return
                    from split_mod_core.skin_relocator import SkinRelocator, make_skin_slug
                    reader = split_mod.FbmodReader(mod_p)
                    an = SkinRelocator.analyze(reader, Path(raw_base_dir))
                    out = an.to_dict()
                    for c in out.get("candidates", []):
                        c["suggested_slug"] = make_skin_slug(mod_p.stem, c["weapon_key"])
                        c["suggested_display_name"] = (an.mod_title or mod_p.stem).strip()
                    out["ok"] = True
                    out["path"] = str(mod_p)
                    out["filename"] = mod_p.name
                    self._send_json(200, out)
                    return

                if path == "/api/skin/relocate":
                    raw_p = str(body.get("path") or "").strip()
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    raw_out_dir = str(body.get("out_dir") or "").strip()
                    targets = body.get("targets") or []
                    if not raw_p or not Path(raw_p).is_file():
                        self._send_json(404, {"error": f"未找到 Mod 文件：{raw_p}"})
                        return
                    if not raw_base_dir or not Path(raw_base_dir).is_dir():
                        self._send_json(400, {"error": "请先在「环境依赖设置」配置原版资产对照缓存目录（BF1Resource）"})
                        return
                    if not raw_out_dir:
                        self._send_json(400, {"error": "请先在「环境依赖设置」配置输出保存目录"})
                        return
                    if not isinstance(targets, list) or not targets:
                        self._send_json(400, {"error": "请至少勾选 1 把要转为新增皮肤的武器"})
                        return
                    from split_mod_core.skin_relocator import SkinRelocator, make_skin_slug, write_standalone_skin_fbmod
                    mod_p = Path(raw_p)
                    base_d = Path(raw_base_dir)
                    out_d = Path(raw_out_dir) / "Standalone_Skins"
                    reader = split_mod.FbmodReader(mod_p)
                    an = SkinRelocator.analyze(reader, base_d)
                    cand_by_wk = {c.weapon_key: c for c in an.candidates}
                    results = []
                    warnings_all = []
                    for t in targets:
                        wk = str(t.get("weapon_key") or "").strip().lower()
                        cand = cand_by_wk.get(wk)
                        if cand is None or not cand.can_convert:
                            continue
                        slug = str(t.get("skin_slug") or "").strip() or make_skin_slug(mod_p.stem, wk)
                        dname = str(t.get("display_name") or "").strip() or (an.mod_title or mod_p.stem)
                        rarity = int(t.get("rarity", 3) or 3)
                        sres = SkinRelocator.relocate(
                            reader,
                            base_d,
                            candidate=cand,
                            skin_slug=slug,
                            display_name=dname,
                            rarity=rarity,
                        )
                        results.append(sres)
                        warnings_all.extend(sres.warnings)
                    if not results:
                        self._send_json(400, {"error": "所选武器均无法转为新增皮肤（请检查原版基准是否齐全）"})
                        return
                    fname = f"Skin_{results[0].skin_slug}.fbmod" if len(results) == 1 else f"Skins_{mod_p.stem}.fbmod"
                    safe_fname = re.sub(r'[\\/:*?"<>|]+', "_", fname)
                    dest = out_d / safe_fname
                    info = write_standalone_skin_fbmod(
                        results,
                        base_d,
                        dest,
                        title=str(body.get("title") or "").strip() or f"Skin - {results[0].skin_slug}",
                    )
                    info["ok"] = True
                    info["warnings"] = list(dict.fromkeys(warnings_all))
                    self._send_json(200, info)
                    return

                if path == "/api/weapon/analyze":
                    raw_p = str(body.get("path") or "").strip()
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    if not raw_p or not Path(raw_p).is_file():
                        self._send_json(404, {"error": f"未找到武器 Mod 文件：{raw_p}"})
                        return
                    mod_p = Path(raw_p)
                    if mod_p.suffix.casefold() != ".fbmod":
                        self._send_json(400, {"error": "武器转独立包目前仅支持 .fbmod 文件"})
                        return
                    base_d = Path(raw_base_dir) if raw_base_dir and Path(raw_base_dir).is_dir() else None
                    reader = split_mod.FbmodReader(mod_p)
                    rel = split_mod.WeaponRelocator()
                    subgraphs = rel.analyze(reader, fast_scan=True)
                    res_only_weapons = rel.detect_res_only_mesh_weapons(
                        reader,
                        existing_prefixes=[sg.root_prefix for sg in subgraphs],
                    )
                    faction_info = _detect_mod_factions(reader, subgraphs=subgraphs, kind="weapon")
                    raw_title = (reader.details[0] if getattr(reader, "details", None) else "") or mod_p.stem
                    all_keys = [sg.weapon_key for sg in subgraphs] + [rw["weapon_key"] for rw in res_only_weapons]
                    all_slugs = _build_suggested_slugs(mod_p.stem, all_keys, "standalone_wep")
                    slugs = all_slugs[: len(subgraphs)]
                    res_slugs = all_slugs[len(subgraphs) :]
                    weapons = []
                    for sg, s_slug in zip(subgraphs, slugs):
                        s_title = f"{raw_title} ({sg.weapon_key} Standalone)" if len(all_keys) > 1 else f"{raw_title} (Standalone)"
                        w_cls_info = _detect_weapon_classes(reader, sg.weapon_class)
                        weapons.append({
                            "mode": "relocate",
                            "weapon_key": sg.weapon_key,
                            "weapon_class": sg.weapon_class,
                            "root_prefix": sg.root_prefix,
                            "blueprint_name": sg.blueprint_name,
                            "unlock_count": len(sg.unlock_names),
                            "ebx_count": len(sg.ebx_records),
                            "res_count": len(sg.res_records),
                            "chunk_count": len(sg.chunk_records),
                            "shared_non_relocated": list(sg.shared_non_relocated),
                            "warnings": list(sg.warnings),
                            "suggested_slug": s_slug,
                            "suggested_title": s_title,
                            "detected_factions": list(faction_info["detected_factions"]),
                            "detected_classes": list(w_cls_info["detected_classes"]),
                            "known_classes": list(w_cls_info["known_classes"]),
                        })
                    if res_only_weapons:
                        from split_mod_core.pure_res_weapon_cloner import (
                            detect_donor_weapon_kits,
                            list_donor_weapon_variants,
                        )
                        for rw, s_slug in zip(res_only_weapons, res_slugs):
                            wk = rw["weapon_key"]
                            wc = rw["weapon_class"]
                            rpref = rw["root_prefix"]
                            s_title = f"{raw_title} ({wk} Standalone)" if len(all_keys) > 1 else f"{raw_title} (Standalone)"
                            w_cls_info = _detect_weapon_classes(reader, wc)
                            variants = list_donor_weapon_variants(base_d, rpref, wk) if base_d is not None else []
                            def_var = next((v for v in variants if v["label"] != "DEFAULT"), None) or (variants[0] if variants else None)
                            donor_fac_entries = list(faction_info["detected_factions"])
                            donor_cls_entries = list(w_cls_info["detected_classes"])
                            if base_d is not None and def_var is not None:
                                d_facs, d_clss = detect_donor_weapon_kits(base_d, def_var["unlock_ebx"])
                                if d_facs:
                                    donor_fac_entries = [_faction_entry(c) for c in d_facs]
                                if d_clss:
                                    donor_cls_entries = [_class_entry(c) for c in d_clss]
                            weapons.append({
                                "mode": "pure_res_clone",
                                "requires_base_dir": base_d is None,
                                "can_convert": (base_d is not None) and bool(variants),
                                "weapon_key": wk,
                                "weapon_class": wc,
                                "root_prefix": rpref,
                                "blueprint_name": f"{rpref.rstrip('/')}/{wk}",
                                "unlock_count": len(variants),
                                "ebx_count": 0,
                                "res_count": int(rw.get("res_count", 0)),
                                "mesh_res_count": int(rw.get("mesh_res_count", 0)),
                                "texture_res_count": int(rw.get("texture_res_count", 0)),
                                "chunk_count": sum(1 for r_rec in reader.records if r_rec.get("kind") == "chunk"),
                                "shared_non_relocated": [],
                                "warnings": [] if base_d is not None else ["请先在「环境依赖设置」配置原版资产对照缓存目录，用于克隆原枪蓝图。"],
                                "variants": variants,
                                "default_donor_unlock_ebx": def_var["unlock_ebx"] if def_var else "",
                                "suggested_slug": s_slug,
                                "suggested_title": s_title,
                                "suggested_display_name": (raw_title or mod_p.stem).strip(),
                                "detected_factions": donor_fac_entries,
                                "detected_classes": donor_cls_entries,
                                "known_classes": list(w_cls_info["known_classes"]),
                            })
                    self._send_json(200, {
                        "ok": True,
                        "path": str(mod_p),
                        "filename": mod_p.name,
                        "title": raw_title,
                        "weapons": weapons,
                        "res_only_weapons": res_only_weapons,
                        **faction_info,
                    })
                    return

                if path == "/api/weapon/relocate":
                    raw_p = str(body.get("path") or "").strip()
                    raw_base_dir = str(body.get("base_dir") or "").strip()
                    raw_out_dir = str(body.get("out_dir") or "").strip()
                    targets = body.get("targets") or []
                    if not raw_p or not Path(raw_p).is_file():
                        self._send_json(404, {"error": f"未找到武器 Mod 文件：{raw_p}"})
                        return
                    if not raw_out_dir:
                        self._send_json(400, {"error": "请先在「环境依赖设置」配置输出保存目录"})
                        return
                    if not isinstance(targets, list) or not targets:
                        self._send_json(400, {"error": "请至少勾选 1 把要转独立包的武器"})
                        return
                    mod_p = Path(raw_p)
                    wep_base_dir = Path(raw_base_dir) if raw_base_dir and Path(raw_base_dir).is_dir() else None
                    has_pure_res_target = any(str(t.get("mode") or "").strip().lower() == "pure_res_clone" for t in targets)
                    if has_pure_res_target and wep_base_dir is None:
                        self._send_json(400, {"error": "纯 RES 改模转新增武器需要先在「环境依赖设置」配置原版资产对照缓存目录"})
                        return
                    wep_out_dir = Path(raw_out_dir) / "StandaloneWeapons"
                    namespace = str(body.get("namespace") or "gameplay/weapons/standalone").strip() or "gameplay/weapons/standalone"
                    combine_pack = bool(body.get("combine_pack", True))
                    pack_name_raw = str(body.get("pack_name") or "").strip()
                    seen_slugs: set[str] = set()
                    dup_slugs: list[str] = []
                    for t in targets:
                        sl = re.sub(r"[^a-z0-9_]+", "_", str(t.get("new_slug") or f"{t.get('weapon_key')}_standalone").strip().lower()).strip("_")
                        if sl in seen_slugs and sl not in dup_slugs:
                            dup_slugs.append(sl)
                        seen_slugs.add(sl)
                    if dup_slugs:
                        self._send_json(400, {"error": f"存在重复的新独立代号：{', '.join(dup_slugs)}，请修改为互不相同的代号后再导出"})
                        return
                    if not job.start(f"开始武器转新增 Mod：{mod_p.name}（共 {len(targets)} 把{'，合并单包' if combine_pack and len(targets) > 1 else ''}）"):
                        self._send_json(409, {"error": "已有任务正在运行"})
                        return
                    run_id, cancel_ev = job.current_run()

                    def _run_weapon_relocate() -> None:
                        def _check_cancel() -> None:
                            if cancel_ev.is_set():
                                raise JobCancelled()

                        def _emit(msg: str) -> None:
                            _check_cancel()
                            job.log(msg, run_id=run_id)

                        try:
                            _emit(f"正在读取源包：{mod_p.name} ...")
                            reader = split_mod.FbmodReader(mod_p)
                            rel = split_mod.WeaponRelocator()
                            mounter = split_mod.WeaponRegistryMounter()
                            standard_targets = [t for t in targets if str(t.get("mode") or "").strip().lower() != "pure_res_clone"]
                            pure_res_targets = [t for t in targets if str(t.get("mode") or "").strip().lower() == "pure_res_clone"]
                            req_prefixes = {
                                str(t.get("root_prefix") or "").strip().lower()
                                for t in standard_targets
                                if str(t.get("root_prefix") or "").strip()
                            }
                            subgraphs = rel.analyze(reader, target_prefixes=req_prefixes or None) if standard_targets else []
                            sg_by_prefix = {sg.root_prefix.lower(): sg for sg in subgraphs}
                            sg_by_key = {sg.weapon_key.lower(): sg for sg in subgraphs}
                            mod_finfo = _detect_mod_factions(reader, subgraphs=subgraphs, kind="weapon")
                            fallback_f = [x["code"] for x in mod_finfo["detected_factions"]]
                            wep_out_dir.mkdir(parents=True, exist_ok=True)
                            outputs = []
                            relocated_batch = []
                            prepared_wep: list[dict] = []
                            for idx, t in enumerate(standard_targets, 1):
                                _check_cancel()
                                rpref = str(t.get("root_prefix") or "").strip().lower()
                                wkey = str(t.get("weapon_key") or "").strip().lower()
                                sg = sg_by_prefix.get(rpref) or sg_by_key.get(wkey)
                                if sg is None:
                                    _emit(f"[{idx}/{len(targets)}] 跳过未知武器键：{wkey or rpref}")
                                    continue
                                new_slug = str(t.get("new_slug") or f"{sg.weapon_key}_standalone").strip()
                                title = str(t.get("title") or "").strip()
                                fac_mode, fac_targets = _normalize_target_factions(
                                    str(t.get("faction_mode") or "follow_mod"),
                                    t.get("target_factions"),
                                    fallback_f,
                                )
                                mod_cinfo = _detect_weapon_classes(reader, sg.weapon_class)
                                fallback_c = [x["code"] for x in mod_cinfo["detected_classes"]]
                                cls_mode, cls_targets = _normalize_target_factions(
                                    str(t.get("class_mode") or "follow_mod"),
                                    t.get("target_classes"),
                                    fallback_c,
                                )
                                prepared_wep.append({
                                    "order": idx,
                                    "sg": sg,
                                    "new_slug": new_slug,
                                    "title": title,
                                    "faction_mode": fac_mode,
                                    "target_factions": fac_targets,
                                    "class_mode": cls_mode,
                                    "target_classes": cls_targets,
                                })

                            if len(prepared_wep) >= 2:
                                from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
                                from split_mod_core.weapon_relocator import _relocate_weapon_worker

                                workers = min(8, os.cpu_count() or 4, len(prepared_wep))
                                use_proc = len(prepared_wep) >= 3
                                _emit(f"正在并行重定位 {len(prepared_wep)} 把武器（{workers} {'进程' if use_proc else '线程'}）...")
                                done_map: dict[int, dict] = {}
                                done_cnt = 0
                                try:
                                    if use_proc:
                                        with ProcessPoolExecutor(max_workers=workers) as ex:
                                            futs = {
                                                ex.submit(_relocate_weapon_worker, (str(mod_p), it["sg"], it["new_slug"], namespace)): it
                                                for it in prepared_wep
                                            }
                                            for fut in as_completed(futs):
                                                _check_cancel()
                                                it = futs[fut]
                                                plan, res = fut.result()
                                                done_cnt += 1
                                                sg = it["sg"]
                                                _emit(f"[{done_cnt}/{len(prepared_wep)}] 已重定位 {sg.weapon_key} -> {it['new_slug']}（EBX={len(sg.ebx_records)}, RES={len(sg.res_records)}, Chunk={len(sg.chunk_records)}）")
                                                done_map[it["order"]] = {
                                                    "sg": sg,
                                                    "plan": plan,
                                                    "result": res,
                                                    "title": it["title"],
                                                    "faction_mode": it["faction_mode"],
                                                    "target_factions": it["target_factions"],
                                                    "class_mode": it["class_mode"],
                                                    "target_classes": it["target_classes"],
                                                }
                                    else:
                                        raise RuntimeError("use_thread")
                                except JobCancelled:
                                    raise
                                except Exception:
                                    done_map.clear()
                                    done_cnt = 0
                                    def _wep_t(it: dict) -> tuple:
                                        pl = rel.build_plan(reader, it["sg"], it["new_slug"], namespace=namespace)
                                        rs = rel.relocate(reader, it["sg"], pl)
                                        return pl, rs
                                    with ThreadPoolExecutor(max_workers=workers) as ex:
                                        futs = {ex.submit(_wep_t, it): it for it in prepared_wep}
                                        for fut in as_completed(futs):
                                            _check_cancel()
                                            it = futs[fut]
                                            plan, res = fut.result()
                                            done_cnt += 1
                                            sg = it["sg"]
                                            _emit(f"[{done_cnt}/{len(prepared_wep)}] 已重定位 {sg.weapon_key} -> {it['new_slug']}（EBX={len(sg.ebx_records)}, RES={len(sg.res_records)}, Chunk={len(sg.chunk_records)}）")
                                            done_map[it["order"]] = {
                                                "sg": sg,
                                                "plan": plan,
                                                "result": res,
                                                "title": it["title"],
                                                "faction_mode": it["faction_mode"],
                                                "target_factions": it["target_factions"],
                                                "class_mode": it["class_mode"],
                                                "target_classes": it["target_classes"],
                                            }
                                relocated_batch = [done_map[it["order"]] for it in prepared_wep]
                            else:
                                for it in prepared_wep:
                                    _check_cancel()
                                    sg = it["sg"]
                                    _emit(f"[1/1] 正在重定位 {sg.weapon_key} -> {it['new_slug']}（阵营={it['faction_mode']}:{','.join(it['target_factions'])}，兵种={it['class_mode']}:{','.join(it['target_classes'])}，EBX={len(sg.ebx_records)}, RES={len(sg.res_records)}, Chunk={len(sg.chunk_records)}）...")
                                    plan = rel.build_plan(reader, sg, it["new_slug"], namespace=namespace)
                                    res = rel.relocate(reader, sg, plan)
                                    _check_cancel()
                                    relocated_batch.append({
                                        "sg": sg,
                                        "plan": plan,
                                        "result": res,
                                        "title": it["title"],
                                        "faction_mode": it["faction_mode"],
                                        "target_factions": it["target_factions"],
                                        "class_mode": it["class_mode"],
                                        "target_classes": it["target_classes"],
                                    })

                            if combine_pack and len(relocated_batch) > 1:
                                raw_mod_title = (reader.details[0] if getattr(reader, "details", None) else "") or mod_p.stem
                                pack_slug = re.sub(r"[^a-z0-9_]+", "_", (pack_name_raw or f"{mod_p.stem}_weapons_pack").lower()).strip("_") or "combined_weapons"
                                out_file = wep_out_dir / f"{pack_slug}.fbmod"
                                pack_title = pack_name_raw or f"{raw_mod_title} (Standalone Pack x{len(relocated_batch)})"
                                _emit(f"正在合并 {len(relocated_batch)} 把新增武器到单个 Mod：{out_file.name} ...")
                                info = mounter.write_combined_fbmod(
                                    relocated_batch,
                                    out_file,
                                    base_dir=wep_base_dir,
                                    pack_slug=pack_slug,
                                    title=pack_title,
                                    version="1.0",
                                )
                                mounted_kits = info.get("mounted_kits") or []
                                custom_unm_f = info.get("unmounted_custom_factions") or []
                                custom_unm_c = info.get("unmounted_custom_classes") or []
                                hook_name = ""
                                if custom_unm_f or custom_unm_c:
                                    hook_path = _write_spawn_hook_sidecar(out_file, {
                                        "kind": "weapon_pack",
                                        "source_mod": mod_p.name,
                                        "items": [
                                            {
                                                "weapon_key": it["sg"].weapon_key,
                                                "weapon_class": it["sg"].weapon_class,
                                                "new_slug": it["plan"].new_slug,
                                                "faction_mode": it["faction_mode"],
                                                "target_factions": it["target_factions"],
                                                "class_mode": it["class_mode"],
                                                "target_classes": it["target_classes"],
                                            }
                                            for it in relocated_batch
                                        ],
                                        "mounted_kits": mounted_kits,
                                        "unmounted_custom_factions": custom_unm_f,
                                        "unmounted_custom_classes": custom_unm_c,
                                        "note": "原版阵营/兵种配装池已通过 TableHandler 自动挂载；以下第三方自定义阵营或兵种请交给 AI 识别对应 Mod 后补充挂载。",
                                    })
                                    hook_name = hook_path.name
                                _emit(
                                    f"  已生成合并包：{out_file.name}（含 {len(relocated_batch)} 把武器，{info['records']} 条记录，{info['bytes'] / (1024 * 1024):.2f} MB，"
                                    f"自动挂载兵种表={len(mounted_kits)} 个，审计={'通过' if info['audit_passed'] else '异常'}）"
                                )
                                outputs.append({
                                    "combined": True,
                                    "item_count": len(relocated_batch),
                                    "weapon_key": ", ".join(it["sg"].weapon_key for it in relocated_batch),
                                    "new_slug": ", ".join(it["plan"].new_slug for it in relocated_batch),
                                    "mod_title": info.get("mod_title", ""),
                                    "filename": out_file.name,
                                    "output": str(out_file),
                                    "records": info["records"],
                                    "bytes": info["bytes"],
                                    "bundle_name": info["bundle_name"],
                                    "audit_passed": info["audit_passed"],
                                    "rid_odd_ok": info.get("rid_odd_ok", True),
                                    "audio_chunks_registered": info.get("audio_chunks_registered", 0),
                                    "streaming_chunks_preserved": info.get("streaming_chunks_preserved", 0),
                                    "shuffled_ebx": info["shuffled_ebx"],
                                    "mounted_kits": mounted_kits,
                                    "unmounted_custom_factions": custom_unm_f,
                                    "unmounted_custom_classes": custom_unm_c,
                                    "mount_skipped_reason": info.get("mount_skipped_reason", ""),
                                    "spawn_hook_file": hook_name,
                                })
                            else:
                                for it in relocated_batch:
                                    sg = it["sg"]
                                    plan = it["plan"]
                                    res = it["result"]
                                    title = it["title"]
                                    fac_mode = it["faction_mode"]
                                    fac_targets = it["target_factions"]
                                    cls_mode = it["class_mode"]
                                    cls_targets = it["target_classes"]
                                    out_file = wep_out_dir / f"{plan.new_slug}.fbmod"
                                    info = mounter.write_standalone_fbmod(
                                        res,
                                        out_file,
                                        base_dir=wep_base_dir,
                                        faction_mode=fac_mode,
                                        target_factions=fac_targets,
                                        class_mode=cls_mode,
                                        target_classes=cls_targets,
                                        title=title or f"Standalone Weapon - {plan.new_slug}",
                                        version="1.0",
                                    )
                                    mounted_kits = info.get("mounted_kits") or []
                                    custom_unm_f = info.get("unmounted_custom_factions") or []
                                    custom_unm_c = info.get("unmounted_custom_classes") or []
                                    hook_name = ""
                                    if custom_unm_f or custom_unm_c:
                                        hook_path = _write_spawn_hook_sidecar(out_file, {
                                            "kind": "weapon",
                                            "source_mod": mod_p.name,
                                            "weapon_key": sg.weapon_key,
                                            "weapon_class": sg.weapon_class,
                                            "new_slug": plan.new_slug,
                                            "bundle_name": info["bundle_name"],
                                            "faction_mode": fac_mode,
                                            "target_factions": fac_targets,
                                            "class_mode": cls_mode,
                                            "target_classes": cls_targets,
                                            "mounted_kits": mounted_kits,
                                            "unmounted_custom_factions": custom_unm_f,
                                            "unmounted_custom_classes": custom_unm_c,
                                            "note": "原版阵营/兵种配装池已通过 TableHandler 自动挂载；以下第三方自定义阵营或兵种请交给 AI 识别对应 Mod 后补充挂载。",
                                        })
                                        hook_name = hook_path.name
                                    _emit(
                                        f"  已生成：{out_file.name}（{info['records']} 条记录，{info['bytes'] / (1024 * 1024):.2f} MB，"
                                        f"自动挂载兵种表={len(mounted_kits)} 个，"
                                        f"审计={'通过' if info['audit_passed'] else '异常'}，"
                                        f"音频Chunk注册={info.get('audio_chunks_registered', 0)}）"
                                    )
                                    outputs.append({
                                        "weapon_key": sg.weapon_key,
                                        "weapon_class": sg.weapon_class,
                                        "new_slug": plan.new_slug,
                                        "mod_title": info.get("mod_title", ""),
                                        "filename": out_file.name,
                                        "output": str(out_file),
                                        "records": info["records"],
                                        "bytes": info["bytes"],
                                        "bundle_name": info["bundle_name"],
                                        "audit_passed": info["audit_passed"],
                                        "rid_odd_ok": info.get("rid_odd_ok", True),
                                        "audio_chunks_registered": info.get("audio_chunks_registered", 0),
                                        "streaming_chunks_preserved": info.get("streaming_chunks_preserved", 0),
                                        "shuffled_ebx": info["shuffled_ebx"],
                                        "faction_mode": fac_mode,
                                        "target_factions": fac_targets,
                                        "class_mode": cls_mode,
                                        "target_classes": cls_targets,
                                        "mounted_kits": mounted_kits,
                                        "unmounted_custom_factions": custom_unm_f,
                                        "unmounted_custom_classes": custom_unm_c,
                                        "mount_skipped_reason": info.get("mount_skipped_reason", ""),
                                        "spawn_hook_file": hook_name,
                                    })

                            if pure_res_targets and wep_base_dir is not None:
                                from split_mod_core.pure_res_weapon_cloner import (
                                    clone_pure_res_weapon,
                                    detect_donor_weapon_kits,
                                    write_pure_res_standalone_fbmod,
                                )
                                pure_res_batch: list[dict] = []
                                for pidx, t in enumerate(pure_res_targets, 1):
                                    _check_cancel()
                                    wkey = str(t.get("weapon_key") or "").strip().lower()
                                    wcls = str(t.get("weapon_class") or "").strip().lower()
                                    rpref = str(t.get("root_prefix") or "").strip().lower()
                                    new_slug = str(t.get("new_slug") or f"{wkey}_standalone").strip()
                                    title = str(t.get("title") or "").strip()
                                    dname = str(t.get("display_name") or "").strip() or title or new_slug
                                    donor_u = str(t.get("donor_unlock_ebx") or "").strip()
                                    _emit(f"[纯 RES {pidx}/{len(pure_res_targets)}] 正在从原版资产克隆 {wkey} 蓝图链 -> {new_slug} ...")
                                    cres = clone_pure_res_weapon(
                                        reader,
                                        wep_base_dir,
                                        weapon_key=wkey,
                                        weapon_class=wcls,
                                        root_prefix=rpref,
                                        new_slug=new_slug,
                                        display_name=dname,
                                        donor_unlock_ebx=donor_u,
                                        namespace=namespace,
                                    )
                                    d_facs, d_clss = detect_donor_weapon_kits(wep_base_dir, cres.donor_unlock_ebx)
                                    fac_mode, fac_targets = _normalize_target_factions(
                                        str(t.get("faction_mode") or "follow_mod"),
                                        t.get("target_factions"),
                                        d_facs or fallback_f,
                                    )
                                    cls_mode, cls_targets = _normalize_target_factions(
                                        str(t.get("class_mode") or "follow_mod"),
                                        t.get("target_classes"),
                                        d_clss or [x["code"] for x in _detect_weapon_classes(reader, wcls)["detected_classes"]],
                                    )
                                    pure_res_batch.append({
                                        "result": cres,
                                        "title": title,
                                        "faction_mode": fac_mode,
                                        "target_factions": fac_targets,
                                        "class_mode": cls_mode,
                                        "target_classes": cls_targets,
                                    })

                                if combine_pack and len(pure_res_batch) > 1:
                                    raw_mod_title = (reader.details[0] if getattr(reader, "details", None) else "") or mod_p.stem
                                    pack_slug = re.sub(r"[^a-z0-9_]+", "_", (pack_name_raw or f"{mod_p.stem}_weapons_pack").lower()).strip("_") or "combined_weapons"
                                    out_file = wep_out_dir / f"{pack_slug}.fbmod"
                                    pack_title = pack_name_raw or f"{raw_mod_title} (Standalone Pack x{len(pure_res_batch)})"
                                    info = write_pure_res_standalone_fbmod(
                                        pure_res_batch,
                                        out_file,
                                        base_dir=wep_base_dir,
                                        title=pack_title,
                                        version="1.0",
                                    )
                                    mounted_kits = info.get("mounted_kits") or []
                                    _emit(
                                        f"  已生成纯 RES 合并包：{out_file.name}（含 {len(pure_res_batch)} 把武器，{info['records']} 条记录，{info['bytes'] / (1024 * 1024):.2f} MB，"
                                        f"自动挂载兵种表={len(mounted_kits)} 个，审计={'通过' if info['audit_passed'] else '异常'}）"
                                    )
                                    outputs.append({
                                        "combined": True,
                                        "item_count": len(pure_res_batch),
                                        "weapon_key": ", ".join(it["result"].weapon_key for it in pure_res_batch),
                                        "new_slug": ", ".join(it["result"].new_slug for it in pure_res_batch),
                                        "mod_title": info.get("mod_title", ""),
                                        "filename": out_file.name,
                                        "output": str(out_file),
                                        "records": info["records"],
                                        "bytes": info["bytes"],
                                        "bundle_name": info["bundle_name"],
                                        "audit_passed": info["audit_passed"],
                                        "rid_odd_ok": info.get("rid_odd_ok", True),
                                        "audio_chunks_registered": 0,
                                        "streaming_chunks_preserved": info.get("streaming_chunks_preserved", 0),
                                        "shuffled_ebx": info["shuffled_ebx"],
                                        "mounted_kits": mounted_kits,
                                        "unmounted_custom_factions": info.get("unmounted_custom_factions") or [],
                                        "unmounted_custom_classes": info.get("unmounted_custom_classes") or [],
                                        "mount_skipped_reason": info.get("mount_skipped_reason", ""),
                                        "spawn_hook_file": "",
                                    })
                                else:
                                    for pit in pure_res_batch:
                                        cres = pit["result"]
                                        out_file = wep_out_dir / f"{cres.new_slug}.fbmod"
                                        info = write_pure_res_standalone_fbmod(
                                            [pit],
                                            out_file,
                                            base_dir=wep_base_dir,
                                            title=pit["title"] or f"Standalone Weapon - {cres.new_slug}",
                                            version="1.0",
                                        )
                                        mounted_kits = info.get("mounted_kits") or []
                                        _emit(
                                            f"  已生成（纯 RES 克隆原枪底座）：{out_file.name}（{info['records']} 条记录，{info['bytes'] / (1024 * 1024):.2f} MB，"
                                            f"自动挂载兵种表={len(mounted_kits)} 个，3P 皮肤 MVDB={cres.stats.get('mvdb_3p_entries', 0)} 条，审计={'通过' if info['audit_passed'] else '异常'}）"
                                        )
                                        outputs.append({
                                            "weapon_key": cres.weapon_key,
                                            "weapon_class": cres.weapon_class,
                                            "new_slug": cres.new_slug,
                                            "mod_title": info.get("mod_title", ""),
                                            "filename": out_file.name,
                                            "output": str(out_file),
                                            "records": info["records"],
                                            "bytes": info["bytes"],
                                            "bundle_name": info["bundle_name"],
                                            "audit_passed": info["audit_passed"],
                                            "rid_odd_ok": info.get("rid_odd_ok", True),
                                            "audio_chunks_registered": 0,
                                            "streaming_chunks_preserved": info.get("streaming_chunks_preserved", 0),
                                            "shuffled_ebx": info["shuffled_ebx"],
                                            "faction_mode": pit["faction_mode"],
                                            "target_factions": pit["target_factions"],
                                            "class_mode": pit["class_mode"],
                                            "target_classes": pit["target_classes"],
                                            "mounted_kits": mounted_kits,
                                            "unmounted_custom_factions": info.get("unmounted_custom_factions") or [],
                                            "unmounted_custom_classes": info.get("unmounted_custom_classes") or [],
                                            "mount_skipped_reason": info.get("mount_skipped_reason", ""),
                                            "spawn_hook_file": "",
                                        })
                            job.finish({
                                "action": "weapon_relocate",
                                "out_dir": str(wep_out_dir),
                                "outputs": outputs,
                            }, run_id=run_id)
                        except JobCancelled:
                            job.mark_stopped(run_id=run_id)
                        except Exception as exc:
                            if cancel_ev.is_set():
                                job.mark_stopped(run_id=run_id)
                            else:
                                job.fail(str(exc), run_id=run_id)

                    threading.Thread(target=_run_weapon_relocate, daemon=True).start()
                    self._send_json(202, {"status": "started"})
                    return

                if path == "/api/stop":
                    self._send_json(200, job.request_stop())
                    return

                if path == "/api/open_dir":
                    p = Path(body.get("path", ""))
                    if os.name == "nt" and p.exists():
                        os.startfile(str(p))  # type: ignore[attr-defined]
                    self._send_json(200, {"ok": True})
                    return

                self._send_json(404, {"error": "not found"})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

    return GuiHandler


def create_server(host: str = "127.0.0.1", port: int = 0) -> tuple[ThreadingHTTPServer, JobState]:
    job = JobState()
    server = ThreadingHTTPServer((host, port), make_handler(job))
    return server, job


def _pick_free_port(host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _watch_file_mtimes(watch_dir: Path | None = None) -> dict[str, int]:
    root = watch_dir or TOOLS_DIR
    result: dict[str, int] = {}
    if not root.is_dir():
        return result
    for p in root.rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        try:
            result[p.relative_to(root).as_posix()] = p.stat().st_mtime_ns
        except OSError:
            pass
    return result


def _wait_port_ready(host: str, port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _stop_child(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass


def _run_with_reload(host: str, port: int, no_browser: bool, poll_interval: float = 0.4) -> int:
    if port == 0:
        port = _pick_free_port(host)
    url = f"http://{host}:{port}/"
    print(f"本地 UI 已启动（热重载模式）：{url}", flush=True)
    print("修改 tools/*.py 后刷新网页即可生效，按 Ctrl+C 退出。", flush=True)

    script_path = str(Path(__file__).resolve())
    child_cmd = [sys.executable, "-B", script_path, "--host", host, "--port", str(port), "--no-browser"]
    child_env = os.environ.copy()
    child_env["_BF1_GUI_RELOAD_CHILD"] = "1"

    def _spawn() -> subprocess.Popen:
        return subprocess.Popen(child_cmd, env=child_env)

    mtimes = _watch_file_mtimes()
    proc: subprocess.Popen | None = _spawn()
    if not no_browser:
        _wait_port_ready(host, port, timeout=5.0)
        webbrowser.open(url)

    exited_notified = False
    try:
        while True:
            time.sleep(poll_interval)
            cur_mtimes = _watch_file_mtimes()
            if cur_mtimes != mtimes:
                changed = sorted(
                    k for k in (set(mtimes) | set(cur_mtimes))
                    if mtimes.get(k) != cur_mtimes.get(k)
                )
                time.sleep(0.15)
                mtimes = _watch_file_mtimes()
                print(f"[热重载] 检测到文件变更（{', '.join(changed)}），正在重启服务...", flush=True)
                _stop_child(proc)
                proc = _spawn()
                exited_notified = False
                continue
            if proc is not None and proc.poll() is not None:
                rc = proc.returncode
                if rc == 0:
                    return 0
                if not exited_notified:
                    print(f"[热重载] 服务异常退出（code={rc}），修复并保存文件后将自动重启...", flush=True)
                    exited_notified = True
    except KeyboardInterrupt:
        print("\n正在关闭...", flush=True)
    finally:
        _stop_child(proc)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="战地 1 Mod 管理助手（冲突检查 / Mod 拆分 / Mod 融合）本地 Web UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="端口（默认 0 自动分配空闲端口）")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    parser.add_argument("--reload", action="store_true", help="热重载模式：监听 tools/*.py 变更自动重启，刷新网页即生效")
    args = parser.parse_args()

    is_reload_child = os.environ.get("_BF1_GUI_RELOAD_CHILD") == "1"
    if args.reload and not getattr(sys, "frozen", False) and not is_reload_child:
        return _run_with_reload(args.host, args.port, args.no_browser)

    server, _ = create_server(args.host, args.port)
    port = server.server_address[1]
    url = f"http://{args.host}:{port}/"
    if is_reload_child:
        print(f"[热重载] 服务已就绪：{url}", flush=True)
    else:
        print(f"本地 UI 已启动：{url}", flush=True)
        print("按 Ctrl+C 退出。", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if not is_reload_child:
            print("\n正在关闭...", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    raise SystemExit(main())
