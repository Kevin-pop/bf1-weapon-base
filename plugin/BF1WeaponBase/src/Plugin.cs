using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Threading.Tasks;
using Frosty.Core;
using Frosty.Core.Attributes;
using Frosty.Core.IO;
using Frosty.Core.Mod;
using FrostySdk;
using FrostySdk.Managers;

[assembly: System.Reflection.AssemblyTitle("bf1 weapon base")]
[assembly: System.Reflection.AssemblyProduct("bf1 weapon base")]
[assembly: System.Reflection.AssemblyCompany("cainiao524")]
[assembly: System.Reflection.AssemblyVersion("0.7.0.1")]
[assembly: System.Reflection.AssemblyFileVersion("0.7.0.1")]
[assembly: System.Reflection.AssemblyInformationalVersion("0.7.0-lab1")]
[assembly: PluginDisplayName("bf1 weapon base")]
[assembly: PluginAuthor("cainiao524")]
[assembly: PluginVersion("0.7.0-lab1")]
[assembly: RegisterCustomHandler(CustomHandlerType.Res, typeof(WeaponLink.AntHandler), (ResourceType)0x51A3C853, "")]
[assembly: RegisterCustomHandler(CustomHandlerType.Res, typeof(WeaponLink.TexPatchHandler), (ResourceType)0x6BDE20BA, "")]
[assembly: RegisterCustomHandler(CustomHandlerType.Ebx, typeof(WeaponLink.TableHandler), ResourceType.Invalid, "InventoryData")]
[assembly: RegisterCustomHandler(CustomHandlerType.Ebx, typeof(WeaponLink.TextHandler), ResourceType.Invalid, "UIItemDescriptionAsset")]
[assembly: RegisterCustomHandler(CustomHandlerType.Ebx, typeof(WeaponLink.MvdbHandler), ResourceType.Invalid, "MeshVariationDatabase")]

namespace WeaponLink {
static class Out {
    /// zlib in 64 KB blocks, the same container the game and Frosty already read. Parallel, because a level bank is ~150 MB.
    public static byte[] Pack(byte[] d){
        int n=(d.Length+65535)/65536; var parts=new byte[n][];
        Parallel.For(0,n,new ParallelOptions{MaxDegreeOfParallelism=Math.Max(1,Environment.ProcessorCount-1)},i=>{
            int at=i*65536,len=Math.Min(65536,d.Length-at); byte[] body; int kind=2;
            using(var m=new MemoryStream()){m.WriteByte(0x78);m.WriteByte(0x9C);using(var z=new DeflateStream(m,CompressionLevel.Optimal,true))z.Write(d,at,len);
                uint a=1,b=0;for(int k=0;k<len;k++){a=(a+d[at+k])%65521;b=(b+a)%65521;}m.WriteByte((byte)(b>>8));m.WriteByte((byte)b);m.WriteByte((byte)(a>>8));m.WriteByte((byte)a);body=m.ToArray();}
            if(body.Length>=len){body=new byte[len];Buffer.BlockCopy(d,at,body,0,len);kind=0;}
            var o=new byte[8+body.Length];Bin.P(o,0,(uint)len);o[4]=(byte)kind;o[5]=(byte)(0x70|body.Length>>16);o[6]=(byte)(body.Length>>8);o[7]=(byte)body.Length;Buffer.BlockCopy(body,0,o,8,body.Length);parts[i]=o;});
        var r=new byte[parts.Sum(x=>(long)x.Length)]; int p=0; foreach(var x in parts){Buffer.BlockCopy(x,0,r,p,x.Length);p+=x.Length;} return r;
    }
    public static byte[] Read(Stream s){using(s)using(var m=new MemoryStream()){s.CopyTo(m);return m.ToArray();}}
    public static void Finish(AssetEntry e,byte[] raw,out byte[] packed){packed=Pack(raw);e.Sha1=Utils.GenerateSha1(packed);e.Size=packed.Length;e.OriginalSize=raw.Length;}
    public static void Log(string s){if(App.Logger!=null)App.Logger.Log("{0}","[bf1 weapon base] "+s);}
}
static class OverlayContext {
    static readonly object Sync = new object();
    static readonly ConditionalWeakTable<AssetManager, FbmodOverlay> Cache = new ConditionalWeakTable<AssetManager, FbmodOverlay>();

