import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin" / "BF1WeaponBase"
TOOLS = PLUGIN / "tools"
SRC = PLUGIN / "src"

sys.path.insert(0, str(TOOLS))
import package7


def make_cas_raw(data: bytes) -> bytes:
    n = len(data)
    return struct.pack(">IBBH", n, 0, 0x70 | (n >> 16), n & 0xFFFF) + data


def make_cas_zlib(data: bytes) -> bytes:
    c = zlib.compress(data, 6)
    n, cn = len(data), len(c)
    return struct.pack(">IBBH", n, 2, 0x70 | (cn >> 16), cn & 0xFFFF) + c


def make_cas_lz4_literal_and_match(raw: bytes) -> bytes:
    """Encode a tiny synthetic LZ4 raw block containing literals + overlapping match."""
    # Expects raw = b'ABCDEFGH' + b'XYZXYZXYZXYZ' (len 20)
    # Wait: use exact general-purpose literal-only + simple match helper.
    lit = raw[:8]
    # Encode literal len 8 (token high nibble 8), then match? For arbitrary bytes, literal-only block:
    assert len(raw) < 15
    block = bytes([len(raw) << 4]) + raw
    n, cn = len(raw), len(block)
    return struct.pack(">IBBH", n, 9, 0x70 | (cn >> 16), cn & 0xFFFF) + block


def make_cas_lz4_overlap(unit: bytes, repeats: int) -> bytes:
    """Encode unit repeated `repeats` times using an overlapping LZ4 match."""
    assert 1 <= len(unit) < 15
    raw = unit * repeats
    match_len = len(raw) - len(unit)
    assert match_len >= 4
    n_minus_4 = match_len - 4
    # literal token + unit bytes + uint16 LE distance + optional extended match length
    if n_minus_4 < 15:
        block = bytes([(len(unit) << 4) | n_minus_4]) + unit + struct.pack("<H", len(unit))
    else:
        ext = []
        rem = n_minus_4 - 15
        while rem >= 255:
            ext.append(255)
            rem -= 255
        ext.append(rem)
        block = bytes([(len(unit) << 4) | 15]) + unit + struct.pack("<H", len(unit)) + bytes(ext)
    n, cn = len(raw), len(block)
    return struct.pack(">IBBH", n, 9, 0x70 | (cn >> 16), cn & 0xFFFF) + block


def write_synthetic_fbmod(path: Path, records: list[dict], title: str = "Test", version: str = "1.0.0"):
    header = bytearray(b"FROSTY\0\1")
    header += struct.pack("<IQI", 5, 0, 0)
    header += b"\x03bf1" + struct.pack("<I", 1386013)
    for s in (title, "test", "Gameplay", version, "desc", ""):
        header += s.encode("utf-8") + b"\0"
    header += struct.pack("<I", len(records))
    kind_map = {"embed": 0, "ebx": 1, "res": 2, "chunk": 3, "bundle": 4}
    payloads = []
    for rec in records:
        data = rec.get("payload")
        if data is not None:
            idx = len(payloads)
            payloads.append(data)
        else:
            idx = -1
        header += struct.pack("<Bi", kind_map[rec["kind"]], idx) + rec["name"].encode("utf-8") + b"\0"
        if idx >= 0:
            header += hashlib.sha1(data).digest()
            header += struct.pack("<QBI", rec["size"], rec.get("flags", 0), rec.get("handler", 0))
            header += b"\0"
        header += struct.pack("<I", 0)
        if rec["kind"] == "res":
            header += struct.pack("<IQI", rec.get("res_type", 0x51A3C853), 0, 0)
        elif rec["kind"] == "chunk":
            header += bytes(24)
        elif rec["kind"] == "bundle":
            header += b"b\0" + struct.pack("<I", 0)
    struct.pack_into("<QI", header, 12, len(header), len(payloads))
    table = bytearray()
    at = 0
    for pb in payloads:
        table += struct.pack("<QQ", at, len(pb))
        at += len(pb)
    path.write_bytes(bytes(header) + bytes(table) + b"".join(payloads))


def find_csc():
    windir = os.environ.get("WINDIR")
    if not windir:
        return None
    p = Path(windir) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    return str(p) if p.exists() else None


