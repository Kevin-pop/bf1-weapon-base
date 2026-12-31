"""One-click base game asset exporter for BF1WeaponBase split_mod.py.

Scans one or more full-replacement BF1 Frosty v5 .fbmod archives (header-only,
safe for 10+ GB packages), builds the exact manifest of base EBX tables,
localization chunks, level ANT animation banks, and conflicting shared
TextureAsset chunks, compiles BaseAssetDump.cs on demand via .NET Framework 4
csc.exe, and exports everything needed into a single --out directory.

Usage:
  python export_base_assets.py --mods ModA.fbmod ModB.fbmod \
                               --frosty "D:\\FrostyTool\\FrostyEditor" \
                               --game "D:\\Program Files (x86)\\Steam\\steamapps\\common\\Battlefield 1" \
                               --out .\\base_assets_1386013
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import split_mod  # noqa: E402


def _find_csc() -> Path:
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    csc = windir / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    if not csc.exists():
        raise FileNotFoundError(f".NET Framework 4 compiler not found: {csc}")
    return csc


def scan_mods(mod_paths: list[Path], extra_tex_chunks: list[str] | None = None) -> dict:
    """Header-only scan of input .fbmod files for base assets needed by split_mod.py."""
    ebx_needed: set[str] = set()
    ant_needed: set[str] = set()
    ebx_shas: dict[str, dict[str, set[bytes]]] = collections.defaultdict(lambda: collections.defaultdict(set))
    chunk_shas: dict[str, dict[str, set[bytes]]] = collections.defaultdict(lambda: collections.defaultdict(set))

    for mp in mod_paths:
        reader = split_mod.FbmodReader(mp)
        label = str(mp)
        for rec in reader.records:
            if rec["index"] < 0 or rec["kind"] == "embed":
                continue
            kind = rec["kind"]
            nc = rec["name"].casefold()
            if kind == "ebx" and not (rec["flags"] & 0x08) and rec["handler"] == 0:
                ebx_shas[nc][label].add(rec["sha1"])
                if (
                    split_mod.is_loc_ebx(nc)
                    or split_mod.is_kit_or_netreg(nc)
                    or nc == "ui/metadata/uiweaponmetadata"
                    or split_mod.is_mvdb(nc)
                    or split_mod.is_level_description(nc)
                    or split_mod.is_level_data(nc)
                ):
                    ebx_needed.add(nc)
            elif kind == "res" and rec.get("res_type") == split_mod.H_ANT and rec["handler"] == 0:
                ant_needed.add(nc)
            elif kind == "chunk" and rec["handler"] == 0:
                chunk_shas[nc][label].add(rec["sha1"])

    for nc, by_mod in ebx_shas.items():
        if len(by_mod) < 2:
            continue
        all_shas = set().union(*by_mod.values())
        if len(all_shas) > 1:
            ebx_needed.add(nc)

    tex_needed: set[str] = {g.casefold() for g in (extra_tex_chunks or [])}
    for guid, by_mod in chunk_shas.items():
        if len(by_mod) < 2:
            continue
        all_shas = set().union(*by_mod.values())
        if len(all_shas) > 1:
            tex_needed.add(guid)

    return {
        "ebx": sorted(ebx_needed),
        "ant": sorted(ant_needed),
        "tex": sorted(tex_needed),
    }


def filter_missing(scan: dict, out_dir: Path) -> tuple[dict, dict]:
    """Check which required base assets already exist in out_dir without launching Frosty."""
    ebx_missing: list[str] = []
    ant_missing: list[str] = []
    tex_missing: list[str] = []
    tex_filtered: list[str] = []
    loc_guids: set[str] = set()
    ebx_existing = ant_existing = tex_existing = 0

    loc_dir = out_dir / "loc"
    if loc_dir.is_dir():
        for p in loc_dir.glob("*.chunk"):
            loc_guids.add(p.stem.casefold())

    for name in scan["ebx"]:
        ep = split_mod.find_base_ebx(out_dir, name)
        ok = ep is not None
        if ok and split_mod.is_loc_ebx(name):
            try:
                bin_g, hist_g = split_mod.extract_loc_guids(ep.read_bytes())
                if bin_g:
                    loc_guids.add(bin_g.casefold())
                if hist_g:
                    loc_guids.add(hist_g.casefold())
                if (bin_g and split_mod.find_base_chunk(out_dir, bin_g) is None) or (
                    hist_g and split_mod.find_base_chunk(out_dir, hist_g) is None
                ):
                    ok = False
            except Exception:
                ok = False
        if ok:
            ebx_existing += 1
        else:
            ebx_missing.append(name)

    for name in scan["ant"]:
        if split_mod.find_base_ant(out_dir, name) is not None:
            ant_existing += 1
        else:
            ant_missing.append(name)

    for guid in scan["tex"]:
        if guid.casefold() in loc_guids:
            continue
        tex_filtered.append(guid)
        if split_mod.find_base_tex_chunk(out_dir, guid) is not None:
            tex_existing += 1
        else:
            tex_missing.append(guid)

    counts = {
        "ebx_existing": ebx_existing,
        "ebx_missing": len(ebx_missing),
        "ant_existing": ant_existing,
        "ant_missing": len(ant_missing),
        "tex_existing": tex_existing,
        "tex_missing": len(tex_missing),
        "tex_filtered": tex_filtered,
        "tex_skipped_loc": len(scan["tex"]) - len(tex_filtered),
    }
    return {"ebx": ebx_missing, "ant": ant_missing, "tex": tex_missing}, counts


def write_manifest(scan: dict, path: Path, all_ant: bool = False, all_ebx: bool = False) -> None:
    lines = [f"EBX {name}" for name in scan["ebx"]]
    lines += [f"ANT {name}" for name in scan["ant"]]
    lines += [f"TEX {guid}" for guid in scan["tex"]]
    if all_ant:
        lines.append("ALL_ANT")
    if all_ebx:
        lines.append("ALL_EBX")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_dump(
    missing_scan: dict,
    out_dir: Path,
    frosty_dir: Path,
    game_dir: Path,
    *,
    all_ant: bool = False,
    all_ebx: bool = False,
    force: bool = False,
    log_cb=None,
    cancel_event=None,
    proc_cb=None,
) -> None:
    """Compile BaseAssetDump.cs via csc.exe and export missing base assets, streaming output."""
    frosty_sdk = frosty_dir / "FrostySdk.dll"
    if not frosty_sdk.exists():
        raise FileNotFoundError(f"FrostySdk.dll not found under {frosty_dir}")
    csc = _find_csc()
    cs_src = Path(__file__).resolve().parent / "BaseAssetDump.cs"
    if not cs_src.exists():
        raise FileNotFoundError(f"BaseAssetDump.cs not found alongside export_base_assets.py: {cs_src}")

    out_dir.mkdir(parents=True, exist_ok=True)
    emit = log_cb if log_cb is not None else print

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    with tempfile.TemporaryDirectory() as td:
        if _is_cancelled():
            raise RuntimeError("已停止")
        td_p = Path(td)
        exe = td_p / "BaseAssetDump.exe"
        manifest = td_p / "manifest.txt"
        write_manifest(missing_scan, manifest, all_ant=all_ant, all_ebx=all_ebx)

        emit("正在编译 BaseAssetDump.cs ...")
        if _is_cancelled():
            raise RuntimeError("已停止")
        comp = subprocess.run(
            [str(csc), "-nologo", "-optimize+", "-platform:x64", f"-r:{frosty_sdk}", f"-out:{exe}", str(cs_src)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if comp.returncode != 0:
            detail = (comp.stdout + "\n" + comp.stderr).strip()
            raise RuntimeError(f"编译 BaseAssetDump.cs 失败（退出码 {comp.returncode}）：\n{detail}")
        if _is_cancelled():
            raise RuntimeError("已停止")

        cmd = [str(exe), str(frosty_dir), str(game_dir), str(manifest), str(out_dir)]
        if force:
            cmd.append("--force")
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc_cb is not None:
            proc_cb(proc)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if _is_cancelled():
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    raise RuntimeError("已停止")
                s = line.strip()
                if s:
                    emit(s)
            rc = proc.wait()
            if _is_cancelled():
                raise RuntimeError("已停止")
            if rc != 0:
                raise RuntimeError(f"BaseAssetDump.exe 退出码 {rc}")
        finally:
            if proc_cb is not None:
                proc_cb(None)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mods", nargs="+", type=Path, required=True, help="Input full-replacement .fbmod files to scan")
    parser.add_argument("--out", type=Path, required=True, help="Output base reference directory (ebx/, loc/, ant/, tex/); reuse an existing directory to avoid re-exporting")
    parser.add_argument("--frosty", type=Path, help="Frosty Editor directory (contains FrostySdk.dll and Profiles/BF1SDK.dll)")
    parser.add_argument("--game", type=Path, help="Battlefield 1 installation directory")
    parser.add_argument("--tex-chunks", nargs="*", default=[], help="Extra shared TextureAsset chunk GUIDs to export")
    parser.add_argument("--all-ant", action="store_true", help="Export all standard MP/frontend ANT banks")
    parser.add_argument("--all-ebx", action="store_true", help="Export all stock EBX assets for future unknown mods")
    parser.add_argument("--force", action="store_true", help="Overwrite existing exported files")
    parser.add_argument("--dry-run", action="store_true", help="Scan inputs and print required assets without exporting")
    args = parser.parse_args()

    scan = scan_mods(args.mods, args.tex_chunks)
    if args.force:
        missing_scan = scan
        effective_tex = scan["tex"]
        counts = {
            "ebx_existing": 0,
            "ebx_missing": len(scan["ebx"]),
            "ant_existing": 0,
            "ant_missing": len(scan["ant"]),
            "tex_existing": 0,
            "tex_missing": len(scan["tex"]),
            "tex_filtered": scan["tex"],
            "tex_skipped_loc": 0,
        }
    else:
        missing_scan, counts = filter_missing(scan, args.out)
        effective_tex = counts["tex_filtered"]

    summary = {
        "mods": [str(p) for p in args.mods],
        "out": str(args.out),
        "ebx_count": len(scan["ebx"]),
        "ant_count": len(scan["ant"]),
        "tex_chunk_count": len(effective_tex),
        "tex_chunks": effective_tex,
        "existing": {
            "ebx": counts["ebx_existing"],
            "ant": counts["ant_existing"],
            "tex": counts["tex_existing"],
        },
        "missing": {
            "ebx": counts["ebx_missing"],
            "ant": counts["ant_missing"],
            "tex": counts["tex_missing"],
        },
        "all_ant": args.all_ant,
        "all_ebx": args.all_ebx,
    }
    if args.dry_run:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if (counts["ebx_existing"] + counts["ant_existing"] + counts["tex_existing"]) > 0:
            print(
                f"\nTip: reusing existing base assets in {args.out} "
                f"(EBX {counts['ebx_existing']}/{len(scan['ebx'])}, "
                f"ANT {counts['ant_existing']}/{len(scan['ant'])}, "
                f"TEX {counts['tex_existing']}/{len(effective_tex)} already present)."
            )
        return 0

    nothing_missing = (
        not missing_scan["ebx"]
        and not missing_scan["ant"]
        and not missing_scan["tex"]
        and not args.all_ant
        and not args.all_ebx
    )
    if nothing_missing and not args.force:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print(f"\nAll required base assets already exist in {args.out}; reusing existing files (skipped Frosty export).")
        print("Tip: pass --force only if you want to overwrite them.")
        return 0

    if not args.frosty or not args.game:
        parser.error("--frosty and --game are required unless --dry-run is used or all assets already exist in --out")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    total_existing = counts["ebx_existing"] + counts["ant_existing"] + counts["tex_existing"]
    if total_existing > 0 and not args.force:
        print(
            f"\nReusing {total_existing} already-exported asset(s) in {args.out}; "
            f"only exporting missing items (EBX={counts['ebx_missing']}, ANT={counts['ant_missing']}, TEX={counts['tex_missing']})."
        )

    run_dump(
        missing_scan,
        args.out,
        args.frosty,
        args.game,
        all_ant=args.all_ant,
        all_ebx=args.all_ebx,
        force=args.force,
    )

    print(f"\nBase reference directory ready: {args.out}")
    print("Tip: keep this directory and pass the same --out path next time to avoid re-exporting gigabytes of base assets.")
    print("Next step example:")
    print(
        f'  python -B "{Path(__file__).resolve().parent / "split_mod.py"}" '
        f'--input "{args.mods[0]}" --base-dir "{args.out}" --out-dir .\\split_out --report .\\split_out\\report.json'
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