    static IEnumerable<string> EnabledModPaths() {
        var pack = App.SelectedPack;
        if (string.IsNullOrEmpty(pack)) return Enumerable.Empty<string>();
        string raw = Config.Get<string>(pack, "", ConfigScope.Pack);
        if (string.IsNullOrEmpty(raw)) return Enumerable.Empty<string>();
        string baseMods = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "Mods", ProfilesLibrary.ProfileName);
        var list = new List<string>();
        foreach (var item in raw.Split('|')) {
            int sep = item.LastIndexOf(':');
            if (sep <= 0) continue;
            string name = item.Substring(0, sep);
            bool enabled;
            if (!bool.TryParse(item.Substring(sep + 1), out enabled) || !enabled) continue;
            string path = Path.Combine(baseMods, name);
            if (File.Exists(path)) list.Add(path);
        }
        return list;
    }

    public static FbmodOverlay For(AssetManager am) {
        if (am == null) return FbmodOverlay.Scan(null);
        lock (Sync) {
            FbmodOverlay existing;
            if (Cache.TryGetValue(am, out existing)) return existing;
            var paths = EnabledModPaths().ToList();
            var overlay = FbmodOverlay.Scan(paths);
            if (overlay.IndexedMods > 0)
                Out.Log("indexed " + overlay.IndexedMods + " enabled mod(s) for base-mod coexistence");
            Cache.Add(am, overlay);
            return overlay;
        }
    }
}
public sealed class TexPatchHandler:ICustomActionHandler {
    static readonly object Gate=new object();
    public HandlerUsage Usage{get{return HandlerUsage.Merge;}}
    public void SaveToMod(FrostyModWriter w,AssetEntry e){throw new NotSupportedException("Use the bf1 weapon base registration tool to build packages");}
    public IEnumerable<string> GetResourceActions(string name,byte[] data){return new[]{name+";Texture;Merge"};}
    public object Load(object existing,byte[] d){var l=(List<TexPatch>)existing??new List<TexPatch>();l.Add(TexPatch.Load(d));return l;}
    public void Modify(AssetEntry e,AssetManager am,RuntimeResources rt,object data,out byte[] outData){
        lock(Gate){
            var patches=((List<TexPatch>)data).OrderBy(x=>x.Name,StringComparer.Ordinal).ToList();
            var stock=am.GetResEntry(e.Name); Bin.Need(stock!=null,"texture not found: "+e.Name);
            var overlay=OverlayContext.For(am);
            var baseRes=overlay.ReadRes(e.Name)??Out.Read(am.GetRes(stock));
            Guid chunkId=patches[0].ChunkId;
            var origCe=am.GetChunkEntry(chunkId); Bin.Need(origCe!=null,"texture chunk not found: "+chunkId);
            var baseChunk=overlay.ReadChunk(chunkId);
            if(baseChunk!=null)Out.Log("overlay tex "+chunkId+" from "+overlay.SourceFor("chunk",chunkId.ToString()));
            else baseChunk=Out.Read(am.GetChunk(origCe));
            var merged=TexPatch.Merge(baseChunk,patches);
            var packed=Out.Pack(merged);
            var ce=new ChunkAssetEntry{
                Id=chunkId,
                Sha1=Utils.GenerateSha1(packed),
                Size=packed.Length,
                OriginalSize=merged.Length,
                LogicalSize=(uint)merged.Length,
                LogicalOffset=origCe.LogicalOffset,
                H32=origCe.H32,
                FirstMip=origCe.FirstMip,
                IsTocChunk=origCe.IsTocChunk
            };
            rt.AddResource(new RuntimeChunkResource(ce),packed);
            Out.Finish(e,baseRes,out outData);
            Out.Log("tex "+e.Name+": "+patches.Count+" patch(es)");
        }
    }
}
public sealed class AntHandler:ICustomActionHandler {
    static readonly object Gate=new object(); // Frosty calls this for many levels at once; each needs several copies of a ~150 MB bank
    public HandlerUsage Usage{get{return HandlerUsage.Merge;}}
    public void SaveToMod(FrostyModWriter w,AssetEntry e){throw new NotSupportedException("Use the bf1 weapon base registration tool to build packages");}
    public IEnumerable<string> GetResourceActions(string name,byte[] data){return new[]{name+";Ant;Merge"};}
    public object Load(object existing,byte[] d){var l=(List<Input>)existing??new List<Input>();l.Add(Input.Load(d));return l;}
    public void Modify(AssetEntry e,AssetManager am,RuntimeResources rt,object data,out byte[] outData){
        lock(Gate){
        var w=((List<Input>)data).OrderBy(x=>x.Name,StringComparer.Ordinal).ToList(); var stock=am.GetResEntry(e.Name); Bin.Need(stock!=null,"level animation bank not found: "+e.Name);
        var overlay=OverlayContext.For(am);
        var baseBank=overlay.ReadRes(e.Name);
        if(baseBank!=null)Out.Log("overlay ant "+e.Name+" from "+overlay.SourceFor("res",e.Name));
        else baseBank=Out.Read(am.GetRes(stock));

        string folder=e.Name.Substring(0,e.Name.LastIndexOf('/')+1);
        Func<string,byte[]> library=key=>{
            string libName=folder+key+"_win32_antstate";
            var libOverlay=overlay.ReadRes(libName);
            if(libOverlay!=null)return libOverlay;
            var sub=am.GetResEntry(libName);
            Bin.Need(sub!=null,"missing animation library "+folder+key);
            return Out.Read(am.GetRes(sub));
        };
        var raw=Input.Merge(baseBank,w,e.Name.EndsWith("/frontend_win32_antstate",StringComparison.OrdinalIgnoreCase),library);
        Out.Finish(e,raw,out outData);
        Out.Log(e.Name.Split('/').Last()+": "+w.Count+" weapon(s)"); raw=null;
        System.Runtime.GCSettings.LargeObjectHeapCompactionMode=System.Runtime.GCLargeObjectHeapCompactionMode.CompactOnce; GC.Collect();}
    }
}
public sealed class TableHandler:ICustomActionHandler {
    public HandlerUsage Usage{get{return HandlerUsage.Merge;}}
    public void SaveToMod(FrostyModWriter w,AssetEntry e){throw new NotSupportedException("Use the bf1 weapon base registration tool to build packages");}
    public IEnumerable<string> GetResourceActions(string name,byte[] data){return new[]{name+";Ebx;Merge"};}
    public object Load(object existing,byte[] d){var l=(List<EbxEntry>)existing??new List<EbxEntry>();l.Add(EbxEntry.Parse(d));return l;}
    public void Modify(AssetEntry e,AssetManager am,RuntimeResources rt,object data,out byte[] outData){
        var stock=am.GetEbxEntry(e.Name); Bin.Need(stock!=null,"table not found: "+e.Name);
        var overlay=OverlayContext.For(am);
        var baseTable=overlay.ReadEbx(e.Name);
        if(baseTable!=null)Out.Log("overlay ebx "+e.Name+" from "+overlay.SourceFor("ebx",e.Name));
        else baseTable=Out.Read(am.GetEbxStream(stock));
        Out.Finish(e,EbxTable.Merge(baseTable,((List<EbxEntry>)data).OrderBy(x=>x.Name,StringComparer.Ordinal)),out outData);
    }
}
public sealed class MvdbHandler:ICustomActionHandler {
    public HandlerUsage Usage{get{return HandlerUsage.Merge;}}
    public void SaveToMod(FrostyModWriter w,AssetEntry e){throw new NotSupportedException("Use the bf1 weapon base registration tool to build packages");}
    public IEnumerable<string> GetResourceActions(string name,byte[] data){return new[]{name+";Mvdb;Merge"};}
    public object Load(object existing,byte[] d){var l=(List<MvdbEntry>)existing??new List<MvdbEntry>();l.Add(MvdbEntry.Parse(d));return l;}
    public void Modify(AssetEntry e,AssetManager am,RuntimeResources rt,object data,out byte[] outData){
        var stock=am.GetEbxEntry(e.Name); Bin.Need(stock!=null,"mvdb not found: "+e.Name);
        var overlay=OverlayContext.For(am);
        var baseDb=overlay.ReadEbx(e.Name);
        if(baseDb!=null)Out.Log("overlay mvdb "+e.Name+" from "+overlay.SourceFor("ebx",e.Name));
        else baseDb=Out.Read(am.GetEbxStream(stock));
        Out.Finish(e,MvdbTable.Merge(baseDb,((List<MvdbEntry>)data).OrderBy(x=>x.Name,StringComparer.Ordinal)),out outData);
    }
}
/// Same data as Frosty's own localization handler, one language at a time. Frosty runs handlers in parallel, but the list
/// that handler adds its new text chunks to is not thread safe, so 13 languages at once can fail at random.
public sealed class TextHandler:ICustomActionHandler {
    const uint Localization=3738170132; static readonly object Gate=new object(); readonly ICustomActionHandler inner;
    readonly MethodInfo modHist; readonly MethodInfo modChunk;
    public TextHandler(){
        inner=App.PluginManager.GetCustomHandler(Localization);Bin.Need(inner!=null,"FsLocalizationPlugin.dll is missing from Frosty's Plugins folder");
        var t=inner.GetType();
        modHist=t.GetMethod("ModifyHistogram",BindingFlags.Instance|BindingFlags.Public|BindingFlags.NonPublic);
        modChunk=t.GetMethod("ModifyChunk",BindingFlags.Instance|BindingFlags.Public|BindingFlags.NonPublic);
    }
    public HandlerUsage Usage{get{return HandlerUsage.Merge;}}
    public void SaveToMod(FrostyModWriter w,AssetEntry e){throw new NotSupportedException("Use the bf1 weapon base registration tool to build packages");}
    public IEnumerable<string> GetResourceActions(string name,byte[] data){return inner.GetResourceActions(name,data);}
    public object Load(object existing,byte[] d){return inner.Load(existing,d);}
    public void Modify(AssetEntry e,AssetManager am,RuntimeResources rt,object data,out byte[] outData){
        lock(Gate){
            var stock=am.GetEbxEntry(e.Name);
            if(stock!=null&&modHist!=null&&modChunk!=null){
                var overlay=OverlayContext.For(am);
                dynamic root=am.GetEbx(stock).RootObject;
                Guid strGuid=(Guid)root.BinaryChunk;
                Guid histGuid=(Guid)root.HistogramChunk;
                var baseStr=overlay.ReadChunk(strGuid);
                var baseHist=overlay.ReadChunk(histGuid);
                if(baseStr!=null||baseHist!=null){
                    Out.Log("overlay loc "+e.Name+" from "+(baseStr!=null?overlay.SourceFor("chunk",strGuid.ToString()):overlay.SourceFor("chunk",histGuid.ToString())));
                    if(baseStr==null)baseStr=Out.Read(am.GetChunk(am.GetChunkEntry(strGuid)));
                    if(baseHist==null)baseHist=Out.Read(am.GetChunk(am.GetChunkEntry(histGuid)));
                    var chars=(List<char>)modHist.Invoke(inner,new object[]{baseHist,data});
                    var mergedChunk=(byte[])modChunk.Invoke(inner,new object[]{baseStr,data,chars});
                    var packedChunk=Out.Pack(mergedChunk);
                    var ce=new ChunkAssetEntry{
                        Id=strGuid,
                        Sha1=Utils.GenerateSha1(packedChunk),
                        Size=packedChunk.Length,
                        OriginalSize=mergedChunk.Length,
                        LogicalSize=(uint)mergedChunk.Length,
                        H32=0,
                        FirstMip=-1,
                        IsTocChunk=true
                    };
                    rt.AddResource(new RuntimeChunkResource(ce),packedChunk);
                    int origChars=(baseHist.Length-8)/2;
                    if(chars.Count!=origChars){
                        var newHist=new byte[8+chars.Count*2];
                        Buffer.BlockCopy(baseHist,0,newHist,0,8);
                        Buffer.BlockCopy(BitConverter.GetBytes(chars.Count*2),0,newHist,4,4);
                        for(int i=0;i<chars.Count;i++)Buffer.BlockCopy(BitConverter.GetBytes(chars[i]),0,newHist,8+i*2,2);
                        var packedHist=Out.Pack(newHist);
                        var he=new ChunkAssetEntry{
                            Id=histGuid,
                            Sha1=Utils.GenerateSha1(packedHist),
                            Size=packedHist.Length,
                            OriginalSize=newHist.Length,
                            LogicalSize=(uint)newHist.Length,
                            H32=0,
                            FirstMip=-1,
                            IsTocChunk=true
                        };
                        rt.AddResource(new RuntimeChunkResource(he),packedHist);
                    }
                    var baseEbx=overlay.ReadEbx(e.Name)??Out.Read(am.GetEbxStream(stock));
                    Out.Finish(e,baseEbx,out outData);
                    return;
                }
            }
            inner.Modify(e,am,rt,data,out outData);
        }
    }
}
}
