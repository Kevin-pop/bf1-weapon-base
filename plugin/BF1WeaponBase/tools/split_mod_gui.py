"""Zero-dependency local Web UI for BF1WeaponBase split_mod.py.

Supports single-file or folder batch processing for both .fbmod and .fbproject.

Usage:
  python split_mod_gui.py [--port 0] [--no-browser]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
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
)

_PREF_BOOL_KEYS = ("input_recursive", "no_features")
_PREF_CHOICE_KEYS = {
    "cmp_mode": ("all", "default", "custom", "selected"),
    "shared_policy": ("duplicate", "shared", "fallback"),
    "output_mode": ("split", "fuse"),
    "max_part_mb": ("0", "1024", "2048", "3584"),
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
    defaults["cmp_mode"] = "all"
    defaults["shared_policy"] = "duplicate"
    defaults["output_mode"] = "split"
    defaults["max_part_mb"] = "0"
    defaults["fuse_name"] = "Fused"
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

    def start(self, initial_msg: str) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running = True
            self.status = "running"
            self.logs = [initial_msg]
            self.report = None
            self.error = None
            self.started_at = time.time()
            self.finished_at = None
            return True

    def log(self, msg: str) -> None:
        with self._lock:
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def finish(self, report: dict) -> None:
        with self._lock:
            self.running = False
            self.status = "done"
            self.report = report
            self.finished_at = time.time()
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] 拆包任务完成。")

    def fail(self, err: str) -> None:
        with self._lock:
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
<title>战地 1 Mod 冲突体检与多模块拆包工具</title>
<style>
  :root {
    --bg: #f4f7fb;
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
    --shadow: 0 2px 12px rgba(15, 23, 42, 0.05);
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
      radial-gradient(900px 420px at 10% -8%, var(--bg-glow), transparent 62%),
      radial-gradient(850px 420px at 92% -6%, var(--bg-glow2), transparent 62%),
      var(--bg);
    color: var(--text);
    line-height: 1.48;
    font-size: 13px;
    -webkit-font-smoothing: antialiased;
  }
  .wrap { max-width: 1240px; margin: 0 auto; padding: 16px 20px 36px; }
  .layout-shell {
    display: grid;
    grid-template-columns: 260px minmax(0, 1fr);
    gap: 16px;
    align-items: start;
  }
  .sidebar {
    position: sticky;
    top: 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .main-col { min-width: 0; }
  @media (max-width: 960px) {
    .layout-shell { grid-template-columns: 1fr; }
    .sidebar { position: static; }
  }

  /* Slim Topbar */
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    background: #ffffff;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 11px 16px;
    margin-bottom: 12px;
    box-shadow: var(--shadow);
  }
  .topbar-left { display: flex; align-items: center; gap: 11px; min-width: 0; }
  .topbar-icon {
    width: 34px; height: 34px; border-radius: 9px; flex-shrink: 0;
    background: linear-gradient(135deg, #0ea5e9, #10b981);
    color: #ffffff;
    display: flex; align-items: center; justify-content: center;
    box-shadow: 0 3px 10px rgba(14, 165, 233, 0.24);
  }
  h1 {
    font-size: 16.5px; margin: 0; font-weight: 700;
    letter-spacing: 0.1px; color: var(--text-strong);
  }
  .topbar-right { display: flex; align-items: center; gap: 9px; flex-shrink: 0; }
  .status-pill {
    display: inline-flex; align-items: center; gap: 6px;
    font-size: 12px; color: var(--ok-text);
    background: var(--ok-bg);
    border: 1px solid var(--ok-border);
    border-radius: 999px;
    padding: 4px 10px;
    white-space: nowrap;
  }
  .status-dot {
    width: 6.5px; height: 6.5px; border-radius: 50%; background: var(--ok);
    box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.18);
  }

  /* Cards */
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 14px 16px;
    margin-bottom: 12px;
    box-shadow: var(--shadow);
  }
  .card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    padding-bottom: 10px;
    margin-bottom: 11px;
    border-bottom: 1px solid #f1f5f9;
  }
  .card h2 {
    font-size: 14px;
    margin: 0;
    color: var(--text-strong);
    display: flex;
    align-items: center;
    gap: 8px;
    font-weight: 650;
  }
  .step-badge {
    background: var(--accent-bg);
    color: var(--accent-2);
    border: 1px solid var(--mod-border);
    font-size: 11.5px;
    width: 21px; height: 21px;
    display: inline-flex; align-items: center; justify-content: center;
    border-radius: 6px;
    font-weight: 700;
  }

  /* Collapsible Environment Paths Card */
  .env-card { padding: 0; overflow: hidden; }
  .env-summary {
    list-style: none;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    padding: 11px 16px;
    user-select: none;
    transition: background 0.14s;
  }
  .env-summary::-webkit-details-marker { display: none; }
  .env-summary:hover { background: #f8fafc; }
  .env-summary-left { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; min-width: 0; }
  .env-summary-title {
    display: inline-flex; align-items: center; gap: 7px;
    font-size: 13.5px; font-weight: 650; color: var(--text-strong);
  }
  .env-summary-title svg { color: var(--accent-2); }
  .env-chips { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .env-chip {
    display: inline-flex; align-items: center; gap: 4px;
    font-size: 11.5px; padding: 2px 8px; border-radius: 999px;
    background: #f1f5f9; color: var(--muted); border: 1px solid var(--border);
  }
  .env-chip.ok {
    background: var(--ok-bg); color: var(--ok-text); border-color: var(--ok-border);
  }
  .env-chevron {
    display: inline-flex; align-items: center; gap: 4px;
    font-size: 12px; color: var(--muted); font-weight: 500;
  }
  .env-chevron svg { transition: transform 0.18s; }
  details[open] > .env-summary {
    border-bottom: 1px solid var(--border);
    background: #f8fafc;
  }
  details[open] > .env-summary .env-chevron svg { transform: rotate(180deg); }
  .env-body { padding: 13px 16px 14px; }

  /* Compact 2-Column Field Grid */
  .field-grid-2 {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px 14px;
  }
  .field-span-2 { grid-column: 1 / -1; }
  .field-col { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
  .field-col > label {
    font-size: 12px; color: #334155; font-weight: 600;
    display: flex; align-items: center; justify-content: flex-start; gap: 6px;
  }
  .field-col.is-optional > label { color: #64748b; font-weight: 500; }
  .field-col.is-optional input[type="text"] { background: #fafcff; border-color: #e2e8f0; }
  .field-col.is-optional input[type="text"]:focus { background: #ffffff; border-color: var(--accent); }
  .badge-req, .badge-cond, .badge-opt {
    display: inline-flex; align-items: center;
    padding: 0.5px 6px; border-radius: 999px;
    font-size: 10.5px; font-weight: 600; line-height: 1.45;
    white-space: nowrap; flex-shrink: 0;
  }
  .badge-req { background: #fff1f2; color: #be123c; border: 1px solid #fecdd3; }
  .badge-cond { background: #fffbeb; color: #b45309; border: 1px solid #fde68a; }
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

  @media (max-width: 760px) {
    .field-grid-2 { grid-template-columns: 1fr; }
  }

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
    box-shadow: 0 3px 12px rgba(2, 132, 199, 0.28);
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
  .btn-ghost {
    background: transparent;
    border-color: var(--border);
    color: #475569;
    padding: 4.5px 10px;
    font-size: 12px;
  }
  .btn-ghost:hover:not(:disabled) { background: #f1f5f9; border-color: var(--border-hi); color: var(--text-strong); }

  .toolbar {
    display: flex;
    flex-wrap: wrap;
    gap: 7px;
    align-items: center;
    margin-top: 9px;
  }
  .toolbar-meta { margin-left: auto; }
  .row-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 9px; }

  /* Segmented Control Radio Group */
  .seg-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .radio-group {
    display: inline-flex;
    flex-wrap: wrap;
    gap: 3px;
    background: #f1f5f9;
    border: 1px solid var(--border);
    padding: 3px;
    border-radius: 9px;
    font-size: 12.5px;
  }
  .radio-group label {
    display: inline-flex; align-items: center; gap: 5px; cursor: pointer;
    padding: 4.5px 11px; border-radius: 6.5px;
    color: #475569;
    font-weight: 500;
    transition: background 0.14s, color 0.14s, box-shadow 0.14s;
  }
  .radio-group label input { margin: 0; }
  .radio-group label:hover { color: var(--text-strong); }
  .radio-group label:has(input:checked) {
    background: #ffffff;
    color: var(--accent-2);
    font-weight: 600;
    box-shadow: 0 1px 4px rgba(15, 23, 42, 0.08);
  }

  /* Compact Lists */
  .mod-list {
    max-height: 175px;
    overflow-y: auto;
    background: var(--panel-inset);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 4px;
    margin-top: 8px;
  }
  #mod_list { max-height: 185px; }
  .mod-item {
    display: grid;
    grid-template-columns: auto 1fr auto auto;
    gap: 9px;
    align-items: center;
    padding: 5px 9px;
    border-radius: 6px;
    font-size: 12.5px;
    border-bottom: 1px solid #f1f5f9;
    color: var(--text);
  }
  .mod-item:last-child { border-bottom: none; }
  .mod-item:hover { background: #f0f9ff; }

  .tag-on { background: var(--ok-bg); color: var(--ok-text); border: 1px solid var(--ok-border); padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .tag-off { background: #f1f5f9; color: var(--muted); border: 1px solid var(--border); padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 500; }
  .tag-warn { background: var(--warn-bg); color: var(--warn-text); border: 1px solid var(--warn-border); padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .tag-fbmod { background: var(--mod-bg); color: var(--mod); border: 1px solid var(--mod-border); padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .tag-fbproj { background: var(--proj-bg); color: var(--proj); border: 1px solid var(--proj-border); padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }

  .banner {
    border-radius: 9px;
    padding: 10px 13px;
    margin-top: 10px;
    font-size: 12.5px;
    border: 1px solid transparent;
  }
  .banner-ok { background: var(--ok-bg); border-color: var(--ok-border); color: var(--ok-text); }
  .banner-warn { background: var(--warn-bg); border-color: var(--warn-border); color: var(--warn-text); }
  .banner-err { background: var(--err-bg); border-color: var(--err-border); color: var(--err-text); }

  /* Modules Grid */
  .grid-mods {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
    gap: 9px;
    margin-top: 10px;
  }
  .mod-card {
    background: #ffffff;
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 10px 12px;
    transition: border-color 0.14s, box-shadow 0.14s, background 0.14s;
  }
  .mod-card:hover { border-color: #93c5fd; box-shadow: 0 3px 10px rgba(14, 165, 233, 0.08); }
  .mod-card:has(.mod-check:checked) {
    border-color: #7dd3fc;
    background: #f0f9ff;
  }
  .mod-card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-size: 13px;
    font-weight: 600;
    color: var(--text-strong);
  }
  .mod-card-meta { color: var(--muted); font-size: 11.5px; margin-top: 4px; }
  .subtags {
    margin-top: 7px; padding-top: 6px;
    border-top: 1px dashed #cbd5e1;
    display: flex; flex-wrap: wrap; gap: 9px; font-size: 11.5px;
  }
  .subtags label { display: flex; align-items: center; gap: 4px; cursor: pointer; color: #334155; }

  /* Footer Action Strip inside Card 3 */
  .action-strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-top: 12px;
    padding: 10px 12px;
    background: var(--panel-inset);
    border: 1px solid var(--border);
    border-radius: 9px;
  }
  .action-strip-left, .action-strip-right {
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
  }

  /* Compact Light Log Console */
  .log-wrap {
    margin-top: 11px;
    border: 1px solid var(--border);
    border-radius: 9px;
    overflow: hidden;
    background: var(--panel-inset);
  }
  .log-head {
    list-style: none;
    cursor: pointer;
    user-select: none;
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 11px;
    background: #f1f5f9;
    border-bottom: 1px solid var(--border);
    font-size: 12px; font-weight: 600; color: #475569;
  }
  .log-head::-webkit-details-marker { display: none; }
  .log-wrap:not([open]) .log-head { border-bottom: none; }
  .log-box {
    padding: 9px 12px;
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 11.5px;
    max-height: 160px;
    overflow-y: auto;
    white-space: pre-wrap;
    color: #334155;
    line-height: 1.55;
    background: #f8fafc;
  }

  table {
    width: 100%; border-collapse: separate; border-spacing: 0; margin-top: 8px;
    font-size: 12px; border: 1px solid var(--border); border-radius: 8px;
    overflow: hidden; background: #ffffff;
  }
  th, td {
    border-bottom: 1px solid #f1f5f9;
    border-right: 1px solid #f1f5f9;
    padding: 6px 9px; text-align: left; color: var(--text);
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
  .hidden { display: none; }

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

  /* Sticky Sidebar Workflow Stepper & Live Next-Step Guide */
  .flow-card {
    padding: 13px 13px;
    margin-bottom: 0;
  }
  .side-title {
    font-size: 11.5px;
    font-weight: 700;
    color: var(--muted);
    letter-spacing: 0.4px;
    margin: 0 0 9px;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .stepper {
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: 0;
  }
  .step-pill {
    display: flex;
    align-items: center;
    gap: 9px;
    width: 100%;
    text-align: left;
    padding: 8px 10px;
    border-radius: 9px;
    border: 1px solid var(--border);
    background: #f8fafc;
    color: #475569;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.14s, border-color 0.14s, color 0.14s, box-shadow 0.14s;
  }
  .step-pill:hover { background: #f1f5f9; color: var(--text-strong); border-color: var(--border-hi); }
  .step-meta { display: flex; flex-direction: column; line-height: 1.25; min-width: 0; }
  .step-sub { font-size: 11px; font-weight: 400; color: var(--muted); margin-top: 1px; }
  .step-pill.active .step-sub { color: #0369a1; }
  .step-pill.done .step-sub { color: var(--ok-text); }
  .step-num {
    width: 22px; height: 22px; border-radius: 50%; flex-shrink: 0;
    display: inline-flex; align-items: center; justify-content: center;
    font-size: 11.5px; font-weight: 700;
    background: #e2e8f0; color: #475569;
  }
  .step-pill.active {
    background: var(--accent-bg);
    border-color: #38bdf8;
    color: var(--accent-2);
    box-shadow: 0 2px 8px rgba(14, 165, 233, 0.14);
  }
  .step-pill.active .step-num {
    background: var(--accent-2); color: #ffffff;
  }
  .step-pill.done {
    background: var(--ok-bg);
    border-color: var(--ok-border);
    color: var(--ok-text);
  }
  .step-pill.done .step-num {
    background: var(--ok); color: #ffffff;
  }
  .step-line {
    width: 2px;
    height: 10px;
    margin-left: 20px;
    background: #e2e8f0;
  }
  .step-line.done { background: var(--ok-border); }
  .guide-bar {
    margin-top: 11px;
    padding: 10px 11px;
    border-radius: 9px;
    background: #f0f9ff;
    border: 1px solid #bae6fd;
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: 8px;
    font-size: 12px;
    line-height: 1.5;
    color: #0369a1;
  }
  .guide-bar.ok {
    background: var(--ok-bg);
    border-color: var(--ok-border);
    color: var(--ok-text);
  }
  .guide-text { font-weight: 500; }
  .guide-bar button { width: 100%; justify-content: center; }
  .side-quick {
    padding: 12px 13px;
    margin-bottom: 0;
  }
  .side-env-list {
    display: flex;
    flex-direction: column;
    gap: 5px;
    margin-bottom: 9px;
  }
  .side-env-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 12px;
    color: #475569;
    padding: 3px 6px;
    border-radius: 6px;
    background: #f8fafc;
    border: 1px solid #f1f5f9;
  }
  .side-env-item.ok {
    background: var(--ok-bg);
    border-color: var(--ok-border);
    color: var(--ok-text);
  }
  .side-shortcuts { display: flex; flex-direction: column; gap: 6px; }
  .side-shortcuts button { width: 100%; text-align: left; justify-content: flex-start; font-size: 12px; padding: 5.5px 9px; }
  .card-active {
    border-color: #38bdf8 !important;
    box-shadow: 0 4px 16px rgba(14, 165, 233, 0.11) !important;
  }

  /* Shared Policy Detail Hint & Comparison */
  .policy-hint {
    margin-top: 8px;
    padding: 8px 11px;
    border-radius: 8px;
    background: #f8fafc;
    border: 1px solid var(--border);
    font-size: 12px;
    color: #475569;
    line-height: 1.55;
  }
  .policy-hint.warn {
    background: var(--warn-bg);
    border-color: var(--warn-border);
    color: var(--warn-text);
  }
  .policy-hint-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    margin-bottom: 3px;
  }
  .policy-hint-title { font-weight: 650; color: var(--text-strong); }
  .policy-hint.warn .policy-hint-title { color: var(--warn-text); }
  .policy-compare {
    margin-top: 6px;
    padding-top: 6px;
    border-top: 1px dashed var(--border-hi);
  }
  .policy-compare summary {
    cursor: pointer;
    user-select: none;
    color: var(--accent-2);
    font-weight: 500;
    font-size: 11.5px;
    list-style: none;
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .policy-compare summary::-webkit-details-marker { display: none; }
  .policy-compare summary:hover { text-decoration: underline; }
  .policy-compare table { margin-top: 6px; font-size: 11.5px; }
  .policy-compare tr.active-row td { background: #f0f9ff; }

  /* 1~7 Module Category Guide */
  .mod-guide {
    margin-top: 9px;
    padding: 8px 11px;
    border-radius: 9px;
    background: #f8fafc;
    border: 1px solid var(--border);
    font-size: 12px;
    color: #475569;
  }
  .mod-guide summary {
    cursor: pointer;
    user-select: none;
    color: var(--accent-2);
    font-weight: 600;
    font-size: 12px;
    list-style: none;
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  .mod-guide summary::-webkit-details-marker { display: none; }
  .mod-guide summary:hover { text-decoration: underline; }
  .mod-guide table { margin-top: 7px; font-size: 11.5px; }
  .mod-guide td:first-child { white-space: nowrap; font-weight: 600; color: var(--text-strong); }
  .mod-guide-note { margin-top: 6px; font-size: 11.5px; color: var(--muted); }
</style>
</head>
<body>
<div class="wrap">
  <!-- Slim Topbar -->
  <header class="topbar">
    <div class="topbar-left">
      <div class="topbar-icon">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">
          <polygon points="12 2 2 7 12 12 22 7 12 2"></polygon>
          <polyline points="2 17 12 22 22 17"></polyline>
          <polyline points="2 12 12 17 22 12"></polyline>
        </svg>
      </div>
      <h1>战地 1 Mod 冲突体检与多模块拆包工具</h1>
    </div>
    <div class="topbar-right">
      <span class="status-pill"><span class="status-dot"></span>本地运行 · 自动记忆</span>
      <button class="btn-ghost" onclick="toggleEnvPanel()">⚙ 环境路径设置</button>
    </div>
  </header>

  <div class="layout-shell">
    <!-- Sticky Left Sidebar: Workflow Guidance -->
    <aside class="sidebar">
      <div class="card flow-card">
        <div class="side-title">操作导向</div>
        <div class="stepper">
          <button type="button" id="flow_step_1" class="step-pill active" onclick="scrollToEl('card_inputs')">
            <span class="step-num">1</span>
            <span class="step-meta"><span>选择 Mod</span><span class="step-sub">批量或单个 Mod</span></span>
          </button>
          <div class="step-line" id="flow_line_1"></div>
          <button type="button" id="flow_step_2" class="step-pill" onclick="scrollToEl('card_conflict')">
            <span class="step-num">2</span>
            <span class="step-meta"><span>冲突体检</span><span class="step-sub">无冲突可免拆直放</span></span>
          </button>
          <div class="step-line" id="flow_line_2"></div>
          <button type="button" id="flow_step_3" class="step-pill" onclick="scrollToEl('card_split')">
            <span class="step-num">3</span>
            <span class="step-meta"><span>勾选模块</span><span class="step-sub">按 1~7 模块拆包</span></span>
          </button>
          <div class="step-line" id="flow_line_3"></div>
          <button type="button" id="flow_step_4" class="step-pill" onclick="scrollToEl('action_strip_box')">
            <span class="step-num">4</span>
            <span class="step-meta"><span>拆包导出</span><span class="step-sub">生成子包与说明</span></span>
          </button>
        </div>
        <div id="flow_guide_bar" class="guide-bar">
          <span id="flow_guide_text" class="guide-text"></span>
          <button type="button" id="flow_guide_btn" class="btn-primary" onclick="runGuideAction()"></button>
        </div>
      </div>

      <div class="card side-quick">
        <div class="side-title">环境状态</div>
        <div id="side_env_status" class="side-env-list"></div>
        <div class="side-shortcuts">
          <button type="button" onclick="toggleEnvPanel()">⚙ 环境路径设置</button>
          <button type="button" onclick="scrollToEl('log_box')">▸ 跳至运行日志</button>
        </div>
      </div>
    </aside>

    <main class="main-col">
  <!-- Collapsible Environment Paths Panel -->
  <details id="env_details" class="card env-card" open>
    <summary class="env-summary">
      <div class="env-summary-left">
        <span class="env-summary-title">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>
          </svg>
          环境路径与原版资产
        </span>
        <span id="env_summary_chips" class="env-chips"></span>
      </div>
      <div style="display:flex; align-items:center; gap:8px;">
        <button class="btn-ghost" style="padding:3px 9px;" onclick="event.preventDefault(); event.stopPropagation(); triggerQuickExportBase();">一键导出原版资产</button>
        <span class="env-chevron">
          <span>展开 / 收起</span>
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
        </span>
      </div>
    </summary>
    <div class="env-body">
      <div class="field-legend">
        <span class="field-legend-item"><span class="badge-req">* 必填</span> 完整流程必填</span>
        <span class="field-legend-item"><span class="badge-opt">可选</span> 可留空、自动填充或保持默认</span>
      </div>
      <div class="field-grid-2">
        <div class="field-col">
          <label><span>Mod Manager 安装目录</span><span class="badge-req">* 必填</span></label>
          <div class="input-group">
            <input type="text" id="manager_dir" placeholder="D:\FrostyTool\FrostyModManager（自动读取 Mods\bf1）" />
            <button onclick="browse('dir','manager_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col is-optional">
          <label><span>Mod Manager .fbmod 目录</span><span class="badge-opt">可选 · 自动填充</span></label>
          <div class="input-group">
            <input type="text" id="mods_dir" placeholder="默认自动填充 <Mod Manager>\Mods\bf1" />
            <button onclick="browse('dir','mods_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col is-optional">
          <label><span>战地 1 ModData 目录</span><span class="badge-opt">可选 · 预设比对用</span></label>
          <div class="input-group">
            <input type="text" id="moddata_dir" placeholder="...\Battlefield 1\ModData" />
            <button onclick="browse('dir','moddata_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col">
          <label><span>《战地 1》游戏目录</span><span class="badge-req">* 必填</span></label>
          <div class="input-group">
            <input type="text" id="game_dir" placeholder="导出原版资产或自动导出 .fbproject 时需要" />
            <button onclick="browse('dir','game_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col is-optional">
          <label><span>Frosty Editor 目录</span><span class="badge-opt">可选 · 自动检测</span></label>
          <div class="input-group">
            <input type="text" id="frosty_dir" placeholder="同级 FrostyEditor 自动识别，也可手动选择" />
            <button onclick="browse('dir','frosty_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col">
          <label><span>拆分后新 Mod 保存目录</span><span class="badge-req">* 必填</span></label>
          <div class="input-group">
            <input type="text" id="out_dir" placeholder="保存拆分后的 .fbmod 和 README 说明文件" />
            <button onclick="browse('dir','out_dir')">浏览</button>
          </div>
        </div>
        <div class="field-col field-span-2">
          <label><span>原版资产对照缓存目录</span><span class="badge-req">* 必填</span></label>
          <div class="input-group">
            <input type="text" id="base_dir" placeholder="由「一键导出原版资产」生成（含 ebx/loc/ant/tex，导出一次可永久复用）" />
            <button onclick="browse('dir','base_dir')">浏览</button>
            <button class="btn-primary" id="btn_export_base" onclick="exportBaseAssets()">一键导出原版资产</button>
          </div>
          <div id="export_base_status"></div>
        </div>
      </div>
    </div>
  </details>

  <!-- Card 1: Pending Files -->
  <section id="card_inputs" class="card">
    <div class="card-head">
      <h2><span class="step-badge">1</span> 待处理的 Mod</h2>
      <span class="muted">支持文件夹批量勾选或单个 .fbmod / .fbproject</span>
    </div>
    <div class="field-grid-2">
      <div class="field-col">
        <label><span>待处理的 Mod 文件夹（批量）</span><span class="badge-req">* 二选一必填</span></label>
        <div class="input-group">
          <input type="text" id="input_dir" placeholder="选择包含 .fbmod / .fbproject 的文件夹" />
          <button onclick="browse('dir','input_dir')">选择文件夹</button>
        </div>
      </div>
      <div class="field-col">
        <label><span>或单个待处理的 Mod</span><span class="badge-req">* 二选一必填</span></label>
        <div class="input-group">
          <input type="text" id="input_mod" placeholder="选择单个 .fbmod 或 .fbproject 文件" />
          <button onclick="browse('file','input_mod')">浏览文件</button>
        </div>
      </div>
    </div>
    <div class="toolbar">
      <button onclick="refreshInputList()">扫描文件夹</button>
      <label style="font-size:12px; display:inline-flex; align-items:center; gap:5px; cursor:pointer; color:#475569;">
        <input type="checkbox" id="input_recursive" /> 包含子目录 <span class="badge-opt">可选</span>
      </label>
      <button onclick="selectAllInputs(true)">全选</button>
      <button onclick="selectAllInputs(false)">全不选</button>
      <input type="text" id="input_filter" placeholder="搜索待处理的 Mod..." style="max-width:210px;" oninput="renderInputList()" />
      <span id="input_list_info" class="muted toolbar-meta"></span>
    </div>
    <div id="input_list" class="mod-list hidden"></div>
  </section>

  <!-- Card 2: Conflict Check -->
  <section id="card_conflict" class="card">
    <div class="card-head">
      <h2><span class="step-badge">2</span> 冲突体检</h2>
      <span class="muted">与 Mod Manager 已有模组比对，无冲突可直接入库</span>
    </div>
    <div class="seg-bar">
      <div class="radio-group">
        <label><input type="radio" name="cmp_mode" value="all" checked /> 全部 Mod</label>
        <label><input type="radio" name="cmp_mode" value="default" /> Default 已启用</label>
        <label><input type="radio" name="cmp_mode" value="custom" /> ModData 其它预设</label>
        <label><input type="radio" name="cmp_mode" value="selected" /> 手动勾选</label>
      </div>
      <button class="btn-primary" onclick="checkConflicts()">开始冲突体检</button>
    </div>
    <div id="custom_dir_row" class="hidden" style="margin-top:9px;">
      <div class="field-grid-2">
        <div class="field-col">
          <label>快速选择预设（Pack）</label>
          <div class="input-group">
            <select id="moddata_pack_select" onchange="onPackSelectChange()">
              <option value="">（点击刷新或手动选择下方目录）</option>
            </select>
            <button onclick="refreshPacks()">刷新预设</button>
          </div>
        </div>
        <div class="field-col">
          <label>ModData 子目录 / 其它目录</label>
          <div class="input-group">
            <input type="text" id="compare_dir" placeholder="...\Battlefield 1\ModData\Editor 或 .fbmod 目录" />
            <button onclick="browse('dir','compare_dir')">浏览</button>
          </div>
        </div>
      </div>
    </div>
    <div class="toolbar">
      <button onclick="refreshModList()">刷新列表</button>
      <button onclick="selectAllCompareMods(true)">全选</button>
      <button onclick="selectAllCompareMods(false)">全不选</button>
      <input type="text" id="mod_filter" placeholder="搜索文件名或标题..." style="max-width:220px;" oninput="renderModList()" />
      <span id="mod_list_info" class="muted toolbar-meta"></span>
    </div>
    <div id="mod_list" class="mod-list hidden"></div>
    <div id="conflict_result"></div>
  </section>

  <!-- Card 3: Module Split & Execute -->
  <section id="card_split" class="card">
    <div class="card-head">
      <h2><span class="step-badge">3</span> 模块拆包与执行</h2>
      <span class="muted">未选中的模块将自动汇入「7 其它功能」</span>
    </div>
    <div class="toolbar" style="margin-top:0;">
      <button class="btn-primary" onclick="inspectMod()">扫描模块内容</button>
      <button onclick="selectAllPrimary(true)">全选 1~6</button>
      <button onclick="selectAllPrimary(false)">清空</button>
      <span id="inspect_summary" class="muted" style="flex:1; min-width:220px;"></span>
    </div>
    <details open id="module_guide_details" class="mod-guide">
      <summary>▸ 1~7 模块分类详细说明（点击展开 / 收起）</summary>
      <table>
        <thead>
          <tr><th>编号与模块</th><th>包含内容</th><th>拆分 / 勾选说明</th></tr>
        </thead>
        <tbody>
          <tr>
            <td>[1] 武器与配备相关<br><span class="muted">1_Weapons</span></td>
            <td>新增武器、兵种配备（医疗箱/弹药箱/榴弹/火箭筒等）、配件与反射镜、槽位、皮肤、枪声/武器动画及专属 UI 图标，以及对已有武器与配备模型/逻辑的改造。</td>
            <td>可按「新增 / 已有改造」细分；兵种表、菜单元数据、材质变体、本地化自动转为增量合并补丁，不会整表覆盖其他 Mod。</td>
          </tr>
          <tr>
            <td>[2] 地图资源相关<br><span class="muted">2_Maps</span></td>
            <td>地图地形、建筑、环境光照、场景资源与关卡加载配置。</td>
            <td>可按「场景资源 / 关卡配置」细分；若存在指向新增角色/武器的硬引用，单选时会自动保留必需依赖防止进图报错。</td>
          </tr>
          <tr>
            <td>[3] 兵种与角色模型相关<br><span class="muted">3_Characters</span></td>
            <td>新增士兵/英雄/阵营模型、新建兵种槽位与英雄单位、兵种天赋/专长、外观贴图，以及对原版角色的改造。</td>
            <td>可按「新增 / 已有改造」细分；可单独启用或与其他角色包共存。</td>
          </tr>
          <tr>
            <td>[4] 角色语音相关<br><span class="muted">4_Voices</span></td>
            <td>角色语音包、战场喊话、旁白与对话音频。</td>
            <td>与角色模型可分开导出；若有绑定角色的新增硬引用，会自动附带所需依赖以防缺失语音报错。</td>
          </tr>
          <tr>
            <td>[5] 载具与重装备相关<br><span class="muted">5_Vehicles</span></td>
            <td>新增或改造的坦克、飞机、船只、固定重武器及其专属音效与物理数据。</td>
            <td>可按「新增 / 已有改造」细分；涉及关卡动画库与队伍注册表时会转为增量合并。</td>
          </tr>
          <tr>
            <td>[6] 背景音与图标/UI<br><span class="muted">6_AudioUI</span></td>
            <td>背景音乐、全局 UI 音效、字体、加载图与图标贴图。</td>
            <td>可按「背景音 / 图标/UI」细分；共享 UI 贴图块自动转为块级差量补丁。</td>
          </tr>
          <tr>
            <td>[7] 其它功能（兜底）<br><span class="muted">7_Features</span></td>
            <td>① 不属于 1~6 的全局玩法、平衡修改、HUD 控件、按键绑定、镜头/模式逻辑等；② 你在 1~6 中<strong>未勾选</strong>的模块。</td>
            <td><strong>自动生成，无需手动勾选。</strong>若只想保留勾选的 1~6 模块而彻底不要原 Mod 其余功能，勾选下方「不生成 7_Features 兜底包」即可（或在 Mod Manager 中不启用它）。</td>
          </tr>
        </tbody>
      </table>
      <div class="mod-guide-note" style="color:#334155; line-height:1.6;">
        <strong>拆分的两种常见用法：</strong>
        <ul style="margin:4px 0 4px 18px; padding:0;">
          <li><strong>只让其中几项生效：</strong>例如只想要某个 Mod 的武器或兵种/角色模型，只需勾选 <code>1</code> 或 <code>3</code> 并勾选下方「不生成 7_Features 兜底包」，导出后只启用这些包，其余功能完全不会生效。</li>
          <li><strong>剔除 1~6 中的某几项功能：</strong>勾选全部 1~6 导出后，在 Frosty Mod Manager 中<strong>取消勾选不想要的那几个子包</strong>即可剔除（或者拆包时只勾要保留的项并勾选「不生成 7_Features 兜底包」）。</li>
        </ul>
        <span class="muted">点击上方「扫描模块内容」后，下方会按当前选中的 Mod 列出实际包含的模块数量与体积，供自由勾选（扫描后此说明自动收起，可随时再展开查看）。</span>
      </div>
    </details>
    <div id="coupling_warn"></div>
    <div id="modules_grid" class="grid-mods"></div>

    <div id="action_strip_box" class="action-strip">
      <div class="action-strip-left">
        <label class="muted" style="white-space:nowrap; display:inline-flex; align-items:center; gap:5px;">输出方式</label>
        <select id="output_mode" style="width:auto; min-width:230px;" onchange="updateOutputModeUI(); savePrefs();">
          <option value="split">独立拆包（每个 Mod 各自拆出）</option>
          <option value="fuse">多包融合（不冲突 Mod 融合成 7 类）</option>
        </select>
        <label class="muted" style="white-space:nowrap; display:inline-flex; align-items:center; gap:5px;">共享依赖 <span class="badge-opt">默认即可</span></label>
        <select id="shared_policy" style="width:auto; min-width:255px;">
          <option value="duplicate">独立内置 · duplicate（推荐，各包单独启用）</option>
          <option value="shared">提取共享底座 · shared（省体积，配 0_Shared）</option>
          <option value="fallback">归入兜底包 · fallback（配 7_Features）</option>
        </select>
        <label style="font-size:12px; display:inline-flex; align-items:center; gap:5px; cursor:pointer; color:#475569; white-space:nowrap;">
          <input type="checkbox" id="no_features" /> 不生成 7_Features 兜底包 <span class="badge-opt">可选</span>
        </label>
      </div>
      <div class="action-strip-right">
        <button onclick="openOutDir()">打开保存目录</button>
        <button onclick="openModsDir()">打开模组目录</button>
        <button class="btn-primary" id="btn_split" onclick="startSplit()">开始批量拆包导出</button>
      </div>
    </div>
    <div id="fuse_opts_row" class="policy-hint hidden">
      <div class="field-grid-2">
        <div class="field-col">
          <label><span>融合包名称前缀</span><span class="badge-opt">可选</span></label>
          <input type="text" id="fuse_name" value="Fused" placeholder="例如 Fused（输出 Fused_1_Weapons.fbmod 等）" />
        </div>
        <div class="field-col">
          <label><span>单包体积上限（超限自动分片 _1 / _2）</span><span class="badge-opt">可选</span></label>
          <select id="max_part_mb">
            <option value="0">不限制（每类单文件）</option>
            <option value="1024">1 GB（超出拆 _1 / _2 ...）</option>
            <option value="2048">2 GB（超出拆 _1 / _2 ...）</option>
            <option value="3584">3.5 GB（超出拆 _1 / _2 ...）</option>
          </select>
        </div>
      </div>
      <div class="muted" style="margin-top:6px;">
        <strong>冲突隔离规则：</strong>所有不冲突 Mod 的功能会融合成 7 类包；若某个 Mod 与其他 Mod 存在不可自动合并的直接覆盖冲突，该 Mod 的<strong>全部功能都不会进入融合包</strong>，而是单独输出为「冲突独立包」，供你在 Mod Manager 按需自行决定加载哪一方。
      </div>
    </div>
    <div id="shared_policy_hint" class="policy-hint"></div>

    <div id="split_reminder"></div>
    <div id="split_outputs"></div>

    <details open class="log-wrap">
      <summary class="log-head">
        <span>运行日志</span>
        <button class="btn-ghost" style="padding:1.5px 8px; font-size:11px;" onclick="event.preventDefault(); event.stopPropagation(); document.getElementById('log_box').textContent='就绪。'">清空</button>
      </summary>
      <div id="log_box" class="log-box">就绪。</div>
    </details>
  </section>
    </main>
  </div>
</div>

<script>
let inputFiles = [];
let selectedInputPaths = new Set();
let managerMods = [];
let selectedComparePaths = new Set();
let listSourceDir = "";
let inspectData = null;
let lastCleanFiles = [];
let pollTimer = null;
let activeJobAction = "";
let conflictChecked = false;
let conflictAllClean = false;
let splitFinished = false;
let currentGuideAction = null;

function scrollToEl(id) {
  const el = document.getElementById(id);
  if (!el) return;
  if (el.tagName === "DETAILS") el.open = true;
  const parentDetails = el.closest ? el.closest("details") : null;
  if (parentDetails) parentDetails.open = true;
  el.scrollIntoView({ behavior: "smooth", block: "start" });
}

function resetFlowProgress() {
  conflictChecked = false;
  conflictAllClean = false;
  splitFinished = false;
}

function runGuideAction() {
  if (typeof currentGuideAction === "function") currentGuideAction();
}

function setStepState(num, state) {
  const el = document.getElementById("flow_step_" + num);
  if (!el) return;
  el.classList.toggle("active", state === "active");
  el.classList.toggle("done", state === "done");
  const numEl = el.querySelector(".step-num");
  if (numEl) numEl.textContent = state === "done" ? "✓" : String(num);
}

function updateFlowGuide() {
  const bar = document.getElementById("flow_guide_bar");
  const textEl = document.getElementById("flow_guide_text");
  const btn = document.getElementById("flow_guide_btn");
  if (!bar || !textEl || !btn) return;

  const inputs = getActiveInputs();
  const hasManager = !!(document.getElementById("manager_dir").value.trim() || document.getElementById("mods_dir").value.trim());
  const hasBase = !!document.getElementById("base_dir").value.trim();
  const hasOut = !!document.getElementById("out_dir").value.trim();
  const selectedMods = collectSelectedModules();

  ["card_inputs", "card_conflict", "card_split", "env_details"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove("card-active");
  });

  let activeStep = 1;
  let doneSteps = new Set();
  let activeCard = "card_inputs";
  let msg = "";
  let cta = "";
  let isOk = false;
  let action = null;

  if (!inputs.length) {
    activeStep = 1;
    activeCard = "card_inputs";
    msg = "下一步：请先选择包含 .fbmod / .fbproject 的 Mod 文件夹，或选择单个 Mod。";
    cta = "选择 Mod 文件夹";
    action = () => { scrollToEl("card_inputs"); browse("dir", "input_dir"); };
  } else if (!hasManager) {
    doneSteps.add(1);
    activeStep = 2;
    activeCard = "env_details";
    msg = "下一步：已选 " + inputs.length + " 个文件，请先配置 Mod Manager 目录以便执行冲突体检。";
    cta = "展开配置 Mod Manager 目录";
    action = () => {
      const envEl = document.getElementById("env_details");
      if (envEl) envEl.open = true;
      scrollToEl("env_details");
      const md = document.getElementById("manager_dir");
      if (md) md.focus();
    };
  } else if (!conflictChecked) {
    doneSteps.add(1);
    activeStep = 2;
    activeCard = "card_conflict";
    msg = "下一步：已选 " + inputs.length + " 个待处理的 Mod，执行冲突体检确认是否需要拆包。";
    cta = "开始冲突体检";
    action = () => { scrollToEl("card_conflict"); checkConflicts(); };
  } else if (conflictAllClean) {
    doneSteps.add(1);
    doneSteps.add(2);
    activeStep = 2;
    activeCard = "card_conflict";
    isOk = true;
    msg = "体检通过：全部 " + inputs.length + " 个文件均无冲突，无需拆包，可直接放入 Mod Manager 目录。";
    cta = "直接放入 Mod Manager";
    action = () => copyCleanToManager();
  } else if (!inspectData) {
    doneSteps.add(1);
    doneSteps.add(2);
    activeStep = 3;
    activeCard = "card_split";
    msg = "检测到冲突：下一步扫描模块内容，选择要独立拆出的功能包（1~6 模块）。";
    cta = "扫描模块内容";
    action = () => { scrollToEl("card_split"); inspectMod(); };
  } else if (!hasBase) {
    doneSteps.add(1);
    doneSteps.add(2);
    if (selectedMods.length) doneSteps.add(3);
    activeStep = 4;
    activeCard = "env_details";
    msg = "下一步：尚未设置原版资产对照缓存目录，点击一键导出原版资产（导出一次永久复用）。";
    cta = "一键导出原版资产";
    action = () => exportBaseAssets();
  } else if (!hasOut) {
    doneSteps.add(1);
    doneSteps.add(2);
    if (selectedMods.length) doneSteps.add(3);
    activeStep = 4;
    activeCard = "env_details";
    msg = "下一步：请先选择拆分后新 Mod 保存目录，用于存放拆出的 .fbmod 与 README。";
    cta = "选择保存目录";
    action = () => {
      const envEl = document.getElementById("env_details");
      if (envEl) envEl.open = true;
      browse("dir", "out_dir");
    };
  } else if (selectedMods.length === 0) {
    doneSteps.add(1);
    doneSteps.add(2);
    activeStep = 3;
    activeCard = "card_split";
    msg = "下一步：请至少勾选 1 个要拆出的模块（或一键全选 1~6 模块）。";
    cta = "全选 1~6 模块";
    action = () => { scrollToEl("card_split"); selectAllPrimary(true); };
  } else if (splitFinished) {
    doneSteps.add(1);
    doneSteps.add(2);
    doneSteps.add(3);
    doneSteps.add(4);
    activeStep = 4;
    activeCard = "card_split";
    isOk = true;
    msg = "拆包已完成！请在保存目录查看新 .fbmod 与 README，并在 Mod Manager 中取消勾选原 Mod。";
    cta = "打开保存目录";
    action = () => openOutDir();
  } else {
    doneSteps.add(1);
    doneSteps.add(2);
    doneSteps.add(3);
    activeStep = 4;
    activeCard = "card_split";
    const isFuseMode = document.getElementById("output_mode") && document.getElementById("output_mode").value === "fuse";
    msg = isFuseMode
      ? "全部就绪：已勾选 " + selectedMods.length + " 个模块，点击即可开始多包融合（冲突 Mod 将整包隔离）。"
      : "全部就绪：已勾选 " + selectedMods.length + " 个模块，点击即可开始批量拆包导出。";
    cta = isFuseMode ? "开始融合导出" : "开始批量拆包导出";
    action = () => { scrollToEl("action_strip_box"); startSplit(); };
  }

  for (let i = 1; i <= 4; i++) {
    setStepState(i, doneSteps.has(i) ? "done" : (i === activeStep ? "active" : "pending"));
  }
  for (let i = 1; i <= 3; i++) {
    const line = document.getElementById("flow_line_" + i);
    if (line) line.classList.toggle("done", doneSteps.has(i));
  }
  bar.classList.toggle("ok", isOk);
  btn.classList.toggle("btn-ok", isOk);
  btn.classList.toggle("btn-primary", !isOk);
  textEl.textContent = msg;
  btn.textContent = cta;
  currentGuideAction = action;

  const targetCard = document.getElementById(activeCard);
  if (targetCard) targetCard.classList.add("card-active");
}

function esc(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtMB(bytes) {
  return (Number(bytes || 0) / (1024 * 1024)).toFixed(2) + " MB";
}
function logMsg(s) {
  const box = document.getElementById("log_box");
  box.textContent += (box.textContent === "就绪。" ? "" : "\n") + s;
  box.scrollTop = box.scrollHeight;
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

const PREF_KEYS = ["manager_dir","mods_dir","moddata_dir","input_dir","input_mod","base_dir","out_dir","compare_dir","frosty_dir","game_dir","fuse_name"];
let saveTimer = null;

function scheduleSavePrefs() {
  if (saveTimer) clearTimeout(saveTimer);
  saveTimer = setTimeout(savePrefs, 350);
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
  savePrefs();
  if (document.getElementById("input_dir").value.trim()) refreshInputList(true);
});
document.getElementById("input_recursive").addEventListener("change", () => {
  savePrefs();
  if (document.getElementById("input_dir").value.trim()) refreshInputList(true);
});
const SHARED_POLICY_INFO = {
  duplicate: {
    name: "独立内置 · duplicate（推荐）",
    badge: "最省心 · 可单勾",
    what: "当多个拆出的模块共同依赖同一份新增资产（如共用贴图、声音、模型或数据表）时，会把这份共享资产同时复制一份进每个需要它的子包里。",
    usage: "在 Mod Manager 中任意勾选一个或几个子包都能直接进游戏，不会因为少勾前置包而报错；缺点是多个子包总磁盘体积略大。适合大多数玩家与单独分发子包。",
    shortWhat: "把跨模块共用的新增资产分别写入每个需要的子包",
    shortUsage: "任意单勾或组合启用均可，无需额外前置；体积略大",
  },
  shared: {
    name: "提取共享底座 · shared",
    badge: "省磁盘空间",
    what: "把多个拆出模块共同依赖的新增资产统一抽离到单独的 0_Shared.fbmod 底座包中，各子包不再重复保存这份数据。",
    usage: "在 Mod Manager 中只要启用了任意拆分后的子包，就必须同时勾选 0_Shared.fbmod，否则会缺资源/闪退。适合想同时开启全部拆包且在意总磁盘体积的用户。",
    shortWhat: "将共用新增资产统一抽离到 0_Shared.fbmod",
    shortUsage: "启用任意子包时必须同时勾选 0_Shared.fbmod",
  },
  fallback: {
    name: "归入兜底包 · fallback",
    badge: "需配 7_Features",
    what: "把多个模块共同依赖的新增资产统一归入未选中模块汇集的 7_Features.fbmod 兜底包中，不再额外生成 0_Shared.fbmod。",
    usage: "在 Mod Manager 中启用拆出的子包时，需要同时勾选 7_Features.fbmod（不可勾选上方「不生成 7_Features 兜底包」）。适合希望把其它功能与公共依赖一起管理的场景。",
    shortWhat: "将共用新增资产并入 7_Features.fbmod 兜底包",
    shortUsage: "需保留并同时勾选 7_Features.fbmod，不能配合「不生成兜底包」",
  },
};

function updateSharedPolicyHint() {
  const el = document.getElementById("shared_policy_hint");
  if (!el) return;
  const sel = document.getElementById("shared_policy");
  const policy = (sel && SHARED_POLICY_INFO[sel.value]) ? sel.value : "duplicate";
  const noFeatures = !!document.getElementById("no_features").checked;
  const info = SHARED_POLICY_INFO[policy];
  const conflict = (policy === "fallback" && noFeatures);
  el.classList.toggle("warn", conflict);

  const cmpRows = Object.keys(SHARED_POLICY_INFO).map(k => {
    const it = SHARED_POLICY_INFO[k];
    const cls = k === policy ? ' class="active-row"' : "";
    return `<tr${cls}><td><strong>${esc(it.name)}</strong></td><td>${esc(it.shortWhat)}</td><td>${esc(it.shortUsage)}</td></tr>`;
  }).join("");

  const conflictHtml = conflict
    ? `<div style="margin-top:4px;"><strong>提示：</strong>当前已勾选「不生成 7_Features 兜底包」，与 <code>fallback</code> 模式冲突。请取消勾选「不生成 7_Features 兜底包」，或切换为 <code>duplicate</code> / <code>shared</code>。</div>`
    : "";

  const prevDetails = el.querySelector("details");
  const wasOpen = prevDetails ? prevDetails.open : false;

  el.innerHTML = `
    <div class="policy-hint-head">
      <span class="policy-hint-title">当前策略：${esc(info.name)}</span>
      <span class="tag-fbmod">${esc(info.badge)}</span>
    </div>
    <div><strong>作用：</strong>${esc(info.what)}</div>
    <div><strong>用法：</strong>${esc(info.usage)}</div>
    ${conflictHtml}
    <details class="policy-compare"${wasOpen ? " open" : ""}>
      <summary>▸ 对比全部 3 种模式用法</summary>
      <table>
        <thead><tr><th>模式</th><th>作用</th><th>Mod Manager 启用要求</th></tr></thead>
        <tbody>${cmpRows}</tbody>
      </table>
    </details>
  `;
}

document.getElementById("shared_policy").addEventListener("change", () => {
  updateSharedPolicyHint();
  savePrefs();
});
document.getElementById("no_features").addEventListener("change", () => {
  updateSharedPolicyHint();
  savePrefs();
});
document.getElementById("max_part_mb").addEventListener("change", savePrefs);
["mods_dir","input_mod","base_dir","out_dir","frosty_dir","fuse_name"].forEach(id => {
  document.getElementById(id).addEventListener("change", () => {
    if (id === "input_mod") resetFlowProgress();
    savePrefs();
  });
});
PREF_KEYS.forEach(id => {
  document.getElementById(id).addEventListener("input", scheduleSavePrefs);
});

function toggleEnvPanel() {
  const el = document.getElementById("env_details");
  if (!el) return;
  el.open = !el.open;
  if (el.open) el.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function triggerQuickExportBase() {
  const envEl = document.getElementById("env_details");
  if (envEl) envEl.open = true;
  const btn = document.getElementById("btn_export_base");
  if (btn && btn.disabled) return;
  exportBaseAssets();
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
      `<span class="env-chip${it.ok ? " ok" : ""}">${it.ok ? "✓" : "○"} ${esc(it.label)}</span>`
    ).join("");
  }
  const sideEl = document.getElementById("side_env_status");
  if (sideEl) {
    sideEl.innerHTML = items.map(it =>
      `<div class="side-env-item${it.ok ? " ok" : ""}"><span>${esc(it.label)}</span><span>${it.ok ? "✓ 已配置" : "○ 待设置"}</span></div>`
    ).join("");
  }
}

function updateOutputModeUI() {
  const modeEl = document.getElementById("output_mode");
  const isFuse = !!(modeEl && modeEl.value === "fuse");
  const row = document.getElementById("fuse_opts_row");
  if (row) row.classList.toggle("hidden", !isFuse);
  const btn = document.getElementById("btn_split");
  if (btn && !btn.disabled) btn.textContent = isFuse ? "开始融合导出" : "开始批量拆包导出";
}

async function loadPrefs() {
  try {
    const p = await api("/api/prefs");
    PREF_KEYS.forEach(k => { if (p[k]) document.getElementById(k).value = p[k]; });
    if (!document.getElementById("fuse_name").value.trim()) document.getElementById("fuse_name").value = "Fused";
    document.getElementById("input_recursive").checked = !!p.input_recursive;
    document.getElementById("no_features").checked = !!p.no_features;
    if (p.shared_policy) document.getElementById("shared_policy").value = p.shared_policy;
    if (p.output_mode) document.getElementById("output_mode").value = p.output_mode;
    if (p.max_part_mb !== undefined && p.max_part_mb !== null) document.getElementById("max_part_mb").value = String(p.max_part_mb);
    const savedMode = p.cmp_mode || "all";
    const radio = document.querySelector(`input[name="cmp_mode"][value="${savedMode}"]`);
    if (radio) radio.checked = true;
    document.getElementById("custom_dir_row").classList.toggle("hidden", savedMode !== "custom");
    updateEnvSummary();
    updateOutputModeUI();
    updateSharedPolicyHint();
    const coreFilled = !!(p.manager_dir && p.base_dir && p.out_dir);
    const envEl = document.getElementById("env_details");
    if (envEl) envEl.open = !coreFilled;
    if (p.manager_dir || p.moddata_dir) refreshPacks(true);
    if (p.input_dir) refreshInputList(true);
    if (p.mods_dir || p.manager_dir || (savedMode === "custom" && p.compare_dir)) {
      syncCompareMode(savedMode);
    }
    updateFlowGuide();
  } catch (e) {
    updateOutputModeUI();
    updateSharedPolicyHint();
  }
}
async function savePrefs() {
  updateEnvSummary();
  updateFlowGuide();
  const body = {};
  PREF_KEYS.forEach(k => { body[k] = document.getElementById(k).value.trim(); });
  body.input_recursive = document.getElementById("input_recursive").checked;
  body.no_features = document.getElementById("no_features").checked;
  body.shared_policy = document.getElementById("shared_policy").value;
  body.output_mode = document.getElementById("output_mode").value;
  body.max_part_mb = document.getElementById("max_part_mb").value;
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
    out_dir: "选择拆分后新 Mod 保存目录",
    frosty_dir: "选择 Frosty Editor 安装目录",
    game_dir: "选择《战地 1》游戏根目录",
    compare_dir: "选择 ModData 预设子目录或自定义 .fbmod 目录",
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
    const modal = document.getElementById("fs_modal");
    if (modal && !modal.classList.contains("hidden")) closeFsPicker("");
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

// ---- Step 1: Input folder & multi-select ----
function updateInputListInfo() {
  let nMod = 0, nProj = 0;
  selectedInputPaths.forEach(p => {
    if (p.toLowerCase().endsWith(".fbproject")) nProj++; else nMod++;
  });
  document.getElementById("input_list_info").textContent =
    `共扫描到 ${inputFiles.length} 个文件，当前已勾选 ${nMod} 个 .fbmod、${nProj} 个 .fbproject`;
  updateFlowGuide();
}

async function refreshInputList(silent = false) {
  const input_dir = document.getElementById("input_dir").value.trim();
  const recursive = document.getElementById("input_recursive").checked;
  if (!input_dir) {
    if (!silent) alert("请先选择「待处理的 Mod 文件夹」");
    return;
  }
  await savePrefs();
  try {
    const res = await api("/api/list_inputs", "POST", { input_dir, recursive });
    inputFiles = res.files || [];
    selectedInputPaths = new Set(inputFiles.map(f => f.path));
    resetFlowProgress();
    document.getElementById("input_list").classList.remove("hidden");
    renderInputList();
    updateInputListInfo();
  } catch (e) {
    if (!silent) alert("扫描 Mod 文件夹失败：" + e.message);
  }
}

function toggleInputItem(path, checked) {
  if (checked) selectedInputPaths.add(path);
  else selectedInputPaths.delete(path);
  resetFlowProgress();
  updateInputListInfo();
}

function selectAllInputs(checked) {
  if (!inputFiles.length) return;
  if (checked) inputFiles.forEach(f => selectedInputPaths.add(f.path));
  else selectedInputPaths.clear();
  resetFlowProgress();
  renderInputList();
  updateInputListInfo();
}

function renderInputList() {
  const box = document.getElementById("input_list");
  const q = document.getElementById("input_filter").value.trim().toLowerCase();
  const items = inputFiles.filter(f => !q || f.display.toLowerCase().includes(q));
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

function getActiveInputs() {
  if (selectedInputPaths.size > 0) return Array.from(selectedInputPaths);
  const single = document.getElementById("input_mod").value.trim();
  return single ? [single] : [];
}

// ---- Step 2: Mod Manager list & conflict check ----
let currentPackLabel = "Default";

function applySelectionForMode(mode) {
  selectedComparePaths = new Set();
  if (mode === "all") {
    managerMods.forEach(m => selectedComparePaths.add(m.path));
  } else if (mode === "default" || mode === "custom") {
    managerMods.forEach(m => {
      if (m.enabled_pack || (mode === "default" && m.enabled_default)) selectedComparePaths.add(m.path);
    });
    // If custom dir directly listed .fbmod files (not a ModData pack), select all of them.
    if (mode === "custom" && selectedComparePaths.size === 0 && managerMods.length && listSourceDir === document.getElementById("compare_dir").value.trim()) {
      managerMods.forEach(m => selectedComparePaths.add(m.path));
    }
  }
}

function updateModListInfo() {
  const enabledCnt = managerMods.filter(m => m.enabled_pack || m.enabled_default).length;
  const srcLabel = listSourceDir ? `（来源：${listSourceDir}）` : "";
  document.getElementById("mod_list_info").textContent =
    `共找到 ${managerMods.length} 个 .fbmod（预设 ${currentPackLabel} 已启用 ${enabledCnt} 个，当前已勾选 ${selectedComparePaths.size} 个）${srcLabel}`;
}

async function syncCompareMode(mode) {
  document.getElementById("custom_dir_row").classList.toggle("hidden", mode !== "custom");
  if (mode === "selected") {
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
    // First try listing compare_dir directly (in case it holds .fbmod files);
    // if empty, fall back to Mod Manager Mods\bf1 filtered by pack name.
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
    if (!silent) alert("请先填写「Mod Manager 安装目录」或「Mod Manager .fbmod 目录」");
    return;
  }
  await savePrefs();
  try {
    const res = await api("/api/list_mods", "POST", { mods_dir: reqModsDir, manager_dir, pack });
    managerMods = res.mods || [];
    listSourceDir = mode === "custom" && compare_dir ? compare_dir : reqModsDir;
    applySelectionForMode(mode === "selected" ? "all" : mode);
    document.getElementById("mod_list").classList.remove("hidden");
    renderModList();
    updateModListInfo();
  } catch (e) {
    if (!silent) alert("读取模组列表失败：" + e.message);
  }
}

function toggleCompareItem(path, checked) {
  if (checked) selectedComparePaths.add(path);
  else selectedComparePaths.delete(path);
  const selRadio = document.querySelector('input[name="cmp_mode"][value="selected"]');
  if (selRadio) selRadio.checked = true;
  updateModListInfo();
}

function selectAllCompareMods(checked) {
  if (!managerMods.length) return;
  if (checked) managerMods.forEach(m => selectedComparePaths.add(m.path));
  else selectedComparePaths.clear();
  const selRadio = document.querySelector('input[name="cmp_mode"][value="selected"]');
  if (selRadio) selRadio.checked = true;
  renderModList();
  updateModListInfo();
}

function renderModList() {
  const box = document.getElementById("mod_list");
  const q = document.getElementById("mod_filter").value.trim().toLowerCase();
  const items = managerMods.filter(m => !q || m.display.toLowerCase().includes(q));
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

async function checkConflicts() {
  const inputs = getActiveInputs();
  const mods_dir = document.getElementById("mods_dir").value.trim();
  const moddata_dir = document.getElementById("moddata_dir").value.trim();
  const manager_dir = document.getElementById("manager_dir").value.trim();
  const compare_mode = document.querySelector('input[name="cmp_mode"]:checked').value;
  const compare_dir = document.getElementById("compare_dir").value.trim();
  const compare_files = Array.from(selectedComparePaths);
  if (!inputs.length) { alert("请先选择待处理的 Mod 文件夹并勾选，或选择单个 Mod。"); return; }
  if ((compare_mode === "all" || compare_mode === "default" || compare_mode === "selected") && !mods_dir && !manager_dir) {
    alert("请先填写「Mod Manager 安装目录」或「Mod Manager .fbmod 目录」"); return;
  }
  const el = document.getElementById("conflict_result");
  el.innerHTML = `<div class="muted" style="margin-top:8px;">正在对 ${inputs.length} 个文件进行冲突体检...</div>`;
  try {
    const res = await api("/api/check_conflicts", "POST", {
      inputs, mods_dir, moddata_dir, manager_dir, compare_mode, compare_dir, compare_files
    });
    lastCleanFiles = res.clean_files || [];
    const results = res.results || [res];
    if (results.length === 1) {
      const r = results[0];
      const warnNote = r.parse_warning ? `<div class="muted" style="margin-top:4px;">注意：${esc(r.parse_warning)}</div>` : "";
      if (r.is_clean) {
        const isProj = r.file_type === "fbproject";
        el.innerHTML = `
          <div class="banner banner-ok">
            <strong>无冲突：</strong>${esc(r.input_display)}（${isProj ? "fbproject 工程" : "fbmod"}）与已比对的 ${r.checked_mod_count} 个 Mod 无冲突。
            ${isProj ? "配置 Frosty Editor 与游戏目录后可一键导出放入 Mod Manager。" : "你可以不拆包，直接放入 Mod Manager 模组目录！"}
            ${warnNote}
            <div class="row-actions">
              <button class="btn-ok" onclick="copyCleanToManager()">${isProj ? "导出并复制到 Mod Manager 目录" : "无需拆包，直接复制到 Mod Manager 目录"}</button>
              <button onclick="inspectMod()">仍要按模块拆分</button>
            </div>
          </div>
        `;
      } else {
        const rows = (r.conflicting_mods || []).map(cm =>
          `<tr><td>${esc(cm.display)}</td><td>${cm.convertible_count}</td><td>${cm.direct_count}</td></tr>`
        ).join("");
        el.innerHTML = `
          <div class="banner banner-warn">
            <strong>检测到冲突：</strong>共比对 ${r.checked_mod_count} 个 Mod；可合并共享表冲突 <strong>${r.convertible_overlap_count}</strong> 处，
            直接覆盖冲突 <strong>${r.direct_overlap_count}</strong> 处。${warnNote}
            <table>
              <thead><tr><th>冲突 Mod（文件名 + 标题）</th><th>可合并共享表</th><th>直接覆盖</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
            <div class="row-actions">
              <button class="btn-primary" onclick="inspectMod(); scrollToEl('card_split')">下一步：扫描模块内容 →</button>
            </div>
          </div>
        `;
      }
    } else {
      const rows = results.map(r => {
        const status = r.is_clean ? `<span class="tag-on">无冲突</span>` : `<span class="tag-warn">冲突(${r.convertible_overlap_count + r.direct_overlap_count})</span>`;
        const typ = r.file_type === "fbproject" ? `<span class="tag-fbproj">fbproject</span>` : `<span class="tag-fbmod">fbmod</span>`;
        return `<tr><td>${typ} ${esc(r.input_display)}</td><td>${status}</td><td>${r.convertible_overlap_count}</td><td>${r.direct_overlap_count}</td></tr>`;
      }).join("");
      const hasConflicts = lastCleanFiles.length < results.length;
      el.innerHTML = `
        <div class="banner ${!hasConflicts ? "banner-ok" : "banner-warn"}">
          <strong>批量体检完成：</strong>共 ${results.length} 个文件，其中 <strong>${lastCleanFiles.length}</strong> 个无冲突。
          <table>
            <thead><tr><th>待处理的 Mod</th><th>状态</th><th>可合并共享表</th><th>直接覆盖</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
          <div class="row-actions">
            ${lastCleanFiles.length ? `<button class="btn-ok" onclick="copyCleanToManager()">复制全部 ${lastCleanFiles.length} 个无冲突项到 Mod Manager 目录</button>` : ""}
            ${hasConflicts ? `<button class="btn-primary" onclick="inspectMod(); scrollToEl('card_split')">下一步：扫描模块内容 →</button>` : ""}
          </div>
        </div>
      `;
    }
    conflictChecked = true;
    conflictAllClean = (lastCleanFiles.length === results.length && results.length > 0);
    updateFlowGuide();
  } catch (e) {
    el.innerHTML = `<div class="banner banner-err">体检失败：${esc(e.message)}</div>`;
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

async function inspectMod() {
  const inputs = getActiveInputs();
  if (!inputs.length) { alert("请先选择待处理的 Mod 文件夹并勾选，或选择单个 Mod。"); return; }
  document.getElementById("inspect_summary").textContent = `正在扫描 ${inputs.length} 个文件的模块内容...`;
  document.getElementById("modules_grid").innerHTML = "";
  document.getElementById("coupling_warn").innerHTML = "";
  try {
    inspectData = await api("/api/inspect", "POST", { inputs });
    const ct = inspectData.convertible_tables;
    const countLabel = inspectData.item_count && inspectData.item_count > 1
      ? `已合并扫描 ${inspectData.item_count} 个文件`
      : `已扫描：${inspectData.filename} (${inspectData.title || ""})`;
    document.getElementById("inspect_summary").textContent =
      `${countLabel} | 总记录 ${inspectData.total_records} | ${fmtMB(inspectData.total_bytes)} | ` +
      `可合并表：兵种/网表/队伍=${ct.kits_netreg}、菜单=${ct.uiweaponmetadata}、材质变体=${ct.mvdb}、关卡=${ct.level}、本地化=${ct.loc}、动画库=${ct.ant}`;

    const warns = [];
    if (inspectData.hard_coupled_dependencies && inspectData.hard_coupled_dependencies.length) {
      warns.push(inspectData.hard_coupled_dependencies
        .map(h => `<li>${esc(h.from_label)} → ${esc(h.to_label)}（${h.count} 条新增硬引用）</li>`).join(""));
    }
    if (warns.length) {
      document.getElementById("coupling_warn").innerHTML = `
        <div class="banner banner-warn">
          <strong>跨模块硬耦合提示：</strong>单独勾选以下源模块时，工具会自动带上必需的新增依赖以防进图报错（不会混入对已有资产的修改）：
          <ul style="margin:6px 0 0 18px; padding:0;">${warns.join("")}</ul>
        </div>
      `;
    }
    renderModuleCards();
    updateFlowGuide();
  } catch (e) {
    document.getElementById("inspect_summary").textContent = "";
    alert("扫描失败：" + e.message);
  }
}

function renderModuleCards() {
  if (!inspectData) return;
  const guideEl = document.getElementById("module_guide_details");
  if (guideEl) guideEl.open = false;
  const grid = document.getElementById("modules_grid");
  grid.innerHTML = inspectData.modules.map(m => {
    const isFallback = m.key === "features";
    const subKeys = Object.keys(m.subtags || {});
    const showSubs = !isFallback && subKeys.length > 1;
    const subHtml = showSubs ? `<div class="subtags">` + subKeys.map(sk => {
      const st = m.subtags[sk];
      return `<label><input type="checkbox" class="sub-check" data-parent="${esc(m.key)}" value="${esc(st.key)}" onchange="onSubToggle('${esc(m.key)}')" /> ${esc(st.label)} (${st.count})</label>`;
    }).join("") + `</div>` : "";
    const extra = ["weapons","characters","vehicles"].includes(m.key)
      ? ` · 新增 ${m.new_count} / 已有改造 ${m.modified_count}` : "";
    return `
      <div class="mod-card">
        <div class="mod-card-head">
          <label style="display:flex;align-items:center;gap:6px;cursor:${isFallback ? "default" : "pointer"};min-width:0;">
            ${isFallback ? "" : `<input type="checkbox" class="mod-check" data-key="${esc(m.key)}" value="${esc(m.key)}" ${m.count > 0 ? "checked" : ""} onchange="onParentToggle('${esc(m.key)}')" />`}
            <span>[${esc(m.num)}] ${esc(m.label)}</span>
            <span class="badge-opt">${isFallback ? "自动兜底" : "按需勾选"}</span>
          </label>
          <span class="muted">${m.count} 条 / ${fmtMB(m.stored_bytes)}</span>
        </div>
        <div class="mod-card-meta">${esc(m.desc)}${extra}</div>
        ${subHtml}
      </div>
    `;
  }).join("");
}

function onParentToggle(key) {
  const checked = document.querySelector(`.mod-check[data-key="${key}"]`).checked;
  if (checked) document.querySelectorAll(`.sub-check[data-parent="${key}"]`).forEach(el => { el.checked = false; });
  updateFlowGuide();
}
function onSubToggle(parent) {
  const anySub = Array.from(document.querySelectorAll(`.sub-check[data-parent="${parent}"]`)).some(el => el.checked);
  if (anySub) {
    const pEl = document.querySelector(`.mod-check[data-key="${parent}"]`);
    if (pEl) pEl.checked = false;
  }
  updateFlowGuide();
}
function selectAllPrimary(val) {
  document.querySelectorAll(".mod-check").forEach(el => { el.checked = val; });
  if (val) document.querySelectorAll(".sub-check").forEach(el => { el.checked = false; });
  updateFlowGuide();
}
function collectSelectedModules() {
  const mods = [];
  document.querySelectorAll(".mod-check:checked").forEach(el => mods.push(el.value));
  document.querySelectorAll(".sub-check:checked").forEach(el => mods.push(el.value));
  return mods;
}

async function exportBaseAssets() {
  const envEl = document.getElementById("env_details");
  if (envEl) envEl.open = true;
  const statusEl = document.getElementById("export_base_status");
  const inputs = getActiveInputs();
  let base_dir = document.getElementById("base_dir").value.trim();
  const frosty_dir = document.getElementById("frosty_dir").value.trim();
  const game_dir = document.getElementById("game_dir").value.trim();
  if (!inputs.length) {
    if (statusEl) {
      statusEl.innerHTML = `<div class="banner banner-warn">请先在下方「1 待处理的 Mod」中选择至少一个 .fbmod 或文件夹（用于分析需要导出哪些原版资产）。</div>`;
    }
    alert("请先在下方「1 待处理的 Mod」中选择至少一个 .fbmod 或文件夹（用于分析需要导出哪些原版资产）。");
    return;
  }
  if (!base_dir) {
    const picked = await openFsPicker("dir", "", "选择原版资产保存目录");
    if (!picked) return;
    base_dir = picked.trim();
    document.getElementById("base_dir").value = base_dir;
  }
  await savePrefs();
  activeJobAction = "export_base";
  const btnExp = document.getElementById("btn_export_base");
  btnExp.disabled = true;
  btnExp.textContent = "正在导出...";
  document.getElementById("btn_split").disabled = true;
  document.getElementById("split_reminder").innerHTML = "";
  document.getElementById("log_box").textContent = "正在启动原版资产检查与导出...";
  if (statusEl) {
    statusEl.innerHTML = `<div class="banner" style="background:#f0f9ff;border-color:#bae6fd;color:#0369a1;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;"><span>正在扫描 ${inputs.length} 个文件并检查原版资产缓存...</span><button type="button" class="btn-ghost" onclick="scrollToEl('log_box')">查看完整日志</button></div>`;
  }
  try {
    const manager_dir = document.getElementById("manager_dir").value.trim();
    await api("/api/export_base", "POST", { inputs, base_dir, frosty_dir, game_dir, manager_dir });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    activeJobAction = "";
    btnExp.disabled = false;
    btnExp.textContent = "一键导出原版资产";
    document.getElementById("btn_split").disabled = false;
    if (statusEl) {
      statusEl.innerHTML = `<div class="banner banner-err"><strong>启动导出失败：</strong>${esc(e.message)}</div>`;
    }
    alert("启动导出失败：" + e.message);
  }
}

async function startSplit() {
  const inputs = getActiveInputs();
  const base_dir = document.getElementById("base_dir").value.trim();
  const out_dir = document.getElementById("out_dir").value.trim();
  const frosty_dir = document.getElementById("frosty_dir").value.trim();
  const game_dir = document.getElementById("game_dir").value.trim();
  const shared_policy = document.getElementById("shared_policy").value;
  const no_features = document.getElementById("no_features").checked;
  const output_mode = document.getElementById("output_mode").value;
  const fuse_name = document.getElementById("fuse_name").value.trim() || "Fused";
  const max_part_mb = parseInt(document.getElementById("max_part_mb").value || "0", 10) || 0;
  const modules = collectSelectedModules();
  if (!inputs.length || !base_dir || !out_dir) {
    alert("请先填写：待处理的 Mod（文件夹或单个文件）、原版资产对照缓存目录、拆分后新 Mod 保存目录。");
    return;
  }
  if (!modules.length) {
    alert("请至少勾选 1 个要拆出的模块（或先点击「扫描模块内容」）。");
    return;
  }
  await savePrefs();
  activeJobAction = "split";
  document.getElementById("btn_export_base").disabled = true;
  document.getElementById("btn_split").disabled = true;
  document.getElementById("split_reminder").innerHTML = "";
  document.getElementById("split_outputs").innerHTML = "";
  document.getElementById("log_box").textContent = output_mode === "fuse" ? "正在启动多包融合任务..." : "正在启动批量拆包任务...";
  try {
    await api("/api/split", "POST", { inputs, base_dir, out_dir, frosty_dir, game_dir, modules, shared_policy, no_features, output_mode, fuse_name, max_part_mb });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    activeJobAction = "";
    document.getElementById("btn_export_base").disabled = false;
    document.getElementById("btn_split").disabled = false;
    alert("启动任务失败：" + e.message);
  }
}

async function pollStatus() {
  try {
    const st = await api("/api/status");
    const logs = st.logs || [];
    document.getElementById("log_box").textContent = logs.join("\n");
    const box = document.getElementById("log_box");
    box.scrollTop = box.scrollHeight;
    const statusEl = document.getElementById("export_base_status");
    if (st.running && activeJobAction === "export_base" && statusEl) {
      const latest = logs.length ? logs[logs.length - 1] : "正在导出原版资产...";
      statusEl.innerHTML = `<div class="banner" style="background:#f0f9ff;border-color:#bae6fd;color:#0369a1;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;"><span>${esc(latest)}</span><button type="button" class="btn-ghost" onclick="scrollToEl('log_box')">查看完整日志</button></div>`;
    }
    if (!st.running) {
      const finishedAction = activeJobAction;
      activeJobAction = "";
      clearInterval(pollTimer);
      pollTimer = null;
      const btnExp = document.getElementById("btn_export_base");
      btnExp.disabled = false;
      btnExp.textContent = "一键导出原版资产";
      document.getElementById("btn_split").disabled = false;
      if (st.status === "done" && st.report) {
        if (st.report.action === "export_base") {
          if (st.report.base_dir) {
            document.getElementById("base_dir").value = st.report.base_dir;
          }
          if (st.report.frosty_dir && !document.getElementById("frosty_dir").value.trim()) {
            document.getElementById("frosty_dir").value = st.report.frosty_dir;
          }
          if (st.report.base_dir || st.report.frosty_dir) savePrefs();
          const modeTxt = st.report.reused_all ? "全部已存在，已自动复用（跳过重复导出）" : "增量导出完成，已自动记住此目录";
          const okHtml = `<div class="banner banner-ok"><strong>原版资产准备就绪：</strong><code>${esc(st.report.base_dir)}</code>（${modeTxt}），现在可以直接进行冲突体检或拆包导出。</div>`;
          document.getElementById("split_reminder").innerHTML = okHtml;
          if (statusEl) statusEl.innerHTML = okHtml;
          updateFlowGuide();
        } else {
          renderSplitResult(st.report);
        }
      } else if (st.status === "error") {
        const errMsg = String(st.error || "");
        const errHtml = `<div class="banner banner-err"><strong>任务失败：</strong>${esc(errMsg)}</div>`;
        document.getElementById("split_reminder").innerHTML = errHtml;
        if (finishedAction === "export_base" && statusEl) {
          let actionBtn = "";
          if (errMsg.includes("Frosty Editor")) {
            actionBtn = `<div class="row-actions"><button type="button" onclick="browse('dir','frosty_dir')">选择 Frosty Editor 目录</button></div>`;
            const fd = document.getElementById("frosty_dir");
            if (fd) fd.focus();
          } else if (errMsg.includes("游戏目录")) {
            actionBtn = `<div class="row-actions"><button type="button" onclick="browse('dir','game_dir')">选择游戏目录</button></div>`;
            const gd = document.getElementById("game_dir");
            if (gd) gd.focus();
          }
          statusEl.innerHTML = `<div class="banner banner-err"><strong>任务失败：</strong>${esc(errMsg)}${actionBtn}</div>`;
        }
      }
    }
  } catch (e) {}
}

function renderSplitResult(r) {
  splitFinished = true;
  updateFlowGuide();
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
    fuseConflictHtml = `
      <div class="banner banner-warn">
        <strong>⚠ 已整包隔离 ${(r.conflicting_sources || []).length} 个冲突 Mod（共 ${r.fuse_conflicts.length} 处非合并冲突）：</strong>${esc(isoList)}
        <div style="margin-top:4px;">以上 Mod 的全部功能均未进入融合包，已单独输出为「冲突独立包」，请在 Mod Manager 中自行决定启用哪一方（明细已写入 <code>README.md</code>）。</div>
        <table>
          <thead><tr><th>资源类型</th><th>冲突资源路径</th><th>冲突原因</th><th>涉及 Mod</th></tr></thead>
          <tbody>${cRows}</tbody>
        </table>
        ${moreNote}
      </div>
    `;
  }
  document.getElementById("split_reminder").innerHTML = `
    <div class="banner banner-ok"><strong>重要提醒：</strong>${esc(rem)}</div>
    ${skip}${warn}${fuseCleanHtml}${fuseConflictHtml}
  `;
  const rows = (r.modules_output || []).map(m => {
    const tag = isFuse
      ? (m.is_conflict_pack ? `<span class="tag-warn">冲突独立包</span> ` : `<span class="tag-on">融合包</span> `)
      : "";
    return `<tr><td>${tag}${esc(m.filename)}</td><td>${esc(m.title || "")}</td><td>${m.non_embed_records}</td><td>${fmtMB(m.bytes)}</td><td>${esc(m.description || "")}</td></tr>`;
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
  if (!path) return;
  try { await api("/api/open_dir", "POST", { path }); } catch (e) { alert(e.message); }
}
async function openModsDir() {
  const path = document.getElementById("mods_dir").value.trim();
  if (!path) return;
  try { await api("/api/open_dir", "POST", { path }); } catch (e) { alert(e.message); }
}

loadPrefs();
</script>

<!-- Pure-Chinese built-in file/folder picker modal -->
<div id="fs_modal" class="modal-backdrop hidden" onclick="if (event.target === this) closeFsPicker('')">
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
                    targets = split_mod.resolve_compare_targets(
                        compare_mode=body.get("compare_mode", "all"),
                        mods_dir=mods_dir,
                        manager_dir=manager_dir,
                        compare_dir=compare_dir,
                        compare_files=body.get("compare_files"),
                        moddata_dir=moddata_dir,
                        pack=body.get("pack", "Default"),
                    )
                    results = [split_mod.check_mod_conflicts(ip, targets) for ip in inputs]
                    clean_files = [r["input"] for r in results if r["is_clean"]]
                    if len(results) == 1:
                        payload = dict(results[0])
                        payload["results"] = results
                        payload["clean_files"] = clean_files
                        self._send_json(200, payload)
                    else:
                        self._send_json(200, {
                            "is_clean": len(clean_files) == len(results),
                            "results": results,
                            "clean_files": clean_files,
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

                    def _run_export() -> None:
                        try:
                            if detected_frosty:
                                job.log(f"已自动检测到 Frosty Editor 目录：{detected_frosty}")
                                save_prefs({"frosty_dir": detected_frosty})
                            scan = export_base_assets.scan_mods(fbmods)
                            missing, counts = export_base_assets.filter_missing(scan, base_dir)
                            job.log(
                                f"扫描完成：EBX 已存在 {counts['ebx_existing']} / 缺失 {counts['ebx_missing']}，"
                                f"ANT 已存在 {counts['ant_existing']} / 缺失 {counts['ant_missing']}，"
                                f"贴图块 已存在 {counts['tex_existing']} / 缺失 {counts['tex_missing']}"
                            )
                            need_total = len(missing["ebx"]) + len(missing["ant"]) + len(missing["tex"])
                            if not force and need_total == 0:
                                job.log("所有必需的原版对照资产已存在，已自动复用，跳过重复导出。")
                                save_prefs({"base_dir": str(base_dir)})
                                job.finish({
                                    "action": "export_base",
                                    "base_dir": str(base_dir),
                                    "frosty_dir": str(frosty_dir) if frosty_dir else "",
                                    "reused_all": True,
                                    "counts": counts,
                                })
                                return
                            if not (frosty_dir and frosty_dir.exists()):
                                job.fail("缺少有效的 Frosty Editor 目录，无法导出缺失的原版资产。")
                                return
                            if not (game_dir and game_dir.exists()):
                                job.fail("缺少有效的《战地 1》游戏目录，无法导出缺失的原版资产。")
                                return
                            cmd = [
                                sys.executable, "-u", "-B", str(TOOLS_DIR / "export_base_assets.py"),
                                "--mods", *[str(p) for p in fbmods],
                                "--frosty", str(frosty_dir),
                                "--game", str(game_dir),
                                "--out", str(base_dir),
                            ]
                            if force:
                                cmd.append("--force")
                            job.log("正在调用 export_base_assets.py 导出缺失的原版资产...")
                            proc = subprocess.Popen(
                                cmd,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                text=True,
                                encoding="utf-8",
                                errors="replace",
                            )
                            assert proc.stdout is not None
                            for line in proc.stdout:
                                s = line.strip()
                                if s:
                                    job.log(s)
                            rc = proc.wait()
                            if rc != 0:
                                job.fail(f"export_base_assets.py 退出码 {rc}")
                                return
                            save_prefs({"base_dir": str(base_dir)})
                            job.finish({
                                "action": "export_base",
                                "base_dir": str(base_dir),
                                "frosty_dir": str(frosty_dir),
                                "reused_all": False,
                                "counts": counts,
                            })
                        except Exception as exc:
                            job.fail(str(exc))

                    threading.Thread(target=_run_export, daemon=True).start()
                    self._send_json(202, {"status": "started"})
                    return

                if path == "/api/split":
                    inputs = _extract_inputs(body)
                    base_dir = Path(body["base_dir"])
                    out_dir = Path(body["out_dir"])
                    frosty_dir = Path(body["frosty_dir"]) if body.get("frosty_dir") else None
                    game_dir = Path(body["game_dir"]) if body.get("game_dir") else None
                    modules = body.get("modules")
                    no_features = bool(body.get("no_features", False))
                    shared_policy = str(body.get("shared_policy", "duplicate"))
                    output_mode = "fuse" if (body.get("output_mode") == "fuse" or body.get("fuse")) else "split"
                    fuse_name = str(body.get("fuse_name", "Fused")).strip() or "Fused"
                    try:
                        max_part_mb = max(0, int(body.get("max_part_mb", 0) or 0))
                    except (TypeError, ValueError):
                        max_part_mb = 0
                    if not inputs:
                        self._send_json(400, {"error": "未选择任何待处理的 Mod"})
                        return
                    if not modules:
                        self._send_json(400, {"error": "未选择任何模块"})
                        return
                    parsed_mods = split_mod.parse_module_selection(modules)
                    start_label = f"开始多包融合：{len(inputs)} 个 Mod -> 7 类包 ({fuse_name})" if output_mode == "fuse" else f"开始批量拆包：{len(inputs)} 个文件 -> 模块 {','.join(parsed_mods)}"
                    if not job.start(start_label):
                        self._send_json(409, {"error": "已有拆包任务正在运行"})
                        return

                    def _run() -> None:
                        try:
                            job.log(f"共享策略：{shared_policy}，忽略兜底包：{'是' if no_features else '否'}")
                            if output_mode == "fuse":
                                job.log(f"融合模式：前缀={fuse_name}，单包上限={max_part_mb} MB（0=不限制）")
                                skipped_projects: list[str] = []
                                fbmod_inputs: list[Path] = []
                                with tempfile.TemporaryDirectory(prefix="bf1_proj_fuse_") as td:
                                    for idx, ip in enumerate(inputs, 1):
                                        if ip.suffix.casefold() == ".fbproject":
                                            if not (frosty_dir and game_dir):
                                                job.log(f"[{idx}/{len(inputs)}] 跳过工程 {ip.name}：请填写 Frosty Editor 目录与游戏目录以自动导出。")
                                                skipped_projects.append(ip.name)
                                                continue
                                            job.log(f"[{idx}/{len(inputs)}] 正在编译导出工程 {ip.name} -> .fbmod ...")
                                            tmp_fbmod = Path(td) / (ip.stem + ".fbmod")
                                            fbmod_inputs.append(split_mod.export_fbproject_to_fbmod(ip, tmp_fbmod, frosty_dir, game_dir))
                                        else:
                                            fbmod_inputs.append(ip)
                                    if not fbmod_inputs:
                                        job.fail("没有可用于融合的 .fbmod 文件。")
                                        return
                                    rep = split_mod.fuse_mods(
                                        input_paths=fbmod_inputs,
                                        base_dir=base_dir,
                                        out_dir=out_dir,
                                        modules=parsed_mods,
                                        fuse_name=fuse_name,
                                        no_features=no_features,
                                        shared_policy=shared_policy,
                                        max_part_mb=max_part_mb,
                                        log_cb=job.log,
                                    )
                                rep["skipped_projects"] = skipped_projects
                                job.finish(rep)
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
                            with tempfile.TemporaryDirectory(prefix="bf1_proj_export_") as td:
                                for idx, ip in enumerate(inputs, 1):
                                    src_fbmod = ip
                                    if ip.suffix.casefold() == ".fbproject":
                                        if not (frosty_dir and game_dir):
                                            msg = f"[{idx}/{len(inputs)}] 跳过工程 {ip.name}：请填写 Frosty Editor 目录与游戏目录以自动导出。"
                                            job.log(msg)
                                            skipped_projects.append(ip.name)
                                            continue
                                        job.log(f"[{idx}/{len(inputs)}] 正在编译导出工程 {ip.name} -> .fbmod ...")
                                        tmp_fbmod = Path(td) / (ip.stem + ".fbmod")
                                        src_fbmod = split_mod.export_fbproject_to_fbmod(ip, tmp_fbmod, frosty_dir, game_dir)
                                    job.log(f"[{idx}/{len(inputs)}] 正在拆包 {ip.name} ...")
                                    rep = split_mod.split_mod(
                                        input_path=src_fbmod,
                                        base_dir=base_dir,
                                        out_dir=out_dir,
                                        modules=parsed_mods,
                                        no_features=no_features,
                                        shared_policy=shared_policy,
                                    )
                                    sub_reports.append(rep)
                                    split_orig_names.append(ip.name)
                                    for m in rep.get("modules_output", []):
                                        all_outputs.append(m)
                                        job.log(f"  已导出：{m['filename']} | 标题：{m.get('title','')} | {m['bytes'] / (1024 * 1024):.2f} MB")
                                    if rep.get("shared_size_warning"):
                                        warnings.append(f"{ip.name}: {rep['shared_size_warning']}")
                                    if rep.get("post_split_reminder"):
                                        reminders.append(rep["post_split_reminder"])
                                    ov = rep.get("internal_overlap_summary", {})
                                    int_handler += ov.get("handler_overlap_count", 0)
                                    int_identical += ov.get("identical_overlap_count", 0)
                                    int_conflict += ov.get("conflict_count", 0)

                            readme_out = None
                            if sub_reports:
                                readme_out = str(split_mod.write_output_readme(out_dir, sub_reports))
                                job.log(f"已生成输出目录说明文件：{readme_out}")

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
                            })
                        except Exception as exc:
                            job.fail(str(exc))

                    threading.Thread(target=_run, daemon=True).start()
                    self._send_json(202, {"status": "started"})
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


def main() -> int:
    parser = argparse.ArgumentParser(description="BF1 Mod 冲突体检与多模块拆包本地 Web UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="端口（默认 0 自动分配空闲端口）")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    server, _ = create_server(args.host, args.port)
    port = server.server_address[1]
    url = f"http://{args.host}:{port}/"
    print(f"本地 UI 已启动：{url}")
    print("按 Ctrl+C 退出。")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
