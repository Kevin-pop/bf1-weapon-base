"""Headless materializer for BF1WeaponBase custom handlers (used by ModData-Plus builder)."""
from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import tempfile
from pathlib import Path

from .constants import LOC_PREFIX
from .handlers import decode_loc_chunk

_SRC_CS_FILES = (
    "Binary.cs",
    "Ebx.cs",
    "Mvdb.cs",
    "AntDiff.cs",
    "Combine.cs",
    "Object.cs",
    "TexPatch.cs",
)


def _find_csc() -> Path:
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    csc = windir / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    if not csc.is_file():
        raise FileNotFoundError(f"未找到 .NET Framework 4 编译器：{csc}")
    return csc


def ensure_handler_apply_exe() -> Path:
    """Compile HandlerApply.cs + plugin/BF1WeaponBase/src/*.cs once into temp cache."""
    tools_dir = Path(__file__).resolve().parent.parent
    plugin_src = tools_dir.parent / "src"
    cli_src = tools_dir / "HandlerApply.cs"
    if not cli_src.is_file():
        raise FileNotFoundError(f"未找到 HandlerApply.cs：{cli_src}")

    src_paths = [cli_src] + [plugin_src / name for name in _SRC_CS_FILES]
    h = hashlib.sha256()
    for p in src_paths:
        if not p.is_file():
            raise FileNotFoundError(f"缺少处理器源码：{p}")
        h.update(p.name.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
    digest = h.hexdigest()[:10]

    cache_dir = Path(tempfile.gettempdir()) / "bf1_weapon_base_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    exe = cache_dir / f"HandlerApply_{digest}.exe"
    if exe.is_file():
        return exe

    csc = _find_csc()
    cmd = [str(csc), "/nologo", "/optimize+", "/platform:x64", "/target:exe", f"/out:{exe}"]
    cmd.extend(str(p) for p in src_paths)
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0 or not exe.is_file():
        raise RuntimeError(f"编译 HandlerApply.exe 失败：\n{res.stdout}\n{res.stderr}")
    return exe


def _run_handler_apply(mode: str, base_bytes: bytes, reg_payloads: list[bytes], extra_args: list[str] | None = None) -> bytes:
    if not reg_payloads:
        return base_bytes
    exe = ensure_handler_apply_exe()
    with tempfile.TemporaryDirectory(prefix="bf1wb_ha_") as td:
        td_p = Path(td)
        base_p = td_p / "base.bin"
        out_p = td_p / "out.bin"
        base_p.write_bytes(base_bytes)
        reg_paths: list[str] = []
        for i, payload in enumerate(reg_payloads):
            rp = td_p / f"reg_{i:03d}.bin"
            rp.write_bytes(payload)
            reg_paths.append(str(rp))
        cmd = [str(exe), mode, str(base_p), str(out_p)]
        if extra_args:
            cmd.extend(extra_args)
        cmd.extend(reg_paths)
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode != 0 or not out_p.is_file():
            raise RuntimeError(f"HandlerApply ({mode}) 失败：\n{res.stdout}\n{res.stderr}")
        return out_p.read_bytes()


def materialize_ebx_table(base_raw: bytes, reg_payloads: list[bytes]) -> bytes:
    """Apply one or more H_TABLE payloads to a stock/base EBX using Ebx.cs."""
    return _run_handler_apply("ebx", base_raw, reg_payloads)


def materialize_mvdb(base_raw: bytes, reg_payloads: list[bytes]) -> bytes:
    """Apply one or more H_MVDB payloads to a stock/base MeshVariationDatabase using Mvdb.cs."""
    return _run_handler_apply("mvdb", base_raw, reg_payloads)


def materialize_tex_patch(base_chunk: bytes, reg_payloads: list[bytes]) -> bytes:
    """Apply one or more H_TEX (BWT1) delta patches to a base texture chunk using TexPatch.cs."""
    return _run_handler_apply("tex", base_chunk, reg_payloads)


def materialize_ant(
    base_raw: bytes,
    reg_payloads: list[bytes],
    is_menu: bool = False,
    lib_dir: Path | None = None,
) -> bytes:
    """Apply one or more H_ANT payloads to a stock/base antstate bank using Object.cs/AntDiff.cs."""
    return _run_handler_apply("ant", base_raw, reg_payloads, ["1" if is_menu else "0", str(lib_dir or "")])


def _parse_loc_payload(raw: bytes) -> dict[int, str]:
    if not raw.startswith(LOC_PREFIX):
        raise ValueError("Invalid H_TEXT / H_FROSTY_LOC payload prefix")
    pos = len(LOC_PREFIX)
    if pos + 8 > len(raw):
        raise ValueError("Truncated localization payload header")
    _ver, marker, count = struct.unpack_from("<HHI", raw, pos)
    if marker != 0xABCD:
        raise ValueError(f"Unexpected localization payload marker: 0x{marker:04x}")
    pos += 8
    out: dict[int, str] = {}
    for _ in range(count):
        if pos + 4 > len(raw):
            raise ValueError("Truncated localization entry sid")
        sid = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        end = pos
        while True:
            if end + 2 > len(raw):
                raise ValueError("Unterminated UTF-16-LE string in localization payload")
            if raw[end] == 0 and raw[end + 1] == 0:
                break
            end += 2
        out[sid] = raw[pos:end].decode("utf-16-le", errors="replace")
        pos = end + 2
    return out


def materialize_loc(
    base_str_chunk: bytes,
    base_hist_chunk: bytes,
    loc_payloads: list[bytes],
) -> tuple[bytes, bytes]:
    """Merge one or more H_TEXT / H_FROSTY_LOC payloads into BF1 0x39000/0x39001 loc chunks."""
    if not loc_payloads:
        return base_str_chunk, base_hist_chunk

    strings = decode_loc_chunk(base_str_chunk, base_hist_chunk)
    for payload in loc_payloads:
        strings.update(_parse_loc_payload(payload))

    # Preserve original histogram header + values, appending any newly introduced non-ASCII chars.
    magic, _, data_off, str_off = struct.unpack_from("<I4xIII", base_str_chunk, 0)
    if magic != 0x00039000:
        raise ValueError(f"Bad loc string chunk magic: 0x{magic:08x}")
    h_magic = struct.unpack_from("<I", base_hist_chunk, 0)[0]
    if h_magic != 0x00039001:
        raise ValueError(f"Bad loc histogram chunk magic: 0x{h_magic:08x}")

    vals = list(struct.unpack_from(f"<{(len(base_hist_chunk) - 12) // 2}H", base_hist_chunk, 12))
    direct_map: dict[int, int] = {}
    for idx, code in enumerate(vals):
        if code >= 0x80 and code not in direct_map:
            direct_map[code] = idx

    # Ensure every non-ASCII character exists in direct_map (reuse free 0x80..0xFF slots first, else append).
    free_single = [i for i in range(0x80, min(0x100, len(vals))) if vals[i] == 0]
    for text in strings.values():
        for ch in text:
            cp = ord(ch)
            if cp >= 0x80 and cp not in direct_map:
                if cp > 0xFFFF:
                    continue
                if free_single:
                    slot = free_single.pop(0)
                    vals[slot] = cp
                    direct_map[cp] = slot
                else:
                    direct_map[cp] = len(vals)
                    vals.append(cp)

    # Find or allocate shift buckets (entries in 0x80..0xFF with value < 0x80) only if needed.
    shift_buckets: list[tuple[int, int]] = []
    for bi in range(0x80, min(0x100, len(vals))):
        if vals[bi] < 0x80:
            shift_buckets.append((bi, vals[bi]))

    def _encode_text(text: str) -> bytes:
        buf = bytearray()
        for ch in text:
            cp = ord(ch)
            if cp < 0x80:
                buf.append(cp)
            elif cp in direct_map:
                idx = direct_map[cp]
                if idx < 0x100:
                    buf.append(idx)
                else:
                    hi = idx >> 7
                    lo = (idx & 0x7F) | 0x80
                    b1 = next((bi for bi, val in shift_buckets if val == hi), None)
                    if b1 is None:
                        raise ValueError(f"Localization histogram lacks shift bucket for high bits {hi} (char U+{cp:04X})")
                    buf.append(b1)
                    buf.append(lo)
            else:
                buf.append(ord("?"))
        buf.append(0)
        return bytes(buf)

    # Keep original 128-byte database name header slice [20:148]
    name_hdr = base_str_chunk[20:148] if len(base_str_chunk) >= 148 else b"Global".ljust(128, b"\0")
    s_blob = bytearray()
    entries: list[tuple[int, int]] = []
    for sid, txt in sorted(strings.items()):
        entries.append((sid, len(s_blob)))
        s_blob.extend(_encode_text(txt))

    new_data_off = 140
    new_str_off = new_data_off + 8 * len(entries)
    out_str = bytearray(struct.pack("<5I", 0x00039000, 0, len(entries), new_data_off, new_str_off))
    out_str.extend(name_hdr)
    for sid, roff in entries:
        out_str.extend(struct.pack("<II", sid, roff))
    out_str.extend(s_blob)
    struct.pack_into("<I", out_str, 4, len(out_str) - 8)

    out_hist = bytearray(base_hist_chunk[:12])
    out_hist.extend(struct.pack(f"<{len(vals)}H", *vals))
    struct.pack_into("<I", out_hist, 4, len(out_hist) - 8)
    return bytes(out_str), bytes(out_hist)