class BaseOverlayTests(unittest.TestCase):
    @unittest.skipUnless(find_csc(), "Windows .NET Framework csc.exe required")
    def test_overlay_scan_and_cas_codecs_and_last_wins(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ebx_raw = b"EBX-RAW-DATA-123"
            res_zlib = b"RES-ZLIB-PAYLOAD-" * 10
            chunk_unit = b"ABC"
            chunk_lz4 = chunk_unit * 12  # 36 bytes, overlapping LZ4 match
            chunk_id = "1c979ce6-687c-ffc2-08e8-d790e059e23d"

            mod1 = td / "base1.fbmod"
            mod2 = td / "base2.fbmod"
            write_synthetic_fbmod(mod1, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": make_cas_raw(b"OLD-EBX-DATA-123"), "size": 16},
                {"kind": "ebx", "name": "gameplay/kits/ignored", "payload": make_cas_raw(b"HANDLER-SKIP-ME!"), "size": 16, "handler": 0x6CB624BF},
                {"kind": "res", "name": "animations/antanimations/levels/frontend/frontend_win32_antstate", "payload": make_cas_zlib(res_zlib), "size": len(res_zlib)},
                {"kind": "chunk", "name": chunk_id, "payload": make_cas_lz4_overlap(chunk_unit, 12), "size": len(chunk_lz4)},
            ])
            write_synthetic_fbmod(mod2, [
                {"kind": "ebx", "name": "gameplay/kits/ahuassault", "payload": make_cas_raw(ebx_raw), "size": len(ebx_raw)},
            ])

            driver = td / "Driver.cs"
            exe = td / "Driver.exe"
            driver.write_text(r'''
using System;
using System.Text;
using WeaponLink;
class Program {
    static void Check(bool ok, string msg) { if (!ok) throw new Exception(msg); }
    static int Main(string[] args) {
        var ov = FbmodOverlay.Scan(new[] { args[0], args[1] });
        Check(ov.IndexedMods == 2, "expected 2 mods");
        Check(ov.SourceFor("ebx", "gameplay/kits/ahuassault") == "base2.fbmod", "last mod must win");
        Check(Encoding.ASCII.GetString(ov.ReadEbx("gameplay/kits/ahuassault")) == "EBX-RAW-DATA-123", "ebx raw mismatch");
        Check(!ov.HasEbx("gameplay/kits/ignored"), "handler entry must be skipped");
        var res = Encoding.ASCII.GetString(ov.ReadRes("animations/antanimations/levels/frontend/frontend_win32_antstate"));
        Check(res.Length == 170 && res.StartsWith("RES-ZLIB-PAYLOAD-"), "res zlib mismatch");
        var chk = Encoding.ASCII.GetString(ov.ReadChunk(new Guid("1c979ce6-687c-ffc2-08e8-d790e059e23d")));
        Check(chk == new string('A', 0) + "ABCABCABCABCABCABCABCABCABCABCABCABC", "chunk lz4 overlap mismatch: " + chk);
        Console.WriteLine("OVERLAY_OK");
        return 0;
    }
}
''', encoding="utf-8")
            subprocess.run(
                [find_csc(), "-nologo", "-platform:x64", f"-out:{exe}", str(driver), str(SRC / "Binary.cs"), str(SRC / "Overlay.cs")],
                check=True,
                capture_output=True,
            )
            r = subprocess.run([str(exe), str(mod1), str(mod2)], check=True, capture_output=True, text=True)
            self.assertIn("OVERLAY_OK", r.stdout)

    def test_package7_blockset_multi_target_dedups_blobs(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            u1 = td / "u1"
            u2 = td / "u2"
            u1.mkdir()
            u2.mkdir()
            blob = b"SHARED-ANIM-BLOB"
            blob_key = hashlib.sha256(blob).hexdigest()
            (u1 / f"{blob_key}.blob").write_bytes(blob)
            (u2 / f"{blob_key}.blob").write_bytes(blob)

            name = "SP4_TEST"
            unit1 = b"PRO7" + struct.pack("<I", len(name)) + name.encode() + b"UNIT1"
            unit2 = b"PRO7" + struct.pack("<I", len(name)) + name.encode() + b"UNIT2"
            k1 = "11" * 32
            k2 = "22" * 32
            (u1 / f"{k1}.unit").write_bytes(unit1)
            (u2 / f"{k2}.unit").write_bytes(unit2)

            data = package7.blockset(u1, name, [k1], extra=[(u2, [k2])])
            head, _, body = data.partition(b"\0")
            self.assertIn(b"format=7", head)
            self.assertIn(b"abi=1", head)
            magic, count = struct.unpack_from("<4sI", body, 0)
            self.assertEqual(magic, b"BWL7")
            # 2 unique units + 1 deduplicated blob = 3 blocks total
            self.assertEqual(count, 3)

    @unittest.skipUnless(find_csc(), "Windows .NET Framework csc.exe required")
    def test_ebx_table_appends_after_unknown_trailing_array_type(self):
        # Construct a valid EBX with array[0] (4-byte refs) and trailing array[1] whose type (7)
        # is not declared in item=...; verify EbxTable.Apply + Save succeeds and preserves all headers.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            hdr = bytearray(64)
            struct.pack_into("<I", hdr, 0, 0x0FB2D1CE)
            # desc: 1 class descriptor (16B) + 1 instance range (classIdx=0, count=1 -> 4B), padded to 16B!
            desc = bytearray(16 + 4)
            struct.pack_into("<HH", desc, 16, 0, 1)
            while (len(hdr) + len(desc)) % 16 != 0:
                desc += b"\0"
            # array[0]: off=4, count=1, type=3 (4B ref, followed by 8B zero pad -> next array starts at off=16)
            # array[1]: off=20, count=2, type=7 (trailing unknown element size: 16B data + 12B zero pad)
            arr_desc = struct.pack("<III", 4, 1, 3) + struct.pack("<III", 20, 2, 7)
            meta = hdr + desc + arr_desc
            while len(meta) % 16 != 0:
                meta += b"\0"
            strings = bytearray(b"ok\0")
            while len(strings) % 16 != 0:
                strings += b"\0"
            objs = bytearray(16)
            body = bytearray(
                struct.pack("<I", 1) + struct.pack("<I", 1) + b"\0" * 8
                + struct.pack("<I", 2) + b"\x01" * 16 + b"\0" * 12
            )
            struct.pack_into("<I", meta, 4, len(meta))
            struct.pack_into("<I", meta, 8, len(strings) + len(objs) + len(body))
            struct.pack_into("<I", meta, 12, 0)
            struct.pack_into("<6H", meta, 16, 1, 0, 0, 1, 0, 0)
            struct.pack_into("<III", meta, 28, len(strings), 2, len(objs))
            ebx_path = td / "base.ebx"
            ebx_path.write_bytes(bytes(meta) + bytes(strings) + bytes(objs) + bytes(body))

            reg_path = td / "add.reg"
            item_hex = (b"\0" * 16).hex()
            arr_hex = (b"\x02" * 8).hex()
            reg_path.write_text(f"format=1\nname=T1\nitem=0,0,0,16,{item_hex};0/8/8/{arr_hex}\n", encoding="utf-8")

            driver = td / "EbxDriver.cs"
            exe = td / "EbxDriver.exe"
            driver.write_text(r'''
using System;
using System.IO;
using WeaponLink;
class Program {
    static int Main(string[] args) {
        var b = File.ReadAllBytes(args[0]);
        var e = EbxEntry.Parse(File.ReadAllBytes(args[1]));
        var t = new EbxTable(b);
        t.Apply(e);
        var outB = t.Save();
        int start = BitConverter.ToInt32(outB, 4);
        int imp = BitConverter.ToInt32(outB, 12);
        ushort rep = BitConverter.ToUInt16(outB, 16);
        ushort nc = BitConverter.ToUInt16(outB, 22);
        ushort nf = BitConverter.ToUInt16(outB, 24);
        ushort ns = BitConverter.ToUInt16(outB, 26);
        int nst = BitConverter.ToInt32(outB, 28);
        int na = BitConverter.ToInt32(outB, 32);
        int nb = BitConverter.ToInt32(outB, 36);
        int at = (64 + 32 * imp + ns + 16 * nf + 16 * nc + 4 * rep + 15) & ~15;
        int bodyStart = start + nst + nb;
        if (na != 3) throw new Exception("expected 3 arrays, got " + na);
        for (int i = 0; i < na; i++) {
            uint off = BitConverter.ToUInt32(outB, at + 12 * i);
            uint cnt = BitConverter.ToUInt32(outB, at + 12 * i + 4);
            if (off != 0 && BitConverter.ToUInt32(outB, bodyStart + (int)off - 4) != cnt)
                throw new Exception("bad array header " + i);
        }
        Console.WriteLine("EBX_OK " + outB.Length);
        return 0;
    }
}
''', encoding="utf-8")
            subprocess.run(
                [find_csc(), "-nologo", "-platform:x64", f"-out:{exe}", str(driver), str(SRC / "Binary.cs"), str(SRC / "Ebx.cs")],
                check=True,
                capture_output=True,
            )
            r = subprocess.run([str(exe), str(ebx_path), str(reg_path)], check=True, capture_output=True, text=True)
            self.assertIn("EBX_OK", r.stdout)

    @unittest.skipUnless(find_csc(), "Windows .NET Framework csc.exe required")
    def test_mvdb_merge_appends_dedups_and_preserves_headers(self):
        def h32(s: str) -> int:
            h = 5381
            for ch in s.encode("utf-8"):
                h = ((h * 33) ^ ch) & 0xFFFFFFFF
            return h

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            # Minimal valid BF1 MeshVariationDatabase EBX with 1 existing entry (1 material slot)
            mesh0 = bytes(range(32))
            mat0 = bytes(range(32, 64))
            mesh1 = bytes(range(64, 96))
            mat1 = bytes(range(96, 128))
            hdr = bytearray(64)
            struct.pack_into("<I", hdr, 0, 0x0FB2D1CE)
            imports = mesh0 + mat0
            # Class 0: MeshVariationDatabase (1 field: Entries at offset 0); each field=16B, class=16B!
            fields = struct.pack("<IHHII", h32("Entries"), 0x0041, 0, 0, 0)
            classes = struct.pack("<IIBBHH2x", h32("MeshVariationDatabase"), 0, 1, 16, 0, 16)
            insts = struct.pack("<HH", 0, 1)
            desc = fields + classes + insts
            while (len(hdr) + len(imports) + len(desc)) % 16 != 0:
                desc += b"\0"
            # array[0]: dummy empty; array[1]: Entries (1 row, 12B, type=10); array[2]: Materials (1 slot, 8B, type=11)
            arrs = (
                struct.pack("<III", 0, 0, 0)
                + struct.pack("<III", 4, 1, 10)
                + struct.pack("<III", 20, 1, 11)
            )
            meta = hdr + imports + desc + arrs
            while len(meta) % 16 != 0:
                meta += b"\0"
            strs = bytearray(16)
            objs = bytearray(16)  # exported=0 -> rootBase=0, Entries array index = 1 at offset 0
            struct.pack_into("<I", objs, 0, 1)
            body = bytearray(
                struct.pack("<I", 1) + struct.pack("<III", 0x80000000, 0x11223344, 2)
                + struct.pack("<I", 1) + struct.pack("<II", 0x80000001, 0)
                + b"\0" * 4
            )
            struct.pack_into("<I", meta, 4, len(meta))
            struct.pack_into("<I", meta, 8, len(strs) + len(objs) + len(body))
            struct.pack_into("<I", meta, 12, 2)
            struct.pack_into("<6H", meta, 16, 1, 0, 0, 1, 1, 0)
            struct.pack_into("<III", meta, 28, len(strs), 3, len(objs))
            ebx_path = td / "mvdb.ebx"
            ebx_path.write_bytes(bytes(meta) + bytes(strs) + bytes(objs) + bytes(body))

            # reg1 duplicates mesh0+0x11223344 (skipped) and adds mesh1+0x55667788 (appended)
            reg_path = td / "m1.reg"
            reg_path.write_text(
                f"format=1\nname=M1\n"
                f"entry={mesh0.hex()},11223344,{mat0.hex()}:0\n"
                f"entry={mesh1.hex()},55667788,{mat1.hex()}:{mat0.hex()}\n",
                encoding="utf-8",
            )
            driver = td / "MvdbDriver.cs"
            exe = td / "MvdbDriver.exe"
            driver.write_text(r'''
using System;
using System.IO;
using WeaponLink;
class Program {
    static int Main(string[] args) {
        var b = File.ReadAllBytes(args[0]);
        var e = MvdbEntry.Parse(File.ReadAllBytes(args[1]));
        var outB = MvdbTable.Merge(b, new[] { e });
        int start = BitConverter.ToInt32(outB, 4);
        int imp = BitConverter.ToInt32(outB, 12);
        ushort rep = BitConverter.ToUInt16(outB, 16);
        ushort nc = BitConverter.ToUInt16(outB, 22);
        ushort nf = BitConverter.ToUInt16(outB, 24);
        ushort ns = BitConverter.ToUInt16(outB, 26);
        int nst = BitConverter.ToInt32(outB, 28);
        int na = BitConverter.ToInt32(outB, 32);
        int nb = BitConverter.ToInt32(outB, 36);
        int at = (64 + 32 * imp + ns + 16 * nf + 16 * nc + 4 * rep + 15) & ~15;
        int bodyStart = start + nst + nb;
        if (imp != 4) throw new Exception("expected 4 imports, got " + imp);
        if (na != 4) throw new Exception("expected 4 arrays, got " + na);
        uint entriesCnt = BitConverter.ToUInt32(outB, at + 12 * 1 + 4);
        if (entriesCnt != 2) throw new Exception("expected 2 deduplicated entries, got " + entriesCnt);
        for (int i = 0; i < na; i++) {
            uint off = BitConverter.ToUInt32(outB, at + 12 * i);
            uint cnt = BitConverter.ToUInt32(outB, at + 12 * i + 4);
            if (off != 0 && BitConverter.ToUInt32(outB, bodyStart + (int)off - 4) != cnt)
                throw new Exception("bad array header " + i);
        }
        Console.WriteLine("MVDB_OK " + outB.Length);
        return 0;
    }
}
''', encoding="utf-8")
            subprocess.run(
                [find_csc(), "-nologo", "-platform:x64", f"-out:{exe}", str(driver), str(SRC / "Binary.cs"), str(SRC / "Mvdb.cs")],
                check=True,
                capture_output=True,
            )
            r = subprocess.run([str(exe), str(ebx_path), str(reg_path)], check=True, capture_output=True, text=True)
            self.assertIn("MVDB_OK", r.stdout)


if __name__ == "__main__":
    unittest.main()
