import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin" / "BF1WeaponBase"
TOOLS = PLUGIN / "tools"
SRC = PLUGIN / "src"

sys.path.insert(0, str(TOOLS))
import split_mod

F = 0x80002


def _p32be(v: int) -> bytes:
    return struct.pack(">I", v)


def _build_refl() -> bytes:
    """Build a minimal valid GD.REFLb containing Guid, DataRef, and IndexChooserControllerAsset."""
    # Each type block: 32B header + N*32B field descriptors + string table (leading \0 + names)
    def make_type(tid: int, elem_size: int, name: str, fields: list[tuple[str, int, int, int, int]]) -> bytes:
        # fields: (fname, v0, off, v4, target_rel_off)
        st = bytearray(b"\0" + name.encode("ascii") + b"\0")
        fbytes = bytearray()
        for fname, v0, foff, v4, v7 in fields:
            noff = len(st)
            st += fname.encode("ascii") + b"\0"
            fbytes += struct.pack(">8I", v0, 0, foff, noff, v4, 0, 0, v7)
        z = 32 + len(fbytes)
        hdr = struct.pack(">8I", 0, 0, elem_size, 0, z, 0, 0, tid)
        return hdr + bytes(fbytes) + bytes(st)

    # First reserve offsets after GD.REFLb header (16 + 12 + 3*8 = 52 -> relative to rf+16 = 36)
    off_guid = 36
    t_guid = make_type(0x10, 16, "Guid", [])
    off_dataref = off_guid + len(t_guid)
    t_dataref = make_type(0x12, 8, "DataRef", [])
    off_chooser = off_dataref + len(t_dataref)
    t_chooser = make_type(0x0B2447BD, 72, "IndexChooserControllerAsset", [
        ("ChoiceAssetList", 0x10, 0, 0x10001, off_guid),
        ("__guid", 0x10, 40, 0x10000, off_guid),
        ("__base", 0x12, 32, 0x10000, off_dataref),
    ])
    body = t_guid + t_dataref + t_chooser
    table = struct.pack(">II", off_guid, 0x10) + struct.pack(">II", off_dataref, 0x12) + struct.pack(">II", off_chooser, 0x0B2447BD)
    rf_hdr = bytearray(b"GD.REFLb" + struct.pack(">II", 0, 0))
    rf_hdr += struct.pack(">III", 0, 3, 0)
    rf = rf_hdr + table + body
    while len(rf) % 8:
        rf += b"\0"
    struct.pack_into(">I", rf, 8, len(rf))
    return bytes(rf)


def _make_chooser_rec(own_id: int, choices: list[int], base_choices: list[int] | None = None) -> bytes:
    """Build a synthetic IndexChooserControllerAsset GD.DATAb record with a ChoiceAssetList vector."""
    # Fixed data up to 16 + 48 + 48 = 112:
    # 0..15: GD.DATAb header (magic, size, rel)
    # 16..47: metadata (tid at 36)
    # 48..63: ChoiceAssetList vector header (cnt, cap, 0, ptr-16)
    # 64..79: padding
    # 80..87: __base DataRef (0, 0)
    # 88..103: __guid (own_id, 0, 0, 0)
    # 104..111: padding
    # 112..: ChoiceAssetList elements (16B each)
    hdr = bytearray(112)
    hdr[0:8] = b"GD.DATAb"
    struct.pack_into(">I", hdr, 36, 0x0B2447BD)
    struct.pack_into(">I", hdr, 88, own_id)
    vec_start = len(hdr)
    vec_data = bytearray()
    for cid in choices:
        vec_data += struct.pack(">IIII", cid, 0, 0, 0)
    if choices:
        struct.pack_into(">IIII", hdr, 48, len(choices), len(choices), 0, vec_start - 16)
        fixes = [40]
    else:
        fixes = []
    rel = len(hdr) + len(vec_data)
    reloc = struct.pack(">I", len(fixes)) + b"".join(struct.pack(">I", x) for x in fixes)
    rec = bytearray(hdr + vec_data + reloc)
    struct.pack_into(">I", rec, 8, len(rec))
    struct.pack_into(">I", rec, 12, rel)
    return bytes(rec)


def _make_bank(rf: bytes, records: list[bytes], exports: dict[bytes, int]) -> bytes:
    cap = 64
    head_len = 60 + 20 * len(exports) + 12 * cap
    h = bytearray(60)
    struct.pack_into(">I", h, 0, 3)
    struct.pack_into(">I", h, 4, head_len - 4)
    struct.pack_into(">I", h, 8, 3)
    struct.pack_into(">I", h, 12, len(records) + 1)
    struct.pack_into(">I", h, 16, 100)
    struct.pack_into(">I", h, 20, 10000)
    struct.pack_into(">I", h, 28, 1)
    struct.pack_into(">I", h, 48, 0)
    struct.pack_into(">I", h, 52, cap)
    struct.pack_into(">I", h, 56, 20 * len(exports))

    exp_b = bytearray()
    for g, tid in exports.items():
        exp_b += g + struct.pack("<I", tid)
    buckets = bytearray()
    for j in range(cap):
        if j == 63 or j > 0:
            buckets += b"\xff" * 12
        else:
            buckets += _p32be(j + 1) + b"\0" * 8
    strm_hdr = bytearray(b"GD.STRMb" + struct.pack(">II", 0, 65536))
    strm = strm_hdr + rf + b"".join(records)
    struct.pack_into(">I", strm, 8, len(strm))
    return bytes(h + exp_b + buckets + strm)


