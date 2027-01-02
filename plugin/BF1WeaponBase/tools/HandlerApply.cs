using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using WeaponLink;

// Headless CLI wrapper around BF1WeaponBase runtime handlers for ModData-Plus materialization.
// Zero Frosty SDK dependencies; compiles with .NET Framework 4 csc.exe against src/*.cs.
class HandlerApply {
    static int Main(string[] args) {
        if (args.Length < 4) {
            Console.Error.WriteLine("usage: HandlerApply <ebx|mvdb|tex|ant> ...");
            return 2;
        }
        string mode = args[0].ToLowerInvariant();
        if (mode == "ebx") {
            byte[] baseRaw = File.ReadAllBytes(args[1]);
            string outPath = args[2];
            var entries = new List<EbxEntry>();
            for (int i = 3; i < args.Length; i++) entries.Add(EbxEntry.Parse(File.ReadAllBytes(args[i])));
            byte[] merged = EbxTable.Merge(baseRaw, entries.OrderBy(x => x.Name, StringComparer.Ordinal));
            File.WriteAllBytes(outPath, merged);
            return 0;
        }
        if (mode == "mvdb") {
            byte[] baseRaw = File.ReadAllBytes(args[1]);
            string outPath = args[2];
            var entries = new List<MvdbEntry>();
            for (int i = 3; i < args.Length; i++) entries.Add(MvdbEntry.Parse(File.ReadAllBytes(args[i])));
            byte[] merged = MvdbTable.Merge(baseRaw, entries.OrderBy(x => x.Name, StringComparer.Ordinal));
            File.WriteAllBytes(outPath, merged);
            return 0;
        }
        if (mode == "tex") {
            byte[] baseChunk = File.ReadAllBytes(args[1]);
            string outPath = args[2];
            var patches = new List<TexPatch>();
            for (int i = 3; i < args.Length; i++) patches.Add(TexPatch.Load(File.ReadAllBytes(args[i])));
            byte[] merged = TexPatch.Merge(baseChunk, patches);
            File.WriteAllBytes(outPath, merged);
            return 0;
        }
        if (mode == "ant") {
            if (args.Length < 6) {
                Console.Error.WriteLine("usage: HandlerApply ant <base_ant> <out_ant> <is_menu:0|1> <lib_dir> <reg1> [...]");
                return 2;
            }
            byte[] baseBank = File.ReadAllBytes(args[1]);
            string outPath = args[2];
            bool isMenu = args[3] == "1" || args[3].Equals("true", StringComparison.OrdinalIgnoreCase);
            string libDir = args[4];
            var inputs = new List<Input>();
            for (int i = 5; i < args.Length; i++) inputs.Add(Input.Load(File.ReadAllBytes(args[i])));
            Func<string, byte[]> loader = name => {
                if (string.IsNullOrEmpty(libDir) || !Directory.Exists(libDir)) return null;
                string safe = name.Replace('/', '_').Replace('\\', '_');
                string p = Path.Combine(libDir, safe);
                return File.Exists(p) ? File.ReadAllBytes(p) : null;
            };
            byte[] merged = Input.Merge(baseBank, inputs, isMenu, loader);
            File.WriteAllBytes(outPath, merged);
            return 0;
        }
        Console.Error.WriteLine("unknown mode: " + mode);
        return 2;
    }
}
