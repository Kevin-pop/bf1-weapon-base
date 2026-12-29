"""One-click vanilla asset exporter for BF1WeaponBase split_mod.py.

Scans one or more full-replacement BF1 Frosty v5 .fbmod archives (header-only,
safe for 10+ GB packages), builds the exact manifest of vanilla EBX tables,
localization chunks, level ANT animation banks, and conflicting shared
TextureAsset chunks, compiles VanillaDump.cs on demand via .NET Framework 4
csc.exe, and exports everything needed into a single --out directory.

Usage:
  python dump_vanilla.py --mods ModA.fbmod ModB.fbmod \
                         --frosty "D:\\FrostyTool\\FrostyEditor" \
                         --game "D:\\Program Files (x86)\\Steam\\steamapps\\common\\Battlefield 1" \
                         --out .\\vanilla_1386013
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
    """Header-only scan of input .fbmod files for vanilla assets needed by split_mod.py."""
    ebx_needed: set[str] = set()
    ant_needed: set[str] = set()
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


def write_manifest(scan: dict, path: Path, all_ant: bool = False) -> None:
    lines = [f"EBX {name}" for name in scan["ebx"]]
    lines += [f"ANT {name}" for name in scan["ant"]]
    lines += [f"TEX {guid}" for guid in scan["tex"]]
    if all_ant:
        lines.append("ALL_ANT")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mods", nargs="+", type=Path, required=True, help="Input full-replacement .fbmod files to scan")
    parser.add_argument("--out", type=Path, required=True, help="Output vanilla reference directory (ebx/, loc/, ant/, tex/)")
    parser.add_argument("--frosty", type=Path, help="Frosty Editor directory (contains FrostySdk.dll and Profiles/BF1SDK.dll)")
    parser.add_argument("--game", type=Path, help="Battlefield 1 installation directory")
    parser.add_argument("--tex-chunks", nargs="*", default=[], help="Extra shared TextureAsset chunk GUIDs to export")
    parser.add_argument("--all-ant", action="store_true", help="Export all standard MP/frontend ANT banks")
    parser.add_argument("--force", action="store_true", help="Overwrite existing exported files")
    parser.add_argument("--dry-run", action="store_true", help="Scan inputs and print required assets without exporting")
    args = parser.parse_args()

    scan = scan_mods(args.mods, args.tex_chunks)
    summary = {
        "mods": [str(p) for p in args.mods],
        "ebx_count": len(scan["ebx"]),
        "ant_count": len(scan["ant"]),
        "tex_chunk_count": len(scan["tex"]),
        "tex_chunks": scan["tex"],
        "all_ant": args.all_ant,
    }
    if args.dry_run:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if not args.frosty or not args.game:
        parser.error("--frosty and --game are required unless --dry-run is used")
    frosty_sdk = args.frosty / "FrostySdk.dll"
    if not frosty_sdk.exists():
        raise FileNotFoundError(f"FrostySdk.dll not found under {args.frosty}")

    csc = _find_csc()
    cs_src = Path(__file__).resolve().parent / "VanillaDump.cs"
    if not cs_src.exists():
        raise FileNotFoundError(f"VanillaDump.cs not found alongside dump_vanilla.py: {cs_src}")

    args.out.mkdir(parents=True, exist_ok=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        exe = td_p / "VanillaDump.exe"
        manifest = td_p / "manifest.txt"
        write_manifest(scan, manifest, all_ant=args.all_ant)

        subprocess.run(
            [str(csc), "-nologo", "-optimize+", "-platform:x64", f"-r:{frosty_sdk}", f"-out:{exe}", str(cs_src)],
            check=True,
        )
        cmd = [str(exe), str(args.frosty), str(args.game), str(manifest), str(args.out)]
        if args.force:
            cmd.append("--force")
        subprocess.run(cmd, check=True)

    print(f"\nVanilla reference directory ready: {args.out}")
    print("Next step example:")
    print(
        f'  python -B "{Path(__file__).resolve().parent / "split_mod.py"}" '
        f'--input "{args.mods[0]}" --vanilla-dir "{args.out}" --out-dir .\\split_out --report .\\split_out\\report.json'
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
