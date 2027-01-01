using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;

namespace WeaponLink {
/// <summary>
/// One mod's additions to a MeshVariationDatabase EBX table. Text, one instruction per line:
///   format=1
///   name=<sortKey>
///   entry=<meshImport64Hex>,<variationHashHex>[,<mat64Hex>:<matVar64Hex>...]
/// </summary>
public sealed class MvdbEntry {
    public sealed class MatSlot {
        public byte[] Material;
        public byte[] MaterialVariation; // null when zero / unset
    }
    public sealed class Row {
        public byte[] Mesh;
        public uint VariationHash;
        public List<MatSlot> Materials = new List<MatSlot>();
    }

    public string Name;
    public List<Row> Rows = new List<Row>();

    static byte[] ParseOptionalImport(string s) {
        s = s.Trim();
        if (s.Length == 0 || s == "0") return null;
        var b = Bin.Hex(s);
        Bin.Need(b.Length == 32, "mvdb import must be 32 bytes (64 hex chars)");
        return b;
    }

    public static MvdbEntry Parse(byte[] raw) {
        var e = new MvdbEntry();
        foreach (var line in Encoding.UTF8.GetString(raw).Split('\n')) {
            int i = line.IndexOf('=');
            if (i < 0 || line[0] == '#') continue;
            string k = line.Substring(0, i).Trim();
            string v = line.Substring(i + 1).TrimEnd('\r').Trim();
            if (k == "name") e.Name = v;
            else if (k == "format") Bin.Need(v == "1", "unsupported mvdb format " + v);
            else if (k == "entry") {
                var parts = v.Split(',');
                Bin.Need(parts.Length >= 2, "invalid mvdb entry line");
                var row = new Row {
                    Mesh = Bin.Hex(parts[0].Trim()),
                    VariationHash = Convert.ToUInt32(parts[1].Trim(), 16),
                };
                Bin.Need(row.Mesh.Length == 32, "mvdb mesh import must be 32 bytes");
                for (int j = 2; j < parts.Length; j++) {
                    var slotText = parts[j].Trim();
                    if (slotText.Length == 0) continue;
                    int colon = slotText.IndexOf(':');
                    if (colon < 0) {
                        row.Materials.Add(new MatSlot { Material = ParseOptionalImport(slotText), MaterialVariation = null });
                    } else {
                        row.Materials.Add(new MatSlot {
                            Material = ParseOptionalImport(slotText.Substring(0, colon)),
                            MaterialVariation = ParseOptionalImport(slotText.Substring(colon + 1)),
                        });
                    }
                }
                e.Rows.Add(row);
            } else {
                throw new InvalidDataException("bf1 weapon base: unknown mvdb field " + k);
            }
        }
        Bin.Need(!string.IsNullOrEmpty(e.Name) && e.Rows.Count > 0, "empty mvdb registration");
        return e;
    }
}

/// <summary>
/// Byte-level merger for BF1 MeshVariationDatabase EBX. Appends deduplicated Entries rows
/// (with their Materials sub-arrays) without altering any existing entry or RedirectEntries.
/// </summary>
public static class MvdbTable {
    struct Arr { public uint Off, Count, Type; }
    static uint R(byte[] b, int p) { return BitConverter.ToUInt32(b, p); }
    static ushort R2(byte[] b, int p) { return BitConverter.ToUInt16(b, p); }
    static void W(byte[] b, int p, uint v) { Buffer.BlockCopy(BitConverter.GetBytes(v), 0, b, p, 4); }
    static byte[] Sub(byte[] b, int p, int n) { var o = new byte[n]; Buffer.BlockCopy(b, p, o, 0, n); return o; }
    static int Pad(int n) { return (n + 15) & ~15; }
    static uint H32(string s) { uint h = 5381; foreach (byte c in Encoding.UTF8.GetBytes(s)) h = unchecked((h * 33) ^ c); return h; }

    static string KeyOf(byte[] mesh, uint variation) {
        return Convert.ToBase64String(mesh) + ":" + variation.ToString("x8");
    }

