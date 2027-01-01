using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Text;

namespace WeaponLink {
/// <summary>
/// Generic binary three-way delta for BF1 level ANT banks (format=8, abi=1).
/// Carries added GD.DATAb records, added Export GUIDs, and stock record deltas
/// (mode 0 full override or mode 1 vector in-place/append delta) so multiple
/// full-replacement mods can merge on top of vanilla or U7 banks without needing
/// weapon.reg decompilation. Pure .NET BCL (no Frosty dependencies).
/// </summary>
public sealed class AntDiff {
    const uint F = 0x80002;
    const uint Magic = 0x384C5742; // "BWL8"

    public sealed class RecordDelta {
        public int[] Relocs;
        public byte[] Data;
    }
    public sealed class ElemPatch {
        public uint Slot; // unused for appends
        public byte[] Data;
        public int[] Relocs;
    }
    public sealed class StockEdit {
        public uint StockIdx;
        public byte Mode; // 0 = full record override, 1 = vector delta
        public RecordDelta Full;
        public int FieldOff;
        public int ElemSize;
        public uint BaseCount;
        public List<ElemPatch> InPlace = new List<ElemPatch>();
        public List<ElemPatch> Appends = new List<ElemPatch>();
    }
    public sealed class ExportEntry {
        public byte[] Guid;
        public uint Target; // >= Unit.Local -> relocated to assignedBase + (target - Unit.Local)
    }

    public string Name;
    public uint BaseRecordCount;
    public List<ExportEntry> Exports = new List<ExportEntry>();
    public List<StockEdit> ModStocks = new List<StockEdit>();
    public List<RecordDelta> Added = new List<RecordDelta>();
    public byte[] NewRefl; // optional trailing GD.REFLb superset (e.g. FrameAnimationAsset on mp_giant/alps/blitz/london)

    static int[] ReadInts(BinaryReader r, int n) {
        Bin.Need(n >= 0 && n <= (1 << 22), "ant diff reloc count");
        var arr = new int[n];
        for (int i = 0; i < n; i++) arr[i] = r.ReadInt32();
        return arr;
    }

