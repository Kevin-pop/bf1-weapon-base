using System;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using FrostySdk;
using FrostySdk.IO;
using FrostySdk.Managers;

class BaseAssetDump {
    static string FrostyDir;

    static Assembly Resolve(object sender, ResolveEventArgs e) {
        var shortName = new AssemblyName(e.Name).Name;
        if (shortName == "EbxClasses") {
            var sdk = Path.Combine(FrostyDir, "Profiles", "BF1SDK.dll");
            if (File.Exists(sdk)) return Assembly.LoadFrom(sdk);
        }
        var name = shortName + ".dll";
        foreach (var dir in new[] { FrostyDir, Path.Combine(FrostyDir, "Profiles"), Path.Combine(FrostyDir, "Plugins") }) {
            var p = Path.Combine(dir, name);
            if (File.Exists(p)) return Assembly.LoadFrom(p);
        }
        return null;
    }

    static int Main(string[] args) {
        if (args.Length < 4) {
            Console.Error.WriteLine("Usage: BaseAssetDump <FrostyEditorDir> <GameDir> <ManifestPath> <OutDir> [--force]");
            return 2;
        }
        FrostyDir = Path.GetFullPath(args[0]);
        bool force = args.Length >= 5 && args[4] == "--force";
        AppDomain.CurrentDomain.AssemblyResolve += Resolve;
        try {
            return Run(Path.GetFullPath(args[1]), Path.GetFullPath(args[2]), Path.GetFullPath(args[3]), force);
        } catch (Exception ex) {
            Console.Error.WriteLine(ex.ToString());
            return 1;
        }
    }

    static void SaveStream(Stream src, string dest) {
        using (src)
        using (var dst = File.Create(dest)) {
            src.CopyTo(dst);
        }
    }

