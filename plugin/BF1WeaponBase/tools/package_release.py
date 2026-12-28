"""Package a local 64-bit Frosty build and the tracked skill. Never upload or install it."""
from __future__ import annotations

import argparse
import hashlib
import struct
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[3]
VERSION = "0.7.0-lab1"
DLL = "BF1WeaponBase.dll"
# Tooling can be revised without changing the installed DLL or overwriting older releases.
TAG = VERSION + "-skill2"
ARCHIVE = f"bf1-weapon-base-{TAG}-with-skill.zip"
SKILL = "skills/bf1-weapon-mod"
PLUGIN = "plugin/BF1WeaponBase"
TOOLS = ("compile", "package", "package7", "profile7", "source_plan", "units", "verify_blocks",
         "registration", "raw_standins")
AUTHOR = (f"{PLUGIN}/templates.json", f"{PLUGIN}/tools/stock.json",
          *(f"{PLUGIN}/tools/{name}.py" for name in TOOLS))
FILES = (
    "README.md",
    "plugin/BF1WeaponBase/README.md",
    "plugin/BF1WeaponBase/CHANGELOG.md",
    "plugin/BF1WeaponBase/REGISTRATION.md",
    f"{SKILL}/references/stock.json",
    f"{SKILL}/SKILL.md",
    f"{SKILL}/agents/openai.yaml",
    *(f"{SKILL}/references/{name}.md" for name in
      ("ak50-jak12", "animation", "assets", "capacity", "complete-build", "hd2-weapon", "menu", "pitfalls", "release",
       "reload-and-parts", "step-by-step", "task-card", "third-person-audio", "todo", "weapon-link",
       "world-qa", "u7")),
    *(f"{SKILL}/scripts/{name}.py" for name in
      ("audio_ebx", "fix_audio_exports", "audit_ant", "audit_engine", "audit_fbmod", "audit_gate", "audit_motion", "audit_reload",
       "audit_world", "audit_u7", "bf1_payload", "locate_fbmods", "weapon_checks", "weapon_job", "weapon_plan")),
)


def validate_dll(data: bytes) -> None:
    if len(data) < 64 or not data.startswith(b"MZ"):
        raise ValueError("Expected a Windows DLL")
    pe = struct.unpack_from("<I", data, 60)[0]
    if pe + 24 > len(data) or data[pe:pe+6] != b"PE\0\0\x64\x86" or not struct.unpack_from("<H", data, pe+22)[0] & 0x2000:
        raise ValueError("Expected a 64-bit DLL")
    for marker in (b"BSJB", b"AntEntry", b"Wire", b"bf1 weapon base", b"cainiao524", VERSION.encode(), DLL.encode()):
        if marker not in data:
            raise ValueError(f"Missing assembly metadata: {marker!r}")


def collect(dll: Path) -> dict[str, bytes]:
    if dll.name != DLL:
        raise ValueError(f"Expected {DLL}")
    binary = dll.read_bytes()
    validate_dll(binary)
    files = {f"1-Plugin/{DLL}": binary}
    tool = dll.with_name("BankTool.exe")
    if tool.is_symlink() or not tool.is_file():
        raise ValueError("Build the compatibility DLL and BankTool.exe in the same folder")
    banktool = tool.read_bytes()
    if not banktool.startswith(b"MZ") or not all(token in banktool for token in
            (b"BSJB", b"BankTool.exe", b"Driver", b"AntEntry", b"Wire")):
        raise ValueError("Expected the author CLI")
    files[f"{PLUGIN}/bin/BankTool.exe"] = banktool
    for name in (*FILES, *AUTHOR):
        path = ROOT / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Missing or redirected release input: {name}")
        files[name] = path.read_bytes()
    if files[f"{SKILL}/references/stock.json"] != files[f"{PLUGIN}/tools/stock.json"]:
        raise ValueError("Inventory copies differ")
    for path in (f"{PLUGIN}/build.ps1", f"{PLUGIN}/src", f"{PLUGIN}/Compiler"):
        relative = path.split("/", 2)[-1]
        url = f"https://github.com/cainiao524/bf1-weapon-base/blob/{TAG}/" + path
        for name in ("plugin/BF1WeaponBase/README.md", "plugin/BF1WeaponBase/REGISTRATION.md"):
            files[name] = files[name].replace(("](" + relative).encode(), ("](" + url).encode())
        files["README.md"] = files["README.md"].replace(("](" + path).encode(), ("](" + url).encode())
    return files


def package(dll: Path, dest: Path) -> None:
    files = collect(dll)
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise FileExistsError("Use an empty release directory")
    with ZipFile(dest / ARCHIVE, "x") as archive:
        for name, payload in sorted(files.items()):
            info = ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, payload)
    with ZipFile(dest / ARCHIVE) as archive:
        if archive.testzip() is not None or sorted(archive.namelist()) != sorted(files):
            raise ValueError("Bad ZIP contents")
        for name, payload in files.items():
            if archive.read(name) != payload:
                raise ValueError(f"ZIP mismatch: {name}")
    (dest / DLL).write_bytes(files[f"1-Plugin/{DLL}"])
    lines = [hashlib.sha256((dest / n).read_bytes()).hexdigest() + "  " + n + "\n"
             for n in (DLL, ARCHIVE)]
    (dest / "SHA256SUMS.txt").write_text("".join(lines), encoding="ascii", newline="\n")
    print("".join(lines), end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    package(args.dll, args.output)