    public static AntDiff Parse(string name, byte[] source, int start) {
        Bin.Need(start + 4 <= source.Length, "short format=8 payload");
        Bin.Need(BitConverter.ToUInt32(source, start) == Magic, "unsupported BWL8 header");
        var diff = new AntDiff { Name = name };
        using (var ms = new MemoryStream(source, start + 4, source.Length - start - 4, false))
        using (var z = new DeflateStream(ms, CompressionMode.Decompress))
        using (var r = new BinaryReader(z)) {
            diff.BaseRecordCount = r.ReadUInt32();
            uint addedCount = r.ReadUInt32();
            uint exportCount = r.ReadUInt32();
            uint modCount = r.ReadUInt32();
            Bin.Need(addedCount <= (1 << 20) && exportCount <= (1 << 20) && modCount <= (1 << 20), "ant diff bounds");

            for (uint i = 0; i < exportCount; i++) {
                var guid = r.ReadBytes(16);
                Bin.Need(guid.Length == 16, "truncated export guid");
                diff.Exports.Add(new ExportEntry { Guid = guid, Target = r.ReadUInt32() });
            }
            for (uint i = 0; i < modCount; i++) {
                var se = new StockEdit {
                    StockIdx = r.ReadUInt32(),
                    Mode = r.ReadByte(),
                };
                if (se.Mode == 0) {
                    int rc = r.ReadInt32();
                    var relocs = ReadInts(r, rc);
                    int len = r.ReadInt32();
                    Bin.Need(len >= 48 && len <= (1 << 28), "bad stock override length");
                    var data = r.ReadBytes(len);
                    Bin.Need(data.Length == len, "truncated stock override");
                    se.Full = new RecordDelta { Relocs = relocs, Data = data };
                } else if (se.Mode == 1) {
                    se.FieldOff = r.ReadInt32();
                    se.ElemSize = r.ReadInt32();
                    se.BaseCount = r.ReadUInt32();
                    Bin.Need(se.FieldOff >= 48 && se.ElemSize > 0 && se.ElemSize <= 1024, "bad vector delta header");
                    int ipCnt = r.ReadInt32();
                    Bin.Need(ipCnt >= 0 && ipCnt <= (1 << 20), "bad in-place count");
                    for (int j = 0; j < ipCnt; j++) {
                        uint slot = r.ReadUInt32();
                        var elem = r.ReadBytes(se.ElemSize);
                        Bin.Need(elem.Length == se.ElemSize, "truncated in-place elem");
                        int rc = r.ReadInt32();
                        se.InPlace.Add(new ElemPatch { Slot = slot, Data = elem, Relocs = ReadInts(r, rc) });
                    }
                    int apCnt = r.ReadInt32();
                    Bin.Need(apCnt >= 0 && apCnt <= (1 << 20), "bad append count");
                    for (int j = 0; j < apCnt; j++) {
                        var elem = r.ReadBytes(se.ElemSize);
                        Bin.Need(elem.Length == se.ElemSize, "truncated append elem");
                        int rc = r.ReadInt32();
                        se.Appends.Add(new ElemPatch { Data = elem, Relocs = ReadInts(r, rc) });
                    }
                } else {
                    throw new InvalidDataException("bf1 weapon base: unknown ant diff mode " + se.Mode);
                }
                diff.ModStocks.Add(se);
            }
            for (uint i = 0; i < addedCount; i++) {
                int rc = r.ReadInt32();
                var relocs = ReadInts(r, rc);
                int len = r.ReadInt32();
                Bin.Need(len >= 48 && len <= (1 << 28), "bad added record length");
                var data = r.ReadBytes(len);
                Bin.Need(data.Length == len, "truncated added record");
                diff.Added.Add(new RecordDelta { Relocs = relocs, Data = data });
            }
            var tailLen = new byte[4];
            int got = 0;
            while (got < 4) {
                int n = z.Read(tailLen, got, 4 - got);
                if (n == 0) break;
                got += n;
            }
            if (got > 0) {
                Bin.Need(got == 4, "truncated refl length");
                int reflLen = BitConverter.ToInt32(tailLen, 0);
                Bin.Need(reflLen >= 28 && reflLen <= (1 << 26), "bad refl length");
                var refl = r.ReadBytes(reflLen);
                Bin.Need(refl.Length == reflLen, "truncated NewRefl");
                Bin.Need(Encoding.ASCII.GetString(refl, 0, 8) == "GD.REFLb" && Bin.U(refl, 8) == (uint)reflLen, "invalid NewRefl header");
                diff.NewRefl = refl;
            }
        }
        return diff;
    }

    static byte[] Relocate(byte[] src, int[] relocs, uint assignedBase, uint addedCount, string label) {
        var b = (byte[])src.Clone();
        foreach (int off in relocs) {
            Bin.Need(off >= 0 && off + 4 <= b.Length, label + ": bad reloc offset " + off);
            uint v = Bin.U(b, off);
            Bin.Need(v >= Unit.Local && (v - Unit.Local) < addedCount, label + ": bad reloc value 0x" + v.ToString("x"));
            Bin.P(b, off, assignedBase + (v - Unit.Local));
        }
        return b;
    }

    static bool BytesEqual(byte[] a, byte[] b) {
        if (a.Length != b.Length) return false;
        for (int i = 0; i < a.Length; i++) if (a[i] != b[i]) return false;
        return true;
    }