    static int Run(string gameDir, string manifestPath, string outDir, bool force) {
        var ebxList = new List<string>();
        var antList = new List<string>();
        var texList = new List<Guid>();
        bool allAnt = false;
        bool allEbx = false;

        foreach (var rawLine in File.ReadAllLines(manifestPath)) {
            var line = rawLine.Trim();
            if (line.Length == 0 || line.StartsWith("#")) continue;
            if (line == "ALL_ANT") { allAnt = true; continue; }
            if (line == "ALL_EBX") { allEbx = true; continue; }
            int sp = line.IndexOf(' ');
            if (sp <= 0) continue;
            string kind = line.Substring(0, sp).ToUpperInvariant();
            string val = line.Substring(sp + 1).Trim();
            if (kind == "EBX") ebxList.Add(val);
            else if (kind == "ANT") antList.Add(val);
            else if (kind == "TEX") texList.Add(Guid.Parse(val));
        }

        string ebxDir = Path.Combine(outDir, "ebx");
        string locDir = Path.Combine(outDir, "loc");
        string antDir = Path.Combine(outDir, "ant");
        string texDir = Path.Combine(outDir, "tex");
        if (ebxList.Count > 0 || allEbx) Directory.CreateDirectory(ebxDir);
        if (antList.Count > 0 || allAnt) Directory.CreateDirectory(antDir);
        if (texList.Count > 0) Directory.CreateDirectory(texDir);

        var pInst = new FrostySdk.Profile {
            Name = "bf1",
            DisplayName = "Battlefield 1",
            DataVersion = 20161117,
            CacheName = "bf1",
            Deobfuscator = "BF4Deobfuscator",
            AssetLoader = "BF1AssetLoader",
            SDKFilename = "BF1SDK",
            Sources = new List<FileSystemSource> {
                new FileSystemSource { Path = "patch/", SubDirs = true },
                new FileSystemSource { Path = "data/", SubDirs = true }
            }
        };
        ProfilesLibrary.Initialize(new List<FrostySdk.Profile> { pInst });
        ProfilesLibrary.Initialize("bf1");
        Environment.CurrentDirectory = FrostyDir;
        TypeLibrary.Initialize();

        var fs = new FileSystem(gameDir);
        foreach (var src in ProfilesLibrary.Sources) fs.AddSource(src.Path, src.SubDirs);
        fs.Initialize();
        var rm = new ResourceManager(fs);
        rm.Initialize();
        var am = new AssetManager(fs, rm);
        am.Initialize(false);

        int nEbx = 0, nLoc = 0, nAnt = 0, nTex = 0;
        var locGuids = new HashSet<Guid>();

        // 1. EBX + localization chunks
        var ebxDone = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        int nEbxSkip = 0, nEbxFail = 0;
        Action<EbxAssetEntry, bool> dumpOneEbx = (e, extractLoc) => {
            string name = e.Name;
            string nc = name.ToLowerInvariant();
            if (!ebxDone.Add(nc)) return;
            string flat = nc.Replace("/", "__") + ".ebx";
            string dest;
            if (flat.Length <= 220) {
                dest = Path.Combine(ebxDir, flat);
            } else {
                dest = Path.Combine(ebxDir, nc.Replace('/', Path.DirectorySeparatorChar) + ".ebx");
                string parent = Path.GetDirectoryName(dest);
                if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
            }
            if (force || !File.Exists(dest)) {
                try {
                    using (var src = am.GetEbxStream(e)) {
                        if (src != null) {
                            using (var dst = File.Create(dest)) {
                                src.CopyTo(dst);
                            }
                            nEbx++;
                        } else {
                            nEbxFail++;
                        }
                    }
                } catch (Exception ex) {
                    nEbxFail++;
                    if (nEbxFail <= 20) Console.Error.WriteLine("FAIL EBX: " + name + " (" + ex.Message + ")");
                }
            } else {
                nEbxSkip++;
            }
            if (extractLoc && nc.StartsWith("localization/fs_") && nc.EndsWith("_loc")) {
                Directory.CreateDirectory(locDir);
                dynamic root = am.GetEbx(e).RootObject;
                Guid strGuid = root.BinaryChunk;
                Guid histGuid = root.HistogramChunk;
                locGuids.Add(strGuid);
                locGuids.Add(histGuid);
                string strDest = Path.Combine(locDir, strGuid.ToString().ToLowerInvariant() + ".chunk");
                string histDest = Path.Combine(locDir, histGuid.ToString().ToLowerInvariant() + ".chunk");
                if (force || !File.Exists(strDest)) {
                    var ce = am.GetChunkEntry(strGuid);
                    if (ce != null) SaveStream(am.GetChunk(ce), strDest);
                }
                if (force || !File.Exists(histDest)) {
                    var ce = am.GetChunkEntry(histGuid);
                    if (ce != null) SaveStream(am.GetChunk(ce), histDest);
                }
                nLoc++;
            }
        };
        foreach (var name in ebxList) {
            var e = am.GetEbxEntry(name);
            if (e == null) {
                Console.Error.WriteLine("MISSING EBX: " + name);
                continue;
            }
            dumpOneEbx(e, true);
        }
        if (allEbx) {
            int seen = 0;
            foreach (var e in am.EnumerateEbx()) {
                seen++;
                dumpOneEbx(e, true);
                if (seen % 10000 == 0) {
                    Console.WriteLine("EBX progress: scanned=" + seen + " exported=" + nEbx + " skipped=" + nEbxSkip + " failed=" + nEbxFail);
                }
            }
            Console.WriteLine("EBX ALL done: scanned=" + seen + " exported=" + nEbx + " skipped=" + nEbxSkip + " failed=" + nEbxFail);
        }

        // 2. ANT animation banks
        var antTargets = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        foreach (var resName in antList) {
            string baseName = resName.Substring(resName.LastIndexOf('/') + 1).ToLowerInvariant();
            string level = baseName.EndsWith("_win32_antstate")
                ? baseName.Substring(0, baseName.Length - "_win32_antstate".Length)
                : baseName;
            antTargets[resName] = level;
        }
        if (allAnt) {
            foreach (var re in am.EnumerateRes(0x51A3C853u)) {
                string rn = re.Name;
                if (!rn.EndsWith("_win32_antstate", StringComparison.OrdinalIgnoreCase)) continue;
                string baseName = rn.Substring(rn.LastIndexOf('/') + 1).ToLowerInvariant();
                if (!baseName.StartsWith("mp_") && baseName != "frontend_win32_antstate") continue;
                string level = baseName.Substring(0, baseName.Length - "_win32_antstate".Length);
                if (!antTargets.ContainsKey(rn)) antTargets[rn] = level;
            }
        }
        foreach (var kv in antTargets) {
            var re = am.GetResEntry(kv.Key);
            if (re == null) {
                Console.Error.WriteLine("MISSING ANT: " + kv.Key);
                continue;
            }
            string sub = Path.Combine(antDir, kv.Value);
            Directory.CreateDirectory(sub);
            string dest = Path.Combine(sub, "main.bin");
            if (force || !File.Exists(dest)) {
                SaveStream(am.GetRes(re), dest);
                nAnt++;
            }
        }

        // 3. Shared TextureAsset chunks (single pass over TextureAsset headers)
        if (texList.Count > 0) {
            var needOwner = new Dictionary<Guid, byte[]>();
            foreach (var g in texList) {
                if (locGuids.Contains(g)) continue;
                string gStr = g.ToString().ToLowerInvariant();
                string chunkDest = Path.Combine(texDir, gStr + ".chunk");
                string metaDest = Path.Combine(texDir, gStr + ".json");
                if (!force && File.Exists(chunkDest) && File.Exists(metaDest)) continue;
                var ce = am.GetChunkEntry(g);
                if (ce == null) {
                    Console.Error.WriteLine("MISSING TEX CHUNK: " + gStr);
                    continue;
                }
                if (force || !File.Exists(chunkDest)) {
                    SaveStream(am.GetChunk(ce), chunkDest);
                }
                needOwner[g] = g.ToByteArray();
            }
            if (needOwner.Count > 0) {
                var remaining = new HashSet<Guid>(needOwner.Keys);
                foreach (var re in am.EnumerateRes(0x6BDE20BAu)) {
                    if (remaining.Count == 0) break;
                    byte[] buf;
                    using (var s = am.GetRes(re))
                    using (var ms = new MemoryStream()) {
                        s.CopyTo(ms);
                        buf = ms.ToArray();
                    }
                    int lim = Math.Min(buf.Length - 16, 128);
                    var found = new List<Guid>();
                    foreach (var g in remaining) {
                        byte[] pat = needOwner[g];
                        for (int i = 0; i <= lim; i++) {
                            bool ok = true;
                            for (int j = 0; j < 16; j++) {
                                if (buf[i + j] != pat[j]) { ok = false; break; }
                            }
                            if (ok) { found.Add(g); break; }
                        }
                    }
                    foreach (var g in found) {
                        string gStr = g.ToString().ToLowerInvariant();
                        string metaHex = BitConverter.ToString(re.ResMeta ?? new byte[0]).Replace("-", "").ToLowerInvariant();
                        string json = "{\n"
                            + "  \"res_name\": \"" + re.Name.ToLowerInvariant() + "\",\n"
                            + "  \"res_type\": " + re.ResType + ",\n"
                            + "  \"res_rid\": " + re.ResRid + ",\n"
                            + "  \"res_meta_hex\": \"" + metaHex + "\"\n"
                            + "}\n";
                        File.WriteAllText(Path.Combine(texDir, gStr + ".json"), json);
                        remaining.Remove(g);
                        nTex++;
                    }
                }
                foreach (var g in remaining) {
                    Console.Error.WriteLine("NO OWNER TEXTURE FOUND FOR CHUNK: " + g.ToString().ToLowerInvariant());
                }
            }
        }

        Console.WriteLine("DONE EBX=" + nEbx + " LOC=" + nLoc + " ANT=" + nAnt + " TEX=" + nTex);
        return 0;
    }
}
