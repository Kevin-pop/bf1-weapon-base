using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Text;

namespace WeaponLink {
/// <summary>
/// Lossless block/span patch for a shared TextureAsset chunk (format=1, BWT1).
/// Text header terminated by NUL:
///   format=1
///   name=<owner>
/// Followed by uint32 magic "BWT1" (0x31545742) and raw-deflate payload:
///   16B ChunkId (little-endian GUID), uint32 ExpectedSize, uint32 SpanCount,
///   then SpanCount * (uint32 Off, uint32 Len, byte[Len] Data).
/// </summary>
public sealed class TexPatch {
    public const uint Magic = 0x31545742u; // "BWT1"
    public struct Span { public uint Off; public byte[] Data; }

    public string Name;
    public Guid ChunkId;
    public uint ExpectedSize;
    public List<Span> Spans = new List<Span>();

    public static TexPatch Load(byte[] raw) {
        int nul = Array.IndexOf(raw, (byte)0);
        Bin.Need(nul > 0 && nul + 5 <= raw.Length, "bad texture patch header");
        var p = new TexPatch();
        foreach (var l in Encoding.UTF8.GetString(raw, 0, nul).Split('\n')) {
            int i = l.IndexOf('=');
            if (i < 0 || l[0] == '#') continue;
            string k = l.Substring(0, i).Trim(), v = l.Substring(i + 1).TrimEnd('\r');
            if (k == "name") p.Name = v;
            else if (k == "format") Bin.Need(v == "1", "unsupported texture patch format " + v);
            else throw new InvalidDataException("bf1 weapon base: unknown texture patch field " + k);
        }
        Bin.Need(!string.IsNullOrEmpty(p.Name), "texture patch missing name");
        uint magic = BitConverter.ToUInt32(raw, nul + 1);
        Bin.Need(magic == Magic, "bad texture patch magic");

        byte[] body;
        using (var src = new MemoryStream(raw, nul + 5, raw.Length - (nul + 5)))
        using (var z = new DeflateStream(src, CompressionMode.Decompress))
        using (var dst = new MemoryStream()) {
            z.CopyTo(dst);
            body = dst.ToArray();
        }
        using (var br = new BinaryReader(new MemoryStream(body))) {
            p.ChunkId = new Guid(br.ReadBytes(16));
            p.ExpectedSize = br.ReadUInt32();
            uint count = br.ReadUInt32();
            for (uint i = 0; i < count; i++) {
                uint off = br.ReadUInt32();
                uint len = br.ReadUInt32();
                byte[] data = br.ReadBytes((int)len);
                Bin.Need(data.Length == (int)len, "truncated texture patch span");
                Bin.Need((ulong)off + len <= p.ExpectedSize, "texture patch span out of bounds");
                p.Spans.Add(new Span { Off = off, Data = data });
            }
            Bin.Need(br.BaseStream.Position == body.Length, "trailing bytes in texture patch");
        }
        return p;
    }

    public static byte[] Merge(byte[] baseChunk, IEnumerable<TexPatch> patches) {
        var ordered = patches.OrderBy(x => x.Name, StringComparer.Ordinal).ToList();
        Bin.Need(ordered.Count > 0, "no texture patches");
        Guid chunkId = ordered[0].ChunkId;
        uint expected = ordered[0].ExpectedSize;
        Bin.Need((uint)baseChunk.Length == expected,
            "texture chunk size mismatch for " + chunkId + ": got " + baseChunk.Length + ", expected " + expected);
        foreach (var p in ordered) {
            Bin.Need(p.ChunkId == chunkId, "conflicting texture chunk IDs in patch group (" + p.Name + ")");
            Bin.Need(p.ExpectedSize == expected, "conflicting texture chunk sizes in patch group (" + p.Name + ")");
        }

        var outChunk = new byte[baseChunk.Length];
        Buffer.BlockCopy(baseChunk, 0, outChunk, 0, baseChunk.Length);
        // Track owning patch index + 1 (supports up to 255 patches per atlas without overhead).
        var owner = new int[baseChunk.Length];
        for (int i = 0; i < ordered.Count; i++) {
            var p = ordered[i];
            int tag = i + 1;
            foreach (var sp in p.Spans) {
                int start = (int)sp.Off;
                var d = sp.Data;
                for (int k = 0; k < d.Length; k++) {
                    int pos = start + k;
                    int prev = owner[pos];
                    if (prev == 0) {
                        outChunk[pos] = d[k];
                        owner[pos] = tag;
                    } else if (outChunk[pos] != d[k]) {
                        throw new InvalidDataException(
                            "bf1 weapon base: conflicting texture patch at 0x" + pos.ToString("x")
                            + " (" + ordered[prev - 1].Name + " vs " + p.Name + ")");
                    }
                }
            }
        }
        return outChunk;
    }
}
}