    static byte[] ApplyVectorDelta(byte[] stockRec, int fieldOff, int elemSize,
                                   Dictionary<uint, byte[]> inPlace, List<byte[]> appends, string label) {
        int rel = checked((int)Bin.U(stockRec, 12));
        int fixCount = checked((int)Bin.U(stockRec, rel));
        Bin.Need(fieldOff >= 48 && fieldOff + 16 <= rel && rel + 4 + 4 * fixCount == stockRec.Length, label + ": bad vector header");
        int curCount = checked((int)Bin.U(stockRec, fieldOff));
        int oldPtr = 16 + (int)Bin.U(stockRec, fieldOff + 12);
        Bin.Need(curCount == Bin.U(stockRec, fieldOff + 4) && Bin.U(stockRec, fieldOff + 8) == 0, label + ": unsupported vector layout");
        Bin.Need(curCount == 0 || (oldPtr >= 48 && oldPtr + (long)curCount * elemSize <= rel), label + ": vector bounds");

        // Fast path: in-place edits only (no length change)
        if (appends.Count == 0) {
            var copy = (byte[])stockRec.Clone();
            foreach (var kv in inPlace) {
                Bin.Need((int)kv.Key < curCount, label + ": in-place slot out of range " + kv.Key);
                Buffer.BlockCopy(kv.Value, 0, copy, oldPtr + (int)kv.Key * elemSize, elemSize);
            }
            return copy;
        }

        var fix = new List<uint>(fixCount);
        for (int i = 0; i < fixCount; i++) fix.Add(Bin.U(stockRec, rel + 4 + 4 * i));
        uint slot = (uint)(fieldOff + 8 - 16);
        if (curCount == 0 && !fix.Contains(slot)) { fix.Add(slot); fix.Sort(); }

        int newCount = checked(curCount + appends.Count);
        bool atEnd = (curCount > 0 && oldPtr + curCount * elemSize == rel);
        int start = atEnd ? oldPtr : ((rel + 7) & ~7);
        int newDataEnd = checked(start + newCount * elemSize);
        int newRel = (newDataEnd + 7) & ~7;
        var outB = new byte[newRel + 4 + fix.Count * 4];
        Buffer.BlockCopy(stockRec, 0, outB, 0, atEnd ? oldPtr : rel);
        if (!atEnd && curCount > 0)
            Buffer.BlockCopy(stockRec, oldPtr, outB, start, curCount * elemSize);
        else if (atEnd && curCount > 0)
            Buffer.BlockCopy(stockRec, oldPtr, outB, start, curCount * elemSize);

        foreach (var kv in inPlace) {
            Bin.Need((int)kv.Key < curCount, label + ": in-place slot out of range " + kv.Key);
            Buffer.BlockCopy(kv.Value, 0, outB, start + (int)kv.Key * elemSize, elemSize);
        }
        for (int i = 0; i < appends.Count; i++) {
            Buffer.BlockCopy(appends[i], 0, outB, start + (curCount + i) * elemSize, elemSize);
        }

        Bin.P(outB, fieldOff, (uint)newCount);
        Bin.P(outB, fieldOff + 4, (uint)newCount);
        Bin.P(outB, fieldOff + 8, 0);
        Bin.P(outB, fieldOff + 12, (uint)(start - 16));
        Bin.P(outB, 8, (uint)outB.Length);
        Bin.P(outB, 12, (uint)newRel);
        Bin.P(outB, newRel, (uint)fix.Count);
        for (int i = 0; i < fix.Count; i++) Bin.P(outB, newRel + 4 + 4 * i, fix[i]);
        return outB;
    }

