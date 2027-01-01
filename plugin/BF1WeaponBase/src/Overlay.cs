using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Text;

namespace WeaponLink {
/// <summary>
/// Read-only index of non-handler (handler == 0) Frosty v5 .fbmod payloads so BF1 Weapon Base
/// can merge on top of full-replacement base mods without loading multi-GB archives into RAM.
/// Pure .NET BCL (no Frosty dependencies) so BankTool.exe and standalone tools can reuse it.
/// </summary>
public sealed class FbmodOverlay {
    sealed class Entry {
        public string ModPath;
        public string ModFile;
        public long FileOffset;
        public long StoredSize;
        public long UnpackedSize;
        public byte Flags;
    }

    static readonly string[] Kinds = { "embed", "ebx", "res", "chunk", "bundle" };
    readonly Dictionary<string, Entry> ebx = new Dictionary<string, Entry>(StringComparer.OrdinalIgnoreCase);
    readonly Dictionary<string, Entry> res = new Dictionary<string, Entry>(StringComparer.OrdinalIgnoreCase);
    readonly Dictionary<string, Entry> chunks = new Dictionary<string, Entry>(StringComparer.OrdinalIgnoreCase);
    public int IndexedMods { get; private set; }

    static string ReadNul(BinaryReader r) {
        var bytes = new List<byte>();
        int b;
        while ((b = r.ReadByte()) != 0) bytes.Add((byte)b);
        return Encoding.UTF8.GetString(bytes.ToArray());
    }

    public static FbmodOverlay Scan(IEnumerable<string> modPaths) {
        var overlay = new FbmodOverlay();
        if (modPaths == null) return overlay;
        foreach (var path in modPaths) {
            if (string.IsNullOrEmpty(path) || !File.Exists(path)) continue;
            try {
                if (overlay.ScanOne(path)) overlay.IndexedMods++;
            } catch {
                // Skip unreadable or non-v5 packages; base mod scanning must never break unrelated packs.
            }
        }
        return overlay;
    }

