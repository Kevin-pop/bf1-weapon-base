using System;
using System.IO;
using System.Linq;
using WeaponLink;

// Preserve the old command line for scripts that only need a merged bank.
static class AntTool {
    static int Main(string[] args) {
        try {
            if (args.Length < 4 || (args[2] != "1" && args[2] != "0"))
                throw new ArgumentException("input output frontend(0|1) registration...");
            var folder = Path.GetDirectoryName(Path.GetFullPath(args[0]));
            var result = Input.Merge(File.ReadAllBytes(args[0]),
                args.Skip(3).Select(p => Input.Load(File.ReadAllBytes(p))).ToList(),
                args[2] == "1", key => File.ReadAllBytes(Path.Combine(folder, key + ".bin")));
            File.WriteAllBytes(args[1], result);
            Console.WriteLine(Wire.Hash(result));
            return 0;
        } catch (Exception e) {
            Console.Error.WriteLine(e);
            return 1;
        }
    }
}