    public static byte[] Merge(byte[] d, IList<AntDiff> diffs) {
        if (diffs == null || diffs.Count == 0) return d;
        Bin.Need(Bin.U(d, 0) == 3 && Bin.U(d, 8) == 3, "not a level ANT bank");
        int st = (int)Bin.U(d, 4) + 4;
        Bin.Need(Bin.U(d, st + 8) == d.Length - st, "stream size");
        int tabEnd = 60 + (int)Bin.U(d, 56);
        var keys = new Dictionary<byte[], uint>(new Bin.KeyEq());
        for (int p = 60; p < tabEnd; p += 20) {
            var k = new byte[16];
            Buffer.BlockCopy(d, p, k, 0, 16);
            keys.Add(k, BitConverter.ToUInt32(d, p + 16));
        }
        var pos = new List<int>();
        int rf = st + 16;
        for (int p = rf + (int)Bin.U(d, rf + 8); p < d.Length; p += (int)Bin.U(d, p + 8))
            pos.Add(p);
        Bin.Need(pos.Count + 1 == Bin.U(d, 12), "record count");

        uint curEnd = F + (uint)pos.Count;
        uint low = Bin.U(d, 48);
        var ordered = diffs.OrderBy(x => x.Name, StringComparer.Ordinal).ToList();
        var bases = new uint[ordered.Count];
        uint next = curEnd;

        var added = new List<byte[]>();
        var editsByIdx = new Dictionary<uint, List<Tuple<AntDiff, uint, StockEdit>>>();
        byte[] newRefl = null;
        string newReflOwner = null;

        for (int i = 0; i < ordered.Count; i++) {
            var df = ordered[i];
            if (df.NewRefl != null) {
                if (newRefl == null) { newRefl = df.NewRefl; newReflOwner = df.Name; }
                else Bin.Need(BytesEqual(newRefl, df.NewRefl), "conflicting GD.REFLb updates (" + newReflOwner + " vs " + df.Name + ")");
            }
            Bin.Need((uint)pos.Count >= df.BaseRecordCount, df.Name + ": bank has fewer records than diff base (" + pos.Count + " < " + df.BaseRecordCount + ")");
            Bin.Need(next + (uint)df.Added.Count < Unit.Local, df.Name + ": record space exhausted");
            uint ab = next;
            bases[i] = ab;
            next += (uint)df.Added.Count;

            foreach (var rec in df.Added) {
                added.Add(Relocate(rec.Data, rec.Relocs, ab, (uint)df.Added.Count, df.Name));
            }
            foreach (var ex in df.Exports) {
                uint target = ex.Target >= Unit.Local ? ab + (ex.Target - Unit.Local) : ex.Target;
                uint existing;
                if (keys.TryGetValue(ex.Guid, out existing)) {
                    Bin.Need(existing == target, df.Name + ": conflicting export GUID");
                } else {
                    keys.Add(ex.Guid, target);
                }
            }
            foreach (var se in df.ModStocks) {
                Bin.Need(se.StockIdx < (uint)pos.Count, df.Name + ": stock index out of range " + se.StockIdx);
                List<Tuple<AntDiff, uint, StockEdit>> lst;
                if (!editsByIdx.TryGetValue(se.StockIdx, out lst)) {
                    lst = new List<Tuple<AntDiff, uint, StockEdit>>();
                    editsByIdx.Add(se.StockIdx, lst);
                }
                lst.Add(Tuple.Create(df, ab, se));
            }
        }

        var edits = new SortedDictionary<uint, byte[]>();
        foreach (var kv in editsByIdx) {
            uint stockIdx = kv.Key;
            var lst = kv.Value;
            int p = pos[(int)stockIdx];
            int origLen = (int)Bin.U(d, p + 8);
            var origRec = new byte[origLen];
            Buffer.BlockCopy(d, p, origRec, 0, origLen);

            if (lst.Count == 1 && lst[0].Item3.Mode == 0) {
                var df = lst[0].Item1;
                var ab = lst[0].Item2;
                var se = lst[0].Item3;
                edits[stockIdx] = Relocate(se.Full.Data, se.Full.Relocs, ab, (uint)df.Added.Count, df.Name + ":0x" + (F + stockIdx).ToString("x"));
                continue;
            }
            // All mods touching this stock record must use mode 1 on the same (FieldOff, ElemSize).
            for (int j = 0; j < lst.Count; j++) {
                var se = lst[j].Item3;
                if (se.Mode != 1) {
                    var names = string.Join(", ", lst.Select(x => x.Item1.Name));
                    throw new InvalidDataException("bf1 weapon base: conflicting full override on stock record 0x" + (F + stockIdx).ToString("x") + " by " + names);
                }
            }
            int fieldOff = lst[0].Item3.FieldOff;
            int elemSize = lst[0].Item3.ElemSize;
            var inPlace = new Dictionary<uint, byte[]>();
            var inPlaceOwner = new Dictionary<uint, string>();
            var appends = new List<byte[]>();
            foreach (var item in lst) {
                var df = item.Item1;
                var ab = item.Item2;
                var se = item.Item3;
                Bin.Need(se.FieldOff == fieldOff && se.ElemSize == elemSize,
                    "conflicting vector fields on stock record 0x" + (F + stockIdx).ToString("x"));
                foreach (var ip in se.InPlace) {
                    var elem = Relocate(ip.Data, ip.Relocs, ab, (uint)df.Added.Count, df.Name + ":ip");
                    byte[] prev;
                    if (inPlace.TryGetValue(ip.Slot, out prev)) {
                        Bin.Need(BytesEqual(prev, elem),
                            "conflicting slot " + ip.Slot + " on stock record 0x" + (F + stockIdx).ToString("x") + " (" + inPlaceOwner[ip.Slot] + " vs " + df.Name + ")");
                    } else {
                        inPlace[ip.Slot] = elem;
                        inPlaceOwner[ip.Slot] = df.Name;
                    }
                }
                foreach (var ap in se.Appends) {
                    appends.Add(Relocate(ap.Data, ap.Relocs, ab, (uint)df.Added.Count, df.Name + ":ap"));
                }
            }
            edits[stockIdx] = ApplyVectorDelta(origRec, fieldOff, elemSize, inPlace, appends, "stock 0x" + (F + stockIdx).ToString("x"));
        }

        int addBytes = added.Sum(x => x.Length);
        int grow = edits.Sum(x => x.Value.Length - (int)Bin.U(d, pos[(int)x.Key] + 8));
        int n = added.Count;
        int links = 0;
        foreach (var r in added) {
            int e = (int)Bin.U(r, 12);
            for (int o = 48; o + 4 <= e; o += 4) {
                uint v = Bin.U(r, o);
                if (v >= F && v < next) links++;
            }
        }
        foreach (var kv in edits) {
            var r = kv.Value;
            int e = (int)Bin.U(r, 12);
            for (int o = 48; o + 4 <= e; o += 4) {
                uint v = Bin.U(r, o);
                if (v >= curEnd && v < next) links++;
            }
        }

        int rfSz = (int)Bin.U(d, rf + 8);
        int reflGrow = newRefl != null ? (newRefl.Length - rfSz) : 0;
        var sorted = keys.OrderBy(x => x.Key, new Bin.SignedOrder()).ToList();
        int cap = checked(((int)low + 1 + 63) / 64 * 64);
        int headLen = 60 + 20 * sorted.Count + 12 * cap;
        var o2 = new byte[headLen + (d.Length - st) + reflGrow + addBytes + grow];
        Buffer.BlockCopy(d, 0, o2, 0, 60);
        int at = 60;
        foreach (var k in sorted) {
            Buffer.BlockCopy(k.Key, 0, o2, at, 16);
            Buffer.BlockCopy(BitConverter.GetBytes(k.Value), 0, o2, at + 16, 4);
            at += 20;
        }
        for (int j = 0; j < cap; j++, at += 12) {
            if (j == 63 || j > low) { for (int i = 0; i < 12; i++) o2[at + i] = 255; }
            else Bin.P(o2, at, (uint)(j + (j < 63 ? 1 : 0)));
        }
        Bin.P(o2, 4, (uint)headLen - 4);
        Bin.P(o2, 12, Bin.U(d, 12) + (uint)n);
        Bin.P(o2, 16, Bin.U(d, 16) + (uint)(links + n));
        Bin.P(o2, 20, Bin.U(d, 20) + (uint)(reflGrow + addBytes + grow + 512 * n));
        Bin.P(o2, 28, low + 1);
        Bin.P(o2, 48, low);
        Bin.P(o2, 52, (uint)cap);
        Bin.P(o2, 56, 20 * (uint)sorted.Count);

        int from = st;
        if (newRefl != null) {
            Buffer.BlockCopy(d, st, o2, at, 16);
            at += 16;
            Buffer.BlockCopy(newRefl, 0, o2, at, newRefl.Length);
            at += newRefl.Length;
            from = rf + rfSz;
        }
        foreach (var kv in edits) {
            int p = pos[(int)kv.Key];
            int len = (int)Bin.U(d, p + 8);
            Buffer.BlockCopy(d, from, o2, at, p - from);
            at += p - from;
            Buffer.BlockCopy(kv.Value, 0, o2, at, kv.Value.Length);
            at += kv.Value.Length;
            from = p + len;
        }
        Buffer.BlockCopy(d, from, o2, at, d.Length - from);
        at += d.Length - from;
        foreach (var r in added) {
            Buffer.BlockCopy(r, 0, o2, at, r.Length);
            at += r.Length;
        }
        Bin.Need(at == o2.Length, "ant diff output length mismatch");
        Bin.P(o2, headLen + 8, (uint)(o2.Length - headLen));
        int biggest = Math.Max(added.Count > 0 ? added.Max(x => x.Length) : 0, edits.Count > 0 ? edits.Values.Max(x => x.Length) : 0);
        uint room = checked((uint)((biggest + 128L) * 10 / 9));
        if (room > Bin.U(d, st + 12)) Bin.P(o2, headLen + 12, room);
        return o2;
    }
}
}
