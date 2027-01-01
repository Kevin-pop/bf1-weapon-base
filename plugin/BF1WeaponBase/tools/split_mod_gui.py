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
                    elif kind == "file" and entry.is_file(follow_symlinks=False):
                        ext = Path(entry.name).suffix.casefold()
                        if ext in (".fbmod", ".fbproject"):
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


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>战地 1 Mod 管理助手 · 冲突检查 / 拆分 / 融合</title>
<style>
  :root {
    --bg: #f3f6fb;
    --bg-glow: rgba(14, 165, 233, 0.08);
    --bg-glow2: rgba(16, 185, 129, 0.07);
    --panel: #ffffff;
    --panel-inset: #f8fafc;
    --border: #e2e8f0;
    --border-hi: #cbd5e1;
    --text: #1e293b;
    --text-strong: #0f172a;
    --muted: #64748b;
    --accent: #0ea5e9;
    --accent-2: #0284c7;
    --accent-bg: #e0f2fe;
    --ok: #10b981;
    --ok-text: #047857;
    --ok-bg: #ecfdf5;
    --ok-border: #a7f3d0;
    --warn: #d97706;
    --warn-text: #b45309;
    --warn-bg: #fffbeb;
    --warn-border: #fde68a;
    --err: #ef4444;
    --err-text: #b91c1c;
    --err-bg: #fef2f2;
    --err-border: #fecaca;
    --proj: #7c3aed;
    --proj-bg: #f3e8ff;
    --proj-border: #ddd6fe;
    --mod: #0369a1;
    --mod-bg: #e0f2fe;
    --mod-border: #bae6fd;
    --radius: 12px;
    --shadow: 0 2px 10px rgba(15, 23, 42, 0.05);
  }
  * { box-sizing: border-box; }
  ::-webkit-scrollbar { width: 7px; height: 7px; }
  ::-webkit-scrollbar-track { background: #f1f5f9; border-radius: 6px; }
  ::-webkit-scrollbar-thumb { background: #cbd5e1; border-radius: 6px; }
  ::-webkit-scrollbar-thumb:hover { background: #94a3b8; }
  body {
    margin: 0;
    min-height: 100vh;
    font-family: "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
    background:
      radial-gradient(900px 420px at 8% -10%, var(--bg-glow), transparent 60%),
      radial-gradient(820px 420px at 94% -8%, var(--bg-glow2), transparent 60%),
      var(--bg);
    color: var(--text);
    line-height: 1.48;
    font-size: 13px;
    -webkit-font-smoothing: antialiased;
  }

  /* Slim Sticky Topbar */
  .topbar {
    position: sticky;
    top: 0;
    z-index: 200;
    height: 54px;
    padding: 0 20px;
    background: rgba(255, 255, 255, 0.94);
    border-bottom: 1px solid var(--border);
    box-shadow: 0 1px 6px rgba(15, 23, 42, 0.04);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .topbar-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .topbar-icon {
    width: 30px; height: 30px; border-radius: 9px; flex-shrink: 0;
    background: linear-gradient(135deg, #0ea5e9, #0284c7);
    color: #ffffff;
    display: flex; align-items: center; justify-content: center;
    box-shadow: 0 2px 8px rgba(2, 132, 199, 0.24);
  }
  .topbar h1 {
    margin: 0; font-size: 15px; font-weight: 700; color: var(--text-strong);
    white-space: nowrap;
  }
  .topbar-pill {
    font-size: 11px; font-weight: 600; color: var(--accent-2);
    background: var(--accent-bg); border: 1px solid var(--mod-border);
    padding: 2px 8px; border-radius: 999px; white-space: nowrap;
  }
  .topbar-right { display: flex; align-items: center; gap: 8px; flex-wrap: nowrap; }
  .env-chips { display: inline-flex; align-items: center; gap: 5px; flex-wrap: nowrap; }
  .env-chip {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 2.5px 8px; border-radius: 999px;
    font-size: 11.5px; font-weight: 500;
    background: #f1f5f9; border: 1px solid var(--border);
    color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: border-color 0.14s, background 0.14s;
  }
  .env-chip:hover { border-color: var(--accent); background: #f0f9ff; }
  .env-chip.ok { background: var(--ok-bg); border-color: var(--ok-border); color: var(--ok-text); }

  /* 2-Column App Shell */
  .app-shell {
    max-width: 1320px;
    margin: 0 auto;
    padding: 16px 20px 132px;
    display: grid;
    grid-template-columns: 218px minmax(0, 1fr);
    gap: 16px;
    align-items: start;
  }
  .nav-rail {
    position: sticky;
    top: 70px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .workspace {
    display: flex;
    flex-direction: column;
    gap: 12px;
    min-width: 0;
  }
  #panel_modules { overflow-anchor: none; }

  /* Cards */
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 14px 16px;
    box-shadow: var(--shadow);
    min-width: 0;
  }
  .card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    margin-bottom: 10px;
  }
  .card-head h3 {
    margin: 0; font-size: 14px; font-weight: 700; color: var(--text-strong);
    display: inline-flex; align-items: center; gap: 7px;
  }

  /* Left Navigation Buttons */
  .nav-card { padding: 10px; }
  .nav-group-title {
    font-size: 11px; font-weight: 700; color: var(--muted);
    letter-spacing: 0.4px; padding: 2px 6px 8px;
  }
  .nav-list { display: flex; flex-direction: column; gap: 5px; }
  .nav-btn {
    width: 100%;
    display: flex;
    align-items: center;
    gap: 10px;
    text-align: left;
    padding: 10px 11px;
    border-radius: 9px;
    border: 1px solid transparent;
    background: transparent;
    color: #334155;
    cursor: pointer;
    transition: background 0.14s, border-color 0.14s, color 0.14s, box-shadow 0.14s;
  }
  .nav-btn:hover:not(:disabled) {
    background: #f1f5f9;
    border-color: var(--border);
    color: var(--text-strong);
  }
  .nav-btn.active {
    background: var(--accent-bg);
    border-color: #7dd3fc;
    color: var(--accent-2);
    box-shadow: 0 2px 8px rgba(14, 165, 233, 0.12);
  }
  .nav-ico {
    width: 28px; height: 28px; border-radius: 8px; flex-shrink: 0;
    display: inline-flex; align-items: center; justify-content: center;
    background: #f1f5f9; color: #475569;
  }
  .nav-btn.active .nav-ico { background: var(--accent-2); color: #ffffff; }
  .nav-meta { display: flex; flex-direction: column; line-height: 1.25; min-width: 0; }
  .nav-title { font-size: 13px; font-weight: 700; }
  .nav-sub { font-size: 11px; color: var(--muted); margin-top: 2px; font-weight: 400; white-space: normal; }
  .nav-btn.active .nav-sub { color: #0369a1; }
  .nav-btn.nav-env-warn { border-color: #f59e0b; background: #fffbeb; }
  .nav-btn.nav-env-warn .nav-ico { background: #fef3c7; color: #b45309; }
  .nav-btn.nav-env-warn .nav-sub { color: #b45309; font-weight: 600; }
  .nav-btn.nav-env-ok .nav-ico { background: #dcfce7; color: #15803d; }
  .nav-btn.nav-env-ok .nav-sub { color: #15803d; }
  .nav-divider { height: 1px; background: var(--border); margin: 4px 2px; }

  .nav-stats { padding: 12px; display: flex; flex-direction: column; gap: 7px; }
  .stat-row {
    display: flex; align-items: center; justify-content: space-between;
    font-size: 12px; color: #475569;
    padding: 5px 8px; border-radius: 7px;
    background: var(--panel-inset); border: 1px solid #f1f5f9;
  }
  .stat-val {
    font-weight: 700; color: var(--text-strong);
    font-family: "Cascadia Mono", Consolas, monospace;
  }
  .nav-shortcuts { display: flex; flex-direction: column; gap: 6px; margin-top: 3px; }
  .nav-shortcuts button { width: 100%; justify-content: flex-start; text-align: left; font-size: 12px; padding: 6px 9px; }

  /* View Header */
  .view-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    padding: 4px 2px 2px;
  }
  .view-header h2 {
    margin: 0; font-size: 18px; font-weight: 750; color: var(--text-strong);
    display: inline-flex; align-items: center; gap: 8px;
  }
  .view-header p { margin: 4px 0 0; font-size: 12.5px; color: var(--muted); line-height: 1.5; }

  /* Picker Grid (1-col in split, 2-col in check & fuse) */
  .picker-grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    align-items: stretch;
  }
  .picker-grid.dual { grid-template-columns: repeat(2, minmax(0, 1fr)); }

  /* Forms */
  .field-grid-2 {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px 12px;
  }
  .field-span-2 { grid-column: 1 / -1; }
  .field-col { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
  .field-col > label {
    font-size: 12px; color: #334155; font-weight: 600;
    display: flex; align-items: center; gap: 6px;
  }
  .field-col.is-optional > label { color: #64748b; font-weight: 500; }
  .field-col.is-optional input[type="text"] { background: #fafcff; border-color: #e2e8f0; }
  .badge-req, .badge-opt {
    display: inline-flex; align-items: center;
    padding: 0.5px 6px; border-radius: 999px;
    font-size: 10.5px; font-weight: 600; line-height: 1.45;
    white-space: nowrap; flex-shrink: 0;
  }
  .badge-req { background: #fff1f2; color: #be123c; border: 1px solid #fecdd3; }
  .badge-opt { background: #f1f5f9; color: #64748b; border: 1px solid #e2e8f0; font-weight: 500; }
  .field-legend {
    display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
    font-size: 11.5px; color: var(--muted);
    margin-bottom: 10px; padding-bottom: 8px;
    border-bottom: 1px dashed var(--border);
  }
  .field-legend-item { display: inline-flex; align-items: center; gap: 5px; }
  .input-group { display: flex; align-items: center; gap: 6px; min-width: 0; }
  .input-group input[type="text"], .input-group select { flex: 1; min-width: 0; }

  input[type="text"], select {
    width: 100%;
    background: #ffffff;
    border: 1px solid var(--border-hi);
    color: var(--text);
    border-radius: 7px;
    padding: 6.5px 10px;
    font-size: 12.5px;
    transition: border-color 0.15s, box-shadow 0.15s;
  }
  input[type="text"]::placeholder { color: #94a3b8; }
  input[type="text"]:hover, select:hover { border-color: #94a3b8; }
  input[type="text"]:focus, select:focus {
    outline: none;
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(14, 165, 233, 0.16);
  }
  input[type="checkbox"], input[type="radio"] { accent-color: var(--accent); cursor: pointer; }

  button {
    display: inline-flex; align-items: center; justify-content: center; gap: 5px;
    background: #ffffff;
    color: #334155;
    border: 1px solid var(--border-hi);
    border-radius: 7px;
    padding: 6px 12px;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.14s, border-color 0.14s, color 0.14s, box-shadow 0.14s;
  }
  button:hover:not(:disabled) { background: #f1f5f9; border-color: #94a3b8; color: var(--text-strong); }
  button:active:not(:disabled) { transform: translateY(0.5px); }
  button:disabled { opacity: 0.48; cursor: not-allowed; }
  .btn-primary {
    background: linear-gradient(135deg, #0ea5e9, #0284c7);
    border-color: #0284c7;
    color: #ffffff;
    font-weight: 600;
    box-shadow: 0 2px 8px rgba(2, 132, 199, 0.22);
  }
  .btn-primary:hover:not(:disabled) {
    background: linear-gradient(135deg, #38bdf8, #0284c7);
    border-color: #0369a1;
    color: #ffffff;
  }
  .btn-ok {
    background: linear-gradient(135deg, #10b981, #059669);
    border-color: #059669;
    color: #ffffff;
    font-weight: 600;
    box-shadow: 0 2px 8px rgba(16, 185, 129, 0.22);
  }
  .btn-ok:hover:not(:disabled) {
    background: linear-gradient(135deg, #34d399, #059669);
    border-color: #047857;
    color: #ffffff;
  }
  .btn-danger {
    background: linear-gradient(135deg, #ef4444, #dc2626);
    border-color: #dc2626;
    color: #ffffff;
    font-weight: 600;
    box-shadow: 0 2px 8px rgba(220, 38, 38, 0.22);
  }
  .btn-danger:hover:not(:disabled) {
    background: linear-gradient(135deg, #f87171, #dc2626);
    border-color: #b91c1c;
    color: #ffffff;
  }
  .btn-ghost {
    background: transparent;
    border-color: var(--border);
    color: #475569;
    padding: 4.5px 10px;
    font-size: 12px;
  }
  .btn-ghost:hover:not(:disabled) { background: #f1f5f9; border-color: var(--border-hi); color: var(--text-strong); }
  .btn-guide {
    background: linear-gradient(135deg, #e0f2fe, #bae6fd);
    color: #0369a1;
    border: 1.5px solid #38bdf8;
    font-weight: 700;
    padding: 5.5px 13px;
    font-size: 12.5px;
    border-radius: 999px;
    white-space: nowrap;
    box-shadow: 0 1px 3px rgba(2, 132, 199, 0.14);
  }
  .btn-guide:hover:not(:disabled) {
    background: #bae6fd;
    border-color: #0284c7;
    color: #0c4a6e;
  }
  .btn-help {
    width: 19px; height: 19px; padding: 0; border-radius: 50%;
    font-size: 11px; font-weight: 700; color: var(--accent-2);
    background: var(--accent-bg); border: 1px solid var(--mod-border);
  }
  .btn-help:hover:not(:disabled) { background: #bae6fd; border-color: var(--accent); color: var(--accent-2); }

  .toolbar { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; margin-top: 9px; }
  .toolbar-meta { margin-left: auto; }
  .row-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 9px; }

  /* Segmented Control */
  .radio-group {
    display: inline-flex;
    flex-wrap: wrap;
    gap: 3px;
    background: #f1f5f9;
    border: 1px solid var(--border);
    padding: 3px;
    border-radius: 9px;
    font-size: 12px;
  }
  .radio-group label {
    display: inline-flex; align-items: center; gap: 4px; cursor: pointer;
    padding: 4px 9px; border-radius: 6px;
    color: #475569; font-weight: 500;
  }
  .radio-group label input { margin: 0; }
  .radio-group label:has(input:checked) {
    background: #ffffff; color: var(--accent-2); font-weight: 600;
    box-shadow: 0 1px 4px rgba(15, 23, 42, 0.08);
  }

  /* File Lists */
  .mod-list {
    max-height: 220px;
    overflow-y: auto;
    background: var(--panel-inset);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 4px;
    margin-top: 8px;
  }
  .mod-item {
    display: grid;
    grid-template-columns: auto 1fr auto auto;
    gap: 8px;
    align-items: center;
    padding: 5px 8px;
    border-radius: 6px;
    font-size: 12px;
    border-bottom: 1px solid #f1f5f9;
    color: var(--text);
  }
  .mod-item:last-child { border-bottom: none; }
  .mod-item:hover { background: #f0f9ff; }
  .mod-item > span:nth-child(2) { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  .tag-on { background: var(--ok-bg); color: var(--ok-text); border: 1px solid var(--ok-border); padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; white-space: nowrap; }
  .tag-off { background: #f1f5f9; color: var(--muted); border: 1px solid var(--border); padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 500; white-space: nowrap; }
  .tag-warn { background: var(--warn-bg); color: var(--warn-text); border: 1px solid var(--warn-border); padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; white-space: nowrap; }
  .tag-fbmod { background: var(--mod-bg); color: var(--mod); border: 1px solid var(--mod-border); padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; white-space: nowrap; }
  .tag-fbproj { background: var(--proj-bg); color: var(--proj); border: 1px solid var(--proj-border); padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; white-space: nowrap; }
  .tag-auto { background: #e0f2fe; color: #0369a1; border: 1px solid #7dd3fc; padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; white-space: nowrap; }
  .tag-err { background: var(--err-bg); color: var(--err-text); border: 1px solid var(--err-border); padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; white-space: nowrap; }
  .conflict-summary-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px;
    margin-bottom: 10px;
  }
  .conflict-stat {
    border-radius: 9px;
    padding: 9px 12px;
    border: 1px solid var(--border);
    background: #ffffff;
    font-size: 12px;
    line-height: 1.45;
  }
  .conflict-stat strong { display: block; font-size: 15px; margin-bottom: 2px; }
  .conflict-stat.ok { background: var(--ok-bg); border-color: var(--ok-border); color: var(--ok-text); }
  .conflict-stat.auto { background: #f0f9ff; border-color: #bae6fd; color: #0369a1; }
  .conflict-stat.err { background: var(--err-bg); border-color: var(--err-border); color: var(--err-text); }
  .conflict-filter-bar {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
    margin: 8px 0 6px;
  }
  .conflict-filter-pill {
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 500;
    background: #ffffff;
    border: 1px solid var(--border-hi);
    color: #475569;
  }
  .conflict-filter-pill.active {
    background: var(--accent-bg);
    border-color: var(--accent);
    color: var(--accent-2);
    font-weight: 650;
  }
  .conflict-detail-row > td {
    background: #f8fafc !important;
    padding: 10px 12px !important;
  }
  .conflict-detail-box {
    display: flex;
    flex-direction: column;
    gap: 8px;
    font-size: 12px;
    color: var(--text);
  }
  .conflict-explain {
    padding: 8px 11px;
    border-radius: 8px;
    background: #ffffff;
    border: 1px solid var(--border);
    line-height: 1.55;
  }
  .conflict-explain strong { color: var(--text-strong); }
  .conflict-subhead {
    font-size: 12px;
    font-weight: 700;
    color: var(--text-strong);
    margin-top: 2px;
  }
  @media (max-width: 760px) {
    .conflict-summary-grid { grid-template-columns: 1fr; }
  }

  .banner {
    border-radius: 9px;
    padding: 10px 13px;
    margin-top: 9px;
    font-size: 12.5px;
    border: 1px solid transparent;
    line-height: 1.55;
  }
  .banner-info { background: #f0f9ff; border-color: #bae6fd; color: #0369a1; }
  .banner-ok { background: var(--ok-bg); border-color: var(--ok-border); color: var(--ok-text); }
  .banner-warn { background: var(--warn-bg); border-color: var(--warn-border); color: var(--warn-text); }
  .banner-err { background: var(--err-bg); border-color: var(--err-border); color: var(--err-text); }
  .empty-state {
    padding: 18px 16px;
    border-radius: 9px;
    background: var(--panel-inset);
    border: 1px dashed var(--border-hi);
    color: var(--muted);
    font-size: 12.5px;
    line-height: 1.6;
    text-align: center;
  }
  .empty-state strong { color: var(--text-strong); }

  .hint-line {
    font-size: 12px;
    color: #475569;
    background: #f0f9ff;
    border: 1px solid #bae6fd;
    border-radius: 8px;
    padding: 6px 10px;
    line-height: 1.5;
  }
  .fuse-scope-pill {
    display: inline-flex; align-items: center; gap: 5px;
    font-size: 11.5px; font-weight: 600; color: var(--accent-2);
    background: var(--accent-bg); border: 1px solid var(--mod-border);
    padding: 2.5px 9px; border-radius: 999px;
  }

  /* Modules Grid */
  .grid-mods {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(265px, 1fr));
    gap: 9px;
    margin-top: 10px;
    transition: opacity 0.15s;
  }
  .grid-mods.is-loading { opacity: 0.55; pointer-events: none; }
  .mod-card {
    background: #ffffff;
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 10px 12px;
    transition: border-color 0.14s, box-shadow 0.14s, background 0.14s, opacity 0.14s;
  }
  .mod-card.has-items {
    background: linear-gradient(180deg, #f0f9ff 0%, #ffffff 100%);
    border-color: #38bdf8;
    box-shadow: inset 4px 0 0 #0284c7, 0 2px 8px rgba(2, 132, 199, 0.08);
  }
  .mod-card.has-items:hover {
    border-color: #0284c7;
    box-shadow: inset 4px 0 0 #0284c7, 0 4px 12px rgba(2, 132, 199, 0.14);
  }
  .mod-card.has-items:has(.mod-check:checked) {
    border-color: #0284c7;
    background: linear-gradient(180deg, #e0f2fe 0%, #f0f9ff 100%);
    box-shadow: inset 4px 0 0 #0369a1, 0 0 0 2px rgba(14, 165, 233, 0.18);
  }
  .mod-card.is-empty {
    background: #f8fafc;
    border-color: #e2e8f0;
    opacity: 0.62;
  }
  .mod-card.is-empty:hover { opacity: 0.88; border-color: #cbd5e1; }
  .mod-card.is-empty:has(.mod-check:checked) {
    opacity: 0.94;
    border-color: #93c5fd;
    background: #f8fafc;
  }
  .mod-card.is-empty .mod-card-head { color: #64748b; }
  .mod-card-head {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    font-size: 13px; font-weight: 600; color: var(--text-strong);
  }
  .mod-stat { font-size: 11.5px; white-space: nowrap; flex-shrink: 0; }
  .mod-stat.has-items {
    color: #0369a1;
    background: #e0f2fe;
    border: 1px solid #bae6fd;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 999px;
  }
  .mod-stat.is-empty { color: #94a3b8; font-weight: 400; }
  .badge-has, .badge-empty {
    font-size: 11px; padding: 1px 7px; border-radius: 999px; white-space: nowrap; flex-shrink: 0;
  }
  .badge-has { background: #dcfce7; color: #15803d; border: 1px solid #86efac; font-weight: 600; }
  .badge-empty { background: #f1f5f9; color: #94a3b8; border: 1px solid #e2e8f0; font-weight: 500; }
  .mod-card-meta { color: var(--muted); font-size: 11.5px; margin-top: 4px; }
  .mod-card.is-empty .mod-card-meta { color: #94a3b8; }
  .split-preview {
    margin-top: 10px;
    padding: 8px 12px;
    border-radius: 8px;
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    font-size: 12.5px;
    color: #334155;
    line-height: 1.5;
  }
  .subtags {
    margin-top: 7px; padding-top: 6px;
    border-top: 1px dashed #cbd5e1;
    display: flex; flex-wrap: wrap; gap: 7px; font-size: 11.5px;
  }
  .subtags label { display: flex; align-items: center; gap: 4px; cursor: pointer; color: #334155; border-radius: 6px; padding: 2px 6px; }
  .subtags label.subtag-has {
    background: #eff6ff; border: 1px solid #bfdbfe; color: #1d4ed8; font-weight: 600;
  }
  .subtags label.subtag-empty {
    color: #94a3b8; opacity: 0.78; padding: 2px 4px;
  }
  .sub-code {
    display: inline-block;
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 10.5px;
    font-weight: 700;
    padding: 0 4px;
    border-radius: 4px;
    background: rgba(15, 23, 42, 0.06);
    color: inherit;
  }

  /* Fixed Bottom Action Dock + Collapsible Log Drawer */
  .footer-dock {
    position: fixed;
    left: 0; right: 0; bottom: 0;
    z-index: 300;
    background: rgba(255, 255, 255, 0.97);
    border-top: 1px solid var(--border-hi);
    box-shadow: 0 -4px 18px rgba(15, 23, 42, 0.08);
  }
  .log-drawer {
    border-bottom: 1px solid var(--border);
    background: var(--panel-inset);
  }
  .log-drawer-head {
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 20px;
    background: #f1f5f9;
    border-bottom: 1px solid var(--border);
    font-size: 12px; font-weight: 600; color: #334155;
  }
  .log-box {
    max-width: 1320px;
    margin: 0 auto;
    padding: 8px 20px;
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 11.5px;
    max-height: 170px;
    overflow-y: auto;
    white-space: pre-wrap;
    color: #334155;
    line-height: 1.55;
  }
  .footer-log-strip {
    max-width: 1320px;
    margin: 0 auto;
    padding: 5px 20px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    font-size: 11.5px; color: var(--muted);
    background: #f8fafc;
    border-bottom: 1px solid var(--border);
    cursor: pointer; user-select: none;
  }
  .footer-log-strip:hover { background: #f1f5f9; color: var(--text-strong); }
  .log-latest {
    flex: 1; min-width: 0;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    font-family: "Cascadia Mono", Consolas, monospace;
  }
  .footer-main {
    max-width: 1320px;
    margin: 0 auto;
    padding: 9px 20px;
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px; flex-wrap: wrap;
  }
  .footer-left { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; min-width: 0; }
  .footer-right { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
  .footer-scope { font-size: 12px; font-weight: 600; color: var(--text-strong); white-space: nowrap; }
  .footer-opts { display: inline-flex; align-items: center; gap: 10px; flex-wrap: wrap; font-size: 12px; color: #475569; }
  .footer-opts label { display: inline-flex; align-items: center; gap: 4px; cursor: pointer; white-space: nowrap; }
  .shared-box {
    margin: 9px 0 2px; padding: 9px 12px; border-radius: 8px;
    background: #fffbeb; border: 1.5px solid #f59e0b;
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13px;
  }
  .shared-box-main { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
  .shared-box-desc { flex-basis: 100%; font-size: 12px; color: #78350f; line-height: 1.55; }
  .footer-shared-note {
    font-size: 11.5px; color: var(--warn-text);
    background: var(--warn-bg); border: 1px solid var(--warn-border);
    padding: 2px 8px; border-radius: 6px;
  }

  /* Tables & Code */
  table {
    width: 100%; border-collapse: separate; border-spacing: 0; margin-top: 8px;
    font-size: 12px; border: 1px solid var(--border); border-radius: 8px;
    overflow: hidden; background: #ffffff;
  }
  th, td {
    border-bottom: 1px solid #f1f5f9;
    border-right: 1px solid #f1f5f9;
    padding: 6px 9px; text-align: left; color: var(--text); vertical-align: top;
  }
  tr:last-child td { border-bottom: none; }
  th:last-child, td:last-child { border-right: none; }
  th { background: #f8fafc; color: #475569; font-weight: 600; font-size: 11.5px; }
  tbody tr:hover td { background: #f8fafc; }
  code {
    background: #f1f5f9; color: #0f172a;
    border: 1px solid #e2e8f0;
    padding: 1px 5px; border-radius: 4px;
    font-family: Consolas, monospace; font-size: 11.5px;
  }
  .muted { color: var(--muted); font-size: 12px; }
  .hidden { display: none !important; }
  .concept-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
    margin-bottom: 12px;
  }
  .concept-card {
    background: var(--panel-inset);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 10px 12px;
    font-size: 12px;
    line-height: 1.55;
  }
  .concept-card strong { color: var(--text-strong); display: block; margin-bottom: 3px; font-size: 12.5px; }
  .qa-list { display: flex; flex-direction: column; gap: 9px; }
  .qa-card {
    background: var(--panel-inset);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 0;
    overflow: hidden;
    transition: border-color 0.14s, background 0.14s;
  }
  .qa-card[open] { background: #ffffff; border-color: #cbd5e1; }
  .qa-card summary {
    list-style: none;
    cursor: pointer;
    padding: 10px 13px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    font-size: 13px;
    font-weight: 700;
    color: var(--text-strong);
    user-select: none;
  }
  .qa-card summary::-webkit-details-marker { display: none; }
  .qa-card summary::after { content: "▸"; color: var(--muted); font-size: 12px; flex-shrink: 0; }
  .qa-card[open] summary::after { content: "▾"; color: var(--accent-2); }
  .qa-q { display: inline-flex; align-items: center; gap: 8px; min-width: 0; }
  .qa-num {
    display: inline-flex; align-items: center; justify-content: center;
    padding: 1px 7px; border-radius: 999px; flex-shrink: 0;
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 11px; font-weight: 700;
    background: #f5f3ff; color: #6d28d9; border: 1px solid #ddd6fe;
  }
  .qa-body {
    padding: 9px 13px 11px 13px;
    border-top: 1px dashed #e2e8f0;
    font-size: 12.2px;
    color: #334155;
    line-height: 1.65;
  }
  .qa-body ul { margin: 5px 0 0 18px; padding: 0; }
  .qa-body li { margin-bottom: 3px; }

  @media (max-width: 960px) {
    .app-shell { grid-template-columns: 1fr; padding-bottom: 170px; }
    .nav-rail { position: static; }
    .nav-list { flex-direction: row; flex-wrap: wrap; }
    .nav-btn { width: auto; flex: 1; min-width: 150px; }
    .picker-grid.dual { grid-template-columns: 1fr; }
    .field-grid-2, .concept-grid { grid-template-columns: 1fr; }
    .env-chips { display: none; }
  }

  /* Built-in Chinese File/Folder Picker Modal (Fresh Light, zero-blur fast rendering) */
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(15, 23, 42, 0.42);
    display: flex; align-items: center; justify-content: center; z-index: 1000;
    padding: 16px;
  }
  .modal-backdrop.hidden { display: none; }
  .modal-box {
    width: min(780px, 95vw); max-height: 84vh; display: flex; flex-direction: column;
    background: #ffffff;
    border: 1px solid var(--border);
    border-top: 3px solid var(--accent);
    border-radius: 14px;
    overflow: hidden;
    box-shadow: 0 10px 28px rgba(15, 23, 42, 0.16);
  }
  .modal-head {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 12px 16px;
    border-bottom: 1px solid var(--border);
    background: linear-gradient(135deg, #f0f9ff, #f8fafc);
    font-weight: 650; font-size: 14px; color: var(--text-strong);
  }
  .modal-title-wrap { display: flex; align-items: center; gap: 9px; min-width: 0; }
  .modal-title-icon {
    width: 28px; height: 28px; border-radius: 8px; flex-shrink: 0;
    background: var(--accent-bg);
    border: 1px solid var(--mod-border);
    display: flex; align-items: center; justify-content: center;
    color: var(--accent-2);
  }
  .modal-close-btn {
    width: 28px; height: 28px; padding: 0; border-radius: 7px;
    display: inline-flex; align-items: center; justify-content: center;
    background: #ffffff;
    border: 1px solid var(--border);
    color: var(--muted);
    font-size: 18px; line-height: 1;
  }
  .modal-close-btn:hover:not(:disabled) {
    background: var(--err-bg);
    border-color: var(--err-border);
    color: var(--err-text);
  }
  .modal-body {
    padding: 12px 16px; display: flex; flex-direction: column; gap: 9px;
    overflow: hidden; flex: 1; background: #ffffff;
  }
  .modal-foot {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 10px 16px;
    border-top: 1px solid var(--border);
    background: var(--panel-inset);
  }
  .fs-toolbar-top {
    display: flex; align-items: center; gap: 9px; flex-wrap: wrap;
    padding: 7px 10px;
    background: var(--panel-inset);
    border: 1px solid var(--border);
    border-radius: 9px;
  }
  .fs-drives { display: flex; flex-wrap: wrap; gap: 5px; flex-shrink: 0; }
  .fs-drive-btn {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 3.5px 9px; font-size: 11.5px; font-weight: 600;
    border-radius: 6px;
    background: #ffffff;
    border: 1px solid var(--border-hi);
    color: #475569;
    font-family: "Cascadia Mono", Consolas, monospace;
  }
  .fs-drive-btn:hover:not(:disabled) {
    background: #f0f9ff; border-color: #7dd3fc; color: var(--accent-2);
  }
  .fs-drive-btn.active {
    background: var(--accent-bg);
    border-color: var(--accent);
    color: var(--accent-2);
  }
  .fs-breadcrumbs {
    display: flex; align-items: center; flex-wrap: wrap; gap: 2px;
    min-width: 0; flex: 1;
    padding-left: 8px;
    border-left: 1px solid var(--border);
    font-size: 12px;
  }
  .fs-crumb {
    background: transparent; border: 1px solid transparent;
    color: #475569; padding: 2px 6px; border-radius: 5px;
    font-size: 12px; font-weight: 500;
  }
  .fs-crumb:hover:not(:disabled) {
    background: var(--accent-bg);
    border-color: var(--mod-border);
    color: var(--accent-2);
  }
  .fs-crumb.current {
    color: var(--text-strong); font-weight: 650;
    background: #ffffff;
    border-color: var(--border);
    cursor: default;
  }
  .fs-crumb-sep { color: #94a3b8; font-size: 12px; user-select: none; padding: 0 1px; }
  .fs-nav { display: flex; gap: 6px; align-items: center; }
  .fs-nav-btn {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 6.5px 11px; font-size: 12px;
  }
  #fs_path_input {
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 12px;
  }
  .fs-search-wrap { position: relative; display: flex; align-items: center; }
  .fs-search-icon {
    position: absolute; left: 10px; color: #94a3b8; pointer-events: none;
    display: flex; align-items: center;
  }
  .fs-search-wrap #fs_filter {
    padding-left: 32px; padding-right: 132px;
    background: var(--panel-inset);
  }
  .fs-count-badge {
    position: absolute; right: 8px;
    font-size: 11px; color: var(--muted);
    background: #ffffff;
    border: 1px solid var(--border);
    padding: 1.5px 8px; border-radius: 999px;
    pointer-events: none; white-space: nowrap;
  }
  .fs-list {
    border: 1px solid var(--border); border-radius: 9px; background: #ffffff;
    overflow-y: auto; flex: 1; min-height: 260px; max-height: 360px; padding: 5px;
    contain: content;
  }
  .fs-row {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    height: 34px; box-sizing: border-box;
    padding: 0 10px; border-radius: 7px; cursor: pointer; font-size: 12.5px;
    border: 1px solid transparent;
    border-left: 2.5px solid transparent;
    margin-bottom: 1px;
    contain: layout style paint;
  }
  .fs-row:last-child { margin-bottom: 0; }
  .fs-row:hover {
    background: #f0f9ff;
    border-left-color: var(--accent);
  }
  .fs-row.selected {
    background: #e0f2fe;
    border-color: #7dd3fc;
    border-left-color: var(--accent-2);
  }
  .fs-row-name {
    display: flex; align-items: center; gap: 8px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    color: var(--text-strong);
  }
  .fs-row-icon {
    display: inline-block; width: 16px; height: 16px; flex-shrink: 0;
    background-size: contain; background-repeat: no-repeat; background-position: center;
  }
  .fs-row-icon.dir {
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%23fef3c7' stroke='%23f59e0b' stroke-width='1.9' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z'/%3E%3C/svg%3E");
  }
  .fs-row-icon.file {
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%230284c7' stroke-width='1.9' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z'/%3E%3Cpolyline points='14 2 14 8 20 8'/%3E%3C/svg%3E");
  }
  .fs-row-icon.proj {
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%237c3aed' stroke-width='1.9' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z'/%3E%3Cpolyline points='14 2 14 8 20 8'/%3E%3C/svg%3E");
  }
  .fs-row-meta {
    display: inline-flex; align-items: center; gap: 6px;
    color: var(--muted); font-size: 11.5px; flex-shrink: 0;
  }
  .fs-chevron { font-size: 14px; line-height: 1; color: #94a3b8; }
  .fs-row:hover .fs-chevron { color: var(--accent-2); }
  .fs-empty {
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 8px; padding: 48px 20px; color: #94a3b8; font-size: 12.5px; text-align: center;
  }
  .fs-foot-path { display: flex; align-items: center; gap: 8px; min-width: 0; flex: 1; }
  .fs-foot-pill {
    display: inline-block; max-width: 100%;
    padding: 3.5px 9px; border-radius: 6px;
    background: #f1f5f9; border: 1px solid var(--border);
    color: #334155;
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 11.5px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }

  /* Clean De-bloated Panels, Advanced Drawer & Toolbox */
  .sub-panel {
    background: var(--panel-inset);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 10px 12px;
    margin-top: 10px;
  }
  .sub-panel-row {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; flex-wrap: wrap;
  }
  .inline-toggle-bar {
    display: flex; align-items: center; justify-content: space-between;
    gap: 8px; flex-wrap: wrap;
    padding: 7px 11px; margin-top: 8px;
    border-radius: 8px;
    background: var(--panel-inset);
    border: 1px solid var(--border);
    font-size: 12.5px;
  }
  .inline-toggle-bar.is-active {
    background: var(--warn-bg);
    border-color: var(--warn-border);
  }
  .adv-drawer {
    margin-top: 10px;
    border: 1px solid var(--border);
    border-radius: 9px;
    background: var(--panel-inset);
    overflow: hidden;
  }
  .adv-drawer > summary {
    list-style: none;
    cursor: pointer;
    padding: 8px 12px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    font-size: 12.5px; font-weight: 600; color: #334155;
    user-select: none;
  }
  .adv-drawer > summary::-webkit-details-marker { display: none; }
  .adv-drawer > summary:hover { background: #f1f5f9; }
  .adv-drawer-body {
    padding: 10px 12px 12px;
    border-top: 1px dashed var(--border);
    background: #ffffff;
    display: flex; flex-direction: column; gap: 10px;
  }
  .adv-summary-pill {
    font-size: 11.5px; font-weight: 500; color: var(--muted);
    background: #ffffff; border: 1px solid var(--border);
    padding: 1.5px 9px; border-radius: 999px;
  }
  .dec-loading-card {
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 10px; padding: 36px 20px; margin: 8px 0 12px;
    border: 1px solid #bae6fd; border-radius: 12px;
    background: linear-gradient(180deg, #f0f9ff 0%, #ffffff 100%);
    text-align: center;
  }
  .dec-loading-card.hidden { display: none; }
  .dec-spinner {
    width: 34px; height: 34px; border-radius: 50%;
    border: 3.5px solid #dbeafe; border-top-color: var(--accent);
    animation: decSpin 0.8s linear infinite;
  }
  @keyframes decSpin { to { transform: rotate(360deg); } }
  .dec-progress-track {
    width: min(320px, 80%); height: 5px; border-radius: 999px;
    background: #e2e8f0; overflow: hidden; position: relative;
  }
  .dec-progress-indeterminate {
    position: absolute; top: 0; bottom: 0; width: 42%; border-radius: 999px;
    background: linear-gradient(90deg, #38bdf8, var(--accent), #0284c7);
    animation: decSlide 1.3s ease-in-out infinite;
  }
  @keyframes decSlide {
    0% { left: -45%; }
    100% { left: 105%; }
  }
  .dec-quick-bar {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; flex-wrap: wrap;
    padding: 8px 12px; margin-bottom: 8px;
    background: #f8fafc; border: 1px solid var(--border); border-radius: 9px;
    font-size: 12.5px;
  }
  .dec-quick-bar.hidden { display: none; }
  .dec-filter-bar {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; flex-wrap: wrap;
    padding: 6px 10px; margin-bottom: 10px;
    background: #ffffff; border: 1px solid var(--border); border-radius: 8px;
    font-size: 12px;
  }
  .dec-filter-bar.hidden { display: none; }
  .dec-field-cn {
    display: inline-block; padding: 1px 6px; border-radius: 5px;
    background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe;
    font-size: 11.5px; font-weight: 600; margin-right: 5px;
  }
  .dec-asset-cn {
    display: inline-block; padding: 1px 6px; border-radius: 5px;
    background: #f1f5f9; color: #334155; font-size: 11px; font-weight: 600;
    margin-left: 4px;
  }
  .dec-pill-group {
    display: flex; flex-wrap: wrap; gap: 5px; align-items: center;
  }
  .dec-pill {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 4px 9px; border-radius: 7px;
    border: 1px solid var(--border-hi); background: #ffffff;
    color: #334155; font-size: 12px; line-height: 1.25;
    cursor: pointer; transition: all 0.12s;
  }
  .dec-pill:hover { border-color: #38bdf8; background: #f0f9ff; }
  .dec-pill.active {
    border-color: var(--accent-2); background: #e0f2fe;
    color: #0369a1; box-shadow: inset 0 0 0 1px rgba(2, 132, 199, 0.25);
  }
  .dec-pill.base-opt.active {
    border-color: #64748b; background: #f1f5f9; color: #0f172a;
  }
  .dec-pill-mod { font-weight: 500; max-width: 145px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .dec-pill-val {
    font-family: "Cascadia Mono", Consolas, monospace; font-weight: 700;
    padding: 0 4px; border-radius: 4px; background: rgba(15, 23, 42, 0.06);
    color: #0f172a;
  }
  .dec-pill.active .dec-pill-val { background: rgba(2, 132, 199, 0.16); color: #0c4a6e; }
  .picker-collapse-bar {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    padding: 7px 12px;
    background: #ffffff;
    border: 1px solid var(--border);
    border-radius: 10px;
    font-size: 12.5px;
    box-shadow: var(--shadow);
  }
  .tool-tabs {
    display: inline-flex; flex-wrap: wrap; gap: 6px;
    background: #ffffff;
    border: 1px solid var(--border);
    padding: 5px;
    border-radius: 11px;
    box-shadow: var(--shadow);
  }
  .tool-tab {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 7px 14px; border-radius: 8px;
    border: 1px solid transparent;
    background: transparent;
    color: #475569; font-size: 13px; font-weight: 600;
    cursor: pointer;
    transition: background 0.14s, color 0.14s, border-color 0.14s;
  }
  .tool-tab:hover:not(:disabled) { background: #f1f5f9; color: var(--text-strong); }
  .tool-tab.active {
    background: var(--accent-bg);
    border-color: #7dd3fc;
    color: var(--accent-2);
  }
  .veh-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
    gap: 10px;
    margin-top: 10px;
  }
  .veh-card {
    background: #ffffff;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    display: flex; flex-direction: column; gap: 8px;
    transition: border-color 0.14s, box-shadow 0.14s;
  }
  .veh-card:has(.veh-check:checked) {
    border-color: #38bdf8;
    background: linear-gradient(180deg, #f0f9ff 0%, #ffffff 100%);
    box-shadow: inset 4px 0 0 #0284c7, 0 2px 8px rgba(2, 132, 199, 0.08);
  }
  .veh-card-head {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  }
  .veh-meta-row {
    display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
    font-size: 11.5px; color: var(--muted);
  }
  .step-badge {
    display: inline-flex; align-items: center; justify-content: center;
    width: 18px; height: 18px; border-radius: 999px;
    font-size: 11px; font-weight: 700;
    background: #e2e8f0; color: #475569; flex-shrink: 0;
  }
  .nav-btn.active .step-badge { background: var(--accent-2); color: #ffffff; }

</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-left">
    <div class="topbar-icon">
      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">
        <polygon points="12 2 2 7 12 12 22 7 12 2"></polygon>
        <polyline points="2 17 12 22 22 17"></polyline>
        <polyline points="2 12 12 17 22 12"></polyline>
      </svg>
    </div>
    <h1>战地 1 Mod 管理助手</h1>
    <button type="button" class="btn-guide" onclick="openGuideModal()">📖 0~7 分类与依赖说明</button>
  </div>
  <div class="topbar-right">
    <div id="env_summary_chips" class="env-chips" title="点击打开环境依赖设置"></div>
    <button type="button" class="btn-ghost" onclick="openEnvModal()">⚙ 环境依赖设置</button>
  </div>
</header>

<div class="app-shell">
  <!-- Left Task Navigation -->
  <aside class="nav-rail">
    <div class="card nav-card">
      <div class="nav-group-title">主线流程（按需选一步）</div>
      <div class="nav-list">
        <button type="button" id="nav_check" class="nav-btn" onclick="switchView('check')">
          <span class="nav-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path></svg>
          </span>
          <span class="nav-meta">
            <span class="nav-title">1. 冲突检查</span>
            <span class="nav-sub">先看新 Mod 会不会打架</span>
          </span>
        </button>
        <button type="button" id="nav_split" class="nav-btn active" onclick="switchView('split')">
          <span class="nav-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="6" r="3"></circle><circle cx="6" cy="18" r="3"></circle><line x1="20" y1="4" x2="8.12" y2="15.88"></line><line x1="14.47" y1="14.48" x2="20" y2="20"></line><line x1="8.12" y1="8.12" x2="12" y2="12"></line></svg>
          </span>
          <span class="nav-meta">
            <span class="nav-title">2. Mod 拆分</span>
            <span class="nav-sub">只保留或剔除部分内容</span>
          </span>
        </button>
        <button type="button" id="nav_fuse" class="nav-btn" onclick="switchView('fuse')">
          <span class="nav-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2"></polygon><polyline points="2 17 12 22 22 17"></polyline><polyline points="2 12 12 17 22 12"></polyline></svg>
          </span>
          <span class="nav-meta">
            <span class="nav-title">3. Mod 融合</span>
            <span class="nav-sub">多包合并 · 冲突隔离</span>
          </span>
        </button>
      </div>

      <div class="nav-divider" style="margin:8px 2px;"></div>
      <div class="nav-group-title">扩展与设置</div>
      <div class="nav-list">
        <button type="button" id="nav_tools" class="nav-btn" onclick="switchView('tools')">
          <span class="nav-ico" style="background:#ecfdf5; color:#047857;">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"></path></svg>
          </span>
          <span class="nav-meta">
            <span class="nav-title">实用工具箱</span>
            <span class="nav-sub">载具转独立包 · 决策表</span>
          </span>
        </button>
        <button type="button" id="nav_env" class="nav-btn nav-env-warn" onclick="openEnvModal()">
          <span class="nav-ico">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"></circle><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"></path></svg>
          </span>
          <span class="nav-meta">
            <span class="nav-title">环境依赖设置</span>
            <span id="nav_env_sub" class="nav-sub">⚠ 必配：目录与原版资产</span>
          </span>
        </button>
        <button type="button" id="nav_qa" class="nav-btn" onclick="openQaModal()">
          <span class="nav-ico" style="background:#f5f3ff; color:#6d28d9;">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>
          </span>
          <span class="nav-meta">
            <span class="nav-title">常见问答 (QA)</span>
            <span class="nav-sub">冲突原因 · 拆分与融合原理</span>
          </span>
        </button>
      </div>
    </div>

    <div class="card nav-stats">
      <div class="nav-group-title" style="padding:0 0 2px;">当前选择</div>
      <div class="stat-row"><span>待处理 Mod</span><span id="nav_cnt_pending" class="stat-val">0</span></div>
      <div class="stat-row"><span>已启用 Mod</span><span id="nav_cnt_enabled" class="stat-val">0</span></div>
    </div>
  </aside>

  <!-- Right Dedicated Task Workspace -->
  <main class="workspace">
    <div class="view-header">
      <div>
        <h2 id="view_title">Mod 拆分</h2>
        <p id="view_desc"></p>
      </div>
    </div>
    <div id="dup_version_warn"></div>

    <!-- Compact Picker Collapse Strip (shown on check / split / fuse) -->
    <div id="picker_collapse_bar" class="picker-collapse-bar">
      <span id="picker_summary_text" style="color:#334155;">正在读取 Mod 选择范围...</span>
      <button type="button" id="btn_toggle_pickers" class="btn-ghost" onclick="togglePickersCollapsed()">▾ 收起 Mod 选择区</button>
    </div>

    <!-- Picker Panels (1-col in Split; 2-col in Check & Fuse) -->
    <div id="picker_grid" class="picker-grid">
      <section id="panel_pending" class="card">
        <div class="card-head">
          <h3>待处理 Mod</h3>
          <span class="muted">支持文件夹批量勾选或单个 .fbmod / .fbproject</span>
        </div>
        <div class="field-grid-2">
          <div class="field-col">
            <label><span>Mod 文件夹（批量）</span><span class="badge-req">* 二选一</span></label>
            <div class="input-group">
              <input type="text" id="input_dir" placeholder="选择包含 .fbmod / .fbproject 的文件夹" />
              <button type="button" onclick="browse('dir','input_dir')">选择</button>
            </div>
          </div>
          <div class="field-col">
            <label><span>或单个 Mod 文件</span><span class="badge-req">* 二选一</span></label>
            <div class="input-group">
              <input type="text" id="input_mod" placeholder="选择单个 .fbmod 或 .fbproject" />
              <button type="button" onclick="browse('file','input_mod')">浏览</button>
            </div>
          </div>
        </div>
        <div class="toolbar">
          <button type="button" onclick="refreshInputList()">扫描文件夹</button>
          <label style="font-size:12px; display:inline-flex; align-items:center; gap:4px; cursor:pointer; color:#475569;">
            <input type="checkbox" id="input_recursive" /> 含子目录
          </label>
          <button type="button" onclick="selectAllInputs(true)">全选</button>
          <button type="button" onclick="selectAllInputs(false)">全不选</button>
          <input type="text" id="input_filter" placeholder="筛选..." style="max-width:160px;" oninput="renderInputList()" />
          <select id="input_sort" title="排序方式" style="max-width:125px;" onchange="renderInputList(); savePrefs();">
            <option value="name_asc">名称 A→Z</option>
            <option value="name_desc">名称 Z→A</option>
            <option value="size_desc">大小 大→小</option>
            <option value="size_asc">大小 小→大</option>
          </select>
        </div>
        <div id="input_list_info" class="muted" style="margin-top:6px;"></div>
        <div id="input_list" class="mod-list hidden"></div>
      </section>

      <section id="panel_enabled" class="card hidden">
        <div class="card-head">
          <h3>已启用 Mod（Mod Manager）</h3>
          <span class="muted" id="enabled_panel_hint">用于比对或参与融合</span>
        </div>
        <div class="radio-group">
          <label><input type="radio" name="cmp_mode" value="all" checked /> 全部 Mod</label>
          <label><input type="radio" name="cmp_mode" value="default" /> Default 已启用</label>
          <label><input type="radio" name="cmp_mode" value="custom" /> 其它预设</label>
          <label><input type="radio" name="cmp_mode" value="selected" /> 手动勾选</label>
        </div>
        <div id="custom_dir_row" class="hidden" style="margin-top:8px;">
          <div class="field-grid-2">
            <div class="field-col">
              <label>快速选择预设（Pack）</label>
              <div class="input-group">
                <select id="moddata_pack_select" onchange="onPackSelectChange()">
                  <option value="">（点击刷新或手动选择）</option>
                </select>
                <button type="button" onclick="refreshPacks()">刷新</button>
              </div>
            </div>
            <div class="field-col">
              <label>ModData 子目录 / 其它目录</label>
              <div class="input-group">
                <input type="text" id="compare_dir" placeholder="...\ModData\Editor 或 .fbmod 目录" />
                <button type="button" onclick="browse('dir','compare_dir')">浏览</button>
              </div>
            </div>
          </div>
        </div>
        <div class="toolbar">
          <button type="button" onclick="refreshModList()">刷新列表</button>
          <button type="button" onclick="selectAllCompareMods(true)">全选</button>
          <button type="button" onclick="selectAllCompareMods(false)">全不选</button>
          <input type="text" id="mod_filter" placeholder="筛选..." style="max-width:160px;" oninput="renderModList()" />
          <select id="mod_sort" title="排序方式" style="max-width:125px;" onchange="renderModList(); savePrefs();">
            <option value="name_asc">名称 A→Z</option>
            <option value="name_desc">名称 Z→A</option>
            <option value="size_desc">大小 大→小</option>
            <option value="size_asc">大小 小→大</option>
          </select>
        </div>
        <div id="mod_list_info" class="muted" style="margin-top:6px;"></div>
        <div id="mod_list" class="mod-list hidden"></div>
      </section>
    </div>

    <!-- Conflict Check Result Panel (check view only) -->
    <section id="panel_conflict_result" class="card hidden">
      <div class="card-head">
        <h3>检查结果</h3>
        <span class="muted">无冲突可直接放入 Mod Manager；有冲突可切去「Mod 拆分」或「Mod 融合」</span>
      </div>
      <div id="conflict_result">
        <div class="empty-state">
          点击右下角 <strong>「检查是否冲突」</strong>，工具会比对左侧「待处理 Mod」与右侧「已启用 Mod」之间有没有互相覆盖的游戏资源。<br>
          （这一步只读检查，<strong>不会修改</strong>任何原文件。）
        </div>
      </div>
    </section>

    <!-- Fuse Options Panel (fuse view only) -->
    <section id="panel_fuse_opts" class="card hidden">
      <div class="card-head">
        <h3>融合输出设置</h3>
        <span id="fuse_scope_badge" class="fuse-scope-pill"></span>
      </div>
      <div class="field-grid-2">
        <div class="field-col">
          <label><span>融合包名称前缀</span><span class="badge-opt">可选</span></label>
          <input type="text" id="fuse_name" value="Fused" placeholder="例如 Fused（默认输出 Fused.fbmod）" />
        </div>
        <div class="field-col">
          <label><span>硬冲突处理模式</span><span class="badge-opt">推荐默认</span></label>
          <select id="fuse_conflict_policy">
            <option value="asset">尝试强行融合（仅隔离硬冲突资产，不冲突部分并入总包）</option>
            <option value="whole_mod">整包隔离（安全稳妥，有硬冲突的 Mod 整包不进总包）</option>
          </select>
        </div>
      </div>
      <div id="fuse_conflict_policy_hint" class="muted" style="margin-top:6px;">
        <strong>尝试强行融合：</strong>不冲突部分全部并入融合包，仅将硬冲突资产及强关联数据块单独输出为「冲突独立包」，供你在 Mod Manager 放在融合包之后按需启用。
      </div>

      <!-- Compact Conflict Decisions Bar -->
      <div class="sub-panel">
        <div class="sub-panel-row">
          <div style="min-width:0; flex:1;">
            <strong style="color:var(--text-strong);">交互式冲突决策表</strong> <span class="badge-opt">按需使用</span>
            <div id="decisions_status_hint" class="muted" style="margin-top:2px;">
              未加载决策表：遇到同字段不同数值（如 500 护甲 vs 5000 护甲）时，点右侧按钮扫描并勾选保留项，导出后不满意随时可改数值重打。
            </div>
          </div>
          <div style="display:flex; gap:6px; flex-wrap:wrap; flex-shrink:0;">
            <button type="button" class="btn-primary" onclick="openDecisionsModal(true)">扫描冲突并选择</button>
            <button type="button" onclick="openDecisionsModal(false)">打开/重选已有表</button>
          </div>
        </div>
      </div>

      <!-- Collapsible Advanced Fuse Settings -->
      <details class="adv-drawer" id="fuse_adv_drawer">
        <summary>
          <span>▸ 高级输出选项（分包 / 体积分片 / 决策表路径）</span>
          <span id="fuse_adv_summary" class="adv-summary-pill">直合总包 · 不限体积</span>
        </summary>
        <div class="adv-drawer-body">
          <div class="field-grid-2">
            <div class="field-col">
              <label><span>单包体积上限（超限自动分片 _1 / _2）</span><span class="badge-opt">可选</span></label>
              <select id="max_part_mb">
                <option value="0">不限制（单文件）</option>
                <option value="1024">1 GB（超出拆 _1 / _2 ...）</option>
                <option value="2048">2 GB（超出拆 _1 / _2 ...）</option>
                <option value="3072">3 GB（超出拆 _1 / _2 ...）</option>
                <option value="4096">4 GB（超出拆 _1 / _2 ...）</option>
                <option value="5120">5 GB（超出拆 _1 / _2 ...）</option>
                <option value="6144">6 GB（超出拆 _1 / _2 ...）</option>
                <option value="7168">7 GB（超出拆 _1 / _2 ...）</option>
                <option value="8192">8 GB（超出拆 _1 / _2 ...）</option>
              </select>
            </div>
            <div class="field-col" style="justify-content:center;">
              <label style="display:inline-flex; align-items:center; gap:6px; cursor:pointer;">
                <input type="checkbox" id="fuse_split_categories" />
                <span>按 7 类分包输出（<code>1_Weapons</code> ~ <code>7_Features</code>）</span>
              </label>
              <span class="muted" style="font-size:11.5px;">默认关闭：直合为单个总包 <code>&lt;前缀&gt;.fbmod</code>。</span>
            </div>
          </div>
          <div class="field-col">
            <label><span>自定义决策表路径（decisions.json）</span><span class="badge-opt">留空自动保存到输出目录旁</span></label>
            <div class="input-group">
              <input id="decisions_path" type="text" placeholder="decisions.json 路径（留空则自动保存在输出目录旁）" onchange="savePrefs(); updateDecisionsHint();" />
              <button type="button" onclick="clearDecisionsPath()">清空</button>
            </div>
          </div>
        </div>
      </details>
    </section>

    <!-- Content Analysis & Module Selection Panel (split & fuse views) -->
    <section id="panel_modules" class="card">
      <div class="card-head">
        <h3 id="modules_panel_title">包含内容与模块勾选（0~7 分类）</h3>
      </div>
      <div id="modules_hint_line" class="hint-line">
        先点「分析包含内容」查看分类：勾选大项（如 [3]）导出合并包（-3_Characters）；改勾下方子项（如 3a / 3b）则单独拆出 -3a_CharactersNew / -3b_CharactersModified，其余内容自动归入 -7_Features。
      </div>
      <div class="toolbar" style="align-items:flex-start;">
        <button id="btn_inspect" type="button" class="btn-primary" style="min-width:112px;" onclick="inspectMod()">分析包含内容</button>
        <button type="button" onclick="selectAllPrimary(true)">全选 1~6</button>
        <button type="button" onclick="selectAllPrimary(false)">清空</button>
        <span id="inspect_summary" class="muted" style="flex:1; min-width:200px; padding-top:4px; line-height:1.45;"></span>
      </div>
      <div id="footer_split_opts" class="inline-toggle-bar">
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
          <label class="shared-box-main" style="font-size:12.5px;">
            <input type="checkbox" id="use_shared_base" />
            <strong>启用 0_Shared 共享底座</strong>
          </label>
          <span class="badge-opt">可选 · 省体积</span>
          <button type="button" class="btn-help" title="查看 0_Shared 说明" onclick="openGuideModal()">?</button>
          <span class="muted" style="font-size:11.5px;">不勾选则各子包独立内置、可任意单勾</span>
        </div>
        <span id="shared_policy_hint" class="footer-shared-note hidden"></span>
      </div>
      <div id="coupling_warn"></div>
      <div id="modules_grid" class="grid-mods">
        <div class="empty-state" style="grid-column:1 / -1;">
          点击上方 <strong>「分析包含内容」</strong>，此处会列出每个分类包含的记录数与体积，供你自由勾选。
        </div>
      </div>
      <div id="split_preview_line" class="split-preview hidden"></div>
      <div id="split_reminder"></div>
      <div id="split_outputs"></div>
    </section>

    <!-- Dedicated Toolbox View (tools view only) -->
    <div id="panel_toolbox" class="hidden" style="display:flex; flex-direction:column; gap:12px;">
      <div class="tool-tabs" role="tablist">
        <button type="button" id="tool_tab_vehicle" class="tool-tab active" onclick="switchTool('vehicle')">✈ 载具转独立包</button>
        <button type="button" id="tool_tab_decisions" class="tool-tab" onclick="switchTool('decisions')">⚖ 冲突决策表管理</button>
        <button type="button" id="tool_tab_env" class="tool-tab" onclick="switchTool('env')">⚙ 资产缓存与目录</button>
      </div>

      <!-- Tool 1: Vehicle Standalone Relocation -->
      <section id="tool_pane_vehicle" class="card">
        <div class="card-head">
          <h3>载具“修改转新增” · 原版覆盖型载具转独立包</h3>
          <span class="tag-on">只追加 · 零原版覆盖</span>
        </div>
        <div class="hint-line">
          自动将覆盖原版载具（如 A-10 覆盖德军攻击机、T34 卡秋莎覆盖 FT-17）的 <code>.fbmod</code> 重定位到独立命名空间，重映射全部 EBX / RES / Chunk GUID 并合成独立 <code>BlueprintBundle</code>，产出可与原版及其他载具 Mod 共存的新包。
        </div>

        <div class="field-grid-2" style="margin-top:10px;">
          <div class="field-col">
            <label><span>选择原版覆盖型载具 .fbmod</span><span class="badge-req">* 必填</span></label>
            <div class="input-group">
              <input type="text" id="vehicle_mod_path" placeholder="选择需要转换为独立载具的 .fbmod 文件" />
              <button type="button" onclick="browse('file','vehicle_mod_path')">浏览</button>
            </div>
          </div>
          <div class="field-col is-optional">
            <label><span>或从已扫描 Mod 中快选</span><span class="badge-opt">快捷填充</span></label>
            <div class="input-group">
              <select id="vehicle_quick_pick" onchange="onVehicleQuickPick()">
                <option value="">（从待处理 / Mod Manager 列表中快选...）</option>
              </select>
              <button type="button" onclick="refreshVehicleQuickPick()">刷新</button>
            </div>
          </div>
        </div>

        <div class="toolbar">
          <button type="button" id="btn_vehicle_scan" class="btn-primary" onclick="scanVehicleMod()">1. 扫描可搬迁载具</button>
          <button type="button" onclick="selectAllVehicles(true)">全选</button>
          <button type="button" onclick="selectAllVehicles(false)">全不选</button>
          <span id="vehicle_scan_summary" class="muted" style="flex:1;"></span>
        </div>

        <div id="vehicle_list_container" style="margin-top:10px;">
          <div class="empty-state">
            选择载具 <code>.fbmod</code> 后点击 <strong>「1. 扫描可搬迁载具」</strong>，工具会自动识别包内所有覆盖原版的载具及其完整依赖（模型、武器、特效、音频、Chunk）。
          </div>
        </div>

        <div id="vehicle_output_container" style="margin-top:10px;"></div>
      </section>

      <!-- Tool 2: Standalone Conflict Decisions Manager -->
      <section id="tool_pane_decisions" class="card hidden">
        <div class="card-head">
          <h3>交互式冲突决策表管理</h3>
          <span class="badge-opt">JSON 持久化 · 支持增量重选</span>
        </div>
        <div class="hint-line">
          导出融合包后如果对某些冲突字段（如精英兵护甲、伤害、射速、装备解锁）的取值不满意，可在这里直接打开已有 <code>decisions.json</code> 修改数值或添加批量规则，然后回「3. Mod 融合」重新出包，已选决策全部保留。
        </div>
        <div class="sub-panel">
          <div class="sub-panel-row">
            <div style="min-width:0; flex:1;">
              <strong style="color:var(--text-strong);">当前绑定决策表</strong>
              <div id="tool_decisions_hint" class="muted" style="margin-top:2px;">尚未指定决策表文件。</div>
            </div>
            <div style="display:flex; gap:8px; flex-wrap:wrap;">
              <button type="button" class="btn-primary" onclick="openDecisionsModal(false)">打开 / 编辑当前决策表</button>
              <button type="button" onclick="switchView('fuse'); openDecisionsModal(true);">去 Mod 融合扫描新冲突</button>
            </div>
          </div>
        </div>
      </section>

      <!-- Tool 3: Base Cache & Directories Quick Panel -->
      <section id="tool_pane_env" class="card hidden">
        <div class="card-head">
          <h3>原版资产缓存与常用目录</h3>
          <button type="button" class="btn-primary" onclick="openEnvModal()">编辑完整环境设置</button>
        </div>
        <div id="tool_env_cards" class="concept-grid" style="margin-bottom:0;"></div>
      </section>
    </div>
  </main>
</div>

<!-- Fixed Bottom Action Dock + Collapsible Log Drawer -->
<footer class="footer-dock">
  <div id="log_drawer" class="log-drawer hidden">
    <div class="log-drawer-head">
      <span>运行日志</span>
      <div style="display:flex; gap:6px;">
        <button type="button" class="btn-ghost" style="padding:2px 8px; font-size:11px;" onclick="clearLogBox()">清空</button>
        <button type="button" class="btn-ghost" style="padding:2px 8px; font-size:11px;" onclick="toggleLogDrawer(false)">收起</button>
      </div>
    </div>
    <div id="log_box" class="log-box">就绪。</div>
  </div>
  <div class="footer-log-strip" onclick="toggleLogDrawer()">
    <span style="display:inline-flex; align-items:center; gap:6px; min-width:0; flex:1;">
      <span id="log_toggle_icon">▸</span>
      <strong>日志</strong>
      <span id="log_latest_line" class="log-latest">就绪。</span>
    </span>
    <span>展开 / 收起</span>
  </div>
  <div class="footer-main">
    <input type="hidden" id="output_mode" value="split" />
    <div class="footer-left">
      <span id="footer_scope_text" class="footer-scope"></span>
    </div>
    <div class="footer-right">
      <button type="button" onclick="openOutDir()">打开保存目录</button>
      <button type="button" onclick="openModsDir()">打开 Mod 目录</button>
      <button type="button" class="btn-danger hidden" id="btn_stop_action" onclick="stopActiveJob()">停止</button>
      <button type="button" class="btn-primary" id="btn_primary_action" onclick="runPrimaryAction()">开始 Mod 拆分</button>
    </div>
  </div>
</footer>

<!-- Environment Paths & Base Asset Export Modal -->
<div id="env_modal" class="modal-backdrop hidden" onclick="if (event.target === this) closeEnvModal()">
  <div class="modal-box" style="width:min(760px, 95vw);">
    <div class="modal-head">
      <div class="modal-title-wrap">
        <span class="modal-title-icon">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path></svg>
        </span>
        <span>环境依赖设置（路径与原版资产）</span>
      </div>
      <button type="button" class="modal-close-btn" aria-label="关闭" onclick="closeEnvModal()">×</button>
    </div>
    <div class="modal-body" style="overflow-y:auto;">
      <div class="field-legend">
        <span class="field-legend-item"><span class="badge-req">* 必填</span> 完整流程必填</span>
        <span class="field-legend-item"><span class="badge-opt">可选</span> 可留空、自动填充或保持默认</span>
        <span class="muted">所有路径自动记住，下次打开无需重填。</span>
      </div>
      <div class="field-grid-2">
        <div class="field-col">
          <label><span>Mod Manager 安装目录</span><span class="badge-req">* 必填</span></label>
          <div class="input-group">
            <input type="text" id="manager_dir" placeholder="D:\FrostyTool\FrostyModManager" />
            <button type="button" onclick="browse('dir','manager_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col is-optional">
          <label><span>Mod Manager .fbmod 目录</span><span class="badge-opt">可选 · 自动填充</span></label>
          <div class="input-group">
            <input type="text" id="mods_dir" placeholder="默认自动填充 <Mod Manager>\Mods\bf1" />
            <button type="button" onclick="browse('dir','mods_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col is-optional">
          <label><span>战地 1 ModData 目录</span><span class="badge-opt">可选 · 预设比对</span></label>
          <div class="input-group">
            <input type="text" id="moddata_dir" placeholder="...\Battlefield 1\ModData" />
            <button type="button" onclick="browse('dir','moddata_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col">
          <label><span>《战地 1》游戏目录</span><span class="badge-req">* 必填</span></label>
          <div class="input-group">
            <input type="text" id="game_dir" placeholder="导出原版资产或自动导出 .fbproject 时需要" />
            <button type="button" onclick="browse('dir','game_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col is-optional">
          <label><span>Frosty Editor 目录</span><span class="badge-opt">可选 · 自动检测</span></label>
          <div class="input-group">
            <input type="text" id="frosty_dir" placeholder="同级 FrostyEditor 自动识别，也可手动选择" />
            <button type="button" onclick="browse('dir','frosty_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col">
          <label><span>输出保存目录</span><span class="badge-req">* 必填</span></label>
          <div class="input-group">
            <input type="text" id="out_dir" placeholder="保存拆分/融合后的 .fbmod 和 README" />
            <button type="button" onclick="browse('dir','out_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col field-span-2">
          <label><span>原版资产对照缓存目录</span><span class="badge-req">* 必填</span></label>
          <div class="input-group">
            <input type="text" id="base_dir" placeholder="由「一键导出原版资产」生成（含 ebx/loc/ant/tex，导出一次可永久复用）" />
            <button type="button" onclick="browse('dir','base_dir')">浏览</button>
            <button type="button" class="btn-danger hidden" id="btn_stop_export" onclick="stopActiveJob()">停止</button>
            <button type="button" class="btn-primary" id="btn_export_base" onclick="exportBaseAssets()">一键导出原版资产</button>
          </div>
          <div id="export_base_status"></div>
        </div>
      </div>
    </div>
    <div class="modal-foot">
      <span class="muted">若仅做「冲突检查」，只需配置 Mod Manager 目录即可。</span>
      <button type="button" class="btn-primary" onclick="closeEnvModal()">完成</button>
    </div>
  </div>
</div>

<!-- Interactive Field & Record Conflict Decisions Modal -->
<div id="decisions_modal" class="modal-backdrop hidden" onclick="if (event.target === this) closeDecisionsModal()">
  <div class="modal-box" style="width:min(1020px, 96vw); max-height:90vh;">
    <div class="modal-head">
      <div class="modal-title-wrap">
        <span>冲突决策表（按项选择保留数值）</span>
      </div>
      <button type="button" class="modal-close-btn" aria-label="关闭" onclick="closeDecisionsModal()">×</button>
    </div>
    <div class="modal-body" style="display:block;overflow-y:auto;">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
        <div id="dec_summary_bar" class="muted">准备中...</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button id="dec_btn_rescan" type="button" onclick="scanDecisionsIntoModal()">增量重扫（保留已选）</button>
          <button id="dec_btn_reload" type="button" onclick="loadDecisionsIntoModal()">重载文件</button>
        </div>
      </div>

      <!-- Prominent Scanning / Loading State -->
      <div id="dec_loading_banner" class="dec-loading-card hidden">
        <div class="dec-spinner" aria-hidden="true"></div>
        <div id="dec_loading_title" style="font-size:14.5px;font-weight:650;color:var(--text-strong);">正在扫描所选 Mod 的字段冲突…</div>
        <div id="dec_loading_timer" style="font-size:12.5px;font-weight:600;color:var(--accent-2);">已耗时 0.0 秒</div>
        <div class="dec-progress-track"><div class="dec-progress-indeterminate"></div></div>
        <div id="dec_loading_sub" class="muted" style="font-size:12px;">正在比对原版资产与各 Mod 的 EBX 字段差异，通常需要 3~10 秒，请稍候…</div>
      </div>

      <!-- Lightweight 1-Row Quick Action Bar + Single Entry for Advanced Rules -->
      <div id="dec_quick_bar" class="dec-quick-bar hidden">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0;">
          <span style="font-weight:600;color:var(--text-strong);white-space:nowrap;">快捷统一：</span>
          <select id="dec_quick_all_sel" style="width:auto;min-width:160px;max-width:260px;font-size:12.5px;padding:3px 8px;"></select>
          <button type="button" style="font-size:12.5px;padding:3px 10px;white-space:nowrap;" onclick="applyAllConflictsChoice()">应用到全部</button>
          <button id="dec_btn_adv_rules" type="button" style="font-size:12px;padding:3px 9px;white-space:nowrap;color:#475569;" onclick="toggleAdvRulesPanel()">⚙ 高级规则 ▾</button>
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
          <button type="button" style="font-size:12px;padding:2px 8px;" onclick="toggleAllDecisionGroups(true)">展开全部</button>
          <button type="button" style="font-size:12px;padding:2px 8px;" onclick="toggleAllDecisionGroups(false)">折叠全部</button>
        </div>
      </div>

      <!-- Collapsible Advanced Wildcard Batch Rules Panel (Opens directly under Quick Bar) -->
      <div id="dec_adv_rules_panel" class="adv-drawer hidden" style="margin-top:0;margin-bottom:10px;">
        <div class="adv-drawer-body" style="border-top:none;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <span class="muted" style="font-size:12px;">
              按路径/字段通配一次匹配整批冲突（优先级：下方单条选择 &gt; 批量规则 &gt; 默认策略）
            </span>
            <button type="button" style="font-size:11.5px;padding:2px 8px;" onclick="toggleAdvRulesPanel(false)">收起</button>
          </div>
          <div id="dec_batch_rules_list"></div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
            <input id="dec_rule_asset" type="text" placeholder="路径通配，如 gameplay/soldiers/*" style="flex:1;min-width:150px;width:auto;" />
            <input id="dec_rule_field" type="text" placeholder="字段通配，如 *Health*|*Armor*" style="flex:1;min-width:140px;width:auto;" />
            <select id="dec_rule_choice" style="width:auto;min-width:150px;max-width:220px;"></select>
            <button type="button" style="white-space:nowrap;" onclick="addBatchRuleFromUi()">+ 添加规则</button>
          </div>
        </div>
      </div>

      <!-- Compact Search & Filter Bar -->
      <div id="dec_filter_bar" class="dec-filter-bar hidden">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;flex:1;min-width:220px;">
          <input id="dec_filter_input" type="text" placeholder="🔍 搜索武器、路径、中文或英文字段（如 射速 / flare / Magazine）…"
                 style="width:min(380px, 100%);font-size:12px;padding:4px 9px;"
                 oninput="onDecFilterChange()" />
          <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;margin:0;white-space:nowrap;user-select:none;">
            <input id="dec_filter_new_only" type="checkbox" style="width:auto;margin:0;" onchange="onDecFilterChange()" />
            <span>仅看新增</span>
          </label>
        </div>
        <span id="dec_filter_count" class="muted" style="font-size:11.5px;white-space:nowrap;"></span>
      </div>

      <!-- Primary Visual Focus: Actual Conflict List -->
      <div id="dec_groups_container"></div>
      <div id="dec_records_container" style="margin-top:12px;"></div>
    </div>
    <div class="modal-foot" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
      <span id="dec_save_path_label" class="muted" style="font-size:12px;"></span>
      <div style="display:flex;gap:8px;">
        <button type="button" onclick="closeDecisionsModal()">取消</button>
        <button id="dec_btn_save_only" type="button" onclick="saveDecisionsFromModal(false)">仅保存决策表</button>
        <button id="dec_btn_save_fuse" type="button" class="btn-primary" onclick="saveDecisionsFromModal(true)">保存并立即融合</button>
      </div>
    </div>
  </div>
</div>

<!-- 0~7 Module Guide & Concept Explanation Modal -->
<div id="guide_modal" class="modal-backdrop hidden" onclick="if (event.target === this) closeGuideModal()">
  <div class="modal-box" style="width:min(860px, 95vw); max-height:86vh;">
    <div class="modal-head">
      <div class="modal-title-wrap">
        <span class="modal-title-icon">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>
        </span>
        <span>功能名词与 0~7 分类说明</span>
      </div>
      <button type="button" class="modal-close-btn" aria-label="关闭" onclick="closeGuideModal()">×</button>
    </div>
    <div class="modal-body" style="overflow-y:auto;">
      <div class="concept-grid">
        <div class="concept-card">
          <strong>冲突检查（只看会不会打架）</strong>
          把「待处理 Mod」和「已启用 Mod」做对比，告诉你哪些 Mod 改到了同一份游戏文件、能不能自动合并。<strong>无冲突</strong>可直接放进 Mod Manager；<strong>有冲突</strong>再去「Mod 拆分」或「Mod 融合」。
        </div>
        <div class="concept-card">
          <strong>分析包含内容（只看里面装了啥）</strong>
          不改任何文件，拆开目录统计所选 Mod 里分别有多少武器、地图、角色、语音、载具、UI 内容，方便你按需勾选要保留或剔除的分类。
        </div>
      </div>

      <table>
        <thead>
          <tr><th>编号与模块</th><th>包含内容</th><th>使用与举例说明</th></tr>
        </thead>
        <tbody>
          <tr>
            <td><strong>[0] 共享底座</strong><br><span class="muted">0_Shared（可选）</span></td>
            <td>多个拆出模块共同依赖的新增资产（共用贴图、声音、模型、数据表等）。</td>
            <td><strong>可选：</strong>勾选「启用 0_Shared 共享底座」后，共用新增资产会统一抽离到 <code>0_Shared.fbmod</code>，可以减少单个模块体积，但启用任意子包时<strong>必须同时勾选</strong> <code>0_Shared.fbmod</code>。默认不勾选（各子包独立内置，可任意单勾）。</td>
          </tr>
          <tr>
            <td><strong>[1] 武器与配备相关</strong><br><span class="muted">1_Weapons</span></td>
            <td>新增武器、兵种配备（医疗箱/弹药箱/榴弹/火箭筒等）、配件与反射镜、槽位、皮肤、枪声/武器动画及专属 UI 图标，以及对已有武器与配备模型/逻辑的改造。</td>
            <td>可按「新增 / 已有改造」细分；兵种表、菜单元数据、材质变体、本地化自动转为增量合并补丁，不会整表覆盖其他 Mod。</td>
          </tr>
          <tr>
            <td><strong>[2] 地图资源相关</strong><br><span class="muted">2_Maps</span></td>
            <td>地图地形、建筑、环境光照、场景资源与关卡加载配置。</td>
            <td>可按「场景资源 / 关卡配置」细分。举例：若地图里直接摆了该 Mod 新建的英雄箱或固定武器，只勾 2 时会自动把那几个必需的新建资源带进 2 防进图闪退（不会把其他武器/兵种混进来）；若只改天气、光照或原版建筑，则什么都不会多带。</td>
          </tr>
          <tr>
            <td><strong>[3] 兵种与角色相关</strong><br><span class="muted">3_Characters</span></td>
            <td>只管「外观与兵种」：新增士兵/英雄/阵营模型、新建兵种槽位与英雄单位、兵种天赋/专长、外观贴图及原版角色改造（不含原版语音替换；但新建角色强绑定的新建语音会自动随角色带入 3 防静音/报错）。</td>
            <td>可按「新增 / 已有改造」细分。与 [4] 语音分开：想「要新角色外观、保留原版语音」时，只勾 3、不勾 4。若该 Mod 给新建角色强绑定了新建语音，只勾 3 时会自动带入这些绑定语音（同时勾 3 和 4 且启用 0_Shared 时则抽入 0_Shared）。</td>
          </tr>
          <tr>
            <td><strong>[4] 角色语音相关</strong><br><span class="muted">4_Voices</span></td>
            <td>只管「声音台词」：士兵战场喊话、角色配音、旁白与播报员语音（不含角色模型）。</td>
            <td>与 [3] 模型分开：想「只换语音、保留原版模型」或「保留模型、去掉外语/二次元语音」时可单独开关。替换原版士兵喊话的语音永远只归 4，不会被 3 带走。</td>
          </tr>
          <tr>
            <td><strong>[5] 载具与重装备相关</strong><br><span class="muted">5_Vehicles</span></td>
            <td>新增或改造的坦克、飞机、船只、固定重武器及其专属音效与物理数据。</td>
            <td>可按「新增 / 已有改造」细分；涉及关卡动画库与队伍注册表时会转为增量合并。</td>
          </tr>
          <tr>
            <td><strong>[6] 背景音与图标/UI</strong><br><span class="muted">6_AudioUI</span></td>
            <td>背景音乐、全局 UI 音效、字体、加载图与图标贴图。</td>
            <td>可按「背景音 / 图标/UI」细分；共享 UI 贴图块自动转为块级差量补丁。</td>
          </tr>
          <tr>
            <td><strong>[7] 其它功能（兜底）</strong><br><span class="muted">7_Features</span></td>
            <td>① 不属于 1~6 的全局玩法、平衡修改、HUD 控件、按键绑定、镜头/模式逻辑等；② 你在 1~6 中<strong>未勾选</strong>的模块。</td>
            <td><strong>自动生成，无需手动勾选。</strong>其余未勾选的分类与不属于 1~6 的全局功能会自动归入此包；导出后按需在 Mod Manager 决定是否启用。</td>
          </tr>
        </tbody>
      </table>

      <div class="concept-card" style="margin-top:10px;">
        <strong>拆分的两种常见用法</strong>
        · <strong>只要某几项：</strong>只勾想要的 1~6 分类导出后，在 Frosty Mod Manager 只启用这几个带后缀的包即可。<br>
        · <strong>只想去掉某几项：</strong>只勾想剔除的分类导出后，在 Frosty Mod Manager 只启用 <code>7_Features</code> 即可（不启用拆出的那几个包）。
      </div>
      <div class="concept-card" style="margin-top:8px;">
        <strong>跨模块依赖会分到哪？（举例说明）</strong>
        · <strong>替换原版内容</strong>（如替换原版士兵喊话、改原版角色外观）：永远只留在各自模块（例如语音替换只归 <code>4</code>），绝对不会被其他模块拉走。<br>
        · <strong>一个模块直接用到了另一个模块「新建」的资源</strong>（例如：新建角色直接绑定了新建语音，或地图里摆了新建英雄箱/新建机枪）：<br>
        　① 只勾其中一个模块 → 被用到的那几个新建资源自动跟进该包（防进图闪退/静音，不带无关内容）；<br>
        　② 两个模块都勾且不启用 <code>0_Shared</code>（默认）→ 两边各存一份（同时启用不冲突，单独开一个也能进游戏）；<br>
        　③ 两个模块都勾且启用 <code>0_Shared</code> → 统一抽进 <code>0_Shared.fbmod</code> 省体积（启用任意子包时必须同时勾 <code>0_Shared.fbmod</code>）。
      </div>
    </div>
    <div class="modal-foot">
      <span class="muted">按 Esc 可随时关闭此说明</span>
      <button type="button" class="btn-primary" onclick="closeGuideModal()">我知道了</button>
    </div>
  </div>
</div>

<!-- Principle & FAQ (QA) Modal (hot-loaded from QA.md) -->
<div id="qa_modal" class="modal-backdrop hidden" onclick="if (event.target === this) closeQaModal()">
  <div class="modal-box" style="width:min(880px, 95vw); max-height:86vh;">
    <div class="modal-head">
      <div class="modal-title-wrap">
        <span class="modal-title-icon" style="background:#f5f3ff; color:#6d28d9; border-color:#ddd6fe;">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>
        </span>
        <span>常见问答 (QA) · Mod 冲突原因与拆分/融合原理</span>
      </div>
      <div style="display:flex; align-items:center; gap:8px;">
        <button id="btn_refresh_qa" type="button" class="btn-ghost" style="padding:4px 10px; font-size:12px;" onclick="refreshQaDoc(true)">🔄 热刷新</button>
        <button type="button" class="modal-close-btn" aria-label="关闭" onclick="closeQaModal()">×</button>
      </div>
    </div>
    <div class="modal-body" style="overflow-y:auto;">
      <div id="qa_meta_bar" class="hint-line" style="margin-bottom:10px;">正在读取 QA.md ...</div>
      <div id="qa_list" class="qa-list"></div>
    </div>
    <div class="modal-foot">
      <span id="qa_path_hint" class="muted" style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:72%;">来源：QA.md（支持修改后热刷新）</span>
      <button type="button" class="btn-primary" onclick="closeQaModal()">我知道了</button>
    </div>
  </div>
</div>

<script>
let activeView = "split";
let inputFiles = [];
let selectedInputPaths = new Set();
let managerMods = [];
let selectedComparePaths = new Set();
let savedSelectedInputPaths = null;
let savedSelectedComparePaths = null;
let inputListLoaded = false;
let modListLoaded = false;
let listSourceDir = "";
let inspectData = null;
let lastCleanFiles = [];
let pollTimer = null;
let activeJobAction = "";

function esc(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtMB(bytes) {
  const b = Number(bytes || 0);
  if (b >= 1024 * 1024 * 1024) return (b / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  return (b / (1024 * 1024)).toFixed(2) + " MB";
}
function updateLogLatest(text) {
  const el = document.getElementById("log_latest_line");
  if (!el) return;
  const parts = String(text || "").split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  el.textContent = parts.length ? parts[parts.length - 1] : "就绪。";
}
function logMsg(s) {
  const box = document.getElementById("log_box");
  box.textContent += (box.textContent === "就绪。" ? "" : "\n") + s;
  box.scrollTop = box.scrollHeight;
  updateLogLatest(box.textContent);
}
function clearLogBox() {
  const box = document.getElementById("log_box");
  if (box) box.textContent = "就绪。";
  updateLogLatest("就绪。");
}
function toggleLogDrawer(forceOpen) {
  const drawer = document.getElementById("log_drawer");
  const icon = document.getElementById("log_toggle_icon");
  if (!drawer) return;
  const willOpen = typeof forceOpen === "boolean" ? forceOpen : drawer.classList.contains("hidden");
  drawer.classList.toggle("hidden", !willOpen);
  if (icon) icon.textContent = willOpen ? "▾" : "▸";
}
function openEnvModal() {
  const el = document.getElementById("env_modal");
  if (el) el.classList.remove("hidden");
}
function closeEnvModal() {
  const el = document.getElementById("env_modal");
  if (el) el.classList.add("hidden");
}
function openGuideModal() {
  const el = document.getElementById("guide_modal");
  if (el) el.classList.remove("hidden");
}
function closeGuideModal() {
  const el = document.getElementById("guide_modal");
  if (el) el.classList.add("hidden");
}
let qaLoading = false;
async function refreshQaDoc(showFeedback = false) {
  if (qaLoading) return;
  qaLoading = true;
  const btn = document.getElementById("btn_refresh_qa");
  if (btn) { btn.disabled = true; btn.textContent = "刷新中..."; }
  try {
    const data = await api("/api/qa");
    const metaBar = document.getElementById("qa_meta_bar");
    const listEl = document.getElementById("qa_list");
    const pathEl = document.getElementById("qa_path_hint");
    if (metaBar) {
      metaBar.innerHTML = data.intro_html || "支持编辑独立 <code>QA.md</code> 后点击右上角「热刷新」立即生效。";
    }
    if (pathEl) {
      pathEl.textContent = data.mtime_str
        ? `文档：${data.path}（更新于 ${data.mtime_str}）`
        : `文档：${data.path || "QA.md"}`;
      pathEl.title = data.path || "";
    }
    if (listEl) {
      if (!data.items || !data.items.length) {
        listEl.innerHTML = `<div class="empty-state">暂无 QA 条目，请检查 <code>QA.md</code> 内容格式（使用 <code>## Q1 | 问题标题</code> 分节）。</div>`;
      } else {
        listEl.innerHTML = data.items.map(it => `
          <details class="qa-card"${it.default_open ? " open" : ""}>
            <summary><span class="qa-q"><span class="qa-num">${esc(it.num)}</span><span>${esc(it.question)}</span></span></summary>
            <div class="qa-body">${it.body_html || ""}</div>
          </details>
        `).join("");
      }
    }
    if (showFeedback) {
      logMsg(`已热刷新 QA 文档（${(data.items || []).length} 条，更新时间 ${data.mtime_str || "未知"}）。`);
    }
  } catch (e) {
    const metaBar = document.getElementById("qa_meta_bar");
    if (metaBar) metaBar.textContent = "读取 QA.md 失败：" + e.message;
  } finally {
    qaLoading = false;
    if (btn) { btn.disabled = false; btn.textContent = "🔄 热刷新"; }
  }
}
function openQaModal() {
  const el = document.getElementById("qa_modal");
  if (el) el.classList.remove("hidden");
  refreshQaDoc(false);
}
function closeQaModal() {
  const el = document.getElementById("qa_modal");
  if (el) el.classList.add("hidden");
}

async function api(url, method = "GET", body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(url, opts);
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

const PREF_KEYS = ["manager_dir","mods_dir","moddata_dir","input_dir","input_mod","base_dir","out_dir","compare_dir","frosty_dir","game_dir","fuse_name","vehicle_mod_path"];
let saveTimer = null;
let activeTool = "vehicle";
let pickersCollapsed = false;

function scheduleSavePrefs() {
  if (saveTimer) clearTimeout(saveTimer);
  saveTimer = setTimeout(savePrefs, 350);
}

function getActiveInputs() {
  if (selectedInputPaths.size > 0) return Array.from(selectedInputPaths);
  const single = document.getElementById("input_mod").value.trim();
  return single ? [single] : [];
}

function getFuseScope() {
  const pending = getActiveInputs();
  const existing = Array.from(selectedComparePaths);
  const seen = new Set();
  const combined = [];
  [...pending, ...existing].forEach(p => {
    const key = String(p || "").trim().replace(/\//g, "\\").toLowerCase();
    if (!key || seen.has(key)) return;
    seen.add(key);
    combined.push(p);
  });
  return { pending, existing, combined };
}

function getModeTargetInputs() {
  return activeView === "fuse" ? getFuseScope().combined : getActiveInputs();
}

function togglePickersCollapsed(forceState) {
  pickersCollapsed = typeof forceState === "boolean" ? forceState : !pickersCollapsed;
  updateViewUI();
}

function updateFuseAdvSummary() {
  const el = document.getElementById("fuse_adv_summary");
  if (!el) return;
  const splitCats = !!(document.getElementById("fuse_split_categories") || {}).checked;
  const mb = parseInt((document.getElementById("max_part_mb") || {}).value || "0", 10) || 0;
  const dec = ((document.getElementById("decisions_path") || {}).value || "").trim();
  const parts = [
    splitCats ? "按 7 类分包" : "直合总包",
    mb > 0 ? `单包上限 ${mb >= 1024 ? (mb / 1024) + "GB" : mb + "MB"}` : "不限体积",
  ];
  if (dec) parts.push("已指定决策表");
  el.textContent = parts.join(" · ");
}

function switchView(view, skipSave = false) {
  if (!["check", "split", "fuse", "tools"].includes(view)) view = "split";
  activeView = view;
  const modeEl = document.getElementById("output_mode");
  if (view === "split" || view === "fuse") {
    if (modeEl) modeEl.value = view;
  }
  if (!skipSave) savePrefs();
  updateViewUI();
  if (view === "tools") {
    switchTool(activeTool, true);
  }
}

function switchTool(tool, skipSave = false) {
  if (!["vehicle", "decisions", "env"].includes(tool)) tool = "vehicle";
  activeTool = tool;
  ["vehicle", "decisions", "env"].forEach(t => {
    const tab = document.getElementById("tool_tab_" + t);
    const pane = document.getElementById("tool_pane_" + t);
    if (tab) tab.classList.toggle("active", t === tool);
    if (pane) pane.classList.toggle("hidden", t !== tool);
  });
  if (tool === "vehicle") refreshVehicleQuickPick();
  if (tool === "decisions") updateDecisionsHint();
  if (tool === "env") renderToolEnvCards();
  if (!skipSave) savePrefs();
  updateViewUI();
}

function runPrimaryAction() {
  if (activeView === "check") checkConflicts();
  else if (activeView === "tools") {
    if (activeTool === "vehicle") runVehicleRelocate();
    else if (activeTool === "decisions") openDecisionsModal(false);
    else openEnvModal();
  }
  else startSplit();
}

function updateViewUI() {
  const isCheck = activeView === "check";
  const isSplit = activeView === "split";
  const isFuse = activeView === "fuse";
  const isTools = activeView === "tools";

  ["check", "split", "fuse", "tools"].forEach(v => {
    const btn = document.getElementById("nav_" + v);
    if (btn) btn.classList.toggle("active", activeView === v);
  });

  const collapseBar = document.getElementById("picker_collapse_bar");
  const grid = document.getElementById("picker_grid");
  const toolbox = document.getElementById("panel_toolbox");
  if (collapseBar) collapseBar.classList.toggle("hidden", isTools);
  if (grid) {
    grid.classList.toggle("dual", isCheck || isFuse);
    grid.classList.toggle("hidden", isTools || pickersCollapsed);
  }
  if (toolbox) toolbox.classList.toggle("hidden", !isTools);

  document.getElementById("panel_enabled").classList.toggle("hidden", isSplit || isTools);
  document.getElementById("panel_conflict_result").classList.toggle("hidden", !isCheck);
  document.getElementById("panel_fuse_opts").classList.toggle("hidden", !isFuse);
  document.getElementById("panel_modules").classList.toggle("hidden", isCheck || isTools);
  document.getElementById("footer_split_opts").classList.toggle("hidden", isCheck || isTools);

  const hintEl = document.getElementById("enabled_panel_hint");
  if (hintEl) hintEl.textContent = isFuse ? "勾选后会与左侧待处理 Mod 一并融合" : "用于与左侧待处理 Mod 比对冲突";

  const scope = getFuseScope();
  const pendingCnt = scope.pending.length;
  const enabledCnt = scope.existing.length;
  const totalFuseCnt = scope.combined.length;

  const navPending = document.getElementById("nav_cnt_pending");
  const navEnabled = document.getElementById("nav_cnt_enabled");
  if (navPending) navPending.textContent = String(pendingCnt);
  if (navEnabled) navEnabled.textContent = String(enabledCnt);

  const pickerSum = document.getElementById("picker_summary_text");
  const toggleBtn = document.getElementById("btn_toggle_pickers");
  if (pickerSum) {
    pickerSum.innerHTML = isSplit
      ? `<strong>Mod 选择区：</strong>已选待处理 Mod <strong>${pendingCnt}</strong> 个`
      : `<strong>Mod 选择区：</strong>已选待处理 <strong>${pendingCnt}</strong> 个 · 已启用 <strong>${enabledCnt}</strong> 个`;
  }
  if (toggleBtn) {
    toggleBtn.textContent = pickersCollapsed ? "▸ 展开 Mod 选择区" : "▾ 收起 Mod 选择区";
  }

  const titleEl = document.getElementById("view_title");
  const descEl = document.getElementById("view_desc");
  const modPanelTitle = document.getElementById("modules_panel_title");
  const modHintLine = document.getElementById("modules_hint_line");
  const footerScope = document.getElementById("footer_scope_text");
  const fuseBadge = document.getElementById("fuse_scope_badge");
  const btn = document.getElementById("btn_primary_action");

  if (isCheck) {
    if (titleEl) titleEl.textContent = "1. 冲突检查";
    if (descEl) descEl.textContent = "比对「待处理 Mod」和「已启用 Mod」有没有互相覆盖的资源；无冲突可直接放入 Mod Manager，有冲突再切去拆分或融合。";
    if (footerScope) footerScope.textContent = `待检查 ${pendingCnt} 个 · 比对 ${enabledCnt} 个已启用`;
    if (btn && !btn.disabled) btn.textContent = "检查是否冲突";
  } else if (isSplit) {
    if (titleEl) titleEl.textContent = "2. Mod 拆分";
    if (descEl) descEl.textContent = "按勾选的分类把待处理 Mod 拆成带对应后缀的独立包，方便只保留或剔除其中某几项。";
    if (modPanelTitle) modPanelTitle.textContent = "包含内容与模块勾选（0~7 分类）";
    if (modHintLine) modHintLine.textContent = "先点「分析包含内容」查看分类：勾选大项（如 [3]）导出合并包（-3_Characters）；改勾下方子项（如 3a / 3b）则单独拆出 -3a_CharactersNew / -3b_CharactersModified，其余内容自动归入 -7_Features。";
    if (footerScope) footerScope.textContent = `仅拆分待处理 Mod：${pendingCnt} 个`;
    if (btn && !btn.disabled) btn.textContent = "开始 Mod 拆分";
  } else if (isFuse) {
    if (titleEl) titleEl.textContent = "3. Mod 融合";
    if (descEl) descEl.textContent = "把「待处理 Mod + 已启用 Mod」合并为融合包；可自动合并共享表，遇到同字段冲突可用决策表自由挑选。";
    if (modPanelTitle) modPanelTitle.textContent = "融合分类勾选（0~7 分类）";
    if (modHintLine) modHintLine.textContent = "先点「分析包含内容」，默认全选 1~6 即可直接点击右下角「开始 Mod 融合」。";
    if (fuseBadge) fuseBadge.textContent = `待处理 ${pendingCnt} + 已启用 ${enabledCnt} = 去重 ${totalFuseCnt} 个`;
    if (footerScope) footerScope.textContent = `融合范围：去重后共 ${totalFuseCnt} 个 Mod`;
    if (btn && !btn.disabled) btn.textContent = "开始 Mod 融合";
  } else {
    if (titleEl) titleEl.textContent = "实用工具箱";
    if (descEl) descEl.textContent = "专项辅助小工具集中入口，不影响主线「冲突检查 / 拆分 / 融合」流程。";
    if (activeTool === "vehicle") {
      const checkedVeh = document.querySelectorAll(".veh-check:checked").length;
      if (footerScope) footerScope.textContent = checkedVeh ? `已勾选 ${checkedVeh} 辆待转独立包的载具` : "载具转独立包：请先扫描载具 Mod";
      if (btn && !btn.disabled) btn.textContent = "生成独立载具包";
    } else if (activeTool === "decisions") {
      if (footerScope) footerScope.textContent = "冲突决策表管理";
      if (btn && !btn.disabled) btn.textContent = "打开决策表";
    } else {
      if (footerScope) footerScope.textContent = "原版资产缓存与目录管理";
      if (btn && !btn.disabled) btn.textContent = "打开环境设置";
    }
  }
  updateFuseAdvSummary();
  if (inspectData && (isSplit || isFuse)) renderModuleCards(true);
  updateSplitPreview();
  renderDupVersionWarn();
}

// ---- Multi-Version / Duplicate Mod Detection (live client mirror of split_mod.detect_mod_version_duplicates) ----
const MOD_BRACKET_VER_RE = /[\[\(（【]\s*(?:v|ver|version|rev|r|u|update|build)?\d+(?:[._-]\d+)*[a-z0-9._-]*\s*[\]\)）】]/gi;
const MOD_TRAILING_VER_RE = /[-_.\s]+(?:v|ver|version|rev|r|u|update|build)?\d+(?:[._-]\d+)*[a-z]?$/i;
const MOD_TRAILING_TAG_RE = /[-_.\s]+(?:u\d+|prototype|beta|alpha|test|final|full|lite|fix|hotfix|4k|2k|1k|hd|sd|repack|new|old)$/i;

function normalizeModFamilyKey(filename) {
  let stem = String(filename || "").trim().replace(/\.(?:fbmod|fbproject)$/i, "");
  stem = stem.replace(MOD_BRACKET_VER_RE, " ").trim();
  for (let i = 0; i < 6; i++) {
    let nxt = stem.replace(MOD_TRAILING_VER_RE, "").replace(MOD_TRAILING_TAG_RE, "").replace(/^[\s\-_.]+|[\s\-_.]+$/g, "");
    if (nxt === stem) break;
    stem = nxt;
  }
  const key = stem.replace(/[\s\-_.]+/g, "_").replace(/^_+|_+$/g, "").toLowerCase();
  return key.length >= 3 ? key : "";
}

function normalizeModTitleKey(title) {
  let txt = String(title || "").trim().replace(MOD_BRACKET_VER_RE, " ").trim();
  for (let i = 0; i < 6; i++) {
    let nxt = txt.replace(MOD_TRAILING_VER_RE, "").replace(MOD_TRAILING_TAG_RE, "").replace(/^[\s\-_./|]+|[\s\-_./|]+$/g, "");
    if (nxt === txt) break;
    txt = nxt;
  }
  const key = txt.replace(/[\s\-_./|]+/g, "_").replace(/^_+|_+$/g, "").toLowerCase();
  return key.length >= 4 ? key : "";
}

function pathBasename(p) {
  const parts = String(p || "").split(/[\\/]/);
  return parts[parts.length - 1] || "";
}

function detectDuplicateVersionsClient() {
  const inputByPath = new Map();
  inputFiles.forEach(f => inputByPath.set(String(f.path || "").replace(/\//g, "\\").toLowerCase(), f));
  const mgrByPath = new Map();
  managerMods.forEach(m => mgrByPath.set(String(m.path || "").replace(/\//g, "\\").toLowerCase(), m));

  const combined = [];
  const seenPaths = new Set();
  const pushItem = (p, source, lookup) => {
    const cleanP = String(p || "").trim();
    if (!cleanP) return;
    const normP = cleanP.replace(/\//g, "\\").toLowerCase();
    if (seenPaths.has(normP)) return;
    seenPaths.add(normP);
    const meta = lookup.get(normP) || {};
    const filename = meta.filename || pathBasename(cleanP);
    if (!filename) return;
    const title = meta.title || "";
    const display = meta.display || (title ? `${filename} (${title})` : filename);
    combined.push({
      path: cleanP,
      filename,
      title,
      display,
      source,
      source_label: source === "pending" ? "待处理" : "已启用",
      family_key: normalizeModFamilyKey(filename),
      title_key: normalizeModTitleKey(title),
    });
  };

  getActiveInputs().forEach(p => pushItem(p, "pending", inputByPath));
  if (activeView !== "split") {
    Array.from(selectedComparePaths).forEach(p => pushItem(p, "existing", mgrByPath));
  }
  if (combined.length < 2) return [];

  const parent = combined.map((_, i) => i);
  const find = x => { while (parent[x] !== x) { parent[x] = parent[parent[x]]; x = parent[x]; } return x; };
  const union = (a, b) => { const ra = find(a), rb = find(b); if (ra !== rb) parent[rb] = ra; };
  const byKey = new Map();
  combined.forEach((it, i) => {
    if (it.family_key) {
      const k = "fn:" + it.family_key;
      if (byKey.has(k)) union(i, byKey.get(k)); else byKey.set(k, i);
    }
    if (it.title_key) {
      const k = "tt:" + it.title_key;
      if (byKey.has(k)) union(i, byKey.get(k)); else byKey.set(k, i);
    }
  });
  const map = new Map();
  combined.forEach((it, i) => {
    const r = find(i);
    if (!map.has(r)) map.set(r, []);
    map.get(r).push(it);
  });
  const groups = [];
  map.forEach(members => {
    if (members.length < 2) return;
    const srcs = new Set(members.map(m => m.source));
    let scope = "existing_only", scope_label = "已启用内部";
    if (srcs.has("pending") && srcs.has("existing")) { scope = "cross"; scope_label = "待处理 ↔ 已启用"; }
    else if (srcs.has("pending")) { scope = "pending_only"; scope_label = "待处理内部"; }
    groups.push({ family: members[0].family_key || members[0].filename, scope, scope_label, items: members });
  });
  const rank = { cross: 0, pending_only: 1, existing_only: 2 };
  groups.sort((a, b) => (rank[a.scope] - rank[b.scope]) || a.family.localeCompare(b.family));
  return groups;
}

function buildDupGroupsHtml(groups) {
  if (!groups || !groups.length) return "";
  const itemsHtml = groups.slice(0, 12).map(g => {
    const listTxt = (g.items || []).map(it => {
      const label = it.display || (it.title ? `${it.filename} (${it.title})` : it.filename);
      return `<code>[${esc(it.source_label || (it.source === "pending" ? "待处理" : "已启用"))}] ${esc(label)}</code>`;
    }).join(" ↔ ");
    return `<li style="margin:3px 0;"><span class="tag-warn">${esc(g.scope_label || "")}</span> ${listTxt}</li>`;
  }).join("");
  const more = groups.length > 12 ? `<div class="muted" style="margin-top:4px;">另有 ${groups.length - 12} 组多版本重复项。</div>` : "";
  return `
    <div class="banner banner-warn" style="margin-top:0;">
      <strong>⚠ 检测到同一 Mod 存在多个版本（共 ${groups.length} 组），请只保留/勾选其中 1 个版本：</strong>
      <div class="muted" style="margin-top:2px;">同一 Mod 同时勾选多个版本会导致重复加载或大面积冲突，建议取消勾选旧版本后再继续。</div>
      <ul style="margin:6px 0 0 18px; padding:0; list-style:disc;">${itemsHtml}</ul>
      ${more}
    </div>
  `;
}

function renderDupVersionWarn() {
  const el = document.getElementById("dup_version_warn");
  if (!el) return;
  el.innerHTML = buildDupGroupsHtml(detectDuplicateVersionsClient());
}

function updateSharedPolicyHint() {
  const el = document.getElementById("shared_policy_hint");
  const bar = document.getElementById("footer_split_opts");
  const chk = document.getElementById("use_shared_base");
  const useShared = !!(chk && chk.checked);
  if (bar) bar.classList.toggle("is-active", useShared);
  if (!el) return;
  el.classList.toggle("hidden", !useShared);
  if (useShared) {
    el.innerHTML = `共用新增资产将抽离到 <code>0_Shared.fbmod</code>，启用任意子包时<strong>必须同时勾选</strong>它`;
  }
}

function updateEnvSummary() {
  const items = [
    { label: "Mod Manager", ok: !!document.getElementById("manager_dir").value.trim() },
    { label: "原版缓存", ok: !!document.getElementById("base_dir").value.trim() },
    { label: "保存目录", ok: !!document.getElementById("out_dir").value.trim() },
  ];
  const el = document.getElementById("env_summary_chips");
  if (el) {
    el.innerHTML = items.map(it =>
      `<span class="env-chip${it.ok ? " ok" : ""}" onclick="openEnvModal()">${it.ok ? "✓" : "○"} ${esc(it.label)}</span>`
    ).join("");
  }
  const allOk = items.every(it => it.ok);
  const missingLabels = items.filter(it => !it.ok).map(it => it.label);
  const navEnv = document.getElementById("nav_env");
  const navEnvSub = document.getElementById("nav_env_sub");
  if (navEnv) {
    navEnv.classList.toggle("nav-env-ok", allOk);
    navEnv.classList.toggle("nav-env-warn", !allOk);
  }
  if (navEnvSub) {
    navEnvSub.textContent = allOk
      ? "✓ 路径与原版资产已就绪"
      : `⚠ 待配置：${missingLabels.join(" / ")}`;
  }
}

document.querySelectorAll('input[name="cmp_mode"]').forEach(el => {
  el.addEventListener("change", () => {
    savePrefs();
    syncCompareMode(el.value);
  });
});
document.getElementById("manager_dir").addEventListener("change", () => {
  const md = document.getElementById("manager_dir").value.trim();
  const modsEl = document.getElementById("mods_dir");
  if (md && !modsEl.value.trim()) {
    modsEl.value = md.replace(/[\\/]+$/, "") + "\\Mods\\bf1";
  }
  savePrefs();
  refreshPacks(true);
});
document.getElementById("moddata_dir").addEventListener("change", () => {
  const mdd = document.getElementById("moddata_dir").value.trim();
  const gameEl = document.getElementById("game_dir");
  if (mdd && !gameEl.value.trim() && /[\\/]ModData[\\/]?$/i.test(mdd)) {
    gameEl.value = mdd.replace(/[\\/]ModData[\\/]?$/i, "");
  }
  savePrefs();
  refreshPacks(true);
});
document.getElementById("game_dir").addEventListener("change", () => {
  const gd = document.getElementById("game_dir").value.trim();
  const mddEl = document.getElementById("moddata_dir");
  if (gd && !mddEl.value.trim()) {
    mddEl.value = gd.replace(/[\\/]+$/, "") + "\\ModData";
  }
  savePrefs();
  refreshPacks(true);
});
document.getElementById("compare_dir").addEventListener("change", () => {
  savePrefs();
  const mode = document.querySelector('input[name="cmp_mode"]:checked').value;
  if (mode === "custom" && document.getElementById("compare_dir").value.trim()) {
    refreshModList(true);
  }
});
document.getElementById("input_dir").addEventListener("change", () => {
  savedSelectedInputPaths = null;
  savePrefs();
  if (document.getElementById("input_dir").value.trim()) refreshInputList(true);
});
document.getElementById("input_recursive").addEventListener("change", () => {
  savePrefs();
  if (document.getElementById("input_dir").value.trim()) refreshInputList(true);
});
document.getElementById("use_shared_base").addEventListener("change", () => {
  updateSharedPolicyHint();
  savePrefs();
});
document.getElementById("fuse_split_categories").addEventListener("change", () => { updateFuseAdvSummary(); savePrefs(); });
document.getElementById("fuse_conflict_policy").addEventListener("change", () => { updateFusePolicyHint(); savePrefs(); });
function updateFusePolicyHint() {
  const el = document.getElementById("fuse_conflict_policy");
  const hint = document.getElementById("fuse_conflict_policy_hint");
  if (!el || !hint) return;
  if (el.value === "whole_mod") {
    hint.innerHTML = "<strong>整包隔离（安全稳妥）：</strong>若某个 Mod 与其他 Mod 存在不可自动合并的硬冲突，该 Mod 的<strong>全部功能都不会进入融合包</strong>，而是整包输出为「冲突独立包」，零半截拆包风险。";
  } else {
    hint.innerHTML = "<strong>尝试强行融合：</strong>不冲突部分全部并入融合包，仅将硬冲突资产及强关联数据块单独输出为「冲突独立包」，供你在 Mod Manager 放在融合包之后按需启用。";
  }
}
document.getElementById("max_part_mb").addEventListener("change", () => { updateFuseAdvSummary(); savePrefs(); });
["mods_dir","input_mod","base_dir","out_dir","frosty_dir","fuse_name","vehicle_mod_path"].forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener("change", () => {
    if (id === "input_mod") updateViewUI();
    if (id === "fuse_name" || id === "out_dir") syncDecisionsPathWithFuseName();
    savePrefs();
  });
});
PREF_KEYS.forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener("input", () => {
    if (id === "fuse_name" || id === "out_dir") syncDecisionsPathWithFuseName();
    scheduleSavePrefs();
  });
});

let prefsLoaded = false;

async function loadPrefs() {
  try {
    const p = await api("/api/prefs");
    PREF_KEYS.forEach(k => { if (p[k]) document.getElementById(k).value = p[k]; });
    if (!document.getElementById("fuse_name").value.trim()) document.getElementById("fuse_name").value = "Fused";
    document.getElementById("input_recursive").checked = !!p.input_recursive;
    document.getElementById("use_shared_base").checked = (p.shared_policy === "shared");
    document.getElementById("fuse_split_categories").checked = !!p.split_categories;
    const polEl = document.getElementById("fuse_conflict_policy");
    if (polEl) polEl.value = (p.conflict_policy === "whole_mod") ? "whole_mod" : "asset";
    const decEl = document.getElementById("decisions_path");
    if (decEl && p.decisions_path) decEl.value = p.decisions_path;
    syncDecisionsPathWithFuseName();
    updateFusePolicyHint();
    updateDecisionsHint();
    savedSelectedInputPaths = Array.isArray(p.selected_input_paths) ? p.selected_input_paths : null;
    savedSelectedComparePaths = Array.isArray(p.selected_compare_paths) ? p.selected_compare_paths : null;
    const initMode = p.output_mode === "fuse" ? "fuse" : "split";
    const initView = ["check", "split", "fuse", "tools"].includes(p.active_view) ? p.active_view : initMode;
    activeTool = ["vehicle", "decisions", "env"].includes(p.active_tool) ? p.active_tool : "vehicle";
    document.getElementById("output_mode").value = initMode;
    if (p.max_part_mb !== undefined && p.max_part_mb !== null) document.getElementById("max_part_mb").value = String(p.max_part_mb);
    if (p.input_sort) document.getElementById("input_sort").value = p.input_sort;
    if (p.mod_sort) document.getElementById("mod_sort").value = p.mod_sort;
    const savedMode = p.cmp_mode || "all";
    const radio = document.querySelector(`input[name="cmp_mode"][value="${savedMode}"]`);
    if (radio) radio.checked = true;
    document.getElementById("custom_dir_row").classList.toggle("hidden", savedMode !== "custom");
    updateEnvSummary();
    updateSharedPolicyHint();
    switchView(initView, true);
    refreshQaDoc(false);
    const coreFilled = !!(p.manager_dir && p.base_dir && p.out_dir);
    if (!coreFilled) openEnvModal();
    if (p.manager_dir || p.moddata_dir) refreshPacks(true);
    if (p.input_dir) refreshInputList(true);
    if (p.mods_dir || p.manager_dir || (savedMode === "custom" && p.compare_dir)) {
      syncCompareMode(savedMode);
    }
  } catch (e) {
    updateEnvSummary();
    updateSharedPolicyHint();
    switchView("split", true);
  } finally {
    prefsLoaded = true;
  }
}

async function savePrefs() {
  if (!prefsLoaded) return;
  updateEnvSummary();
  updateViewUI();
  const body = {};
  PREF_KEYS.forEach(k => { body[k] = document.getElementById(k).value.trim(); });
  body.input_recursive = document.getElementById("input_recursive").checked;
  body.shared_policy = document.getElementById("use_shared_base").checked ? "shared" : "duplicate";
  body.split_categories = document.getElementById("fuse_split_categories").checked;
  const polEl = document.getElementById("fuse_conflict_policy");
  body.conflict_policy = polEl ? polEl.value : "asset";
  const decEl = document.getElementById("decisions_path");
  body.decisions_path = decEl ? decEl.value.trim() : "";
  body.output_mode = document.getElementById("output_mode").value;
  body.active_view = activeView;
  body.active_tool = activeTool;
  body.max_part_mb = document.getElementById("max_part_mb").value;
  body.input_sort = document.getElementById("input_sort").value;
  body.mod_sort = document.getElementById("mod_sort").value;
  if (inputListLoaded) {
    body.selected_input_paths = Array.from(selectedInputPaths);
    savedSelectedInputPaths = body.selected_input_paths;
  }
  if (modListLoaded) {
    body.selected_compare_paths = Array.from(selectedComparePaths);
    savedSelectedComparePaths = body.selected_compare_paths;
  }
  const checkedMode = document.querySelector('input[name="cmp_mode"]:checked');
  body.cmp_mode = checkedMode ? checkedMode.value : "all";
  try { await api("/api/prefs", "POST", body); } catch (e) {}
}

async function browse(kind, targetId) {
  let initial = document.getElementById(targetId).value.trim();
  if (targetId === "compare_dir" && !initial) {
    initial = document.getElementById("moddata_dir").value.trim();
  }
  const titleMap = {
    manager_dir: "选择 Frosty Mod Manager 安装目录",
    moddata_dir: "选择《战地 1》ModData 目录",
    mods_dir: "选择 Mod Manager 的 .fbmod 目录",
    input_dir: "选择包含 .fbmod / .fbproject 的文件夹",
    input_mod: "选择单个 .fbmod 或 .fbproject 文件",
    base_dir: "选择原版资产对照缓存目录",
    out_dir: "选择输出保存目录",
    frosty_dir: "选择 Frosty Editor 安装目录",
    game_dir: "选择《战地 1》游戏根目录",
    compare_dir: "选择 ModData 预设子目录或自定义 .fbmod 目录",
    vehicle_mod_path: "选择原版覆盖型载具 .fbmod 文件",
  };
  const chosen = await openFsPicker(kind, initial, titleMap[targetId] || (kind === "file" ? "选择文件" : "选择目录"));
  if (!chosen) return;
  document.getElementById(targetId).value = chosen;
  if (targetId === "manager_dir" && !document.getElementById("mods_dir").value.trim()) {
    document.getElementById("mods_dir").value = chosen.replace(/[\\/]+$/, "") + "\\Mods\\bf1";
  } else if (targetId === "game_dir" && !document.getElementById("moddata_dir").value.trim()) {
    document.getElementById("moddata_dir").value = chosen.replace(/[\\/]+$/, "") + "\\ModData";
  } else if (targetId === "moddata_dir" && !document.getElementById("game_dir").value.trim() && /[\\/]ModData[\\/]?$/i.test(chosen)) {
    document.getElementById("game_dir").value = chosen.replace(/[\\/]ModData[\\/]?$/i, "");
  }
  savePrefs();
  if (targetId === "compare_dir") {
    const mode = document.querySelector('input[name="cmp_mode"]:checked').value;
    if (mode === "custom") refreshModList(true);
  } else if (targetId === "moddata_dir" || targetId === "manager_dir" || targetId === "game_dir") {
    refreshPacks(true);
  } else if (targetId === "input_dir") {
    savedSelectedInputPaths = null;
    refreshInputList(true);
  }
}

// ---- Built-in pure-Chinese File/Folder Picker Modal ----
let fsState = { kind: "dir", curPath: "", parent: "", selectedFile: "", dirs: [], files: [], resolve: null };

function openFsPicker(kind, initial, title) {
  return new Promise(resolve => {
    fsState = { kind, curPath: "", parent: "", selectedFile: "", dirs: [], files: [], resolve };
    document.getElementById("fs_modal_title").textContent = title || (kind === "file" ? "选择文件" : "选择目录");
    document.getElementById("fs_btn_mkdir").classList.toggle("hidden", kind === "file");
    document.getElementById("fs_btn_ok").textContent = kind === "file" ? "确定选择" : "选择当前目录";
    document.getElementById("fs_filter").value = "";
    document.getElementById("fs_modal").classList.remove("hidden");
    fsLoadDir(initial || "");
  });
}

function closeFsPicker(result = "") {
  document.getElementById("fs_modal").classList.add("hidden");
  const cb = fsState.resolve;
  fsState.resolve = null;
  if (cb) cb(result || "");
}

const FS_ICON_DRIVE = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="22" y1="12" x2="2" y2="12"></line><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"></path><line x1="6" y1="16" x2="6.01" y2="16"></line><line x1="10" y1="16" x2="10.01" y2="16"></line></svg>`;

function fsRenderBreadcrumbs(rawPath) {
  const el = document.getElementById("fs_breadcrumbs");
  if (!el) return;
  const clean = (rawPath || "").trim();
  if (!clean) { el.innerHTML = ""; return; }
  const isWin = /^[A-Za-z]:/.test(clean);
  const parts = [];
  if (isWin) {
    const m = clean.match(/^([A-Za-z]:\\?)(.*)$/);
    const root = m[1].endsWith("\\") ? m[1] : m[1] + "\\";
    const rest = (m[2] || "").split(/[\\/]+/).filter(Boolean);
    let acc = root;
    parts.push({ label: root, path: root });
    rest.forEach(seg => {
      acc = acc.endsWith("\\") ? (acc + seg) : (acc + "\\" + seg);
      parts.push({ label: seg, path: acc });
    });
  } else {
    const rest = clean.split("/").filter(Boolean);
    let acc = "/";
    parts.push({ label: "/", path: "/" });
    rest.forEach(seg => {
      acc = acc === "/" ? ("/" + seg) : (acc + "/" + seg);
      parts.push({ label: seg, path: acc });
    });
  }
  el.innerHTML = parts.map((seg, i) => {
    const isLast = i === parts.length - 1;
    const sep = i > 0 ? `<span class="fs-crumb-sep">›</span>` : "";
    if (isLast) return `${sep}<span class="fs-crumb current">${esc(seg.label)}</span>`;
    const enc = encodeURIComponent(seg.path);
    return `${sep}<button class="fs-crumb" onclick="fsLoadDir(decodeURIComponent('${enc}'))">${esc(seg.label)}</button>`;
  }).join("");
}

async function fsLoadDir(path) {
  try {
    const res = await api("/api/fs_list", "POST", { path, kind: fsState.kind });
    fsState.curPath = res.path || "";
    fsState.parent = res.parent || "";
    fsState.dirs = res.dirs || [];
    fsState.files = res.files || [];
    fsState.selectedFile = "";
    document.getElementById("fs_path_input").value = fsState.curPath;
    document.getElementById("fs_btn_up").disabled = !fsState.parent;
    const curUpper = fsState.curPath.toUpperCase();
    document.getElementById("fs_drives").innerHTML = (res.drives || []).map(d => {
      const active = curUpper.startsWith(d.toUpperCase()) ? " active" : "";
      const enc = encodeURIComponent(d);
      return `<button class="fs-drive-btn${active}" onclick="fsLoadDir(decodeURIComponent('${enc}'))">${FS_ICON_DRIVE}<span>${esc(d)}</span></button>`;
    }).join("");
    fsRenderBreadcrumbs(fsState.curPath);
    fsRenderList();
    fsUpdateSelectionText();
  } catch (e) {
    alert("读取目录失败：" + e.message);
  }
}

function fsUpdateSelectionText() {
  const el = document.getElementById("fs_selected_label");
  if (fsState.kind === "file") {
    const txt = fsState.selectedFile || "请点击选择一个 .fbmod 或 .fbproject 文件";
    el.textContent = txt;
    el.title = txt;
    document.getElementById("fs_btn_ok").disabled = !fsState.selectedFile;
  } else {
    const txt = fsState.curPath || "";
    el.textContent = txt;
    el.title = txt;
    document.getElementById("fs_btn_ok").disabled = !fsState.curPath;
  }
}

function fsRenderList() {
  const q = document.getElementById("fs_filter").value.trim().toLowerCase();
  const box = document.getElementById("fs_list");
  const badge = document.getElementById("fs_count_badge");
  const dirs = fsState.dirs.filter(d => !q || d.name.toLowerCase().includes(q));
  const files = fsState.kind === "file" ? fsState.files.filter(f => !q || f.name.toLowerCase().includes(q)) : [];
  if (badge) {
    badge.textContent = fsState.kind === "file"
      ? `${dirs.length} 个文件夹 · ${files.length} 个文件`
      : `${dirs.length} 个文件夹`;
  }
  if (!dirs.length && !files.length) {
    const tip = q ? "没有匹配当前筛选条件的项目" : (fsState.kind === "file" ? "此目录下暂无子文件夹或 .fbmod / .fbproject 文件" : "此目录下没有子文件夹");
    box.innerHTML = `<div class="fs-empty"><svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" style="opacity:.45;"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path></svg><div>${tip}</div></div>`;
    return;
  }
  const dHtml = dirs.map(d => {
    const enc = encodeURIComponent(d.path);
    return `<div class="fs-row" onclick="fsLoadDir(decodeURIComponent('${enc}'))"><span class="fs-row-name"><span class="fs-row-icon dir"></span><span>${esc(d.name)}</span></span><span class="fs-row-meta"><span>文件夹</span><span class="fs-chevron">›</span></span></div>`;
  }).join("");
  const fHtml = files.map(f => {
    const enc = encodeURIComponent(f.path);
    const sel = fsState.selectedFile === f.path ? " selected" : "";
    const isProj = f.ext === ".fbproject";
    const badgeHtml = isProj ? `<span class="tag-fbproj">fbproject</span>` : `<span class="tag-fbmod">fbmod</span>`;
    return `<div class="fs-row${sel}" onclick="fsPickFile(decodeURIComponent('${enc}'))" ondblclick="fsPickFile(decodeURIComponent('${enc}')); fsConfirm();"><span class="fs-row-name"><span class="fs-row-icon ${isProj ? "proj" : "file"}"></span><span>${esc(f.name)}</span></span><span class="fs-row-meta">${badgeHtml}<span>${fmtMB(f.size)}</span></span></div>`;
  }).join("");
  box.innerHTML = dHtml + fHtml;
}

document.addEventListener("keydown", e => {
  if (e.key === "Escape") {
    const fsModal = document.getElementById("fs_modal");
    if (fsModal && !fsModal.classList.contains("hidden")) { closeFsPicker(""); return; }
    const guideModal = document.getElementById("guide_modal");
    if (guideModal && !guideModal.classList.contains("hidden")) { closeGuideModal(); return; }
    const qaModal = document.getElementById("qa_modal");
    if (qaModal && !qaModal.classList.contains("hidden")) { closeQaModal(); return; }
    const decModal = document.getElementById("decisions_modal");
    if (decModal && !decModal.classList.contains("hidden")) { closeDecisionsModal(); return; }
    const envModal = document.getElementById("env_modal");
    if (envModal && !envModal.classList.contains("hidden")) { closeEnvModal(); return; }
  }
});

function fsPickFile(path) {
  fsState.selectedFile = path;
  fsRenderList();
  fsUpdateSelectionText();
}

function fsGoUp() {
  if (fsState.parent) fsLoadDir(fsState.parent);
}

function fsGoTyped() {
  const p = document.getElementById("fs_path_input").value.trim();
  if (p) fsLoadDir(p);
}

async function fsMakeDir() {
  const name = prompt("请输入新文件夹名称：", "");
  if (!name || !name.trim()) return;
  try {
    const res = await api("/api/fs_mkdir", "POST", { parent: fsState.curPath, name: name.trim() });
    await fsLoadDir(res.path);
  } catch (e) {
    alert("新建文件夹失败：" + e.message);
  }
}

function fsConfirm() {
  if (fsState.kind === "file") {
    if (!fsState.selectedFile) return;
    closeFsPicker(fsState.selectedFile);
  } else {
    if (!fsState.curPath) return;
    closeFsPicker(fsState.curPath);
  }
}


async function refreshPacks(silent = false) {
  const manager_dir = document.getElementById("manager_dir").value.trim();
  const moddata_dir = document.getElementById("moddata_dir").value.trim();
  if (!manager_dir && !moddata_dir) return;
  try {
    const res = await api("/api/list_packs", "POST", { manager_dir, moddata_dir });
    const packs = res.packs || [];
    const sel = document.getElementById("moddata_pack_select");
    const prev = sel.value;
    sel.innerHTML = `<option value="">（选择 ModData 预设子目录）</option>` +
      packs.map(pk => `<option value="${esc(pk)}">${esc(pk)}</option>`).join("");
    if (prev && packs.includes(prev)) sel.value = prev;
  } catch (e) {
    if (!silent) alert("刷新预设列表失败：" + e.message);
  }
}

function onPackSelectChange() {
  const pk = document.getElementById("moddata_pack_select").value;
  if (!pk) return;
  const mdd = document.getElementById("moddata_dir").value.trim();
  document.getElementById("compare_dir").value = mdd ? (mdd.replace(/[\\/]+$/, "") + "\\" + pk) : pk;
  savePrefs();
  refreshModList(true);
}

// ---- Pending Mods ----
function updateInputListInfo() {
  let nMod = 0, nProj = 0;
  selectedInputPaths.forEach(p => {
    if (p.toLowerCase().endsWith(".fbproject")) nProj++; else nMod++;
  });
  document.getElementById("input_list_info").textContent =
    `共扫描到 ${inputFiles.length} 个文件，已勾选 ${nMod} 个 .fbmod、${nProj} 个 .fbproject`;
  updateViewUI();
}

async function refreshInputList(silent = false) {
  const input_dir = document.getElementById("input_dir").value.trim();
  const recursive = document.getElementById("input_recursive").checked;
  if (!input_dir) {
    if (!silent) alert("请先选择「Mod 文件夹（批量）」");
    return;
  }
  await savePrefs();
  try {
    const res = await api("/api/list_inputs", "POST", { input_dir, recursive });
    inputFiles = res.files || [];
    if (silent && savedSelectedInputPaths !== null) {
      const savedSet = new Set(savedSelectedInputPaths.map(p => String(p || "").replace(/\//g, "\\").toLowerCase()));
      selectedInputPaths = new Set(
        inputFiles.filter(f => savedSet.has(String(f.path || "").replace(/\//g, "\\").toLowerCase())).map(f => f.path)
      );
    } else {
      selectedInputPaths = new Set(inputFiles.map(f => f.path));
    }
    inputListLoaded = true;
    document.getElementById("input_list").classList.remove("hidden");
    renderInputList();
    updateInputListInfo();
    if (!silent) savePrefs();
  } catch (e) {
    if (!silent) alert("扫描 Mod 文件夹失败：" + e.message);
  }
}

function toggleInputItem(path, checked) {
  if (checked) selectedInputPaths.add(path);
  else selectedInputPaths.delete(path);
  updateInputListInfo();
  savePrefs();
}

function selectAllInputs(checked) {
  if (!inputFiles.length) return;
  if (checked) inputFiles.forEach(f => selectedInputPaths.add(f.path));
  else selectedInputPaths.clear();
  renderInputList();
  updateInputListInfo();
  savePrefs();
}

function sortModItems(items, sortMode) {
  const arr = items.slice();
  const cmpName = (a, b) => String(a.display || "").localeCompare(String(b.display || ""), undefined, { numeric: true, sensitivity: "base" });
  if (sortMode === "name_desc") {
    arr.sort((a, b) => cmpName(b, a));
  } else if (sortMode === "size_desc") {
    arr.sort((a, b) => ((b.bytes || 0) - (a.bytes || 0)) || cmpName(a, b));
  } else if (sortMode === "size_asc") {
    arr.sort((a, b) => ((a.bytes || 0) - (b.bytes || 0)) || cmpName(a, b));
  } else {
    arr.sort(cmpName);
  }
  return arr;
}

function renderInputList() {
  const box = document.getElementById("input_list");
  const q = document.getElementById("input_filter").value.trim().toLowerCase();
  const sortMode = (document.getElementById("input_sort") || {}).value || "name_asc";
  const items = sortModItems(inputFiles.filter(f => !q || f.display.toLowerCase().includes(q)), sortMode);
  if (!items.length) {
    box.innerHTML = `<div class="muted" style="padding:8px;">没有匹配的 .fbmod 或 .fbproject 文件。</div>`;
    return;
  }
  box.innerHTML = items.map(f => {
    const checked = selectedInputPaths.has(f.path);
    const enc = encodeURIComponent(f.path);
    const isProj = f.file_type === "fbproject";
    return `
      <div class="mod-item">
        <input type="checkbox" ${checked ? "checked" : ""} onchange="toggleInputItem(decodeURIComponent('${enc}'), this.checked)" />
        <span title="${esc(f.path)}">${esc(f.display)}</span>
        <span class="${isProj ? "tag-fbproj" : "tag-fbmod"}">${isProj ? "fbproject" : "fbmod"}</span>
        <span class="muted">${fmtMB(f.bytes)}</span>
      </div>
    `;
  }).join("");
}

// ---- Enabled Mods (Mod Manager) ----
let currentPackLabel = "Default";

function applySelectionForMode(mode) {
  selectedComparePaths = new Set();
  if (mode === "all") {
    managerMods.forEach(m => selectedComparePaths.add(m.path));
  } else if (mode === "selected") {
    if (savedSelectedComparePaths !== null) {
      const savedSet = new Set(savedSelectedComparePaths.map(p => String(p || "").replace(/\//g, "\\").toLowerCase()));
      managerMods.forEach(m => {
        if (savedSet.has(String(m.path || "").replace(/\//g, "\\").toLowerCase())) {
          selectedComparePaths.add(m.path);
        }
      });
    } else {
      managerMods.forEach(m => selectedComparePaths.add(m.path));
    }
  } else if (mode === "default" || mode === "custom") {
    managerMods.forEach(m => {
      if (m.enabled_pack || (mode === "default" && m.enabled_default)) selectedComparePaths.add(m.path);
    });
    if (mode === "custom" && selectedComparePaths.size === 0 && managerMods.length && listSourceDir === document.getElementById("compare_dir").value.trim()) {
      managerMods.forEach(m => selectedComparePaths.add(m.path));
    }
  }
}

function updateModListInfo() {
  const enabledCnt = managerMods.filter(m => m.enabled_pack || m.enabled_default).length;
  const srcLabel = listSourceDir ? ` · ${listSourceDir}` : "";
  document.getElementById("mod_list_info").textContent =
    `共 ${managerMods.length} 个 .fbmod（${currentPackLabel} 启用 ${enabledCnt} 个，已勾选 ${selectedComparePaths.size} 个）${srcLabel}`;
  updateViewUI();
}

async function syncCompareMode(mode) {
  document.getElementById("custom_dir_row").classList.toggle("hidden", mode !== "custom");
  if (mode === "selected") {
    if (managerMods.length === 0 && document.getElementById("mods_dir").value.trim()) {
      await refreshModList(true);
      return;
    }
    updateModListInfo();
    return;
  }
  if (mode === "custom") {
    refreshPacks(true);
    await refreshModList(true);
    return;
  }
  currentPackLabel = "Default";
  const targetDir = document.getElementById("mods_dir").value.trim();
  if (!targetDir) {
    managerMods = [];
    selectedComparePaths = new Set();
    listSourceDir = "";
    renderModList();
    updateModListInfo();
    return;
  }
  await refreshModList(true);
}

async function refreshModList(silent = false) {
  const mode = document.querySelector('input[name="cmp_mode"]:checked').value;
  const baseModsDir = document.getElementById("mods_dir").value.trim();
  const manager_dir = document.getElementById("manager_dir").value.trim();
  const compare_dir = document.getElementById("compare_dir").value.trim();
  let reqModsDir = baseModsDir;
  let pack = "Default";
  if (mode === "custom" && compare_dir) {
    const parts = compare_dir.replace(/[\\/]+$/, "").split(/[\\/]/);
    pack = parts[parts.length - 1] || "Default";
    currentPackLabel = pack;
    try {
      const direct = await api("/api/list_mods", "POST", { mods_dir: compare_dir, manager_dir, pack });
      if ((direct.mods || []).length > 0) {
        managerMods = direct.mods;
        listSourceDir = compare_dir;
        selectedComparePaths = new Set(managerMods.map(m => m.path));
        document.getElementById("mod_list").classList.remove("hidden");
        renderModList();
        updateModListInfo();
        return;
      }
    } catch (e) {}
  } else {
    currentPackLabel = "Default";
  }
  if (!reqModsDir) {
    if (!silent) { openEnvModal(); alert("请先填写「Mod Manager 安装目录」或「Mod Manager .fbmod 目录」"); }
    return;
  }
  await savePrefs();
  try {
    const res = await api("/api/list_mods", "POST", { mods_dir: reqModsDir, manager_dir, pack });
    managerMods = res.mods || [];
    listSourceDir = mode === "custom" && compare_dir ? compare_dir : reqModsDir;
    applySelectionForMode(mode);
    modListLoaded = true;
    document.getElementById("mod_list").classList.remove("hidden");
    renderModList();
    updateModListInfo();
    if (!silent) savePrefs();
  } catch (e) {
    if (!silent) alert("读取 Mod 列表失败：" + e.message);
  }
}

function toggleCompareItem(path, checked) {
  if (checked) selectedComparePaths.add(path);
  else selectedComparePaths.delete(path);
  const selRadio = document.querySelector('input[name="cmp_mode"][value="selected"]');
  if (selRadio) selRadio.checked = true;
  updateModListInfo();
  savePrefs();
}

function selectAllCompareMods(checked) {
  if (!managerMods.length) return;
  if (checked) managerMods.forEach(m => selectedComparePaths.add(m.path));
  else selectedComparePaths.clear();
  const selRadio = document.querySelector('input[name="cmp_mode"][value="selected"]');
  if (selRadio) selRadio.checked = true;
  renderModList();
  updateModListInfo();
  savePrefs();
}

function renderModList() {
  const box = document.getElementById("mod_list");
  const q = document.getElementById("mod_filter").value.trim().toLowerCase();
  const sortMode = (document.getElementById("mod_sort") || {}).value || "name_asc";
  const items = sortModItems(managerMods.filter(m => !q || m.display.toLowerCase().includes(q)), sortMode);
  if (!items.length) {
    box.innerHTML = `<div class="muted" style="padding:8px;">没有匹配的 .fbmod 文件。</div>`;
    return;
  }
  box.innerHTML = items.map(m => {
    const isChecked = selectedComparePaths.has(m.path);
    const encPath = encodeURIComponent(m.path);
    return `
      <div class="mod-item">
        <input type="checkbox" class="cmp-check" ${isChecked ? "checked" : ""} onchange="toggleCompareItem(decodeURIComponent('${encPath}'), this.checked)" />
        <span title="${esc(m.path)}">${esc(m.display)}</span>
        <span class="${m.enabled_default ? "tag-on" : "tag-off"}">${m.enabled_default ? "Default 已启用" : "未启用"}</span>
        <span class="muted">${fmtMB(m.bytes)}</span>
      </div>
    `;
  }).join("");
}

// ---- Conflict Check ----
let lastConflictResults = [];
let lastDupGroups = [];
let conflictFilter = "all";

function conflictLevel(r) {
  if (r.is_clean) return "clean";
  if ((r.direct_overlap_count || 0) === 0 && (r.convertible_overlap_count || 0) > 0) return "auto";
  return "direct";
}

function formatModCounts(mapObj) {
  const entries = Object.entries(mapObj || {});
  if (!entries.length) return "";
  return entries.map(([k, v]) => `${k} ${v}`).join("、");
}

function renderConflictBrief(r) {
  const lvl = conflictLevel(r);
  if (lvl === "clean") return `<span class="muted">无覆盖重叠</span>`;
  const parts = [];
  const mods = (r.conflicting_mods || []).slice(0, 2).map(m => m.filename);
  const moreMods = (r.conflicting_mods || []).length > 2 ? ` 等 ${r.conflicting_mods.length} 个` : "";
  if (mods.length) parts.push(`涉及：${esc(mods.join("、"))}${moreMods}`);
  if ((r.direct_overlap_count || 0) > 0) {
    const dm = formatModCounts(r.direct_by_module);
    parts.push(`直接冲突 ${r.direct_overlap_count} 处${dm ? "（" + esc(dm) + "）" : ""}`);
  }
  if ((r.ebx_needs_base_count || 0) > 0) {
    parts.push(`缺原版 EBX ${r.ebx_needs_base_count} 处`);
  }
  if ((r.ebx_mergeable_count || 0) > 0) {
    parts.push(`EBX 可三方合并 ${r.ebx_mergeable_count} 处`);
  }
  if ((r.convertible_overlap_count || 0) > 0) {
    const tableConv = Math.max(0, (r.convertible_overlap_count || 0) - (r.ebx_mergeable_count || 0));
    if (tableConv > 0) parts.push(`共享表可自动合并 ${tableConv} 处`);
  }
  return parts.join(" · ");
}

function renderConflictDetailHtml(r) {
  const directCnt = r.direct_overlap_count || 0;
  const convCnt = r.convertible_overlap_count || 0;
  const ebxMergeCnt = r.ebx_mergeable_count || 0;
  const ebxNeedBaseCnt = r.ebx_needs_base_count || 0;
  const tableConvCnt = Math.max(0, convCnt - ebxMergeCnt);
  const dm = formatModCounts(r.direct_by_module);
  const cm = formatModCounts(r.convertible_by_module);
  const explains = [];
  if (directCnt > 0) {
    explains.push(
      `<div><span class="tag-err">真冲突</span> <strong>直接覆盖冲突 ${directCnt} 处</strong>${dm ? `（主要在：${esc(dm)}）` : ""}：双方改到了同一份目前无法自动合并的文件，同时开启会互相覆盖，需自行二选一、拆掉冲突模块，或先导出原版基准后走融合。</div>`
    );
  }
  if (ebxNeedBaseCnt > 0) {
    explains.push(
      `<div><span class="tag-warn">待预判</span> 其中 <strong>${ebxNeedBaseCnt} 处普通 EBX 缺少原版基准</strong>，暂时无法判定字段是否重叠；点「一键导出原版资产」补齐后重新检查，或直接走「Mod 融合」即可自动尝试三方合并。</div>`
    );
  }
  if (ebxMergeCnt > 0) {
    explains.push(
      `<div><span class="tag-auto">EBX 三方合并</span> <strong>${ebxMergeCnt} 处普通 EBX 可自动合并</strong>：已对照原版基准确认双方修改的字段互不重叠，走「Mod 融合」后会自动合入同一份文件并共存。</div>`
    );
  }
  if (tableConvCnt > 0) {
    explains.push(
      `<div><span class="tag-auto">可自动合并</span> <strong>共享表重叠 ${tableConvCnt} 处</strong>${cm ? `（${esc(cm)}）` : ""}：属于兵种表、武器菜单、本地化、材质变体或动画库等公共表，原 Mod 未拆成增量补丁才会报重叠；<strong>这不是真冲突</strong>，走一遍「Mod 拆分」或「Mod 融合」后会自动转为增量合并补丁并共存。</div>`
    );
  }
  if (r.parse_warning) {
    explains.push(`<div class="muted">解析提示：${esc(r.parse_warning)}</div>`);
  }

  const cMods = r.conflicting_mods || [];
  const modRows = cMods.slice(0, 20).map(m =>
    `<tr><td>${esc(m.display)}</td><td>${m.convertible_count > 0 ? `<span class="tag-auto">${m.convertible_count}</span>` : "0"}</td><td>${m.direct_count > 0 ? `<span class="tag-err">${m.direct_count}</span>` : "0"}</td></tr>`
  ).join("");
  const modTableHtml = cMods.length ? `
    <div class="conflict-subhead">涉及的已启用 Mod（共 ${cMods.length} 个）</div>
    <table>
      <thead><tr><th>已启用 Mod（文件名 + 标题）</th><th>可自动合并共享表</th><th>直接覆盖冲突</th></tr></thead>
      <tbody>${modRows}</tbody>
    </table>
    ${cMods.length > 20 ? `<div class="muted">仅显示前 20 个涉及的 Mod。</div>` : ""}
  ` : "";

  const directList = r.direct_overlaps || [];
  const directRows = directList.slice(0, 30).map(it =>
    `<tr><td>${esc(it.module_label || "其它")}</td><td><code>${esc(it.kind)}</code></td><td><code>${esc(it.name)}</code></td><td>${esc(it.other_display || it.other_mod || "")}</td></tr>`
  ).join("");
  const directTableHtml = directList.length ? `
    <div class="conflict-subhead">直接覆盖冲突明细（${directCnt > directList.slice(0, 30).length ? `显示前 30 条，共 ${directCnt} 条` : `共 ${directList.length} 条`}）</div>
    <table>
      <thead><tr><th>所属分类</th><th>类型</th><th>冲突资源路径</th><th>冲突对象 Mod</th></tr></thead>
      <tbody>${directRows}</tbody>
    </table>
  ` : "";

  const convList = r.convertible_overlaps || [];
  const convRows = convList.slice(0, 15).map(it =>
    `<tr><td>${esc(it.module_label || "共享表")}</td><td><code>${esc(it.kind)}</code></td><td><code>${esc(it.name)}</code></td><td>${esc(it.other_display || it.other_mod || "")}</td></tr>`
  ).join("");
  const convDetailsHtml = convList.length ? `
    <details style="margin-top:2px;">
      <summary style="cursor:pointer; color:var(--accent-2); font-size:12px; font-weight:600;">▸ 查看可自动合并共享表示例（前 ${Math.min(15, convList.length)} 条，共 ${convCnt} 条）</summary>
      <table>
        <thead><tr><th>所属分类</th><th>类型</th><th>共享表路径</th><th>涉及 Mod</th></tr></thead>
        <tbody>${convRows}</tbody>
      </table>
    </details>
  ` : "";

  return `
    <div class="conflict-detail-box">
      <div class="conflict-explain">${explains.join("")}</div>
      ${modTableHtml}
      ${directTableHtml}
      ${convDetailsHtml}
    </div>
  `;
}

function toggleConflictDetail(idx) {
  const row = document.getElementById("conflict_detail_" + idx);
  const btn = document.getElementById("conflict_toggle_" + idx);
  if (!row) return;
  const open = row.classList.contains("hidden");
  row.classList.toggle("hidden", !open);
  if (btn) btn.textContent = open ? "▾ 收起明细" : "▸ 展开明细";
}

function filterConflictRows(kind) {
  conflictFilter = kind || "all";
  renderConflictBatchReport();
}

function renderConflictBatchReport() {
  const el = document.getElementById("conflict_result");
  const results = lastConflictResults || [];
  const directItems = results.filter(r => conflictLevel(r) === "direct");
  const autoItems = results.filter(r => conflictLevel(r) === "auto");
  const cleanItems = results.filter(r => conflictLevel(r) === "clean");

  const sorted = [...directItems, ...autoItems, ...cleanItems];
  const filtered = conflictFilter === "all" ? sorted : sorted.filter(r => conflictLevel(r) === conflictFilter);

  const rowsHtml = filtered.map((r, idx) => {
    const lvl = conflictLevel(r);
    const typ = r.file_type === "fbproject" ? `<span class="tag-fbproj">fbproject</span>` : `<span class="tag-fbmod">fbmod</span>`;
    let badge = `<span class="tag-on">✓ 无冲突</span>`;
    if (lvl === "auto") badge = `<span class="tag-auto">⚡ 可自动合并(${r.convertible_overlap_count})</span>`;
    else if (lvl === "direct") badge = `<span class="tag-err">⚠ 直接冲突(${r.direct_overlap_count})</span>`;
    const toggleBtn = lvl === "clean"
      ? `<span class="muted">—</span>`
      : `<button type="button" id="conflict_toggle_${idx}" class="btn-ghost" style="padding:3px 8px; font-size:11.5px;" onclick="toggleConflictDetail(${idx})">▸ 展开明细</button>`;
    const detailRow = lvl === "clean" ? "" : `<tr id="conflict_detail_${idx}" class="conflict-detail-row hidden"><td colspan="4">${renderConflictDetailHtml(r)}</td></tr>`;
    return `
      <tr>
        <td>${typ} ${esc(r.input_display)}</td>
        <td>${badge}</td>
        <td style="font-size:11.5px;">${renderConflictBrief(r)}</td>
        <td style="white-space:nowrap;">${toggleBtn}</td>
      </tr>
      ${detailRow}
    `;
  }).join("");

  const hasNonClean = directItems.length > 0 || autoItems.length > 0;
  const activeCls = k => conflictFilter === k ? " active" : "";
  const dupBanner = buildDupGroupsHtml(lastDupGroups);

  el.innerHTML = `
    ${dupBanner}
    <div class="conflict-summary-grid">
      <div class="conflict-stat ok"><strong>✓ ${cleanItems.length} 个无冲突</strong>可直接放入 Mod Manager</div>
      <div class="conflict-stat auto"><strong>⚡ ${autoItems.length} 个仅共享表重叠</strong>无真冲突，拆分/融合后自动合并</div>
      <div class="conflict-stat err"><strong>⚠ ${directItems.length} 个有直接覆盖冲突</strong>点「展开明细」看具体哪个 Mod/文件</div>
    </div>
    <div class="conflict-filter-bar">
      <button type="button" class="conflict-filter-pill${activeCls("all")}" onclick="filterConflictRows('all')">全部 (${results.length})</button>
      <button type="button" class="conflict-filter-pill${activeCls("direct")}" onclick="filterConflictRows('direct')">⚠ 直接冲突 (${directItems.length})</button>
      <button type="button" class="conflict-filter-pill${activeCls("auto")}" onclick="filterConflictRows('auto')">⚡ 可自动合并 (${autoItems.length})</button>
      <button type="button" class="conflict-filter-pill${activeCls("clean")}" onclick="filterConflictRows('clean')">✓ 无冲突 (${cleanItems.length})</button>
      <span class="muted" style="margin-left:auto;">共 ${results.length} 个待处理 Mod</span>
    </div>
    <table>
      <thead><tr><th>待处理 Mod</th><th>结论</th><th>摘要（涉及 Mod / 分类）</th><th>详情</th></tr></thead>
      <tbody>${rowsHtml || `<tr><td colspan="4" class="muted" style="text-align:center; padding:14px;">当前筛选下没有项目。</td></tr>`}</tbody>
    </table>
    <div class="row-actions">
      ${cleanItems.length ? `<button type="button" class="btn-ok" onclick="copyCleanToManager()">复制全部 ${cleanItems.length} 个无冲突项到 Mod Manager 目录</button>` : ""}
      ${hasNonClean ? `<button type="button" class="btn-primary" onclick="switchView('split'); inspectMod();">去 Mod 拆分 →</button><button type="button" onclick="switchView('fuse'); inspectMod();">去 Mod 融合 →</button>` : ""}
    </div>
  `;
}

async function checkConflicts() {
  const inputs = getActiveInputs();
  const mods_dir = document.getElementById("mods_dir").value.trim();
  const moddata_dir = document.getElementById("moddata_dir").value.trim();
  const manager_dir = document.getElementById("manager_dir").value.trim();
  const compare_mode = document.querySelector('input[name="cmp_mode"]:checked').value;
  const base_dir = document.getElementById("base_dir").value.trim();
  const compare_dir = document.getElementById("compare_dir").value.trim();
  const compare_files = Array.from(selectedComparePaths);
  if (!inputs.length) { alert("请先在「待处理 Mod」中选择文件夹并勾选，或选择单个文件。"); return; }
  if ((compare_mode === "all" || compare_mode === "default" || compare_mode === "selected") && !mods_dir && !manager_dir) {
    openEnvModal();
    alert("请先填写「Mod Manager 安装目录」或「Mod Manager .fbmod 目录」");
    return;
  }
  const el = document.getElementById("conflict_result");
  el.innerHTML = `<div class="banner banner-info">正在检查 ${inputs.length} 个待处理 Mod 是否与已启用 Mod 冲突...</div>`;
  try {
    const res = await api("/api/check_conflicts", "POST", {
      inputs, mods_dir, moddata_dir, manager_dir, base_dir, compare_mode, compare_dir, compare_files
    });
    lastCleanFiles = res.clean_files || [];
    const results = res.results || [res];
    lastConflictResults = results;
    lastDupGroups = res.duplicate_version_groups || [];
    conflictFilter = "all";
    const dupBannerSingle = buildDupGroupsHtml(lastDupGroups);
    if (results.length === 1) {
      const r = results[0];
      const lvl = conflictLevel(r);
      if (lvl === "clean") {
        const isProj = r.file_type === "fbproject";
        const warnNote = r.parse_warning ? `<div class="muted" style="margin-top:4px;">注意：${esc(r.parse_warning)}</div>` : "";
        el.innerHTML = `
          ${dupBannerSingle}
          <div class="banner banner-ok">
            <strong>✓ 无冲突：</strong>${esc(r.input_display)}（${isProj ? "fbproject 工程" : "fbmod"}）与已比对的 ${r.checked_mod_count} 个 Mod 无冲突。
            ${isProj ? "配置 Frosty Editor 与游戏目录后可一键导出放入 Mod Manager。" : "你可以不拆分，直接放入 Mod Manager 目录！"}
            ${warnNote}
            <div class="row-actions">
              <button type="button" class="btn-ok" onclick="copyCleanToManager()">${isProj ? "导出并复制到 Mod Manager 目录" : "直接复制到 Mod Manager 目录"}</button>
              <button type="button" onclick="switchView('split')">仍要去 Mod 拆分 →</button>
            </div>
          </div>
        `;
      } else {
        const head = lvl === "auto"
          ? `<div class="banner banner-info"><strong>⚡ 无真冲突（仅共享表重叠 ${r.convertible_overlap_count} 处）：</strong>${esc(r.input_display)} 与已比对的 ${r.checked_mod_count} 个 Mod 只有公共共享表重叠，拆分或融合后会自动合并。</div>`
          : `<div class="banner banner-warn"><strong>⚠ 发现直接覆盖冲突 ${r.direct_overlap_count} 处${r.convertible_overlap_count ? `（另有可自动合并共享表 ${r.convertible_overlap_count} 处）` : ""}：</strong>请查看下方明细决定拆分、融合或二选一。</div>`;
        el.innerHTML = `
          ${dupBannerSingle}
          ${head}
          <div style="margin-top:8px;">${renderConflictDetailHtml(r)}</div>
          <div class="row-actions">
            <button type="button" class="btn-primary" onclick="switchView('split'); inspectMod();">去 Mod 拆分 →</button>
            <button type="button" onclick="switchView('fuse'); inspectMod();">去 Mod 融合 →</button>
          </div>
        `;
      }
    } else {
      renderConflictBatchReport();
    }
    const directCnt = results.filter(r => conflictLevel(r) === "direct").length;
    const autoCnt = results.filter(r => conflictLevel(r) === "auto").length;
    logMsg(`冲突检查完成：共 ${results.length} 个待处理 Mod（无冲突 ${lastCleanFiles.length}、可自动合并 ${autoCnt}、直接冲突 ${directCnt}）。`);
  } catch (e) {
    el.innerHTML = `<div class="banner banner-err">冲突检查失败：${esc(e.message)}</div>`;
  }
}

async function copyCleanToManager() {
  const inputs = lastCleanFiles.length ? lastCleanFiles : getActiveInputs();
  const mods_dir = document.getElementById("mods_dir").value.trim();
  const frosty_dir = document.getElementById("frosty_dir").value.trim();
  const game_dir = document.getElementById("game_dir").value.trim();
  try {
    const res = await api("/api/copy_to_manager", "POST", { inputs, mods_dir, frosty_dir, game_dir });
    const copied = res.copied || [];
    const skipped = res.skipped_projects || [];
    copied.forEach(p => logMsg("已放入 Mod Manager：" + p));
    skipped.forEach(s => logMsg("跳过工程（需配置 Frosty Editor 与游戏目录）：" + s));
    let msg = `已放入 ${copied.length} 个文件到 Mod Manager 目录。`;
    if (skipped.length) msg += `\n另有 ${skipped.length} 个 .fbproject 因未配置 Frosty Editor / 游戏目录被跳过。`;
    alert(msg);
    if (managerMods.length) refreshModList(true);
  } catch (e) {
    alert("放入失败：" + e.message);
  }
}

// ---- Content Analysis (Inspect) & Module Selection ----
let inspectBusy = false;
async function inspectMod() {
  if (inspectBusy) return;
  const inputs = getModeTargetInputs();
  if (!inputs.length) {
    alert(activeView === "fuse"
      ? "请先选择要融合的 Mod（在「待处理 Mod」或「已启用 Mod」中至少勾选 1 个）。"
      : "请先在「待处理 Mod」中选择文件夹并勾选，或选择单个 Mod。");
    return;
  }
  inspectBusy = true;
  const btn = document.getElementById("btn_inspect");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "分析中...";
  }
  const grid = document.getElementById("modules_grid");
  const prevGridH = grid ? grid.offsetHeight : 0;
  if (grid && prevGridH > 0) grid.style.minHeight = prevGridH + "px";
  if (grid) {
    grid.classList.add("is-loading");
    const emptyEl = grid.querySelector(".empty-state");
    if (emptyEl && grid.children.length === 1) {
      emptyEl.textContent = `正在分析 ${inputs.length} 个 Mod 的包含内容...`;
    }
  }
  document.getElementById("inspect_summary").textContent = `正在分析 ${inputs.length} 个 Mod 的包含内容...`;
  try {
    inspectData = await api("/api/inspect", "POST", { inputs });
    const ct = inspectData.convertible_tables;
    const countLabel = inspectData.item_count && inspectData.item_count > 1
      ? `已汇总分析 ${inspectData.item_count} 个 Mod`
      : `已分析：${inspectData.filename} (${inspectData.title || ""})`;
    document.getElementById("inspect_summary").textContent =
      `${countLabel} | 总记录 ${inspectData.total_records} | ${fmtMB(inspectData.total_bytes)} | ` +
      `可自动合并表：兵种/网表/队伍=${ct.kits_netreg}、菜单=${ct.uiweaponmetadata}、材质变体=${ct.mvdb}、关卡=${ct.level}、本地化=${ct.loc}、动画库=${ct.ant}`;

    const warns = [];
    if (inspectData.hard_coupled_dependencies && inspectData.hard_coupled_dependencies.length) {
      warns.push(inspectData.hard_coupled_dependencies
        .map(h => `<li>${esc(h.from_label)} → ${esc(h.to_label)}（${h.count} 条新建依赖）</li>`).join(""));
    }
    if (warns.length) {
      document.getElementById("coupling_warn").innerHTML = `
        <div class="banner banner-warn">
          <strong>跨模块依赖提示：</strong>单独勾选以下分类时，工具会自动带上必需的新建资源以防进图闪退/静音（不会混入对原版内容的修改；点顶栏左上角「0~7 分类与依赖说明」可看例子）：
          <ul style="margin:6px 0 0 18px; padding:0;">${warns.join("")}</ul>
        </div>
      `;
    } else {
      document.getElementById("coupling_warn").innerHTML = "";
    }
    renderModuleCards();
    logMsg(`包含内容分析完成：${countLabel}（${inspectData.total_records} 条记录）。`);
  } catch (e) {
    document.getElementById("inspect_summary").textContent = "";
    if (grid && !inspectData) {
      const emptyEl = grid.querySelector(".empty-state");
      if (emptyEl) {
        emptyEl.innerHTML = '点击上方 <strong>「分析包含内容」</strong>，此处会列出每个分类包含的记录数与体积，供你自由勾选。';
      }
    }
    alert("分析失败：" + e.message);
  } finally {
    inspectBusy = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = "分析包含内容";
    }
    if (grid) {
      grid.style.minHeight = "";
      grid.classList.remove("is-loading");
    }
  }
}

function renderModuleCards(preserveChecks = false) {
  if (!inspectData) return;
  const prevMods = new Set();
  const prevSubs = new Set();
  if (preserveChecks) {
    document.querySelectorAll(".mod-check:checked").forEach(el => prevMods.add(el.value));
    document.querySelectorAll(".sub-check:checked").forEach(el => prevSubs.add(el.value));
  }
  const isSplit = activeView === "split";
  const nonEmptyPrimary = inspectData.modules.filter(m => m.key !== "features" && Number(m.count || 0) > 0);
  const featMod = inspectData.modules.find(m => m.key === "features");
  const featEmpty = !featMod || Number(featMod.count || 0) === 0;
  const soleAutoKey = (isSplit && !preserveChecks && nonEmptyPrimary.length === 1 && featEmpty)
    ? nonEmptyPrimary[0].key : "";
  const grid = document.getElementById("modules_grid");
  grid.innerHTML = inspectData.modules.map(m => {
    const isFallback = m.key === "features";
    const hasItems = Number(m.count || 0) > 0;
    const subKeys = Object.keys(m.subtags || {});
    const showSubs = !isFallback && subKeys.length > 1;
    const subHtml = showSubs ? `<div class="subtags">` + subKeys.map(sk => {
      const st = m.subtags[sk];
      const subChecked = preserveChecks && prevSubs.has(st.key) ? "checked" : "";
      const subCls = Number(st.count || 0) > 0 ? "subtag-has" : "subtag-empty";
      const subCode = (st.suffix || "").split("_")[0] || st.key;
      return `<label class="${subCls}" title="单独拆出 -${esc(st.suffix)}（标题 [${esc(st.suffix)}]）"><input type="checkbox" class="sub-check" data-parent="${esc(m.key)}" value="${esc(st.key)}" ${subChecked} onchange="onSubToggle('${esc(m.key)}')" /> <span class="sub-code">${esc(subCode)}</span> ${esc(st.label)} (${st.count})</label>`;
    }).join("") + `</div>` : "";
    const extra = ["weapons","characters","vehicles"].includes(m.key)
      ? ` · 新增 ${m.new_count} / 已有改造 ${m.modified_count}` : "";

    const stateCls = hasItems ? "has-items" : "is-empty";
    const cardCls = `mod-card ${stateCls}`;
    const badgeCls = hasItems ? "badge-has" : "badge-empty";
    const badgeText = isFallback
      ? (hasItems ? "待汇总" : "无其余内容")
      : (hasItems ? "含资源" : "无资源");
    const metaText = isSplit && isFallback
      ? "未勾选的其余内容会自动归入 -7_Features。"
      : `${esc(m.desc)}${extra}`;
    const isChecked = preserveChecks
      ? prevMods.has(m.key)
      : (isSplit ? (soleAutoKey === m.key) : (m.count > 0));
    return `
      <div class="${cardCls}">
        <div class="mod-card-head">
          <label style="display:flex;align-items:center;gap:6px;cursor:${isFallback ? "default" : "pointer"};min-width:0;">
            ${isFallback ? "" : `<input type="checkbox" class="mod-check" data-key="${esc(m.key)}" value="${esc(m.key)}" ${isChecked ? "checked" : ""} onchange="onParentToggle('${esc(m.key)}')" />`}
            <span>[${esc(m.num)}] ${esc(m.label)}</span>
            <span class="${badgeCls}">${badgeText}</span>
          </label>
          <span class="mod-stat ${stateCls}">${m.count} 条 / ${fmtMB(m.stored_bytes)}</span>
        </div>
        <div class="mod-card-meta">${metaText}</div>
        ${subHtml}
      </div>
    `;
  }).join("");
  updateSplitPreview();
}

function getSelectedModuleLabels() {
  if (!inspectData) return [];
  const labelMap = new Map();
  inspectData.modules.forEach(m => {
    labelMap.set(m.key, `[${m.num}] ${m.label} (-${m.suffix})`);
    Object.values(m.subtags || {}).forEach(st => {
      const code = (st.suffix || "").split("_")[0] || m.num;
      labelMap.set(st.key, `[${code}] ${st.label} (-${st.suffix})`);
    });
  });
  return collectSelectedModules().map(k => labelMap.get(k) || k);
}

function updateSplitPreview() {
  const el = document.getElementById("split_preview_line");
  if (!el) return;
  if (activeView !== "split" || !inspectData) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  const labels = getSelectedModuleLabels();
  el.classList.remove("hidden");
  if (!labels.length) {
    el.innerHTML = "当前尚未勾选：请勾选至少 1 个需要单独拆出的分类。";
    return;
  }
  const selectedKeys = new Set(collectSelectedModules());
  const hasLeftover = (inspectData.modules || []).some(m => {
    const cnt = Number(m.count || 0);
    if (cnt <= 0) return false;
    if (m.key === "features") return true;
    if (selectedKeys.has(m.key)) return false;
    const subEntries = Object.values(m.subtags || {}).filter(st => Number(st.count || 0) > 0);
    if (subEntries.length > 0) {
      return subEntries.some(st => !selectedKeys.has(st.key));
    }
    return true;
  });
  const listTxt = esc(labels.join("、"));
  if (!hasLeftover) {
    el.innerHTML = `<strong>导出预览：</strong>将直接输出：<strong>${listTxt}</strong>（无其余内容，不会生成 <code>-7_Features</code>）。`;
  } else {
    el.innerHTML = `<strong>导出预览：</strong>按勾选生成带后缀的独立包：<strong>${listTxt}</strong>，其余内容自动汇总到 <code>-7_Features</code>。`;
  }
}

function onParentToggle(key) {
  const checked = document.querySelector(`.mod-check[data-key="${key}"]`).checked;
  if (checked) document.querySelectorAll(`.sub-check[data-parent="${key}"]`).forEach(el => { el.checked = false; });
  updateSplitPreview();
}
function onSubToggle(parent) {
  const anySub = Array.from(document.querySelectorAll(`.sub-check[data-parent="${parent}"]`)).some(el => el.checked);
  if (anySub) {
    const pEl = document.querySelector(`.mod-check[data-key="${parent}"]`);
    if (pEl) pEl.checked = false;
  }
  updateSplitPreview();
}
function selectAllPrimary(val) {
  document.querySelectorAll(".mod-check").forEach(el => { el.checked = val; });
  if (val) document.querySelectorAll(".sub-check").forEach(el => { el.checked = false; });
  updateSplitPreview();
}
function collectSelectedModules() {
  const mods = [];
  document.querySelectorAll(".mod-check:checked").forEach(el => mods.push(el.value));
  document.querySelectorAll(".sub-check:checked").forEach(el => mods.push(el.value));
  return mods;
}

// ---- Export Base Assets & Run Split / Fuse ----
async function exportBaseAssets() {
  openEnvModal();
  const statusEl = document.getElementById("export_base_status");
  const inputs = getModeTargetInputs();
  let base_dir = document.getElementById("base_dir").value.trim();
  const frosty_dir = document.getElementById("frosty_dir").value.trim();
  const game_dir = document.getElementById("game_dir").value.trim();
  if (!inputs.length) {
    const msg = "请先在主界面勾选至少一个 Mod（用于分析需要导出哪些原版资产）。";
    if (statusEl) statusEl.innerHTML = `<div class="banner banner-warn">${msg}</div>`;
    alert(msg);
    return;
  }
  if (!base_dir) {
    const picked = await openFsPicker("dir", "", "选择原版资产保存目录");
    if (!picked) return;
    base_dir = picked.trim();
    document.getElementById("base_dir").value = base_dir;
  }
  await savePrefs();
  setJobRunningUi(true, "export_base");
  document.getElementById("log_box").textContent = "正在启动原版资产检查与导出...";
  updateLogLatest("正在启动原版资产检查与导出...");
  if (statusEl) {
    statusEl.innerHTML = `<div class="banner banner-info" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;"><span>正在分析 ${inputs.length} 个 Mod 并检查原版资产缓存...</span><button type="button" class="btn-ghost" onclick="toggleLogDrawer(true)">展开日志</button></div>`;
  }
  try {
    const manager_dir = document.getElementById("manager_dir").value.trim();
    const mods_dir = document.getElementById("mods_dir").value.trim();
    const moddata_dir = document.getElementById("moddata_dir").value.trim();
    const compare_mode = (document.querySelector('input[name="cmp_mode"]:checked') || {}).value || "all";
    const compare_dir = document.getElementById("compare_dir").value.trim();
    const compare_files = Array.from(selectedComparePaths);
    await api("/api/export_base", "POST", {
      inputs, base_dir, frosty_dir, game_dir, manager_dir,
      mods_dir, moddata_dir, compare_mode, compare_dir, compare_files,
    });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    setJobRunningUi(false);
    if (statusEl) statusEl.innerHTML = `<div class="banner banner-err"><strong>启动导出失败：</strong>${esc(e.message)}</div>`;
    alert("启动导出失败：" + e.message);
  }
}

function setJobRunningUi(running, action) {
  const btnExp = document.getElementById("btn_export_base");
  const mainBtn = document.getElementById("btn_primary_action");
  const stopBtn = document.getElementById("btn_stop_action");
  const stopExpBtn = document.getElementById("btn_stop_export");
  if (running) {
    activeJobAction = action || "split";
    if (btnExp) {
      btnExp.disabled = true;
      btnExp.textContent = activeJobAction === "export_base" ? "正在导出..." : "一键导出原版资产";
    }
    if (mainBtn) mainBtn.disabled = true;
    if (stopBtn) {
      stopBtn.classList.remove("hidden");
      stopBtn.disabled = false;
      stopBtn.textContent = "停止";
    }
    if (stopExpBtn) {
      stopExpBtn.classList.remove("hidden");
      stopExpBtn.disabled = false;
      stopExpBtn.textContent = "停止";
    }
  } else {
    activeJobAction = "";
    if (btnExp) {
      btnExp.disabled = false;
      btnExp.textContent = "一键导出原版资产";
    }
    if (mainBtn) mainBtn.disabled = false;
    if (stopBtn) {
      stopBtn.classList.add("hidden");
      stopBtn.disabled = false;
      stopBtn.textContent = "停止";
    }
    if (stopExpBtn) {
      stopExpBtn.classList.add("hidden");
      stopExpBtn.disabled = false;
      stopExpBtn.textContent = "停止";
    }
    updateViewUI();
  }
}

async function stopActiveJob() {
  const stopBtn = document.getElementById("btn_stop_action");
  const stopExpBtn = document.getElementById("btn_stop_export");
  const finishedAction = activeJobAction;
  if (stopBtn) { stopBtn.disabled = true; stopBtn.textContent = "正在停止..."; }
  if (stopExpBtn) { stopExpBtn.disabled = true; stopExpBtn.textContent = "正在停止..."; }
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  try {
    await api("/api/stop", "POST", {});
  } catch (e) {}
  setJobRunningUi(false);
  const stopHtml = `<div class="banner banner-warn"><strong>已停止当前任务：</strong>你可以修改设置后重新操作。</div>`;
  document.getElementById("split_reminder").innerHTML = stopHtml;
  const statusEl = document.getElementById("export_base_status");
  if (finishedAction === "export_base" && statusEl) statusEl.innerHTML = stopHtml;
  updateLogLatest("已停止当前任务，可以重新操作。");
}

async function startSplit() {
  const output_mode = activeView === "fuse" ? "fuse" : "split";
  const inputs = getActiveInputs();
  const compare_files = output_mode === "fuse" ? Array.from(selectedComparePaths) : [];
  const targetInputs = getModeTargetInputs();
  const base_dir = document.getElementById("base_dir").value.trim();
  const out_dir = document.getElementById("out_dir").value.trim();
  const frosty_dir = document.getElementById("frosty_dir").value.trim();
  const game_dir = document.getElementById("game_dir").value.trim();
  const shared_policy = document.getElementById("use_shared_base").checked ? "shared" : "duplicate";
  const no_features = false;
  const fuse_name = document.getElementById("fuse_name").value.trim() || "Fused";
  const split_categories = document.getElementById("fuse_split_categories").checked;
  const conflict_policy = (document.getElementById("fuse_conflict_policy") || {}).value || "asset";
  const decisions_path = ((document.getElementById("decisions_path") || {}).value || "").trim();
  const max_part_mb = parseInt(document.getElementById("max_part_mb").value || "0", 10) || 0;
  const modules = collectSelectedModules();
  if (!targetInputs.length) {
    alert(output_mode === "fuse"
      ? "请先选择要融合的 Mod（在「待处理 Mod」或「已启用 Mod」中至少勾选 1 个）。"
      : "请先在「待处理 Mod」中选择文件夹并勾选，或选择单个文件。");
    return;
  }
  if (!base_dir || !out_dir) {
    openEnvModal();
    alert("请先在「环境依赖设置」中配置：原版资产对照缓存目录、输出保存目录。");
    return;
  }
  if (!modules.length) {
    alert("请先点击「分析包含内容」并至少勾选 1 个模块。");
    return;
  }
  await savePrefs();
  setJobRunningUi(true, "split");
  document.getElementById("split_reminder").innerHTML = "";
  document.getElementById("split_outputs").innerHTML = "";
  const startMsg = output_mode === "fuse"
    ? `正在启动 Mod 融合任务（${split_categories ? "7 类分包" : "直合总包"} / ${conflict_policy === "whole_mod" ? "整包隔离" : "尝试强行融合"}，待处理 ${inputs.length} 个 + 已启用 ${compare_files.length} 个，去重后共 ${targetInputs.length} 个）...`
    : "正在启动 Mod 拆分任务...";
  document.getElementById("log_box").textContent = startMsg;
  updateLogLatest(startMsg);
  try {
    await api("/api/split", "POST", { inputs, compare_files, base_dir, out_dir, frosty_dir, game_dir, modules, shared_policy, no_features, output_mode, fuse_name, split_categories, conflict_policy, decisions_path, max_part_mb });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    setJobRunningUi(false);
    alert("启动任务失败：" + e.message);
  }
}

let currentDecisionManifest = null;
let currentDecisionAutoPath = "";

function updateDecisionsHint() {
  const el = document.getElementById("decisions_path");
  const hint = document.getElementById("decisions_status_hint");
  const toolHint = document.getElementById("tool_decisions_hint");
  const p = el ? el.value.trim() : "";
  const txt = !p
    ? "未加载决策表：遇到同字段不同数值（如 500 护甲 vs 5000 护甲）时，点右侧按钮扫描并勾选保留项，导出后不满意随时可改数值重打。"
    : `已绑定决策表：<code>${esc(p)}</code>（融合时自动按此表应用字段与批量规则；不满意可点「打开/重选已有表」修改）`;
  if (hint) hint.innerHTML = txt;
  if (toolHint) toolHint.innerHTML = p ? `当前决策表：<code>${esc(p)}</code>` : "尚未指定决策表文件（可点击下方按钮打开或去「3. Mod 融合」扫描生成）。";
  updateFuseAdvSummary();
}

function _computeAutoDecisionsPath() {
  const outDir = ((document.getElementById("out_dir") || {}).value || "").trim().replace(/[\\/]+$/, "");
  if (!outDir) return "";
  const rawFuse = ((document.getElementById("fuse_name") || {}).value || "").trim() || "Fused";
  const safeFuse = rawFuse.replace(/[\\/:*?"<>|]+/g, "_") || "Fused";
  const sep = outDir.includes("\\") ? "\\" : "/";
  return `${outDir}${sep}${safeFuse}${sep}${safeFuse}_decisions.json`;
}

function _isAutoManagedDecisionsPath(p) {
  const s = String(p || "").trim();
  if (!s) return true;
  const norm = s.replace(/\\/g, "/");
  const outNorm = ((document.getElementById("out_dir") || {}).value || "").trim().replace(/\\/g, "/").replace(/\/+$/, "");
  const m = norm.match(/^(.*)\/([^/]+)\/\2_decisions\.json$/i);
  if (!m) return false;
  if (!outNorm) return true;
  return m[1].toLowerCase() === outNorm.toLowerCase();
}

function syncDecisionsPathWithFuseName() {
  const el = document.getElementById("decisions_path");
  const autoP = _computeAutoDecisionsPath();
  if (autoP) currentDecisionAutoPath = autoP;
  if (!el) return;
  const cur = el.value.trim();
  if (cur && autoP && _isAutoManagedDecisionsPath(cur) && cur !== autoP) {
    el.value = autoP;
    updateDecisionsHint();
  }
}

function _resolveActiveDecisionsSavePath() {
  const cur = ((document.getElementById("decisions_path") || {}).value || "").trim();
  const autoP = _computeAutoDecisionsPath() || currentDecisionAutoPath;
  if (!cur) return autoP;
  if (autoP && _isAutoManagedDecisionsPath(cur)) return autoP;
  return cur;
}

function clearDecisionsPath() {
  const el = document.getElementById("decisions_path");
  if (el) el.value = "";
  updateDecisionsHint();
  savePrefs();
}

let _decScanTimer = null;
let _decScanStartTs = 0;
let _decAdvRulesOpen = false;
let _decFilterQuery = "";
let _decFilterNewOnly = false;
const _decExpandedRows = new Set();

function toggleDecRowExpand(idx) {
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  if (_decExpandedRows.has(idx)) _decExpandedRows.delete(idx);
  else _decExpandedRows.add(idx);
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
}

const DEC_FIELD_CN_MAP = {
  "MagazineCapacity": "弹匣容量",
  "NumberOfMagazines": "备弹数量",
  "AmmoPickupMinAmount": "最低补弹量",
  "AmmoPickupMaxAmount": "最高补弹量",
  "AutoReplenishDelay": "自动补弹延迟",
  "AutoReplenishMagazine": "自动补弹",
  "RateOfFire": "射速 (RPM)",
  "RateOfFireForBurst": "点射射速",
  "ReloadTime": "换弹时间",
  "ReloadTimeBulletsLeft": "战术换弹时间",
  "ReloadThreshold": "换弹阈值",
  "BoltActionTime": "拉栓时间",
  "PreFireDelay": "开火前摇",
  "TriggerPullWeight": "扳机延迟",
  "MinAngle": "最小散布",
  "MaxAngle": "最大散布",
  "IncreasePerShot": "单发散布增量",
  "DecreasePerSecond": "散布恢复速度",
  "RecoilAmplitudeMax": "最大后坐力",
  "RecoilAmplitudeIncPerShot": "单发后坐力",
  "HorizontalRecoilAmplitudeMax": "水平后坐力",
  "FirstShotRecoilMultiplier": "首枪后坐倍率",
  "StartDamage": "近距起始伤害",
  "EndDamage": "远距衰减伤害",
  "DamageFalloffStartDistance": "衰减起始距离",
  "DamageFalloffEndDistance": "衰减结束距离",
  "InitialSpeed": "子弹初速",
  "Gravity": "弹道下坠",
  "TimeToLive": "弹体存活时间",
  "InnerBlastRadius": "内圈爆炸半径",
  "BlastRadius": "爆炸半径",
  "BlastDamage": "爆炸伤害",
  "BlastImpulse": "爆炸冲击力",
  "ShockwaveRadius": "冲击波半径",
  "MaxCount": "最大同时存在数",
  "MaxHealth": "最大生命值",
  "MaxArmor": "最大护甲值",
  "RegenerationRate": "回血速度",
  "RegenerationDelay": "回血延迟",
  "SprintMultiplier": "冲刺速度倍率",
  "JumpHeight": "跳跃高度",
  "FieldOfView": "开镜视野 (FOV)",
  "OverHeatDropPerSecond": "散热速度",
  "HeatPerBullet": "单发热量",
  "OverHeatPenaltyTime": "过热惩罚时间",
  "MaxSpeed": "最高速度",
  "EnginePower": "引擎功率",
  "DamageMultiplier": "伤害倍率",
  "HeadshotMultiplier": "爆头倍率"
};

const DEC_ASSET_CN_HINTS = [
  ["breechgun_supported_aa", "防空火箭炮"],
  ["breechgun", "反坦克火箭炮"],
  ["flaregun", "信号枪"],
  ["maximmg0815", "哨兵机枪 (MG08/15)"],
  ["tankgewehr", "反坦克步枪 (Tankgewehr)"],
  ["martinigrenadelauncher", "马提尼榴弹发射器"],
  ["flamethrower", "喷火器"],
  ["villarperosa", "双管冲锋枪 (VP)"],
  ["trenchraider", "战壕奇兵"],
  ["infiltrator", "渗透者"],
  ["9x19mm", "9x19mm 弹药"],
  ["bullets/", "弹药/弹道"],
  ["gadgets/", "兵种装备"],
  ["fieldkits/", "精英兵武器"],
  ["soldiers/", "士兵属性"],
  ["vehicles/", "载具属性"]
];

function _translateFieldCn(fieldName) {
  if (!fieldName) return "";
  if (DEC_FIELD_CN_MAP[fieldName]) return DEC_FIELD_CN_MAP[fieldName];
  const low = String(fieldName).toLowerCase();
  if (low.includes("magazinecapacity")) return "弹匣容量";
  if (low.includes("numberofmagazines")) return "备弹数量";
  if (low.includes("rateoffire")) return "射速";
  if (low.includes("reloadtime")) return "换弹时间";
  if (low.includes("initialspeed")) return "初速";
  if (low.includes("damage")) return "伤害";
  if (low.includes("health")) return "生命值";
  if (low.includes("armor")) return "护甲值";
  if (low.includes("recoil")) return "后坐力";
  if (low.includes("dispersion") || low.includes("spread")) return "散布";
  if (low.includes("blastradius")) return "爆炸半径";
  if (low.includes("gravity")) return "重力/下坠";
  return "";
}

function _translateAssetCn(assetPath) {
  const low = String(assetPath || "").toLowerCase();
  for (const [kw, label] of DEC_ASSET_CN_HINTS) {
    if (low.includes(kw)) return label;
  }
  return "";
}

function _fmtDecVal(val, fieldName) {
  if (val === null || val === undefined) return "null";
  if (typeof val === "boolean") return val ? "true (开)" : "false (关)";
  if (typeof val === "object") return JSON.stringify(val);
  const s = String(val);
  const low = String(fieldName || "").toLowerCase();
  if ((val === -1 || s === "-1") && (low.includes("magazine") || low.includes("ammo") || low.includes("count"))) {
    return "-1 (无限)";
  }
  return s;
}

function _shortModLabel(name) {
  const base = String(name || "").replace(/\.fbmod$/i, "");
  return base.length > 16 ? (base.slice(0, 15) + "…") : base;
}

function onDecFilterChange() {
  const inp = document.getElementById("dec_filter_input");
  const chk = document.getElementById("dec_filter_new_only");
  _decFilterQuery = inp ? inp.value.trim().toLowerCase() : "";
  _decFilterNewOnly = chk ? !!chk.checked : false;
  renderDecisionsModal();
}

function _syncAdvRulesBtn() {
  const btn = document.getElementById("dec_btn_adv_rules");
  const panel = document.getElementById("dec_adv_rules_panel");
  const cnt = (currentDecisionManifest && Array.isArray(currentDecisionManifest.batch_rules))
    ? currentDecisionManifest.batch_rules.length : 0;
  if (panel) {
    if (_decAdvRulesOpen) panel.classList.remove("hidden");
    else panel.classList.add("hidden");
  }
  if (btn) {
    btn.textContent = `⚙ 高级规则${cnt ? ` (${cnt})` : ""} ${_decAdvRulesOpen ? "▴" : "▾"}`;
  }
}

function toggleAdvRulesPanel(forceState) {
  _decAdvRulesOpen = (typeof forceState === "boolean") ? forceState : !_decAdvRulesOpen;
  _syncAdvRulesBtn();
}

function _setDecisionsLoading(isLoading, titleText, subText) {
  const banner = document.getElementById("dec_loading_banner");
  const quickBar = document.getElementById("dec_quick_bar");
  const filterBar = document.getElementById("dec_filter_bar");
  const advPanel = document.getElementById("dec_adv_rules_panel");
  const btns = ["dec_btn_rescan", "dec_btn_reload", "dec_btn_save_only", "dec_btn_save_fuse"];
  btns.forEach(id => {
    const b = document.getElementById(id);
    if (b) b.disabled = !!isLoading;
  });
  if (_decScanTimer) {
    clearInterval(_decScanTimer);
    _decScanTimer = null;
  }
  if (isLoading) {
    if (titleText) document.getElementById("dec_loading_title").textContent = titleText;
    if (subText) document.getElementById("dec_loading_sub").textContent = subText;
    document.getElementById("dec_loading_timer").textContent = "已耗时 0.0 秒";
    if (banner) banner.classList.remove("hidden");
    if (quickBar) quickBar.classList.add("hidden");
    if (filterBar) filterBar.classList.add("hidden");
    if (advPanel) advPanel.classList.add("hidden");
    _decScanStartTs = Date.now();
    _decScanTimer = setInterval(() => {
      const el = document.getElementById("dec_loading_timer");
      if (el) el.textContent = "已耗时 " + ((Date.now() - _decScanStartTs) / 1000).toFixed(1) + " 秒";
    }, 200);
  } else {
    if (banner) banner.classList.add("hidden");
  }
}

function closeDecisionsModal() {
  _setDecisionsLoading(false);
  document.getElementById("decisions_modal").classList.add("hidden");
}

function _collectDecisionScanPayload() {
  const inputs = getActiveInputs();
  const compare_files = Array.from(selectedComparePaths);
  const base_dir = document.getElementById("base_dir").value.trim();
  const out_dir = document.getElementById("out_dir").value.trim();
  const fuse_name = document.getElementById("fuse_name").value.trim() || "Fused";
  const shared_policy = document.getElementById("use_shared_base").checked ? "shared" : "duplicate";
  const modules = collectSelectedModules();
  const decisions_path = ((document.getElementById("decisions_path") || {}).value || "").trim();
  return { inputs, compare_files, base_dir, out_dir, fuse_name, shared_policy, no_features: false, modules: modules.length ? modules : ["all"], decisions_path };
}

async function openDecisionsModal(doScan) {
  document.getElementById("decisions_modal").classList.remove("hidden");
  if (doScan) {
    await scanDecisionsIntoModal();
  } else {
    const p = ((document.getElementById("decisions_path") || {}).value || "").trim();
    if (p) {
      await loadDecisionsIntoModal();
    } else {
      await scanDecisionsIntoModal();
    }
  }
}

async function scanDecisionsIntoModal() {
  const payload = _collectDecisionScanPayload();
  const totalSelected = new Set([...payload.inputs, ...payload.compare_files]).size;
  if (!totalSelected) {
    alert("请先至少勾选 2 个要融合的 Mod。");
    closeDecisionsModal();
    return;
  }
  if (!payload.base_dir || !payload.out_dir) {
    alert("请先在「环境依赖设置」中配置原版资产目录和输出目录。");
    closeDecisionsModal();
    return;
  }
  document.getElementById("dec_summary_bar").innerHTML = `<span style="color:var(--accent-2);font-weight:600;">扫描中…</span> 正在分析 ${totalSelected} 个 Mod 的字段与记录冲突`;
  document.getElementById("dec_groups_container").innerHTML = "";
  document.getElementById("dec_records_container").innerHTML = "";
  _setDecisionsLoading(
    true,
    `正在扫描 ${totalSelected} 个 Mod 的字段冲突…`,
    "正在比对原版资产与各 Mod 的 EBX 字段差异（增量保留已有选择），通常需要 3~10 秒，请稍候…"
  );
  try {
    const res = await api("/api/decisions/scan", "POST", payload);
    currentDecisionManifest = res.manifest;
    currentDecisionAutoPath = res.auto_path || payload.decisions_path || "";
    _decExpandedRows.clear();
    _setDecisionsLoading(false);
    renderDecisionsModal();
  } catch (e) {
    _setDecisionsLoading(false);
    document.getElementById("dec_summary_bar").innerHTML = `<span style="color:var(--err-text);font-weight:600;">扫描失败：</span>${esc(e.message)}`;
  }
}

async function loadDecisionsIntoModal() {
  const p = ((document.getElementById("decisions_path") || {}).value || "").trim();
  if (!p) {
    alert("请先在输入框填写 decisions.json 路径，或点击「扫描冲突并选择」。");
    return;
  }
  document.getElementById("dec_summary_bar").innerHTML = `<span style="color:var(--accent-2);font-weight:600;">加载中…</span> 正在读取已有决策表`;
  document.getElementById("dec_groups_container").innerHTML = "";
  document.getElementById("dec_records_container").innerHTML = "";
  _setDecisionsLoading(true, "正在加载已有决策表…", "正在读取本地 JSON 决策文件，马上就好…");
  try {
    const res = await api("/api/decisions/load", "POST", { path: p });
    currentDecisionManifest = res.manifest;
    currentDecisionAutoPath = p;
    _decExpandedRows.clear();
    _setDecisionsLoading(false);
    renderDecisionsModal();
  } catch (e) {
    _setDecisionsLoading(false);
    document.getElementById("dec_summary_bar").innerHTML = `<span style="color:var(--err-text);font-weight:600;">加载失败：</span>${esc(e.message)}`;
  }
}

function renderDecisionsModal() {
  const m = currentDecisionManifest;
  if (!m) return;
  const fds = Array.isArray(m.field_decisions) ? m.field_decisions : [];
  const rds = Array.isArray(m.record_decisions) ? m.record_decisions : [];
  const rules = Array.isArray(m.batch_rules) ? m.batch_rules : [];
  const newCount = fds.filter(x => x.status === "new").length + rds.filter(x => x.status === "new").length;
  document.getElementById("dec_summary_bar").innerHTML =
    `共 <strong>${fds.length}</strong> 处字段冲突、<strong>${rds.length}</strong> 处整条记录冲突`
    + (rules.length ? `、<strong>${rules.length}</strong> 条高级规则` : "")
    + (newCount ? `（其中 <span style="color:#d97706;font-weight:600;">新增 ${newCount} 处</span>）` : (fds.length + rds.length ? "（全部已有选择）" : "（无冲突，可直接融合）"));

  const savePath = _resolveActiveDecisionsSavePath();
  document.getElementById("dec_save_path_label").textContent = savePath ? ("保存路径：" + savePath) : "";

  // Populate mod options for both quick bar and advanced batch rules
  const allMods = Array.from(new Set([
    ...(m.mods || []),
    ...fds.flatMap(x => Object.keys(x.candidates || {})),
    ...rds.flatMap(x => x.candidates || []),
  ]));
  const modOptsHtml = allMods.map(mn => `<option value="${esc(mn)}">采用：${esc(mn)}</option>`).join("")
    + `<option value="base">回退原版 (base)</option>`;
  const ruleSel = document.getElementById("dec_rule_choice");
  if (ruleSel) ruleSel.innerHTML = modOptsHtml;
  const quickSel = document.getElementById("dec_quick_all_sel");
  if (quickSel) quickSel.innerHTML = modOptsHtml;

  const quickBar = document.getElementById("dec_quick_bar");
  const filterBar = document.getElementById("dec_filter_bar");
  if (quickBar) {
    if (fds.length + rds.length > 0 || rules.length > 0) quickBar.classList.remove("hidden");
    else quickBar.classList.add("hidden");
  }
  if (filterBar) {
    if (fds.length + rds.length > 0) filterBar.classList.remove("hidden");
    else filterBar.classList.add("hidden");
  }

  // Sync single advanced batch rules toggle button + panel
  if (rules.length > 0) _decAdvRulesOpen = true;
  _syncAdvRulesBtn();

  // Render existing batch rules
  const rulesBox = document.getElementById("dec_batch_rules_list");
  if (!rules.length) {
    rulesBox.innerHTML = `<div class="muted" style="font-size:12px;">暂无高级规则。</div>`;
  } else {
    rulesBox.innerHTML = rules.map((r, idx) => `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:4px 8px;margin-bottom:4px;border:1px solid var(--border);border-radius:6px;font-size:12px;">
        <span>#${idx + 1} 路径 <code>${esc(r.asset_glob || "*")}</code> · 字段 <code>${esc(r.field_glob || "*")}</code> → <strong>${esc(typeof r.choice === "object" ? JSON.stringify(r.choice) : r.choice)}</strong></span>
        <button type="button" onclick="deleteBatchRule(${idx})" style="padding:2px 8px;font-size:12px;">删除</button>
      </div>
    `).join("");
  }

  // Filter field decisions (preserving original indices)
  const fq = _decFilterQuery;
  const fNewOnly = _decFilterNewOnly;
  const filteredFds = [];
  fds.forEach((item, idx) => {
    if (fNewOnly && item.status !== "new") return;
    if (fq) {
      const hay = [
        item.asset, item.class, item.field,
        _translateFieldCn(item.field), _translateAssetCn(item.asset),
        ...Object.keys(item.candidates || {})
      ].join(" ").toLowerCase();
      if (!hay.includes(fq)) return;
    }
    filteredFds.push({ item, idx });
  });
  const filteredRds = [];
  rds.forEach((r, idx) => {
    if (fNewOnly && r.status !== "new") return;
    if (fq) {
      const hay = [r.kind, r.asset, r.reason, ...(r.candidates || [])].join(" ").toLowerCase();
      if (!hay.includes(fq)) return;
    }
    filteredRds.push({ r, idx });
  });

  const filterCountEl = document.getElementById("dec_filter_count");
  if (filterCountEl) {
    const shownTotal = filteredFds.length + filteredRds.length;
    const allTotal = fds.length + rds.length;
    filterCountEl.textContent = (fq || fNewOnly) ? `筛选显示 ${shownTotal} / ${allTotal} 处` : `共 ${allTotal} 处`;
  }

  // Group field decisions by (mods + asset prefix)
  const groupsBox = document.getElementById("dec_groups_container");
  if (!fds.length) {
    groupsBox.innerHTML = `<div class="muted" style="padding:8px 0;">未检测到标量字段冲突（ebx_field_conflict）。</div>`;
  } else if (!filteredFds.length) {
    groupsBox.innerHTML = `<div class="muted" style="padding:14px 4px;text-align:center;">没有匹配当前筛选条件的字段冲突。</div>`;
  } else {
    const grouped = new Map();
    filteredFds.forEach(({ item, idx }) => {
      const prefix = (item.asset || "").split("/").slice(0, 2).join("/") || item.asset || "other";
      const modKey = Object.keys(item.candidates || {}).join(" vs ");
      const gKey = prefix + " || " + modKey;
      if (!grouped.has(gKey)) grouped.set(gKey, { prefix, modKey, mods: Object.keys(item.candidates || {}), items: [] });
      grouped.get(gKey).items.push({ item, idx });
    });
    let gHtml = "";
    let gIdx = 0;
    for (const grp of grouped.values()) {
      const hasNew = grp.items.some(x => x.item.status === "new");
      const modOpts = grp.mods.map(mn => `<option value="${esc(mn)}">${esc(mn)}</option>`).join("")
        + `<option value="base">base（原版）</option><option value="">继承批量规则</option>`;
      const rows = grp.items.map(({ item, idx }) => {
        const isCustom = item.choice && typeof item.choice === "object" && ("custom" in item.choice);
        const curSel = isCustom ? "__custom__" : String(item.choice ?? "");
        const customVal = isCustom ? String(item.choice.custom) : "";
        const badge = item.status === "new"
          ? `<span style="color:#d97706;font-weight:600;">[新]</span>`
          : `<span class="muted">[已保留]</span>`;
        const fieldCn = _translateFieldCn(item.field);
        const assetCn = _translateAssetCn(item.asset);
        const fieldCnHtml = fieldCn ? `<span class="dec-field-cn">${esc(fieldCn)}</span>` : "";
        const assetCnHtml = assetCn ? `<span class="dec-asset-cn">${esc(assetCn)}</span>` : "";
        const baseDisp = _fmtDecVal(item.base, item.field);
        const allCandEntries = Object.entries(item.candidates || {});
        const isRowExpanded = _decExpandedRows.has(idx);
        let shownCandEntries = allCandEntries;
        let moreCandBtn = "";
        if (allCandEntries.length > 4 && !isRowExpanded) {
          shownCandEntries = allCandEntries.slice(0, 3);
          if (curSel && curSel !== "base" && curSel !== "__custom__") {
            const selEntry = allCandEntries.find(([mn]) => mn === curSel);
            if (selEntry && !shownCandEntries.some(([mn]) => mn === curSel)) {
              shownCandEntries = [selEntry, ...allCandEntries.slice(0, 2)];
            }
          }
          const hiddenCount = allCandEntries.length - shownCandEntries.length;
          moreCandBtn = `<button type="button" class="dec-pill base-opt" style="border-style:dashed;" title="展开查看全部 ${allCandEntries.length} 个候选 Mod" onclick="toggleDecRowExpand(${idx})">+ 其余 ${hiddenCount} 个 ▾</button>`;
        } else if (allCandEntries.length > 4 && isRowExpanded) {
          moreCandBtn = `<button type="button" class="dec-pill base-opt" style="border-style:dashed;" onclick="toggleDecRowExpand(${idx})">收起 ▴</button>`;
        }
        const candPills = shownCandEntries.map(([mn, val]) => {
          const valDisp = _fmtDecVal(val, item.field);
          const shortMn = _shortModLabel(mn);
          const isAct = curSel === mn ? "active" : "";
          return `<button type="button" class="dec-pill ${isAct}" title="${esc(mn)} = ${esc(valDisp)}" onclick="onFieldChoiceChange(${idx}, ${esc(JSON.stringify(mn))})"><span class="dec-pill-mod">${esc(shortMn)}</span><span class="dec-pill-val">${esc(valDisp)}</span></button>`;
        }).join("") + moreCandBtn;
        const basePill = `<button type="button" class="dec-pill base-opt ${curSel === "base" ? "active" : ""}" title="回退游戏原版数值：${esc(baseDisp)}" onclick="onFieldChoiceChange(${idx}, 'base')"><span>原版</span><span class="dec-pill-val">${esc(baseDisp)}</span></button>`;
        const rulePill = (rules.length > 0 || curSel === "")
          ? `<button type="button" class="dec-pill base-opt ${curSel === "" ? "active" : ""}" title="跟随高级批量规则或默认策略" onclick="onFieldChoiceChange(${idx}, '')"><span>按规则</span></button>`
          : "";
        const customPill = `<button type="button" class="dec-pill ${curSel === "__custom__" ? "active" : ""}" title="手动填写自定义数值" onclick="onFieldChoiceChange(${idx}, '__custom__')"><span>自定义</span></button>`;
        return `
          <tr>
            <td style="font-size:12px;width:36%;">
              <div>${badge} ${fieldCnHtml}<strong>${esc(item.field)}</strong>${assetCnHtml}</div>
              <div class="muted" style="font-size:11px;margin-top:2px;word-break:break-all;"><code>${esc(item.asset)}</code> · ${esc(item.class)}</div>
            </td>
            <td style="width:64%;">
              <div class="dec-pill-group">
                ${candPills}${basePill}${rulePill}${customPill}
                <input id="dec_custom_${idx}" type="text" value="${esc(customVal)}" placeholder="输入自定义值"
                       style="width:100px;font-size:12px;padding:3px 7px;${isCustom ? "" : "display:none;"}"
                       oninput="onFieldCustomInput(${idx}, this.value)" />
              </div>
            </td>
          </tr>`;
      }).join("");
      const grpIndicesJson = JSON.stringify(grp.items.map(x => x.idx));
      let grpFieldBarHtml = "";
      if (grp.items.length >= 6) {
        const fieldCounts = new Map();
        grp.items.forEach(({ item }) => {
          const fn = String(item.field || "");
          fieldCounts.set(fn, (fieldCounts.get(fn) || 0) + 1);
        });
        const sortedFields = Array.from(fieldCounts.entries()).sort((a, b) => b[1] - a[1]);
        const fieldOpts = sortedFields.map(([fn, cnt]) => {
          const cn = _translateFieldCn(fn);
          const lbl = cn ? `${cn} · ${fn} (${cnt}处)` : `${fn} (${cnt}处)`;
          return `<option value="${esc(fn)}">${esc(lbl)}</option>`;
        }).join("");
        grpFieldBarHtml = `
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:8px;padding:6px 8px;background:#f8fafc;border:1px dashed var(--border-hi);border-radius:7px;font-size:12px;">
            <span class="muted" style="font-weight:600;white-space:nowrap;">组内按字段：</span>
            <select id="dec_grp_field_${gIdx}" style="width:auto;max-width:240px;font-size:12px;padding:2px 6px;">${fieldOpts}</select>
            <span class="muted">→</span>
            <select id="dec_grp_fmod_${gIdx}" style="width:auto;max-width:200px;font-size:12px;padding:2px 6px;">${modOpts}</select>
            <button type="button" style="font-size:12px;padding:2px 8px;white-space:nowrap;" onclick="applyGroupFieldChoice(${grpIndicesJson}, 'dec_grp_field_${gIdx}', 'dec_grp_fmod_${gIdx}')">组内应用</button>
          </div>`;
      }
      const grpGlob = grp.prefix.endsWith("/*") ? grp.prefix : (grp.prefix + "/*");
      gHtml += `
        <details ${hasNew || gIdx === 0 || !!fq ? "open" : ""} style="border:1px solid var(--border);border-radius:8px;padding:8px 10px;margin-bottom:8px;">
          <summary style="cursor:pointer;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <span><strong>${esc(grp.prefix)}</strong>（${grp.items.length} 处字段冲突 · ${esc(grp.modKey)}）</span>
            <span onclick="event.stopPropagation();" style="display:flex;gap:4px;align-items:center;flex-wrap:wrap;">
              <select id="dec_grp_sel_${gIdx}" style="width:auto;max-width:220px;font-size:12px;padding:2px 6px;">${modOpts}</select>
              <button type="button" style="font-size:12px;padding:2px 8px;white-space:nowrap;" onclick="applyGroupChoice(${grpIndicesJson}, 'dec_grp_sel_${gIdx}')">整组采用</button>
              <button type="button" style="font-size:11.5px;padding:2px 7px;white-space:nowrap;color:#475569;" title="将本组路径 (${esc(grpGlob)}) 带入顶部高级规则" onclick="prefillAdvRuleFromGroup(${esc(JSON.stringify(grpGlob))})">⚙ 设规则</button>
            </span>
          </summary>
          ${grpFieldBarHtml}
          <table style="width:100%;margin-top:8px;">
            <thead><tr><th>字段 / 资产</th><th>点击直接选择要保留的数值（含原版对比）</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </details>`;
      gIdx++;
    }
    groupsBox.innerHTML = gHtml;
  }

  // Render record-level conflicts
  const recBox = document.getElementById("dec_records_container");
  if (!filteredRds.length) {
    recBox.innerHTML = "";
  } else {
    const recRows = filteredRds.map(({ r, idx }) => {
      const opts = (r.candidates || []).map(mn => `<option value="${esc(mn)}" ${r.choice === mn ? "selected" : ""}>${esc(mn)}</option>`).join("")
        + `<option value="" ${!r.choice ? "selected" : ""}>保持隔离/继承规则</option>`;
      return `<tr><td style="font-size:12px;"><code>${esc(r.kind)}:${esc(r.asset)}</code></td><td style="font-size:12px;">${esc(r.reason)}</td><td><select style="width:auto;max-width:240px;" onchange="onRecordChoiceChange(${idx}, this.value)">${opts}</select></td></tr>`;
    }).join("");
    recBox.innerHTML = `
      <details open style="border:1px solid var(--border);border-radius:8px;padding:8px 10px;">
        <summary style="cursor:pointer;"><strong>整条记录冲突（RES / Chunk / 结构不兼容 EBX，共 ${filteredRds.length} 处）</strong></summary>
        <table style="width:100%;margin-top:8px;">
          <thead><tr><th>资产</th><th>原因</th><th>采用选择</th></tr></thead>
          <tbody>${recRows}</tbody>
        </table>
      </details>`;
  }
}

function addBatchRuleFromUi() {
  if (!currentDecisionManifest) return;
  const asset_glob = document.getElementById("dec_rule_asset").value.trim() || "*";
  const field_glob = document.getElementById("dec_rule_field").value.trim() || "*";
  const choice = document.getElementById("dec_rule_choice").value;
  if (!choice) return;
  if (!Array.isArray(currentDecisionManifest.batch_rules)) currentDecisionManifest.batch_rules = [];
  currentDecisionManifest.batch_rules.push({ asset_glob, class_glob: "*", field_glob, kind: "*", choice });
  document.getElementById("dec_rule_asset").value = "";
  document.getElementById("dec_rule_field").value = "";
  renderDecisionsModal();
}

function deleteBatchRule(idx) {
  if (!currentDecisionManifest || !Array.isArray(currentDecisionManifest.batch_rules)) return;
  currentDecisionManifest.batch_rules.splice(idx, 1);
  renderDecisionsModal();
}

function applyGroupChoice(indices, selId) {
  if (!currentDecisionManifest) return;
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  const val = document.getElementById(selId).value;
  indices.forEach(i => {
    if (currentDecisionManifest.field_decisions[i]) {
      currentDecisionManifest.field_decisions[i].choice = val;
    }
  });
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
}

function applyGroupFieldChoice(indices, fieldSelId, modSelId) {
  if (!currentDecisionManifest) return;
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  const fieldName = (document.getElementById(fieldSelId) || {}).value || "";
  const val = (document.getElementById(modSelId) || {}).value;
  if (!fieldName) return;
  indices.forEach(i => {
    const it = currentDecisionManifest.field_decisions[i];
    if (it && String(it.field || "") === fieldName) {
      it.choice = val;
    }
  });
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
}

function prefillAdvRuleFromGroup(assetGlob) {
  toggleAdvRulesPanel(true);
  const aEl = document.getElementById("dec_rule_asset");
  const fEl = document.getElementById("dec_rule_field");
  if (aEl) aEl.value = assetGlob || "*";
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  if (bodyEl) bodyEl.scrollTo({ top: 0, behavior: "smooth" });
  if (fEl) { fEl.focus(); fEl.select(); }
}

function applyAllConflictsChoice() {
  if (!currentDecisionManifest) return;
  const val = (document.getElementById("dec_quick_all_sel") || {}).value;
  if (!val) return;
  const fds = Array.isArray(currentDecisionManifest.field_decisions) ? currentDecisionManifest.field_decisions : [];
  fds.forEach(item => {
    if (val === "base" || (item.candidates && Object.prototype.hasOwnProperty.call(item.candidates, val))) {
      item.choice = val;
    }
  });
  const rds = Array.isArray(currentDecisionManifest.record_decisions) ? currentDecisionManifest.record_decisions : [];
  rds.forEach(r => {
    if (Array.isArray(r.candidates) && r.candidates.includes(val)) {
      r.choice = val;
    }
  });
  renderDecisionsModal();
}

function toggleAllDecisionGroups(openState) {
  const box = document.getElementById("dec_groups_container");
  if (!box) return;
  box.querySelectorAll("details").forEach(d => { d.open = !!openState; });
}

function onFieldChoiceChange(idx, val) {
  if (!currentDecisionManifest || !currentDecisionManifest.field_decisions[idx]) return;
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  const inp = document.getElementById("dec_custom_" + idx);
  if (val === "__custom__") {
    const rawVal = inp ? inp.value.trim() : "";
    const parsed = rawVal !== "" && !isNaN(Number(rawVal)) ? Number(rawVal) : rawVal;
    currentDecisionManifest.field_decisions[idx].choice = { custom: parsed };
  } else {
    currentDecisionManifest.field_decisions[idx].choice = val;
  }
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
  if (val === "__custom__") {
    const newInp = document.getElementById("dec_custom_" + idx);
    if (newInp) { newInp.focus(); newInp.select(); }
  }
}

function onFieldCustomInput(idx, rawVal) {
  if (!currentDecisionManifest || !currentDecisionManifest.field_decisions[idx]) return;
  const s = rawVal.trim();
  const parsed = s !== "" && !isNaN(Number(s)) ? Number(s) : s;
  currentDecisionManifest.field_decisions[idx].choice = { custom: parsed };
}

function onRecordChoiceChange(idx, val) {
  if (!currentDecisionManifest || !currentDecisionManifest.record_decisions[idx]) return;
  currentDecisionManifest.record_decisions[idx].choice = val;
}

async function saveDecisionsFromModal(runFuseAfter) {
  if (!currentDecisionManifest) return;
  const savePath = _resolveActiveDecisionsSavePath();
  if (!savePath) {
    alert("请先在「环境依赖设置」配置输出目录，或在输入框填写保存路径。");
    return;
  }
  try {
    const res = await api("/api/decisions/save", "POST", { path: savePath, manifest: currentDecisionManifest });
    document.getElementById("decisions_path").value = res.path;
    updateDecisionsHint();
    await savePrefs();
    closeDecisionsModal();
    if (runFuseAfter) {
      if (activeView !== "fuse") switchView("fuse");
      await startSplit();
    }
  } catch (e) {
    alert("保存决策表失败：" + e.message);
  }
}

async function pollStatus() {
  try {
    const st = await api("/api/status");
    const logs = st.logs || [];
    const box = document.getElementById("log_box");
    box.textContent = logs.join("\n");
    box.scrollTop = box.scrollHeight;
    updateLogLatest(logs.length ? logs[logs.length - 1] : "就绪。");
    const statusEl = document.getElementById("export_base_status");
    if (st.running && activeJobAction === "export_base" && statusEl) {
      const latest = logs.length ? logs[logs.length - 1] : "正在导出原版资产...";
      statusEl.innerHTML = `<div class="banner banner-info" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;"><span>${esc(latest)}</span><button type="button" class="btn-ghost" onclick="toggleLogDrawer(true)">展开日志</button></div>`;
    }
    if (!st.running) {
      const finishedAction = activeJobAction;
      clearInterval(pollTimer);
      pollTimer = null;
      setJobRunningUi(false);
      if (st.status === "done" && st.report) {
        if (st.report.action === "export_base") {
          if (st.report.base_dir) document.getElementById("base_dir").value = st.report.base_dir;
          if (st.report.frosty_dir && !document.getElementById("frosty_dir").value.trim()) {
            document.getElementById("frosty_dir").value = st.report.frosty_dir;
          }
          if (st.report.base_dir || st.report.frosty_dir) savePrefs();
          const modeTxt = st.report.reused_all ? "全部已存在，已自动复用（跳过重复导出）" : "增量导出完成，已自动记住此目录";
          const okHtml = `<div class="banner banner-ok"><strong>原版资产准备就绪：</strong><code>${esc(st.report.base_dir)}</code>（${modeTxt}）。</div>`;
          document.getElementById("split_reminder").innerHTML = okHtml;
          if (statusEl) statusEl.innerHTML = okHtml;
        } else if (st.report.action === "vehicle_relocate") {
          renderVehicleRelocateResult(st.report);
        } else {
          renderSplitResult(st.report);
        }
      } else if (st.status === "stopped") {
        const stopHtml = `<div class="banner banner-warn"><strong>已停止当前任务：</strong>你可以修改设置后重新操作。</div>`;
        document.getElementById("split_reminder").innerHTML = stopHtml;
        if (finishedAction === "export_base" && statusEl) statusEl.innerHTML = stopHtml;
      } else if (st.status === "error") {
        const errMsg = String(st.error || "");
        toggleLogDrawer(true);
        const errHtml = `<div class="banner banner-err"><strong>任务失败：</strong>${esc(errMsg)}</div>`;
        document.getElementById("split_reminder").innerHTML = errHtml;
        if (finishedAction === "export_base" && statusEl) {
          let actionBtn = "";
          if (errMsg.includes("Frosty Editor")) {
            actionBtn = `<div class="row-actions"><button type="button" onclick="browse('dir','frosty_dir')">选择 Frosty Editor 目录</button></div>`;
          } else if (errMsg.includes("游戏目录")) {
            actionBtn = `<div class="row-actions"><button type="button" onclick="browse('dir','game_dir')">选择游戏目录</button></div>`;
          }
          statusEl.innerHTML = `<div class="banner banner-err"><strong>任务失败：</strong>${esc(errMsg)}${actionBtn}</div>`;
        }
      }
    }
  } catch (e) {}
}

function renderSplitResult(r) {
  const rem = r.post_split_reminder || "";
  const skip = (r.skipped_projects || []).length
    ? `<div class="banner banner-warn">已跳过 ${r.skipped_projects.length} 个未配置 Frosty Editor / 游戏目录的 .fbproject 工程：${esc(r.skipped_projects.join("、"))}</div>`
    : "";
  const warn = r.shared_size_warning ? `<div class="banner banner-warn">${esc(r.shared_size_warning)}</div>` : "";
  const isFuse = r.mode === "fuse";
  const fuseCleanHtml = (isFuse && r.fused_sources && r.fused_sources.length)
    ? `<div class="banner banner-ok"><strong>✓ 无冲突并已融合（${r.fused_sources.length} 个 Mod）：</strong>${esc(r.fused_sources.join("、"))}</div>`
    : (isFuse ? `<div class="banner banner-warn">本次没有可合并到融合包的 Mod（全部存在直接覆盖冲突，已各自输出为冲突独立包）。</div>` : "");
  let fuseConflictHtml = "";
  if (r.fuse_conflicts && r.fuse_conflicts.length) {
    const cRows = r.fuse_conflicts.slice(0, 20).map(c =>
      `<tr><td><code>${esc(c.kind)}</code></td><td><code>${esc(c.name)}</code></td><td>${esc(c.reason_label || c.reason || "")}</td><td>${esc((c.sources || []).join("、"))}</td></tr>`
    ).join("");
    const moreNote = r.fuse_conflicts.length > 20
      ? `<div class="muted" style="margin-top:5px;">仅显示前 20 条冲突，完整 ${r.fuse_conflicts.length} 条明细已写入输出目录 <code>README.md</code>。</div>`
      : "";
    const isoList = (r.conflicting_sources || []).join("、");
    const isWholeModIso = r.conflict_policy === "whole_mod";
    const isoHead = isWholeModIso
      ? `⚠ 已整包隔离 ${(r.conflicting_sources || []).length} 个冲突 Mod（共 ${r.fuse_conflicts.length} 处非合并冲突）：`
      : `⚠ 已隔离 ${(r.conflicting_sources || []).length} 个 Mod 的 ${r.fuse_conflicts.length} 处硬冲突资产（尝试强行融合模式）：`;
    const isoDesc = isWholeModIso
      ? `以上 Mod 的全部功能均未进入融合包，已单独输出为「冲突独立包」，请在 Mod Manager 中自行决定启用哪一方（明细已写入 <code>README.md</code>）。`
      : `以上 Mod 的不冲突部分已并入融合包，仅将不可自动合并的硬冲突资产（及强关联数据块）单独输出为「冲突独立包」，请在 Mod Manager 中放在融合包之后按需启用（明细已写入 <code>README.md</code>）。`;
    fuseConflictHtml = `
      <div class="banner banner-warn">
        <strong>${isoHead}</strong>${esc(isoList)}
        <div style="margin-top:4px;">${isoDesc}</div>
        <table>
          <thead><tr><th>资源类型</th><th>冲突资源路径</th><th>冲突原因</th><th>涉及 Mod</th></tr></thead>
          <tbody>${cRows}</tbody>
        </table>
        ${moreNote}
      </div>
    `;
  }
  const hasSavedDec = !!(((document.getElementById("decisions_path") || {}).value || "").trim());
  const fuseRepickHtml = isFuse ? `
    <div class="banner banner-info" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
      <span>进游戏实测后如对某些冲突数值不满意，可随时改几个字段后一键重打融合包。</span>
      <button type="button" class="btn-ghost" onclick="openDecisionsModal(${hasSavedDec ? "false" : "true"})">⚖ 微调冲突数值并重打</button>
    </div>
  ` : "";
  document.getElementById("split_reminder").innerHTML = `
    <div class="banner banner-ok"><strong>重要提醒：</strong>${esc(rem)}</div>
    ${skip}${warn}${fuseCleanHtml}${fuseRepickHtml}${fuseConflictHtml}
  `;
  const rows = (r.modules_output || []).map(m => {
    let tag = "";
    if (isFuse) {
      tag = m.is_conflict_pack ? `<span class="tag-warn">冲突独立包</span> ` : `<span class="tag-on">融合包</span> `;
    } else {
      const fname = String(m.filename || "");
      const isShared = m.key === "shared" || fname.includes("0_Shared");
      const isFeat = m.key === "features" || fname.includes("7_Features");
      if (!isShared) {
        tag = isFeat ? `<span class="tag-on">其余内容</span> ` : `<span class="tag-off">已拆出模块</span> `;
      }
    }
    const displayTitle = m.fbmod_title || m.title || "";
    const titleExtra = (m.title && m.fbmod_title && m.title !== m.fbmod_title)
      ? `<div class="muted" style="font-size:11px;">${esc(m.title)}</div>` : "";
    const displayFile = m.subdir ? `${m.subdir}/${m.filename}` : m.filename;
    return `<tr><td>${tag}${esc(displayFile)}</td><td>${esc(displayTitle)}${titleExtra}</td><td>${m.non_embed_records}</td><td>${fmtMB(m.bytes)}</td><td>${esc(m.description || "")}</td></tr>`;
  }).join("");
  const ov = r.internal_overlap_summary || {};
  const readmeInfo = r.readme_output ? ` · 已生成详细说明文件：<code>${esc(r.readme_output)}</code>` : "";
  document.getElementById("split_outputs").innerHTML = `
    <div class="muted" style="margin-top:8px;">
      内部重叠审计：自动合并表重叠 ${ov.handler_overlap_count || 0} 处，相同只读资产 ${ov.identical_overlap_count || 0} 处，
      <strong>非合并冲突 ${ov.conflict_count || 0} 处</strong>${readmeInfo}
    </div>
    <table>
      <thead><tr><th>导出文件名</th><th>Mod Manager 显示标题（ModTitle）</th><th>记录数</th><th>体积</th><th>具体说明</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
  `;
}

async function openOutDir() {
  const path = document.getElementById("out_dir").value.trim();
  if (!path) { openEnvModal(); return; }
  try { await api("/api/open_dir", "POST", { path }); } catch (e) { alert(e.message); }
}
async function openModsDir() {
  const path = document.getElementById("mods_dir").value.trim();
  if (!path) { openEnvModal(); return; }
  try { await api("/api/open_dir", "POST", { path }); } catch (e) { alert(e.message); }
}

// ---- Toolbox: Vehicle Standalone Relocation & Env Quick Cards ----
let vehicleScanData = null;
let lastVehicleOutputs = [];

function refreshVehicleQuickPick() {
  const sel = document.getElementById("vehicle_quick_pick");
  if (!sel) return;
  const seen = new Set();
  const opts = [];
  const addItems = (arr, tag) => {
    (arr || []).forEach(it => {
      const p = String(it.path || "").trim();
      if (!p || !p.toLowerCase().endsWith(".fbmod")) return;
      const k = p.replace(/\//g, "\\").toLowerCase();
      if (seen.has(k)) return;
      seen.add(k);
      opts.push({ path: p, label: `[${tag}] ${it.display || pathBasename(p)}` });
    });
  };
  addItems(inputFiles, "待处理");
  addItems(managerMods, "Mod Manager");
  const prev = sel.value;
  sel.innerHTML = `<option value="">（从待处理 / Mod Manager 列表中快选，共 ${opts.length} 个 .fbmod）</option>`
    + opts.map(o => `<option value="${esc(o.path)}">${esc(o.label)}</option>`).join("");
  if (prev && opts.some(o => o.path === prev)) sel.value = prev;
}

function onVehicleQuickPick() {
  const sel = document.getElementById("vehicle_quick_pick");
  if (!sel || !sel.value) return;
  document.getElementById("vehicle_mod_path").value = sel.value;
  savePrefs();
}

function renderToolEnvCards() {
  const box = document.getElementById("tool_env_cards");
  if (!box) return;
  const rows = [
    { title: "Mod Manager 目录", val: document.getElementById("manager_dir").value.trim(), action: "openModsDir()", btn: "打开 Mod 目录" },
    { title: "原版资产对照缓存目录", val: document.getElementById("base_dir").value.trim(), action: "exportBaseAssets()", btn: "增量导出/校验原版资产" },
    { title: "输出保存目录", val: document.getElementById("out_dir").value.trim(), action: "openOutDir()", btn: "打开保存目录" },
    { title: "游戏根目录 / Frosty Editor", val: [document.getElementById("game_dir").value.trim(), document.getElementById("frosty_dir").value.trim()].filter(Boolean).join(" | "), action: "openEnvModal()", btn: "修改路径设置" },
  ];
  box.innerHTML = rows.map(r => `
    <div class="concept-card">
      <strong>${esc(r.title)} ${r.val ? `<span class="tag-on">已配置</span>` : `<span class="tag-warn">未配置</span>`}</strong>
      <div class="muted" style="word-break:break-all; margin:4px 0 8px;">${r.val ? `<code>${esc(r.val)}</code>` : "尚未设置"}</div>
      <button type="button" class="btn-ghost" onclick="${r.action}">${esc(r.btn)}</button>
    </div>
  `).join("");
}

async function scanVehicleMod() {
  const modPath = (document.getElementById("vehicle_mod_path").value || "").trim();
  if (!modPath) {
    alert("请先选择需要转换的载具 .fbmod 文件。");
    return;
  }
  const btn = document.getElementById("btn_vehicle_scan");
  const box = document.getElementById("vehicle_list_container");
  const sumEl = document.getElementById("vehicle_scan_summary");
  if (btn) { btn.disabled = true; btn.textContent = "扫描中..."; }
  if (sumEl) sumEl.textContent = "正在解析载具蓝图与完整依赖子图...";
  document.getElementById("vehicle_output_container").innerHTML = "";
  try {
    const res = await api("/api/vehicle/analyze", "POST", { path: modPath });
    vehicleScanData = res;
    const vehs = res.vehicles || [];
    if (!vehs.length) {
      if (sumEl) sumEl.textContent = `已扫描 ${res.filename}：未发现覆盖原版载具的 VehicleBlueprint。`;
      box.innerHTML = `<div class="banner banner-warn">未在 <code>${esc(res.filename)}</code> 中检测到覆盖原版载具路径（<code>gameplay/vehicles/&lt;载具名&gt;/...</code>）的 <code>VehicleBlueprint</code>，该 Mod 可能本身已是独立载具包或非载具 Mod。</div>`;
      updateViewUI();
      return;
    }
    if (sumEl) sumEl.textContent = `已扫描 ${res.filename}（${res.title || "无标题"}）：发现 ${vehs.length} 辆可搬迁载具`;
    const archLabel = { attack_plane: "攻击机", light_tank: "轻坦", generic_vehicle: "通用载具" };
    box.innerHTML = `<div class="veh-grid">` + vehs.map((v, idx) => {
      const checked = idx === 0 ? "checked" : "";
      const warnTag = (v.shared_non_relocated && v.shared_non_relocated.length)
        ? `<span class="tag-warn" title="共享全局表已自动剥离，不污染原版">隔离共享表 ${v.shared_non_relocated.length} 项</span>` : "";
      return `
        <div class="veh-card">
          <div class="veh-card-head">
            <label style="display:flex; align-items:center; gap:6px; cursor:pointer; font-weight:700; color:var(--text-strong);">
              <input type="checkbox" class="veh-check" data-idx="${idx}" ${checked} onchange="updateViewUI()" />
              <span>${esc(v.vehicle_key)}</span>
            </label>
            <span class="tag-auto">${esc(archLabel[v.archetype] || v.archetype)}</span>
          </div>
          <div class="veh-meta-row">
            <span>EBX <strong>${v.ebx_count}</strong></span>
            <span>· RES <strong>${v.res_count}</strong></span>
            <span>· Chunk <strong>${v.chunk_count}</strong></span>
            ${warnTag}
          </div>
          <div class="field-col">
            <label style="font-size:11.5px;">新独立代号（仅小写字母/数字/下划线）</label>
            <input type="text" id="veh_slug_${idx}" value="${esc(v.suggested_slug)}" placeholder="例如 a10_warthog" />
          </div>
          <div class="field-col">
            <label style="font-size:11.5px;">Mod Manager 显示标题</label>
            <input type="text" id="veh_title_${idx}" value="${esc(v.suggested_title)}" placeholder="例如 A-10 Warthog Standalone" />
          </div>
        </div>
      `;
    }).join("") + `</div>`;
    logMsg(`载具扫描完成：${res.filename}，发现 ${vehs.length} 辆可搬迁载具。`);
    updateViewUI();
  } catch (e) {
    if (sumEl) sumEl.textContent = "";
    box.innerHTML = `<div class="banner banner-err">扫描失败：${esc(e.message)}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "1. 扫描可搬迁载具"; }
  }
}

function selectAllVehicles(val) {
  document.querySelectorAll(".veh-check").forEach(el => { el.checked = val; });
  updateViewUI();
}

async function runVehicleRelocate() {
  if (!vehicleScanData || !(vehicleScanData.vehicles || []).length) {
    alert("请先点击「1. 扫描可搬迁载具」并至少勾选 1 辆载具。");
    return;
  }
  const base_dir = document.getElementById("base_dir").value.trim();
  const out_dir = document.getElementById("out_dir").value.trim();
  if (!base_dir || !out_dir) {
    openEnvModal();
    alert("请先在「环境依赖设置」中配置：原版资产对照缓存目录、输出保存目录。");
    return;
  }
  const targets = [];
  document.querySelectorAll(".veh-check:checked").forEach(chk => {
    const idx = parseInt(chk.getAttribute("data-idx"), 10);
    const v = vehicleScanData.vehicles[idx];
    if (!v) return;
    const slug = (document.getElementById("veh_slug_" + idx).value || "").trim() || v.suggested_slug;
    const title = (document.getElementById("veh_title_" + idx).value || "").trim() || v.suggested_title;
    targets.push({ vehicle_key: v.vehicle_key, new_slug: slug, title });
  });
  if (!targets.length) {
    alert("请至少勾选 1 辆要转独立包的载具。");
    return;
  }
  await savePrefs();
  setJobRunningUi(true, "vehicle_relocate");
  document.getElementById("vehicle_output_container").innerHTML = `<div class="banner banner-info">正在重映射 GUID、合成 BlueprintBundle 并打包 ${targets.length} 辆独立载具...</div>`;
  document.getElementById("log_box").textContent = `开始载具转独立包（共 ${targets.length} 辆）...`;
  updateLogLatest(`开始载具转独立包（共 ${targets.length} 辆）...`);
  try {
    await api("/api/vehicle/relocate", "POST", {
      path: vehicleScanData.path,
      base_dir,
      out_dir,
      targets,
    });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    setJobRunningUi(false);
    document.getElementById("vehicle_output_container").innerHTML = `<div class="banner banner-err">启动失败：${esc(e.message)}</div>`;
  }
}

function renderVehicleRelocateResult(rep) {
  const box = document.getElementById("vehicle_output_container");
  if (!box) return;
  const outs = rep.outputs || [];
  lastVehicleOutputs = outs.map(o => o.output).filter(Boolean);
  const rows = outs.map(o => `
    <tr>
      <td><span class="tag-on">独立包</span> <code>${esc(o.filename)}</code></td>
      <td>${esc(o.vehicle_key)} → <strong>${esc(o.new_slug)}</strong></td>
      <td>${o.records} 条（${fmtMB(o.bytes)}）</td>
      <td>
        ${o.blueprint_bundle_synthesized ? `<span class="tag-on">✓ BlueprintBundle 已合成</span>` : `<span class="tag-warn">未合成 Bundle</span>`}
        ${o.audit_passed ? `<span class="tag-on">✓ 零原版覆盖</span>` : `<span class="tag-err">审计异常</span>`}
        ${(o.shuffled_ebx && o.shuffled_ebx.length) ? `<span class="tag-err">乱序 ${o.shuffled_ebx.length}</span>` : `<span class="tag-auto">✓ 0 乱序</span>`}
      </td>
    </tr>
  `).join("");
  box.innerHTML = `
    <div class="banner banner-ok">
      <strong>✓ 独立载具包生成完成（共 ${outs.length} 个）：</strong>已保存至 <code>${esc(rep.out_dir || "")}</code>，全部为只追加资产，与原版载具及其他载具 Mod 零冲突。
    </div>
    <table>
      <thead><tr><th>输出文件</th><th>原版 → 独立代号</th><th>记录与体积</th><th>完整性审计</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <div class="row-actions">
      <button type="button" class="btn-ok" onclick="copyVehicleOutputsToManager()">一键复制到 Mod Manager 目录</button>
      <button type="button" onclick="openOutDir()">打开保存目录</button>
    </div>
  `;
}

async function copyVehicleOutputsToManager() {
  if (!lastVehicleOutputs.length) return;
  const mods_dir = document.getElementById("mods_dir").value.trim();
  if (!mods_dir) { openEnvModal(); alert("请先配置 Mod Manager .fbmod 目录。"); return; }
  try {
    const res = await api("/api/copy_to_manager", "POST", { inputs: lastVehicleOutputs, mods_dir });
    const copied = res.copied || [];
    copied.forEach(p => logMsg("已复制独立载具包到 Mod Manager：" + p));
    alert(`已复制 ${copied.length} 个独立载具包到 Mod Manager 目录！`);
    if (managerMods.length) refreshModList(true);
  } catch (e) {
    alert("复制失败：" + e.message);
  }
}

loadPrefs();
</script>

<!-- Pure-Chinese built-in file/folder picker modal -->
<div id="fs_modal" class="modal-backdrop hidden" style="z-index:1100;" onclick="if (event.target === this) closeFsPicker('')">
  <div class="modal-box">
    <div class="modal-head">
      <div class="modal-title-wrap">
        <span class="modal-title-icon">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" fill-opacity="0.2" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>
          </svg>
        </span>
        <span id="fs_modal_title">选择目录</span>
      </div>
      <button class="modal-close-btn" aria-label="关闭" onclick="closeFsPicker('')">×</button>
    </div>
    <div class="modal-body">
      <div class="fs-toolbar-top">
        <div id="fs_drives" class="fs-drives"></div>
        <div id="fs_breadcrumbs" class="fs-breadcrumbs"></div>
      </div>
      <div class="fs-nav">
        <button id="fs_btn_up" class="fs-nav-btn" onclick="fsGoUp()">
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"></polyline></svg>
          上一级
        </button>
        <input type="text" id="fs_path_input" placeholder="可直接粘贴路径并按回车前往..." onkeydown="if (event.key === 'Enter') fsGoTyped()" />
        <button class="fs-nav-btn" onclick="fsGoTyped()">
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="12" x2="19" y2="12"></line><polyline points="12 5 19 12 12 19"></polyline></svg>
          前往
        </button>
        <button id="fs_btn_mkdir" class="fs-nav-btn" onclick="fsMakeDir()">
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path><line x1="12" y1="11" x2="12" y2="17"></line><line x1="9" y1="14" x2="15" y2="14"></line></svg>
          新建文件夹
        </button>
      </div>
      <div class="fs-search-wrap">
        <span class="fs-search-icon">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>
        </span>
        <input type="text" id="fs_filter" placeholder="过滤当前目录..." oninput="fsRenderList()" />
        <span id="fs_count_badge" class="fs-count-badge">0 个文件夹</span>
      </div>
      <div id="fs_list" class="fs-list"></div>
    </div>
    <div class="modal-foot">
      <div class="fs-foot-path">
        <span class="muted" style="flex-shrink:0;">当前选择</span>
        <span id="fs_selected_label" class="fs-foot-pill"></span>
      </div>
      <div style="display:flex; gap:8px; flex-shrink:0;">
        <button onclick="closeFsPicker('')">取消</button>
        <button id="fs_btn_ok" class="btn-primary" onclick="fsConfirm()">选择当前目录</button>
      </div>
    </div>
  </div>
</div>
</body>
</html>
"""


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
    class GuiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            pass

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
                raw = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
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
                    targets = split_mod.resolve_compare_targets(
                        compare_mode=body.get("compare_mode", "all"),
                        mods_dir=mods_dir,
                        manager_dir=manager_dir,
                        compare_dir=compare_dir,
                        compare_files=body.get("compare_files"),
                        moddata_dir=moddata_dir,
                        pack=body.get("pack", "Default"),
                    )
                    results = [split_mod.check_mod_conflicts(ip, targets, base_dir=base_dir) for ip in inputs]
                    clean_files = [r["input"] for r in results if r["is_clean"]]
                    pending_meta = [
                        {"path": r["input"], "filename": r["input_filename"], "title": r.get("input_title", ""), "source": "pending"}
                        for r in results
                    ]
                    existing_meta = [
                        {"path": m["path"], "filename": m["filename"], "title": m.get("title", ""), "source": "existing"}
                        for m in (results[0].get("checked_mods", []) if results else [])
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
                    with tempfile.TemporaryDirectory(prefix="bf1_dec_scan_") as td:
                        tmp_out = Path(td) / "decisions.json"
                        split_mod.fuse_mods(
                            input_paths=fbmods,
                            base_dir=Path(raw_base_dir),
                            out_dir=Path(td) / "out",
                            modules=parsed_mods,
                            fuse_name=fuse_name,
                            shared_policy=shared_policy,
                            dry_run=True,
                            decisions_path=prev_path,
                            export_decisions_path=tmp_out,
                        )
                        manifest = split_mod.DecisionManifest.load(tmp_out)
                    self._send_json(200, {
                        "ok": True,
                        "auto_path": str(auto_path),
                        "manifest": manifest.to_dict(),
                    })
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
                    subgraphs = rel.analyze(reader)
                    raw_title = (reader.details[0] if getattr(reader, "details", None) else "") or mod_p.stem
                    stem_slug = re.sub(r"[^a-z0-9_]+", "_", mod_p.stem.lower()).strip("_")
                    stem_slug = re.sub(r"_v?\d+(?:_\d+)*$", "", stem_slug).strip("_") or "standalone_veh"
                    if len(stem_slug) > 28:
                        stem_slug = stem_slug[:28].rstrip("_")
                    vehicles = []
                    for sg in subgraphs:
                        if len(subgraphs) == 1:
                            s_slug = stem_slug if stem_slug != sg.vehicle_key.lower() else f"{stem_slug}_standalone"
                        else:
                            vk_short = sg.vehicle_key.lower().split("_")[0]
                            s_slug = f"{stem_slug}_{vk_short}"
                        s_slug = re.sub(r"[^a-z0-9_]+", "_", s_slug).strip("_") or f"{sg.vehicle_key}_standalone"
                        s_title = f"{raw_title} ({sg.vehicle_key} Standalone)" if len(subgraphs) > 1 else f"{raw_title} (Standalone)"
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
                        })
                    self._send_json(200, {
                        "ok": True,
                        "path": str(mod_p),
                        "filename": mod_p.name,
                        "title": raw_title,
                        "vehicles": vehicles,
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
                    if not job.start(f"开始载具转独立包：{mod_p.name}（共 {len(targets)} 辆）"):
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
                            subgraphs = rel.analyze(reader)
                            sg_by_key = {sg.vehicle_key.lower(): sg for sg in subgraphs}
                            veh_out_dir.mkdir(parents=True, exist_ok=True)
                            outputs = []
                            for idx, t in enumerate(targets, 1):
                                _check_cancel()
                                vkey = str(t.get("vehicle_key") or "").strip().lower()
                                sg = sg_by_key.get(vkey)
                                if sg is None:
                                    _emit(f"[{idx}/{len(targets)}] 跳过未知载具键：{vkey}")
                                    continue
                                new_slug = str(t.get("new_slug") or f"{vkey}_standalone").strip()
                                title = str(t.get("title") or "").strip()
                                _emit(f"[{idx}/{len(targets)}] 正在重定位 {sg.vehicle_key} -> {new_slug}（EBX={len(sg.ebx_records)}, RES={len(sg.res_records)}, Chunk={len(sg.chunk_records)}）...")
                                plan = rel.build_plan(reader, sg, new_slug, namespace=namespace)
                                res = rel.relocate(reader, sg, plan)
                                _check_cancel()
                                out_file = veh_out_dir / f"{plan.new_slug}.fbmod"
                                info = mounter.write_standalone_fbmod(
                                    res,
                                    out_file,
                                    base_dir=base_dir,
                                    title=title or f"Standalone Vehicle - {plan.new_slug}",
                                    version="1.0",
                                )
                                _emit(
                                    f"  已生成：{out_file.name}（{info['records']} 条记录，{info['bytes'] / (1024 * 1024):.2f} MB，"
                                    f"BlueprintBundle={'已合成' if info['blueprint_bundle_synthesized'] else '未合成'}，"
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
    for p in root.glob("*.py"):
        try:
            result[p.name] = p.stat().st_mtime_ns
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
    raise SystemExit(main())
