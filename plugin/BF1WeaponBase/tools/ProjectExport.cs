using System;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using System.Threading;
using Frosty.Core;
using FrostySdk;
using FrostySdk.Interfaces;
using FrostySdk.IO;
using FrostySdk.Managers;

class ConsoleLogger : ILogger {
    public void Log(string text, params object[] vars) {
        Console.WriteLine(vars != null && vars.Length > 0 ? string.Format(text, vars) : text);
    }
    public void LogWarning(string text, params object[] vars) {
        Console.Error.WriteLine("[WARN] " + (vars != null && vars.Length > 0 ? string.Format(text, vars) : text));
    }
    public void LogError(string text, params object[] vars) {
        Console.Error.WriteLine("[ERROR] " + (vars != null && vars.Length > 0 ? string.Format(text, vars) : text));
    }
}

class ProjectExport {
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
            Console.Error.WriteLine("Usage: ProjectExport <FrostyEditorDir> <GameDir> <ProjectPath> <OutFbmodPath>");
            return 2;
        }
        FrostyDir = Path.GetFullPath(args[0]);
        AppDomain.CurrentDomain.AssemblyResolve += Resolve;
        try {
            return Run(
                Path.GetFullPath(args[1]),
                Path.GetFullPath(args[2]),
                Path.GetFullPath(args[3])
            );
        } catch (Exception ex) {
            Console.Error.WriteLine(ex.ToString());
            return 1;
        }
    }

    static int Run(string gameDir, string projectPath, string outFbmodPath) {
        if (!File.Exists(projectPath)) {
            Console.Error.WriteLine("Project file not found: " + projectPath);
            return 2;
        }

        var logger = new ConsoleLogger();
        App.Logger = logger;
        App.SelectedProfile = "bf1";
        App.WhitelistedBundles = new HashSet<int>();

        var pInst = new Profile {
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
        ProfilesLibrary.Initialize(new List<Profile> { pInst });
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

        App.FileSystem = fs;
        App.ResourceManager = rm;
        App.AssetManager = am;

        var pm = new PluginManager(logger, PluginManagerType.Editor);
        App.PluginManager = pm;
        pm.Initialize();

        var project = new FrostyProject();
        if (!project.Load(projectPath)) {
            Console.Error.WriteLine("Failed to load Frosty project: " + projectPath);
            return 1;
        }

        var settings = project.ModSettings;
        if (string.IsNullOrEmpty(settings.Title)) {
            settings.Title = Path.GetFileNameWithoutExtension(projectPath);
        }
        if (string.IsNullOrEmpty(settings.Version)) {
            settings.Version = "1.0";
        }

        string outDir = Path.GetDirectoryName(outFbmodPath);
        if (!string.IsNullOrEmpty(outDir)) {
            Directory.CreateDirectory(outDir);
        }

        project.WriteToMod(outFbmodPath, settings, false, CancellationToken.None);
        Console.WriteLine("EXPORTED=" + outFbmodPath);
        return 0;
    }
}
