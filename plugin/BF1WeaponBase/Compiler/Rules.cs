using System;
using System.Collections.Generic;
using System.Linq;
using System.IO;
using System.Text;

namespace WeaponLink {
public sealed partial class AntEntry {
    public bool Universal;
    public readonly Dictionary<string,string> Prototypes=new Dictionary<string,string>();
    public readonly Dictionary<string,string> Inherit=new Dictionary<string,string>();
    public readonly List<string[]> Direct=new List<string[]>(), Layers=new List<string[]>();
    public string Library, PreviewLibrary;
    // Operations compile into the same merge plan as the compatibility reader.
    static readonly Dictionary<string,string> Operations=new Dictionary<string,string> {
        {"name","name"},{"entry","root"},{"base","template"},{"menu","preview"},{"category","class"},
        {"track","clip"},{"alternative","alt"},{"borrow","use"},{"clone","copy"},{"select","pick"},
        {"stages","stage"},{"cycle","loop"},{"timemap","warp"},{"event","tag"},{"excludeLike","exempt"},
        {"pose","ammo"},{"third","world"},{"symbol","bind"},{"graph","node"},{"connect","route"}
    };
    static readonly HashSet<string> Caps=new HashSet<string>{
        "bank","selection","timeline","layers","conditions","poses","graph","dispatch"
    };
    string Decode(string text){
        var lines=text.Split('\n').Select(l=>l.Trim()).Where(l=>l!=""&&!l.StartsWith("#")).ToList();
        var formats=lines.Where(l=>l.Split('=')[0].Trim()=="format").ToList();
        Bin.Need(formats.Count==1,"missing or duplicate format");
        string version=formats[0].Substring(formats[0].IndexOf('=')+1).Trim();
        Universal=version=="6";
        if(!Universal){
            Bin.Need(version=="4"||version=="5"||version=="3","unsupported registration format "+version+"; older external streams need migration");
            return text;
        }
        var outLines=new List<string>();var seen=new HashSet<string>();
        var required=new HashSet<string>();var used=new HashSet<string>{"bank"};
        foreach(string l in lines){
            int sep=l.IndexOf('=');Bin.Need(sep>0,"invalid registration operation");
            string k=l.Substring(0,sep).Trim(),v=l.Substring(sep+1).Trim();
            Bin.Need(seen.Add(k)&&v.Length>0,"missing value or duplicate "+k);
            int dot=k.IndexOf('.');string op=dot<0?k:k.Substring(0,dot),tail=dot<0?"":k.Substring(dot+1);
            if(k=="format")continue;
            if(k=="requires"){foreach(var a in v.Split(',')){Bin.Need(Caps.Contains(a),"unsupported capability "+a);required.Add(a);}continue;}
            if(k=="library"||k=="menuLibrary"){
                Bin.Need(v.All(c=>char.IsLetterOrDigit(c)||c=='_'),"invalid library");
                if(k=="library")Library=v;else PreviewLibrary=v;continue;
            }
            if(op=="prototype"){Bin.Need(tail!=""&&Roles.Contains(tail),"unknown prototype "+tail);Prototypes.Add(tail,v);continue;}
            if(op=="inherit"){used.Add("graph");Bin.Need(tail!="","missing selector");Inherit.Add(tail,v);continue;}
            if(op=="layer"||op=="dispatch"){
                var p=v.Split('|');int count=op=="layer"?3:6;
                Bin.Need(tail!=""&&p.Length==count&&p.All(x=>x!=""),"invalid "+k);
                if(op=="layer"){used.Add("layers");Layers.Add(p);}else{used.Add("dispatch");Direct.Add(p);}
                continue;
            }
            if(op=="motion"){
                used.Add("graph");var p=v.Split(',');
                Bin.Need(tail!=""&&p.Length==3&&p.All(x=>x.Length>0&&x.Length<=8&&x.All(Uri.IsHexDigit)),"invalid symbolic motion "+k);
                Native.Add(k,v);continue;
            }
            string dest;Bin.Need(Operations.TryGetValue(op,out dest),"unsupported operation "+k);
            bool scalar=new[]{"name","entry","base","menu","category","excludeLike","third"}.Contains(op);
            Bin.Need(scalar?dot<0:tail.Length>0,"bad operand "+k);
            if(op=="entry"||op=="third"||op=="track"||op=="alternative"){
                string id=v.Split(',')[0];Bin.Need(id.Length==32&&id.All(Uri.IsHexDigit),"invalid asset key "+k);
            }
            if(op=="third"||op=="symbol"||op=="graph"||op=="connect")used.Add("graph");
            if(op=="clone"||op=="select"||op=="borrow")used.Add("selection");
            if(op=="event"||op=="stages"||op=="timemap"||op=="cycle")used.Add("timeline");
            if(op=="excludeLike")used.Add("conditions");
            if(op=="pose")used.Add("poses");
            outLines.Add(dest+(dot<0?"":"."+tail)+"="+v);
        }
        Bin.Need(used.IsSubsetOf(required),"undeclared capability "+string.Join(",",used.Except(required)));
        return string.Join("\n",outLines);
    }
    void ValidatePlan(){
        if(!Universal)return;
        Bin.Need(packed!=null&&packed.Length>0,Name+": no animation stream");
        Bin.Need(Clips.All(q=>q.Value.Value>=0)&&Alt.Keys.All(Clips.ContainsKey),"unknown alternative or negative ticks");
        Bin.Need(Direct.All(a=>Clips.ContainsKey(a[0])&&(a[5]=="preserve"||a[5]=="allow")),"invalid dispatch track or policy");
        Bin.Need(!Direct.Any(a=>a[5]=="allow")||Exempt!=null,"allow requires excludeLike");
        Bin.Need(Native.Count==0?Inherit.Count==0:Native.ContainsKey("world")&&Template==null&&
            Picks.Count+Copies.Count+Use.Count+Tags.Count+Loops.Count+Warps.Count==0&&Class==null,"incompatible graph operations");
        Bin.Need(Inherit.Keys.All(k=>!Native.ContainsKey("route."+k)),"two routes write one selector");
        Bin.Need(Direct.Select(a=>a[0]).Distinct().Count()==Direct.Count,"ambiguous dispatch track");
    }
    public string Role(string key){
        if(!Universal)return LegacyRoles[key];
        string value;Bin.Need(Prototypes.TryGetValue(key,out value),Name+": missing prototype "+key);
        return value;
    }
}

public static partial class Linker {
    // Resolve a stream by its signature and content, never by a map name or a low-id count.
    static void MatchMotion(byte[] data,int at,uint id,Dictionary<ulong,uint> motions,
        Dictionary<ulong,uint> proofs,Dictionary<ulong,byte[]> matched,bool external){
        uint type=U(data,at+36);int key;
        if(type==0xf7754a75)key=120;else if(!ClipId.TryGetValue(type,out key))return;
        int rel=(int)U(data,at+12);ulong sig=((ulong)type<<32)|U(data,at+rel-12);
        uint proof;if(!proofs.TryGetValue(sig,out proof))return;
        uint hash=2166136261;
        for(int q=at+key+16;q<at+rel-104;q++)hash=unchecked((hash^data[q])*16777619);
        if(hash!=proof)return;
        int n=(int)U(data,at+8);var normalized=new byte[n];Buffer.BlockCopy(data,at,normalized,0,n);
        if(external)id=U(data,at+key);
        Array.Clear(normalized,key,16);
        byte[] prev;
        if(matched.TryGetValue(sig,out prev)){
            Need(prev.SequenceEqual(normalized),"ambiguous shared motion "+sig.ToString("x"));
            if(external && motions[sig]<=id)return;
        }
        motions[sig]=id;matched[sig]=normalized;
    }
    static void ScanLibrary(byte[] stream,uint low,Dictionary<ulong,uint> motions,Dictionary<ulong,uint> proofs,
        Dictionary<ulong,byte[]> matched){
        Need(stream!=null&&stream.Length>60&&Encoding.ASCII.GetString(stream,28,8)=="GD.STRMb"&&
            Encoding.ASCII.GetString(stream,44,8)=="GD.REFLb"&&U(stream,36)==stream.Length-28,"invalid secondary bank");
        var seek=motions.Where(x=>x.Value==0).ToDictionary(x=>x.Key,x=>proofs[x.Key]);
        for(int p=44+(int)U(stream,52);p<stream.Length;){
            Need(p>=60&&p<=stream.Length-48,"library record bounds");
            int n=(int)U(stream,p+8);Need(n>=48&&n<=stream.Length-p&&U(stream,p+12)<=n,"library record size");
            MatchMotion(stream,p,0,motions,seek,matched,true);p+=n;
        }
        foreach(var k in seek.Keys)Need(motions[k]>0&&motions[k]<=low,"missing streamed motion "+k.ToString("x"));
    }
    sealed class Site {public uint Host,Base,Parent,Chooser,Init; public Dictionary<int,string> Tracks=new Dictionary<int,string>();}
    sealed class Routing {
        public readonly SortedDictionary<uint,Site> Sites=new SortedDictionary<uint,Site>();
        public readonly Dictionary<int,HashSet<uint>> AllowEntry=new Dictionary<int,HashSet<uint>>(),AllowCache=new Dictionary<int,HashSet<uint>>();
        public readonly List<HashSet<string>> Muted=new List<HashSet<string>>();
        public bool Skip(int w,uint id,string field){
            HashSet<uint> targets;
            if(field=="EntryConditionsRequiredFalse")return AllowEntry[w].Contains(id);
            return field=="AllTransitionConditions"&&AllowCache.TryGetValue(w,out targets)&&targets.Contains(id);
        }
        public Routing(IList<AntEntry> weapons,Schema s,Func<uint,byte[]> rec,Func<uint,uint> typ,uint end,uint state,bool front){
            var nodes=new List<uint>();var layers=new List<uint>();
            if(!front&&weapons.Any(w=>w.Direct.Count+w.Layers.Count>0)){
                for(uint id=F;id<end;id++){
                    if(typ(id)==LAYERS)layers.Add(id);
                    if(s.TypeName(typ(id))=="StateFlowNodeControllerAsset")nodes.Add(id);
                }
            }
            Func<uint,string> name=i=>s.Name(rec(i));
            Func<string,string,uint,uint> find=(label,child,ty)=>{
                var found=nodes.Where(q=>name(q)==label).Where(q=>{
                    uint x=s.Ref(rec(q),"SubjectController");return x>=F&&x<end&&typ(x)==ty&&name(x)==child;
                }).ToList();
                Need(found.Count==1,"state match count "+found.Count+": "+label+" / "+child);return found[0];
            };
            for(int w=0;w<weapons.Count;w++){
                AntEntry e=weapons[w];var mute=new HashSet<string>(e.Mute);Muted.Add(mute);
                AllowEntry[w]=new HashSet<uint>();AllowCache[w]=new HashSet<uint>();
                if(front)continue;
                foreach(var a in e.Layers){
                    var hits=layers.Where(i=>name(i)==a[0]).ToList();Need(hits.Count==1,"missing or ambiguous layer "+a[0]);
                    var children=s.Refs(rec(hits[0]),"ControllerAssets");
                    var slots=Enumerable.Range(0,children.Length).Where(j=>children[j]>=F&&children[j]<end&&s.TypeName(typ(children[j]))==a[1]&&name(children[j])==a[2]).ToList();
                    Need(slots.Count==1&&mute.Add(a[0]+"/"+slots[0]),"missing or duplicate layer child "+a[2]);
                }
                foreach(var a in e.Direct){
                    uint host=find(a[1],a[2],CTRL),parent=find(a[3],a[4],CHOOSE);
                    uint orig=s.Ref(rec(host),"SubjectController"),choose=s.Ref(rec(parent),"SubjectController");
                    uint init=s.Ref(rec(parent),"SubjectControllerInitParams");
                    Need(s.Ref(rec(choose),"IndexAsset")==state&&s.TypeName(typ(init))=="NullTag"&&
                        s.TypeName(typ(s.Ref(rec(host),"SubjectControllerInitParams")))=="ClipInitParam","incompatible state "+a[1]);
                    Site site;
                    if(!Sites.TryGetValue(host,out site))Sites.Add(host,site=new Site{Host=host,Base=orig,Parent=parent,Chooser=choose,Init=init});
                    Need(site.Parent==parent&&!site.Tracks.ContainsKey(w),"conflicting dispatch at "+a[1]);
                    site.Tracks.Add(w,a[0]);
                    if(a[5]=="allow"){AllowEntry[w].Add(host);AllowCache[w].Add(parent);}
                }
            }
        }
    }
    static void Dispatch(Routing plan,IList<AntEntry> weapons,int columns,uint end,Schema s,Func<uint,byte[]> rec,
        Dictionary<byte[],uint> keys,List<byte[]> added,SortedDictionary<uint,byte[]> edits,List<Report> reports,Builder build){
        foreach(var site in plan.Sites.Values){
            build.Phase(added.Count,"3/"+site.Host.ToString("x8"));
            byte[] host;if(!edits.TryGetValue(site.Host,out host))host=rec(site.Host);
            var cells=Enumerable.Repeat(site.Base,columns+weapons.Count).ToArray();
            foreach(var binding in site.Tracks.OrderBy(k=>k.Key)){
                var e=weapons[binding.Key];string label=binding.Value;
                var files=e.Records().ToDictionary(x=>Key(x,ClipId[U(x,36)]),new Bin.KeyEq());
                var spec=e.Clips[label];var clip=files[spec.Key];
                if(!s.Has(U(clip,36))){byte[] key;Need(e.Alt.TryGetValue(label,out key),"missing alternative "+label);clip=files[key];}
                Need(s.Has(U(clip,36)),"unsupported dispatch clip "+label);
                uint cid=build.Base+(uint)added.Count;
                var raw=Embed(clip,cid,e.Name+"/"+label,keys);
                var ctrl=rec(site.Base);int off=Ptr(raw,ClipId[U(raw,36)]-8);
                uint channels=U(raw,off+72);
                Need(Vec(ctrl).Length==1&&s.TypeName(U(rec(channels),36))=="ChannelToDofAsset","invalid dispatch binding");
                if(U(raw,36)==0xe614683a)Need(U(raw,48)>0&&U(raw,64)==U(rec(channels),48)&&
                    (ulong)U(raw,48)*U(raw,64)*4==U(raw,96),"dispatch RAW channel count");
                uint orig=Vec(ctrl)[0];
                if(orig>=F&&orig<end){
                    var old=rec(orig);int offset;
                    if(ClipId.TryGetValue(U(old,36),out offset))Need(U(old,Ptr(old,offset-8)+72)==channels,"dispatch rig mismatch "+label);
                }
                added.Add(raw);uint id=cid+1;
                P(ctrl,s.Find(ctrl,"__guid"),id);P(ctrl,Ptr(ctrl,56),cid);
                if(spec.Value!=0)PF(ctrl,s.Find(ctrl,"NumTicks"),spec.Value);
                Name(ctrl,64,label);added.Add(ctrl);cells[columns+binding.Key]=id;
                if(reports!=null){var report=reports.Single(r=>r.Weapon==e.Name);report.Clips++;report.Clones++;report.Notes.Add("dispatch "+label);report.Unused.Remove(label);}
            }
            var chooser=rec(site.Chooser);uint router=build.Base+(uint)added.Count;
            P(chooser,s.Find(chooser,"__guid"),router);Name(chooser,64,"WL_"+s.Name(host));
            build.Share(router,site.Base,cells[columns]);
            added.Add(chooser);
            build.Set(site.Host,s.Find(host,"SubjectController"),router);
            build.Set(site.Host,s.Find(host,"SubjectControllerInitParams"),site.Init);
edits[site.Host]=host;
        }
    }
}
}