def _find_csc():
    windir = os.environ.get("WINDIR")
    if not windir:
        return None
    p = Path(windir) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    return str(p) if p.exists() else None


class AntDiffTests(unittest.TestCase):
    @unittest.skipUnless(_find_csc(), "Windows .NET Framework csc.exe required")
    def test_format8_three_way_diff_and_merge(self):
        rf = _build_refl()
        g_stock = bytes([1]) * 16
        g_a = bytes([2]) * 16
        g_b = bytes([3]) * 16

        # Vanilla: 2 records (0x80002 chooser with [0x80003, 0x80003], 0x80003 target)
        v_bank = _make_bank(rf, [
            _make_chooser_rec(F + 0, [F + 1, F + 1]),
            _make_chooser_rec(F + 1, []),
        ], {g_stock: F + 0})

        # Mod A: appends 0x80004 (new record) to 0x80002, adds export g_a -> 0x80004
        a_bank = _make_bank(rf, [
            _make_chooser_rec(F + 0, [F + 1, F + 1, F + 2]),
            _make_chooser_rec(F + 1, []),
            _make_chooser_rec(F + 2, [F + 2]),
        ], {g_stock: F + 0, g_a: F + 2})

        # Mod B: replaces slot 1 in 0x80002 with 0x80004 (new record) AND appends 0x80005, adds export g_b -> 0x80005
        b_bank = _make_bank(rf, [
            _make_chooser_rec(F + 0, [F + 1, F + 2, F + 3]),
            _make_chooser_rec(F + 1, []),
            _make_chooser_rec(F + 2, []),
            _make_chooser_rec(F + 3, [F + 2]),
        ], {g_stock: F + 0, g_b: F + 3})

        da, sa = split_mod.diff_ant_bank(v_bank, a_bank, "ModA")
        db, sb = split_mod.diff_ant_bank(v_bank, b_bank, "ModB")
        self.assertIsNotNone(da)
        self.assertIsNotNone(db)
        self.assertEqual(sa["mod_stock_mode1"], 1)
        self.assertEqual(sb["mod_stock_mode1"], 1)
        self.assertEqual(sa["unmapped_ref_hits"], 0)
        self.assertEqual(sb["unmapped_ref_hits"], 0)

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "v.bin").write_bytes(v_bank)
            (td / "a.bwl8").write_bytes(da)
            (td / "b.bwl8").write_bytes(db)
            drv = td / "TestAnt.cs"
            exe = td / "TestAnt.exe"
            drv.write_text(r'''
using System;
using System.IO;
using WeaponLink;
class Program {
    static int Main(string[] args) {
        var v = File.ReadAllBytes(args[0]);
        var a = Input.Load(File.ReadAllBytes(args[1]));
        var b = Input.Load(File.ReadAllBytes(args[2]));
        var merged = Input.Merge(v, new[] { b, a }, false, k => new byte[0]);
        File.WriteAllBytes(args[3], merged);
        Console.WriteLine("ANTDIFF_OK");
        return 0;
    }
}
''', encoding="utf-8")
            subprocess.run(
                [_find_csc(), "-nologo", "-platform:x64", f"-out:{exe}", str(drv),
                 str(SRC / "Binary.cs"), str(SRC / "Combine.cs"), str(SRC / "Object.cs"), str(SRC / "AntDiff.cs")],
                check=True, capture_output=True,
            )
            out = td / "out.bin"
            r = subprocess.run([str(exe), str(td / "v.bin"), str(td / "a.bwl8"), str(td / "b.bwl8"), str(out)],
                               check=True, capture_output=True, text=True)
            self.assertIn("ANTDIFF_OK", r.stdout)

            m = out.read_bytes()
            m_exp, _, _, m_spans = split_mod._parse_ant_bank(m)
            # Vanilla 2 + ModA 1 + ModB 2 = 5 records
            self.assertEqual(len(m_spans), 5)
            # Exports: g_stock, g_a -> F+2, g_b -> F+4
            self.assertEqual(m_exp[g_a], F + 2)
            self.assertEqual(m_exp[g_b], F + 4)
            # Merged chooser 0x80002: [F+1, F+3 (ModB slot1 relocated!), F+2 (ModA append), F+4 (ModB append relocated!)]
            p0, z0 = m_spans[0]
            r0 = m[p0:p0 + z0]
            cnt = struct.unpack_from(">I", r0, 48)[0]
            ptr = 16 + struct.unpack_from(">I", r0, 60)[0]
            ids = [struct.unpack_from(">I", r0, ptr + 16 * i)[0] for i in range(cnt)]
            self.assertEqual(ids, [F + 1, F + 3, F + 2, F + 4])
            # Self-reference inside ModA added record (F+2) stayed F+2; ModB record F+4 references F+3
            p2, z2 = m_spans[2]
            self.assertEqual(struct.unpack_from(">I", m[p2:p2 + z2], 88)[0], F + 2)
            p4, z4 = m_spans[4]
            self.assertEqual(struct.unpack_from(">I", m[p4:p4 + z4], 88)[0], F + 4)
            ptr4 = 16 + struct.unpack_from(">I", m[p4:p4 + z4], 60)[0]
            self.assertEqual(struct.unpack_from(">I", m[p4:p4 + z4], ptr4)[0], F + 3)

    @unittest.skipUnless(_find_csc(), "Windows .NET Framework csc.exe required")
    def test_format8_new_refl_superset_merge(self):
        rf_base = _build_refl()
        # Append a synthetic 4th type ("FrameAnimationAsset") to a superset GD.REFLb.
        # Keep existing type offsets valid by expanding the header table? Easiest: rebuild with extra type.
        def build_refl_with_extra():
            def make_type(tid, elem_size, name, fields):
                st = bytearray(b"\0" + name.encode("ascii") + b"\0")
                fb = bytearray()
                for fname, v0, foff, v4, v7 in fields:
                    noff = len(st)
                    st += fname.encode("ascii") + b"\0"
                    fb += struct.pack(">8I", v0, 0, foff, noff, v4, 0, 0, v7)
                z = 32 + len(fb)
                return struct.pack(">8I", 0, 0, elem_size, 0, z, 0, 0, tid) + bytes(fb) + bytes(st)
            off_guid = 44  # 12 + 4*8
            t_guid = make_type(0x10, 16, "Guid", [])
            off_dr = off_guid + len(t_guid)
            t_dr = make_type(0x12, 8, "DataRef", [])
            off_ch = off_dr + len(t_dr)
            t_ch = make_type(0x0B2447BD, 72, "IndexChooserControllerAsset", [
                ("ChoiceAssetList", 0x10, 0, 0x10001, off_guid),
                ("__guid", 0x10, 40, 0x10000, off_guid),
                ("__base", 0x12, 32, 0x10000, off_dr),
            ])
            off_ex = off_ch + len(t_ch)
            t_ex = make_type(0x13FC15F6, 16, "FrameAnimationAsset", [])
            body = t_guid + t_dr + t_ch + t_ex
            table = (struct.pack(">II", off_guid, 0x10) + struct.pack(">II", off_dr, 0x12)
                     + struct.pack(">II", off_ch, 0x0B2447BD) + struct.pack(">II", off_ex, 0x13FC15F6))
            rf = bytearray(b"GD.REFLb" + struct.pack(">IIIII", 0, 0, 0, 4, 0) + table + body)
            while len(rf) % 8:
                rf += b"\0"
            struct.pack_into(">I", rf, 8, len(rf))
            return bytes(rf)

        rf_sup = build_refl_with_extra()
        g_stock = bytes([1]) * 16
        v_bank = _make_bank(rf_base, [_make_chooser_rec(F + 0, [])], {g_stock: F + 0})
        a_bank = _make_bank(rf_sup, [_make_chooser_rec(F + 0, []), _make_chooser_rec(F + 1, [])], {g_stock: F + 0})
        da, sa = split_mod.diff_ant_bank(v_bank, a_bank, "ModSup")
        self.assertEqual(sa["refl_added_types"], ["FrameAnimationAsset"])

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "v.bin").write_bytes(v_bank)
            (td / "a.bwl8").write_bytes(da)
            drv = td / "TestRefl.cs"
            exe = td / "TestRefl.exe"
            drv.write_text(r'''
using System;
using System.IO;
using WeaponLink;
class Program {
    static int Main(string[] args) {
        var v = File.ReadAllBytes(args[0]);
        var a = Input.Load(File.ReadAllBytes(args[1]));
        var merged = Input.Merge(v, new[] { a }, false, k => new byte[0]);
        File.WriteAllBytes(args[2], merged);
        return 0;
    }
}
''', encoding="utf-8")
            subprocess.run(
                [_find_csc(), "-nologo", "-platform:x64", f"-out:{exe}", str(drv),
                 str(SRC / "Binary.cs"), str(SRC / "Combine.cs"), str(SRC / "Object.cs"), str(SRC / "AntDiff.cs")],
                check=True, capture_output=True,
            )
            out = td / "out.bin"
            subprocess.run([str(exe), str(td / "v.bin"), str(td / "a.bwl8"), str(out)], check=True, capture_output=True)
            m = out.read_bytes()
            _, m_rf, m_rfsz, m_spans = split_mod._parse_ant_bank(m)
            self.assertEqual(len(m_spans), 2)
            self.assertEqual(m_rfsz, len(rf_sup))
            self.assertEqual(m[m_rf:m_rf + m_rfsz], rf_sup)


if __name__ == "__main__":
    unittest.main()