    bool ScanOne(string path) {
        string fileName = Path.GetFileName(path);
        using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read)) {
            if (fs.Length < 32) return false;
            using (var r = new BinaryReader(fs, Encoding.UTF8, true)) {
                var magic = r.ReadBytes(8);
                if (magic.Length != 8 || Encoding.ASCII.GetString(magic, 0, 6) != "FROSTY" || magic[6] != 0 || magic[7] != 1)
                    return false;
                uint version = r.ReadUInt32();
                if (version != 5) return false;
                ulong dataOffset = r.ReadUInt64();
                uint tableCount = r.ReadUInt32();
                ulong payloadBase = dataOffset + (ulong)tableCount * 16UL;
                if (dataOffset < 32 || dataOffset > (64UL << 20) || tableCount > 1000000 || payloadBase > (ulong)fs.Length)
                    return false;

                var meta = r.ReadBytes((int)(dataOffset - 24));
                var table = new ulong[tableCount * 2];
                for (uint i = 0; i < tableCount; i++) {
                    table[i * 2] = r.ReadUInt64();
                    table[i * 2 + 1] = r.ReadUInt64();
                }

                using (var ms = new MemoryStream(meta, false))
                using (var mr = new BinaryReader(ms, Encoding.UTF8, false)) {
                    int profLen = mr.ReadByte();
                    string profile = Encoding.ASCII.GetString(mr.ReadBytes(profLen));
                    if (!profile.Equals("bf1", StringComparison.OrdinalIgnoreCase)) return false;
                    mr.ReadUInt32(); // game data head version
                    for (int i = 0; i < 6; i++) ReadNul(mr); // title, author, category, version, desc, link
                    uint recCount = mr.ReadUInt32();
                    if (recCount > 1000000) return false;
                    for (uint i = 0; i < recCount; i++) {
                        byte code = mr.ReadByte();
                        if (code >= Kinds.Length) return false;
                        string kind = Kinds[code];
                        int index = mr.ReadInt32();
                        if (index < -1 || index >= (int)tableCount) return false;
                        string name = ReadNul(mr);
                        ulong unpackedSize = 0;
                        byte flags = 0;
                        uint handler = 0;
                        if (index >= 0) {
                            mr.BaseStream.Position += 20; // sha1
                            unpackedSize = mr.ReadUInt64();
                            flags = mr.ReadByte();
                            handler = mr.ReadUInt32();
                            ReadNul(mr); // user data
                        }
                        uint bundleCount = mr.ReadUInt32();
                        mr.BaseStream.Position += 4L * bundleCount;
                        if (kind == "res") {
                            mr.ReadUInt32(); // resType
                            mr.ReadUInt64(); // resRid
                            uint metaLen = mr.ReadUInt32();
                            mr.BaseStream.Position += metaLen;
                        } else if (kind == "chunk") {
                            mr.BaseStream.Position += 24;
                        } else if (kind == "bundle") {
                            ReadNul(mr);
                            mr.ReadUInt32();
                        }
                        if (index < 0 || handler != 0 || kind == "embed" || kind == "bundle") continue;
                        long fileOffset = (long)payloadBase + (long)table[index * 2];
                        long storedSize = (long)table[index * 2 + 1];
                        if (fileOffset < 0 || storedSize < 0 || fileOffset + storedSize > fs.Length) return false;
                        var entry = new Entry {
                            ModPath = path,
                            ModFile = fileName,
                            FileOffset = fileOffset,
                            StoredSize = storedSize,
                            UnpackedSize = (long)unpackedSize,
                            Flags = flags,
                        };
                        if (kind == "ebx") ebx[name] = entry;
                        else if (kind == "res") res[name] = entry;
                        else if (kind == "chunk") chunks[name] = entry;
                    }
                }
            }
        }
        return true;
    }

    public bool HasEbx(string name) { return name != null && ebx.ContainsKey(name); }
    public bool HasRes(string name) { return name != null && res.ContainsKey(name); }
    public bool HasChunk(Guid id) { return chunks.ContainsKey(id.ToString()); }

    public byte[] ReadEbx(string name) { return ReadEntry(ebx, name); }
    public byte[] ReadRes(string name) { return ReadEntry(res, name); }
    public byte[] ReadChunk(Guid id) { return ReadEntry(chunks, id.ToString()); }

    public string SourceFor(string kind, string key) {
        if (key == null) return null;
        Entry e = null;
        if (string.Equals(kind, "ebx", StringComparison.OrdinalIgnoreCase)) ebx.TryGetValue(key, out e);
        else if (string.Equals(kind, "res", StringComparison.OrdinalIgnoreCase)) res.TryGetValue(key, out e);
        else if (string.Equals(kind, "chunk", StringComparison.OrdinalIgnoreCase)) chunks.TryGetValue(key, out e);
        return e != null ? e.ModFile : null;
    }

    static byte[] ReadEntry(Dictionary<string, Entry> map, string key) {
        Entry e;
        if (key == null || !map.TryGetValue(key, out e)) return null;
        var packed = new byte[e.StoredSize];
        using (var fs = new FileStream(e.ModPath, FileMode.Open, FileAccess.Read, FileShare.Read)) {
            fs.Position = e.FileOffset;
            int got = 0;
            while (got < packed.Length) {
                int n = fs.Read(packed, got, packed.Length - got);
                Bin.Need(n > 0, "truncated overlay payload: " + e.ModFile);
                got += n;
            }
        }
        return UnpackCas(packed, e.UnpackedSize);
    }

    /// <summary>Unpack Frosty CAS block stream (codec 0 raw, codec 2 zlib, codec 9 LZ4 raw block).</summary>
    public static byte[] UnpackCas(byte[] packed, long expectedSize) {
        Bin.Need(expectedSize >= 0 && expectedSize <= (1L << 30), "overlay resource size out of bounds");
        var dst = new byte[expectedSize];
        int srcAt = 0, dstAt = 0;
        while (srcAt < packed.Length) {
            Bin.Need(srcAt + 8 <= packed.Length, "truncated CAS block header");
            int blockSize = (packed[srcAt] << 24) | (packed[srcAt + 1] << 16) | (packed[srcAt + 2] << 8) | packed[srcAt + 3];
            byte codec = packed[srcAt + 4];
            byte flags = packed[srcAt + 5];
            int low = (packed[srcAt + 6] << 8) | packed[srcAt + 7];
            int compLen = low + ((flags & 15) << 16);
            srcAt += 8;
            Bin.Need(blockSize > 0 && dstAt + blockSize <= dst.Length && srcAt + compLen <= packed.Length, "bad CAS block bounds");
            if (codec == 0) {
                Bin.Need(compLen == blockSize, "raw CAS block size mismatch");
                Buffer.BlockCopy(packed, srcAt, dst, dstAt, blockSize);
            } else if (codec == 2) {
                Bin.Need(compLen >= 2, "short zlib CAS block");
                using (var input = new MemoryStream(packed, srcAt + 2, compLen - 2, false))
                using (var deflate = new DeflateStream(input, CompressionMode.Decompress)) {
                    int pos = 0;
                    while (pos < blockSize) {
                        int n = deflate.Read(dst, dstAt + pos, blockSize - pos);
                        Bin.Need(n > 0, "truncated zlib CAS block");
                        pos += n;
                    }
                }
            } else if (codec == 9) {
                DecompressLz4Block(packed, srcAt, compLen, dst, dstAt, blockSize);
            } else {
                throw new InvalidDataException("bf1 weapon base: unsupported CAS codec " + codec);
            }
            srcAt += compLen;
            dstAt += blockSize;
        }
        Bin.Need(dstAt == dst.Length, "CAS unpacked length mismatch");
        return dst;
    }

    static void DecompressLz4Block(byte[] src, int srcStart, int srcLen, byte[] dst, int dstStart, int dstLen) {
        int sp = srcStart, sEnd = srcStart + srcLen;
        int dp = dstStart, dEnd = dstStart + dstLen;
        while (sp < sEnd) {
            byte token = src[sp++];
            int litLen = token >> 4;
            if (litLen == 15) {
                byte more;
                do {
                    Bin.Need(sp < sEnd, "LZ4 literal length overrun");
                    more = src[sp++];
                    litLen += more;
                } while (more == 255);
            }
            Bin.Need(sp + litLen <= sEnd && dp + litLen <= dEnd, "LZ4 literal overrun");
            Buffer.BlockCopy(src, sp, dst, dp, litLen);
            sp += litLen;
            dp += litLen;
            if (sp == sEnd) break;
            Bin.Need(sp + 2 <= sEnd, "LZ4 match offset truncated");
            int dist = src[sp] | (src[sp + 1] << 8);
            sp += 2;
            int matchLen = (token & 15) + 4;
            if ((token & 15) == 15) {
                byte more;
                do {
                    Bin.Need(sp < sEnd, "LZ4 match length overrun");
                    more = src[sp++];
                    matchLen += more;
                } while (more == 255);
            }
            Bin.Need(dist > 0 && dp - dist >= dstStart && dp + matchLen <= dEnd, "bad LZ4 match");
            int matchPos = dp - dist;
            for (int i = 0; i < matchLen; i++) dst[dp++] = dst[matchPos + i];
        }
        Bin.Need(dp == dEnd, "LZ4 output size mismatch");
    }
}
}