    public static byte[] Merge(byte[] x, IEnumerable<MvdbEntry> entries) {
        Bin.Need(R(x, 0) == 0x0fb2d1ce, "EBX version");
        int start = (int)R(x, 4), impCount = (int)R(x, 12);
        int rep = R2(x, 16), exported = R2(x, 18), nc = R2(x, 22), nf = R2(x, 24), ns = R2(x, 26);
        int nst = (int)R(x, 28), na = (int)R(x, 32), nb = (int)R(x, 36);
        Bin.Need(start + R(x, 8) == x.Length && rep > 0, "EBX size");

        var head = Sub(x, 0, 64);
        var imports = new List<byte[]>(impCount);
        var importIndex = new Dictionary<string, uint>(StringComparer.Ordinal);
        for (int i = 0; i < impCount; i++) {
            var im = Sub(x, 64 + 32 * i, 32);
            imports.Add(im);
            var bk = Convert.ToBase64String(im);
            if (!importIndex.ContainsKey(bk)) importIndex[bk] = (uint)i;
        }
        int d0 = 64 + 32 * impCount;
        int fieldAt = d0 + ns;
        int classAt = fieldAt + 16 * nf;
        int instAt = classAt + 16 * nc;
        int arrAt = (instAt + 4 * rep + 15) & ~15;
        var des = Sub(x, d0, arrAt - d0);

        var arr = new List<Arr>(na);
        for (int i = 0; i < na; i++)
            arr.Add(new Arr { Off = R(x, arrAt + 12 * i), Count = R(x, arrAt + 12 * i + 4), Type = R(x, arrAt + 12 * i + 8) });

        var str = Sub(x, start, nst);
        var obj = Sub(x, start + nst, nb);
        var body = Sub(x, start + nst + nb, x.Length - start - nst - nb);

        for (int i = 0; i < na; i++)
            if (arr[i].Off != 0) Bin.Need(R(body, (int)arr[i].Off - 4) == arr[i].Count, "mvdb array header " + i);

        // Locate MeshVariationDatabase root class & Entries array field offset (following '$' inheritance).
        int rootClassIdx = R2(x, instAt);
        uint hEntries = H32("Entries");
        uint hDollar = H32("$");
        int entriesFieldOff = FindFieldOffset(x, classAt, fieldAt, nc, nf, rootClassIdx, hEntries, hDollar, 0);
        Bin.Need(entriesFieldOff >= 0, "MeshVariationDatabase.Entries field not found");

        // BF1 EBX field offsets include an 8-byte DataContainer header bias:
        // exported root objects store a 16-byte instance GUID at objs[0..15] followed by
        // fields at objs[8 + fieldOffset] (so doff=8 maps to objs[16], doff=12 to objs[20]).
        int rootBase = (exported > 0 ? 8 : 0);
        int entriesArrIdx = (int)R(obj, rootBase + entriesFieldOff);
        Bin.Need(entriesArrIdx > 0 && entriesArrIdx < arr.Count, "invalid Entries array index");
        var entriesArr = arr[entriesArrIdx];
        Bin.Need(entriesArr.Off != 0, "null Entries array");

        // Infer existing Materials sub-array type ID and collect existing (mesh, variation) keys.
        var existingKeys = new HashSet<string>(StringComparer.Ordinal);
        uint matArrType = 0;
        for (uint i = 0; i < entriesArr.Count; i++) {
            int rowAt = (int)entriesArr.Off + (int)i * 12;
            uint meshPtr = R(body, rowAt);
            uint varHash = R(body, rowAt + 4);
            int matIdx = (int)R(body, rowAt + 8);
            if ((meshPtr & 0x80000000u) != 0) {
                int imIdx = (int)(meshPtr & 0x7fffffffu);
                if (imIdx < imports.Count) existingKeys.Add(KeyOf(imports[imIdx], varHash));
            }
            if (matIdx > 0 && matIdx < arr.Count && matArrType == 0)
                matArrType = arr[matIdx].Type;
        }
        Bin.Need(matArrType != 0, "could not infer MeshVariationDatabaseMaterial array type");

        Func<byte[], uint> getImportPtr = im => {
            if (im == null) return 0u;
            var bk = Convert.ToBase64String(im);
            uint idx;
            if (!importIndex.TryGetValue(bk, out idx)) {
                idx = (uint)imports.Count;
                imports.Add(im);
                importIndex[bk] = idx;
            }
            return 0x80000000u | idx;
        };

        var newRows = new List<byte[]>();
        var bodyList = new List<byte>(body);

        // Remember body layout: Entries array must grow in place (shifting any arrays with Off > entriesArr.Off).
        // Append new Materials sub-arrays FIRST at body end? No — if we shift later arrays when growing Entries,
        // wait: if we append Materials sub-arrays at body end AFTER growing Entries, we don't even have to relocate them!
        var pendingRows = new List<MvdbEntry.Row>();
        foreach (var e in entries) {
            foreach (var r in e.Rows) {
                var k = KeyOf(r.Mesh, r.VariationHash);
                if (existingKeys.Add(k)) pendingRows.Add(r);
            }
        }
        if (pendingRows.Count == 0) return x;

        // 1. Insert placeholder 12-byte rows into Entries array (updates offsets of any array located after Entries).
        int insertBytes = pendingRows.Count * 12;
        int end = (int)entriesArr.Off + (int)entriesArr.Count * 12;
        int nextOff = int.MaxValue;
        foreach (var z in arr) if (z.Off > entriesArr.Off && z.Off < nextOff) nextOff = (int)z.Off;
        int room = nextOff == int.MaxValue ? body.Length - end : nextOff - 4 - end;
        Bin.Need(room >= 0, "mvdb array overlap");
        for (int i = end; i < end + room; i++) Bin.Need(body[i] == 0, "mvdb array padding");
        int used = Math.Min(room, insertBytes);
        int grow = Pad(insertBytes - used);
        var grown = new byte[body.Length + grow];
        Buffer.BlockCopy(body, 0, grown, 0, end);
        Buffer.BlockCopy(body, end + room, grown, end + room + grow, body.Length - end - room);
        uint newCount = entriesArr.Count + (uint)pendingRows.Count;
        W(grown, (int)entriesArr.Off - 4, newCount);
        for (int i = 0; i < arr.Count; i++) {
            var z = arr[i];
            if (i == entriesArrIdx) z.Count = newCount;
            else if (z.Off > entriesArr.Off) z.Off += (uint)grow;
            arr[i] = z;
        }
        bodyList = new List<byte>(grown);
        while (bodyList.Count % 16 != 0) bodyList.Add(0);

        // 2. Append each new row's Materials sub-array at body end and fill the 12-byte entry row.
        for (int i = 0; i < pendingRows.Count; i++) {
            var row = pendingRows[i];
            uint matArrIdx = 0;
            if (row.Materials.Count > 0) {
                while (bodyList.Count % 16 != 0) bodyList.Add(0);
                int writeAt = bodyList.Count;
                bodyList.AddRange(BitConverter.GetBytes((uint)row.Materials.Count));
                foreach (var ms in row.Materials) {
                    bodyList.AddRange(BitConverter.GetBytes(getImportPtr(ms.Material)));
                    bodyList.AddRange(BitConverter.GetBytes(getImportPtr(ms.MaterialVariation)));
                }
                while (bodyList.Count % 16 != 0) bodyList.Add(0);
                matArrIdx = (uint)arr.Count;
                arr.Add(new Arr { Off = (uint)writeAt + 4, Count = (uint)row.Materials.Count, Type = matArrType });
            }
            int rowPos = end + i * 12;
            uint meshPtr = getImportPtr(row.Mesh);
            bodyList[rowPos] = (byte)meshPtr; bodyList[rowPos + 1] = (byte)(meshPtr >> 8); bodyList[rowPos + 2] = (byte)(meshPtr >> 16); bodyList[rowPos + 3] = (byte)(meshPtr >> 24);
            bodyList[rowPos + 4] = (byte)row.VariationHash; bodyList[rowPos + 5] = (byte)(row.VariationHash >> 8); bodyList[rowPos + 6] = (byte)(row.VariationHash >> 16); bodyList[rowPos + 7] = (byte)(row.VariationHash >> 24);
            bodyList[rowPos + 8] = (byte)matArrIdx; bodyList[rowPos + 9] = (byte)(matArrIdx >> 8); bodyList[rowPos + 10] = (byte)(matArrIdx >> 16); bodyList[rowPos + 11] = (byte)(matArrIdx >> 24);
        }

        // 3. Assemble final EBX with 16-byte aligned header and body.
        var headerOut = new List<byte>(head);
        foreach (var im in imports) headerOut.AddRange(im);
        headerOut.AddRange(des);
        foreach (var z in arr) {
            headerOut.AddRange(BitConverter.GetBytes(z.Off));
            headerOut.AddRange(BitConverter.GetBytes(z.Count));
            headerOut.AddRange(BitConverter.GetBytes(z.Type));
        }
        while (headerOut.Count % 16 != 0) headerOut.Add(0);
        while (bodyList.Count % 16 != 0) bodyList.Add(0);
        var hBytes = headerOut.ToArray();
        W(hBytes, 4, (uint)hBytes.Length);
        W(hBytes, 8, (uint)(str.Length + obj.Length + bodyList.Count));
        W(hBytes, 12, (uint)imports.Count);
        W(hBytes, 28, (uint)str.Length);
        W(hBytes, 32, (uint)arr.Count);
        W(hBytes, 36, (uint)obj.Length);
        var result = new byte[hBytes.Length + str.Length + obj.Length + bodyList.Count];
        Buffer.BlockCopy(hBytes, 0, result, 0, hBytes.Length);
        Buffer.BlockCopy(str, 0, result, hBytes.Length, str.Length);
        Buffer.BlockCopy(obj, 0, result, hBytes.Length + str.Length, obj.Length);
        var bo = bodyList.ToArray();
        Buffer.BlockCopy(bo, 0, result, hBytes.Length + str.Length + obj.Length, bo.Length);
        return result;
    }

    static int FindFieldOffset(byte[] x, int classAt, int fieldAt, int nc, int nf, int ci, uint targetHash, uint dollarHash, int depth) {
        if (ci < 0 || ci >= nc || depth > 32) return -1;
        uint first = R(x, classAt + ci * 16 + 4);
        int count = x[classAt + ci * 16 + 8];
        for (int s = 0; s < count; s++) {
            int f = (int)first + s;
            if (f >= nf) break;
            uint key = R(x, fieldAt + f * 16);
            if (key == targetHash) return (int)R(x, fieldAt + f * 16 + 8);
            if (key == dollarHash) {
                int parentCi = R2(x, fieldAt + f * 16 + 6);
                int r = FindFieldOffset(x, classAt, fieldAt, nc, nf, parentCi, targetHash, dollarHash, depth + 1);
                if (r >= 0) return r;
            }
        }
        return -1;
    }
}
}
