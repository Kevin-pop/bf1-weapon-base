using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;

namespace WeaponLink {
/// <summary>One weapon's animation registration. Text so that mod authors can read and diff it.</summary>
public sealed partial class AntEntry {
    public Dictionary<string,string> Native = new Dictionary<string,string>(); public string Name, Template, Preview; public byte[] Root;
    // clip label -> (stream key, ticks at 60 per second; 0 keeps the template's timing)
    public Dictionary<string,KeyValuePair<byte[],int>> Clips=new Dictionary<string,KeyValuePair<byte[],int>>();
    // format 2: take one selector from another stock weapon; reuse that weapon's class; loop points; time map and single time tags of a clip
    public HashSet<string> Mute=new HashSet<string>(); public string Class, Exempt; public Dictionary<string,byte[]> Alt=new Dictionary<string,byte[]>(); public Dictionary<string,string> Use=new Dictionary<string,string>(); public Dictionary<string,float[]> Loops=new Dictionary<string,float[]>(); public Dictionary<string,SortedDictionary<float,float>> Warps=new Dictionary<string,SortedDictionary<float,float>>(); public Dictionary<string,Dictionary<string,float[]>> Tags=new Dictionary<string,Dictionary<string,float[]>>();
    static float F(string s){return float.Parse(s,System.Globalization.CultureInfo.InvariantCulture);}
    byte[] packed;
    /// The weapon's clips, in the same record form as a stock weapon stream. The registration carries them compressed behind its text.
    public List<byte[]> Records(){
        Bin.Need(packed!=null,Name+" is an older package without its own clips. Use the version made for BF1 Weapon Link 0.3.0 or later");
        byte[] d;using(var i=new MemoryStream(packed))using(var z=new System.IO.Compression.DeflateStream(i,System.IO.Compression.CompressionMode.Decompress))using(var o=new MemoryStream()){z.CopyTo(o);d=o.ToArray();}
        Bin.Need(d.Length>60&&Encoding.ASCII.GetString(d,28,8)=="GD.STRMb"&&Encoding.ASCII.GetString(d,44,8)=="GD.REFLb"&&Bin.U(d,36)==d.Length-28,"clip stream of "+Name);
        var l=new List<byte[]>();int p=44+(int)Bin.U(d,52);while(p<d.Length){int n=(int)Bin.U(d,p+8);Bin.Need(n>48&&p+n<=d.Length,"clip record of "+Name);var r=new byte[n];Buffer.BlockCopy(d,p,r,0,n);l.Add(r);p+=n;}
        return l;
    }
    public bool Retimed(string clip){return Warps.ContainsKey(clip)||Tags.ContainsKey(clip);}
    public readonly Dictionary<string,string> Copies=new Dictionary<string,string>(); public readonly List<string[]> Picks=new List<string[]>();
    public string[] AmmoBones;
    public readonly SortedDictionary<int,string> Ammo=new SortedDictionary<int,string>();
    public static AntEntry Parse(byte[] raw){
        var e=new AntEntry(); int cut=Array.IndexOf(raw,(byte)0); // text, one zero byte, clips
        if(cut>=0){e.packed=raw.Skip(cut+1).ToArray();raw=raw.Take(cut).ToArray();}
        foreach(var line in e.Decode(new UTF8Encoding(false,true).GetString(raw)).Split('\n')){
            int i=line.IndexOf('='); if(i<0||line[0]=='#'){
                Bin.Need(!line.TrimStart().StartsWith("ammo.",StringComparison.Ordinal),"expected ammo.<count>=clip or ammo.bones=list");continue;}
            string k=line.Substring(0,i).Trim(), v=line.Substring(i+1).Trim();
            if(k=="name")e.Name=v; else if(k=="template")e.Template=v; else if(k=="preview")e.Preview=v; else if(k=="root")e.Root=Bin.Hex(v);
            else if(k.StartsWith("clip.")){var p=v.Split(',');e.Clips.Add(k.Substring(5),new KeyValuePair<byte[],int>(Bin.Hex(p[0]),p.Length>1?int.Parse(p[1]):0));}
            else if(k=="ammo.bones"){
                Bin.Need(e.AmmoBones==null,"duplicate ammo.bones");
                e.AmmoBones=v.Split(',').Select(z=>z.Trim()).ToArray();
                Bin.Need(e.AmmoBones.All(z=>z.StartsWith("Wep_",StringComparison.Ordinal)&&z!="Wep_Root")&&
                    e.AmmoBones.Distinct().Count()==e.AmmoBones.Length,"ammo.bones needs distinct WeaponParts bones: "+v);
            }
            else if(k.StartsWith("ammo.")){
                int count;
                Bin.Need(int.TryParse(k.Substring(5),out count)&&count>=0&&count<ushort.MaxValue&&k=="ammo."+count&&!e.Ammo.ContainsKey(count)
                    &&v.Length>0,"invalid or duplicate "+k+" (expected ammo.0 through the final contiguous pose)");
                e.Ammo.Add(count,v);
            }
            else if(k=="exempt"){Bin.Need(e.Exempt==null&&v.Length>0,"invalid exempt");e.Exempt=v;}
            else if(k=="class")e.Class=v;
            else if(k.StartsWith("mute."))e.Mute.Add(k.Substring(5)); // mute.<layer>/<slot>: this weapon gets no movement from that slot
            else if(k.StartsWith("alt."))e.Alt.Add(k.Substring(4),Bin.Hex(v)); // RAW stand-in for levels that do not define the clip's own type
            else if(k.StartsWith("use."))e.Use.Add(k.Substring(4),v);
            else if(k.StartsWith("copy."))e.Copies.Add(k.Substring(5),v); // copy.<new>=<stock clip>: a second player with its own clip, length and time tags
            else if(k=="rounds"){ // short form of pick.reload: rounds=<left in the gun>:<clip>,...  low:<clip> is used when less than one full magazine is left
                var by=v.Split(',').Select(q=>q.Split(':')).ToList();Bin.Need(by.All(p=>p.Length==2),"rounds: "+v);int no;bool low=by.Any(p=>p[0].Trim()=="low");Bin.Need(by.All(p=>p[0].Trim()=="low"||int.TryParse(p[0],out no))&&by.Any(p=>p[0].Trim()=="0"),"rounds needs numbers and the empty gun (0)");
                foreach(var p in by.Where(p=>p[0].Trim()!="low").OrderByDescending(p=>int.Parse(p[0])))e.Picks.Add(new[]{"reload",p[1].Trim(),"left:"+p[0].Trim()+(low?",low:0":"")});foreach(var p in by.Where(p=>p[0].Trim()=="low"))e.Picks.Add(new[]{"reload",p[1].Trim(),"low:1"});}
            else if(k.StartsWith("pick.")){int q=k.LastIndexOf('/');Bin.Need(q>5,"pick needs selector/clip: "+k);e.Picks.Add(new[]{k.Substring(5,q-5),k.Substring(q+1),v});} // pick.<reload, bolt or selectors joined by +>/<clip>=<signal:value>,...|...  or else
            else if(k.StartsWith("stage.")){var t=v.Split(',').Select(F).ToArray();Dictionary<string,float[]> own;if(!e.Tags.TryGetValue(k.Substring(6),out own))e.Tags[k.Substring(6)]=own=new Dictionary<string,float[]>();for(int q=0;q<t.Length;q++){Bin.Need(q==0||t[q]>t[q-1],"stages must rise: "+k);own.Add("Reload_Stage"+(q+1)+"_Branch",new[]{t[q]});}} // stage.<clip>=where an interrupted reload goes on, one time per stage
            else if(k.StartsWith("loop."))e.Loops.Add(k.Substring(5),v.Split(',').Select(F).ToArray());
            else if(k.StartsWith("warp.")){var m=new SortedDictionary<float,float>();foreach(var q in v.Split(',')){var p=q.Split(':');m.Add(F(p[0]),F(p[1]));}e.Warps.Add(k.Substring(5),m);}
            else if(k.StartsWith("tag.")){var t=k.Substring(4);int j=t.IndexOf('/');Bin.Need(j>0,"tag needs clip/signal: "+k);Dictionary<string,float[]> d;if(!e.Tags.TryGetValue(t.Substring(0,j),out d))e.Tags[t.Substring(0,j)]=d=new Dictionary<string,float[]>();d.Add(t.Substring(j+1),v.Split(',').Select(F).ToArray());}
            else if(k=="world"||k.StartsWith("bind.")||k.StartsWith("motion.")||k.StartsWith("node.")||k.StartsWith("route."))e.Native.Add(k,v); else if(k!="format")throw new InvalidDataException("bf1 weapon base: unknown field "+k);
        }
        Bin.Need(!string.IsNullOrEmpty(e.Name)&&(e.Native.ContainsKey("world")?string.IsNullOrEmpty(e.Template):!string.IsNullOrEmpty(e.Template))&&e.Root!=null&&e.Root.Length==16,"incomplete weapon registration");
        foreach(var x in e.Copies)Bin.Need(e.Clips.ContainsKey(x.Key),"copy."+x.Key+" has no clip."+x.Key);
        if(e.Ammo.Count!=0||e.AmmoBones!=null){
            Bin.Need(e.AmmoBones!=null&&e.Ammo.Count>=2&&e.Ammo.Keys.Last()==e.Ammo.Count-1,
                e.Name+": ammo.bones and consecutive ammo.0 through ammo.N required (positive N)");
            foreach(var pair in e.Ammo){
                string label=pair.Value;
                Bin.Need(e.Clips.ContainsKey(label)&&e.Clips[label].Key.Length==16&&e.Clips[label].Value==1,
                    e.Name+": ammo."+pair.Key+" needs clip."+label+"=<16-byte key>,1");
            }
        }
        e.ValidatePlan();if(e.Preview==null)e.Preview=e.Template;
        return e;
    }
}
public static partial class Linker {
    const uint ROOT=0x562f166c, ATTR=0x17061ca5, CHOOSE=0x0b2447bd, CTRL=0xc6094710, PLAYER=0x00030172, ENUM=0x29b176c, MEMBER=0x49fa6dbf, LOOP=0xf4bf21f0, LAYERS=0x3d544878;
    static readonly HashSet<uint> Stop=new HashSet<uint>{ROOT,ATTR,ENUM,MEMBER,0x122713f1,0x6339241e,0xb6669a18,0xc3ff937f,0xc1c51e53,0x73c6d935,0xbd0ef73c,0xe614683a,0x13fc15f6,0xf8ff03e3,0xf7754a75,0x5554e672,0x9ef0b474,0xc9955f48};
    static int SelfField(uint ty){return ty==ATTR||ty==MEMBER?72:ty==PLAYER?104:88;}
    // Clip types: offset of the record's own id. The eight bytes before it point to the part that names the channel list.
    static readonly Dictionary<uint,int> ClipId=new Dictionary<uint,int>{{0xe614683a,152},{0x13fc15f6,88},{0xf8ff03e3,200},{0x5554e672,184}};
    static byte[] Key(byte[] r,int p){var g=new byte[16];for(int i=0;i<4;i++)g[i]=r[p+3-i];g[4]=r[p+5];g[5]=r[p+4];g[6]=r[p+7];g[7]=r[p+6];Buffer.BlockCopy(r,p+8,g,8,8);return g;}
    /// A stream names clips and channel lists by key. Inside a bank both are record ids.
    static byte[] Embed(byte[] source,uint id,string title,Dictionary<byte[],uint> keys){
        var r=(byte[])source.Clone();int at=ClipId[U(r,36)],d=Ptr(r,at-8);Need(d+104==U(r,12)&&U(r,d+20)==0x709efcca,"clip layout "+title);
        uint channels;Need(keys.TryGetValue(Key(r,d+72),out channels)&&channels>=F,"this level has no channel list for "+title);
        for(int i=0;i<16;i++)r[at+i]=r[d+72+i]=0;P(r,at,id);P(r,d+72,channels);
        using(var h=System.Security.Cryptography.SHA256.Create())Buffer.BlockCopy(h.ComputeHash(Encoding.UTF8.GetBytes("BF1-WeaponLink/"+title)),0,r,d+92,4);
        return r;
    }
    public sealed class Report{public string Weapon;public int Column,Cells,Clones,Clips,Tags;public List<string> Unused=new List<string>();public List<string> Notes=new List<string>();}

    /// Give a retimed player its own time tags. The stock tags belong to the stock clip and are shared with the stock weapon.
    static int Retime(Schema s,Func<uint,byte[]> rec,byte[] player,AntEntry e,string clip,float was,float now,ref uint next,List<byte[]> late){
        uint set=s.Ref(player,"TagCollectionSet"); if(set==0)return 0;
        SortedDictionary<float,float> w; var pts=new SortedDictionary<float,float>(); if(e.Warps.TryGetValue(clip,out w))foreach(var p in w)pts[p.Key]=p.Value; if(!pts.ContainsKey(0))pts[0]=0; if(!pts.ContainsKey(was))pts[was]=now;
        var ks=pts.Keys.ToArray(); var vs=pts.Values.ToArray(); for(int i=1;i<vs.Length;i++)Need(vs[i]>=vs[i-1],"time map of "+clip+" runs backwards"); Need(vs[vs.Length-1]<=Math.Max(now,was)+.01f,"time map of "+clip+" passes the end");
        Func<float,float> W=t=>{if(t>=ks[ks.Length-1])return vs[vs.Length-1]+(t-ks[ks.Length-1]);int i=1;while(ks[i]<t)i++;return vs[i-1]+(vs[i]-vs[i-1])*(t-ks[i-1])/(ks[i]-ks[i-1]);};
        var ids=new List<uint>{set}; foreach(var c in s.Refs(rec(set),"TagCollectionKeys"))if(c!=0){ids.Add(c);foreach(var t in s.Refs(rec(c),"TagKeys"))if(t!=0)ids.Add(t);}
        ids=ids.Distinct().ToList(); var map=new Dictionary<uint,uint>(); foreach(var i in ids)map[i]=next++;
        var done=new HashSet<string>(); Dictionary<string,float[]> own; e.Tags.TryGetValue(clip,out own); int count=0;
        foreach(var i in ids){
            var r=rec(i); int rel=(int)U(r,12); bool seen=false; for(int o=48;o+4<=rel;o+=4){uint v=U(r,o),nv;if(v==i)seen=true;if(map.TryGetValue(v,out nv))P(r,o,nv);} Need(seen,"tag record without its own id");
            int a=s.Find(r,"StartLinkOffset"),b=s.Find(r,"EndLinkOffset");
            if(a>0&&b>0){float from=Fl(r,a),span=Fl(r,b),to=W(from),len=Math.Max(0,W(from+span)-to); uint sig=s.Ref(r,"BranchTypeAsset");if(sig==0)sig=s.Ref(r,"BranchType");if(sig==0)sig=s.Ref(r,"ValueAsset"); string name=sig!=0?s.Name(rec(sig)):s.Name(r); float[] v;
                if(own!=null&&own.TryGetValue(name,out v)){to=v[0];if(v.Length>1)len=v[1];done.Add(name);}
                else Need(own==null||!name.StartsWith("Reload_Stage")||!own.Keys.Any(q=>q.StartsWith("Reload_Stage")),clip+" has no time for "+name);
                float over0=Math.Max(0,from+span-was); Need(to>=0&&to+len<=Math.Max(now,was)+.51f+over0,"tag "+name+" of "+clip+" passes the end"); PF(r,a,to);PF(r,b,len);count++;
                int f=s.Find(r,"Value"); if(sig!=0&&f>0&&s.Find(r,"SplineStorageFlags")>0&&Fl(r,f)==was)PF(r,f,now);}
            late.Add(r);
        }
        if(own!=null)foreach(var k in own.Keys)Need(done.Contains(k),"no tag "+k+" in "+clip+(k.StartsWith("Reload_Stage")?". Copy a stock reload that has this many stages":""));
        int at=s.Find(player,"TagCollectionSet");P(player,at,map[set]);return count;
    }
    const uint SEQ=0x7c2d1ab5, TABLE=0x9679f1c2, PICK=0x1f011499, FIELD=0x10f490d0;
    static readonly string[] ReloadSelectors={"Wep_Attachment_NoAddOn_ClipFull_ReloadChooser","Wep_Attachment_NoAddOn_ClipEmpty_ReloadChooser","Wep_Attachment_ReloadClip_SingleLoop_ReloadChooser"};
    /// A stock selection table: rows of (target node, one wanted value per field). Values: -1 = any number, 2 = either state.
    sealed class Table{public List<string> Names=new List<string>();public List<byte[]> Fields=new List<byte[]>();public List<KeyValuePair<uint,int[]>> Rows=new List<KeyValuePair<uint,int[]>>();public byte[] Head,RowHead,CellHead;}
    static Table ReadTable(byte[] r){
        var t=new Table{Head=r.Take(48).ToArray()}; Need(U(r,36)==TABLE,"not a selection table"); int rows=(int)U(r,64),rp=Ptr(r,72),cols=(int)U(r,80),cp=Ptr(r,88),rel=(int)U(r,12);
        for(int i=0;i<cols;i++){int at=16+(int)U(r,cp+8*i+4),q=16+(int)U(r,at+44),n=(int)U(r,at+32);Need(U(r,at+20)==FIELD&&q==at+118&&q+n<=rel,"table field");var f=new byte[(118+n+7)/8*8];Buffer.BlockCopy(r,at,f,0,118+n);t.Fields.Add(f);t.Names.Add(Encoding.ASCII.GetString(r,q,n-1));}
        for(int i=0;i<rows;i++){int at=16+(int)U(r,rp+8*i+4);Need(U(r,at+32)==cols,"table row");if(t.RowHead==null)t.RowHead=r.Skip(at).Take(32).ToArray();int q=16+(int)U(r,at+44);var v=new int[cols];
            for(int j=0;j<cols;j++){int c=16+(int)U(r,q+8*j+4);if(t.CellHead==null)t.CellHead=r.Skip(c).Take(32).ToArray();v[j]=(int)U(r,c+32);}t.Rows.Add(new KeyValuePair<uint,int[]>(U(r,at+48),v));}
        return t;}
    /// Short names of the conditions people need most. Any other signal that a stock table uses can be written with its full name.
    static readonly Dictionary<string,string> Signal=new Dictionary<string,string>{{"left","ANT.Weapon.NumberOfBulletsLeft"},{"loaded","Game.Weapon.BulletsLeftInGun"},{"last","Game.Weapon.LastRoundChambered"},{"low","Ant.Weapon.LessThanOneFullMagazineLeft"},{"spare","1P_NumberOfBulletsLeftInMags"},{"alt","Game.Weapon.AltReload"},{"mode","WeaponAnimType"},{"zoom","Game.Character.Zoom"},{"prone","Game.Character.Prone"},{"crouch","Game.Character.Crouch"},{"sprint","Game.Character.Sprint"},{"supported","Game.Character.Weapon.isSupported"},{"kbullet","Game.Weapon.1P.isKbullet"}};
    static uint stockTableUser(uint table,List<int> pos,byte[] d,Schema s,Func<uint,byte[]> rec){for(int i=0;i<pos.Count;i++)if(U(d,pos[i]+36)==PICK&&s.Ref(rec(F+(uint)i),"ContextDatabaseAsset")==table)return F+(uint)i;Need(false,"no stock table selector");return 0;}
    static byte[] WriteTable(Table t,uint id,string name){
        var o=new List<byte>(t.Head);var fix=new List<int>(); Action<uint> w=v=>{o.Add((byte)(v>>24));o.Add((byte)(v>>16));o.Add((byte)(v>>8));o.Add((byte)v);}; Action pad=()=>{while(o.Count%8!=0)o.Add(0);};
        Action<int,int> point=(slot,to)=>{uint v=(uint)(to-16);o[slot+4]=(byte)(v>>24);o[slot+5]=(byte)(v>>16);o[slot+6]=(byte)(v>>8);o[slot+7]=(byte)v;fix.Add(slot-16);};
        uint n=(uint)name.Length+1; w(n);w(n);w(0);w(0); w((uint)t.Rows.Count);w((uint)t.Rows.Count);w(0);w(0); w((uint)t.Fields.Count);w((uint)t.Fields.Count);w(0);w(0); w(0);w(0); w(id);w(0);w(0);w(0);
        Need(o.Count==120,"table layout"); point(56,120);o.AddRange(Encoding.ASCII.GetBytes(name));o.Add(0);pad();
        int rp=o.Count;for(int i=0;i<t.Rows.Count;i++){w(0);w(0);} int cp=o.Count;for(int i=0;i<t.Fields.Count;i++){w(0);w(0);} point(72,rp);point(88,cp);
        for(int i=0;i<t.Rows.Count;i++){point(rp+8*i,o.Count);o.AddRange(t.RowHead);int a=o.Count;uint k=(uint)t.Fields.Count;w(k);w(k);w(0);w(0);w(t.Rows[i].Key);w(0);w(0);w(0);int q=o.Count;point(a+8,q);for(int j=0;j<k;j++){w(0);w(0);}
            for(int j=0;j<k;j++){point(q+8*j,o.Count);o.AddRange(t.CellHead);w((uint)t.Rows[i].Value[j]);w(0);w(0);w(0);}}
        for(int i=0;i<t.Fields.Count;i++){int at=o.Count;point(cp+8*i,at);var f=t.Fields[i];int len=(int)U(f,32),keep=i<t.Fields.Count-1?f.Length:(118+len+3)/4*4;o.AddRange(f.Take(keep));point(at+40,at+118);}
        int rel=o.Count;fix.Sort();w((uint)fix.Count);foreach(var f in fix)w((uint)f); var r=o.ToArray();P(r,8,(uint)r.Length);P(r,12,(uint)rel);return r;}
    /// Reads every stock table of a bank and writes it again. Returns "name: same" or the first difference, for tests.
    public static List<string> CheckTables(byte[] d){
        var l=new List<string>();int st=(int)U(d,4)+4,rf=st+16;var s=new Schema(d,rf);for(int p=rf+(int)U(d,rf+8);p<d.Length;p+=(int)U(d,p+8)){if(U(d,p+36)!=TABLE)continue;var r=new byte[(int)U(d,p+8)];Buffer.BlockCopy(d,p,r,0,r.Length);string n=s.Name(r),say="same";
            try{var o=WriteTable(ReadTable(r),U(r,104),n);if(o.Length!=r.Length)say="length "+o.Length+" for "+r.Length;else for(int i=0;i<r.Length;i++)if(o[i]!=r[i]){say="differs at "+i.ToString("x");break;}}catch(Exception x){say=x.Message;}l.Add(n+"\t"+say);}
        return l;}
    internal static void Lower(byte[] d,IList<AntEntry> weapons,bool frontend,List<Report> reports,Func<string,byte[]> library,Builder build){
        Need(U(d,0)==3&&U(d,8)==3,"not a level ANT bank"); int st=(int)U(d,4)+4; Need(U(d,st+8)==d.Length-st,"stream size");
        int tabEnd=60+(int)U(d,56);
        var keys=new Dictionary<byte[],uint>(new Bin.KeyEq());
        for(int p=60;p<tabEnd;p+=20){var k=new byte[16];Buffer.BlockCopy(d,p,k,0,16);keys.Add(k,BitConverter.ToUInt32(d,p+16));}
        var pos=new List<int>(); int rf=st+16; for(int p=rf+(int)U(d,rf+8);p<d.Length;p+=(int)U(d,p+8))pos.Add(p);
        Need(pos.Count+1==U(d,12),"record count"); uint end=F+(uint)pos.Count;
        Func<uint,byte[]> Rec=id=>{int p=pos[(int)(id-F)],z=(int)U(d,p+8);var r=new byte[z];Buffer.BlockCopy(d,p,r,0,z);return r;};
        Func<uint,int,uint> Field=(id,o)=>U(d,pos[(int)(id-F)]+o);
        Func<uint,uint> Typ=id=>Field(id,36);
        // the weapon enum, reached from any root
        uint anyRoot=0; for(int i=0;i<pos.Count&&anyRoot==0;i++)if(U(d,pos[i]+36)==ROOT)anyRoot=F+(uint)i;
        Need(anyRoot!=0,"no weapon roots"); uint state=Field(Field(anyRoot,104),88),en=Field(state,88);
        var enumRec=Rec(en); Need(Typ(en)==ENUM&&Text(enumRec,64)=="SpecificWeapon_Enumeration","weapon enum");
        var members=Vec(enumRec); int columns=members.Length; var byName=new Dictionary<string,int>(StringComparer.OrdinalIgnoreCase);
        var values=new HashSet<uint>(); foreach(var x in members){uint v=Field(x,104);Need(v<columns&&values.Add(v),"enum values");byName[Text(Rec(x),48)]=(int)v;} // array order differs from the value; selectors use the value
        var roots=new Dictionary<int,uint>(); var choosers=new List<uint>();
        for(int i=0;i<pos.Count;i++){uint ty=U(d,pos[i]+36),id=F+(uint)i;
            if(ty==CHOOSE&&U(d,pos[i]+104)==state)choosers.Add(id);
            else if(ty==ROOT){int c=(int)Field(Field(Field(id,104),104),104);if(!roots.ContainsKey(c)&&Text(Rec(id),64).StartsWith("1P_",StringComparison.OrdinalIgnoreCase))roots[c]=id;}}
        Func<string,int> Column=title=>{int c;Need(byName.TryGetValue(title,out c)&&roots.ContainsKey(c),"template "+title+" has no first-person root");return c;};
        var schema=new Schema(d,rf); var selector=choosers.ToDictionary(x=>x,x=>Text(Rec(x),64));
        var added=new List<byte[]>(); uint next=build.Base; uint low=U(d,48);
        var plan=new Routing(weapons,schema,Rec,Typ,end,state,frontend);
        build.Result.Width=columns;var newMembers=new List<uint>(); var cells=choosers.ToDictionary(x=>x,x=>new uint[weapons.Count]); var rows=choosers.ToDictionary(x=>x,x=>Vec(Rec(x)));
        foreach(var r in rows.Values)Need(r.Length==columns,"selector length");
        var kidsMemo=new Dictionary<uint,uint[]>();
        Func<uint,uint[]> Kids=id=>{uint[] k;if(kidsMemo.TryGetValue(id,out k))return k;int p=pos[(int)(id-F)],e=(int)U(d,p+12);var l=new List<uint>();
            for(int o=48;o+4<=e;o+=4){uint v=U(d,p+o);if(v<F||v>=end||v==id||l.Contains(v))continue;uint ty=Typ(v);if(Stop.Contains(ty)||(ty==CHOOSE&&Field(v,104)==state))continue;l.Add(v);}
            return kidsMemo[id]=l.ToArray();};
        // Clips chosen by conditions. Every copied clip gets its own player, and a selection table in front of the selectors picks one.
        Dictionary<string,byte[]> signals=null; uint stockTable=0;
        Action<AntEntry,Func<uint,uint>,Report,Dictionary<uint,uint>,Action<uint,Dictionary<uint,uint>,Dictionary<uint,string>,Dictionary<uint,bool>,Dictionary<string,uint>,List<byte[]>>,int> Branch=(e,cellOf,rep,baseMap,Emit,w)=>{
            Func<uint,HashSet<uint>> Below=id=>{var l=new HashSet<uint>();var todo=new Stack<uint>();todo.Push(id);while(todo.Count>0){var q=todo.Pop();if(!l.Add(q))continue;if(Typ(q)!=CTRL&&!Stop.Contains(Typ(q)))foreach(var kid in Kids(q))todo.Push(kid);}return l;};
            Func<string,List<uint>> Gates=t=>(t=="reload"?ReloadSelectors:t=="bolt"?new[]{"Wep_SniperBoltActionChooser"}:t.Split('+')).Select(z=>{var hit=choosers.Where(c=>selector[c]==z).ToList();Need(hit.Count==1,e.Name+": no selector "+z);return hit[0];}).ToList();
            // the players a weapon has in some selectors, by the one clip each of them plays
            Func<Func<uint,uint>,IEnumerable<uint>,Dictionary<string,uint>> Units=(cell,list)=>{var found=new Dictionary<string,uint>();foreach(var g in list){uint top=cell(g);if(Typ(top)==CTRL){string t=Text(Rec(top),64);if(!found.ContainsKey(t))found[t]=top;continue;}
                foreach(var q in Below(top).OrderBy(z=>z))if(Typ(q)==SEQ){var plays=Below(q).Where(z=>Typ(z)==CTRL).Select(z=>Text(Rec(z),64)).Distinct().ToList();if(plays.Count==1&&!found.ContainsKey(plays[0]))found[plays[0]]=q;}}return found;};
            var picked=e.Picks.Select(z=>z[0]).Distinct().ToList(); var near=Gates("reload").Concat(picked.SelectMany(Gates)).Distinct().ToList();
            var unit=Units(cellOf,near); var play=new Dictionary<string,uint>(); foreach(var u0 in unit)play[u0.Key]=baseMap.ContainsKey(u0.Value)?baseMap[u0.Value]:u0.Value;
            foreach(var copy in e.Copies){
                // copy.<new>=<stock clip> takes the template's player, <weapon>/<stock clip> the one of any other stock weapon
                int slash=copy.Value.IndexOf('/'); string want=copy.Value.Substring(slash+1); var source=unit; uint seq;
                if(slash>0){int col;Need(byName.TryGetValue(copy.Value.Substring(0,slash),out col),e.Name+": copy."+copy.Key+": no stock weapon "+copy.Value.Substring(0,slash));source=Units(c=>rows[c][col],near);if(!source.ContainsKey(want))source=Units(c=>rows[c][col],choosers);}
                else if(!source.ContainsKey(want))source=Units(cellOf,choosers);
                Need(!unit.ContainsKey(copy.Key)&&source.TryGetValue(want,out seq),e.Name+": copy."+copy.Key+" needs a player with one clip, for example "+string.Join(", ",source.Keys.OrderBy(z=>z.IndexOf("eload")<0).Take(16))); seq=source[want];
                var set=Below(seq); var on=new Dictionary<uint,bool>(); foreach(var q in set)on[q]=Below(q).Any(z=>Typ(z)==CTRL); var list=set.Where(q=>on[q]).OrderBy(q=>q).ToList();
                var own=new Dictionary<uint,uint>(); foreach(var q in list)own[q]=next++; var title=new Dictionary<uint,string>(); foreach(var q in list)if(Typ(q)==CTRL)title[q]=copy.Key; var tail=new List<byte[]>(); var hold=new Dictionary<string,uint>();
                byte[] clip,alt;var file=e.Records().ToDictionary(z=>Key(z,ClipId[U(z,36)]),new Bin.KeyEq());Need(file.TryGetValue(e.Clips[copy.Key].Key,out clip),"clip data missing: "+e.Name+"/"+copy.Key);if(!schema.Has(U(clip,36)))Need(e.Alt.TryGetValue(copy.Key,out alt)&&file.TryGetValue(alt,out clip)&&schema.Has(U(clip,36)),"this level cannot hold clip "+e.Name+"/"+copy.Key);
                uint cid=next++;hold[copy.Key]=cid;tail.Add(Embed(clip,cid,e.Name+"/"+copy.Key,keys)); foreach(var q in list)Emit(q,own,title,on,hold,tail); added.AddRange(tail); Need(build.Base+(uint)added.Count==next,"record ids of "+copy.Key); play[copy.Key]=own[seq]; rep.Clones+=list.Count;rep.Clips++;
            }
            if(picked.Count==0)return;
            if(signals==null||schema.Name(Rec(stockTable))!=e.Role("table")){stockTable=0; // field descriptions, copied from the stock tables that already use each signal
                signals=new Dictionary<string,byte[]>(StringComparer.OrdinalIgnoreCase); var all=new List<uint>(); for(int i=0;i<pos.Count;i++)if(U(d,pos[i]+36)==TABLE){uint q=F+(uint)i;if(schema.Name(Rec(q))==e.Role("table")){stockTable=q;all.Insert(0,q);}else all.Add(q);}
                Need(stockTable!=0,"no stock table to copy from"); foreach(var q in all){Table t;try{t=ReadTable(Rec(q));}catch(InvalidDataException){continue;}foreach(var f in t.Fields){uint by=U(f,48);if(by<F||by>=end)continue;string s=schema.Name(Rec(by));if(!signals.ContainsKey(s))signals[s]=f;}}}
            var model=ReadTable(Rec(stockTable));
            foreach(var group in picked){
                var gates=Gates(group); bool reload=group=="reload"; var mine=new List<KeyValuePair<string,Dictionary<string,int>>>(); string other=null;
                foreach(var p in e.Picks.Where(z=>z[0]==group))foreach(var one in p[2].Split('|')){
                    if(one.Trim()=="else"){Need(other==null,e.Name+": two else clips in "+group);other=p[1];continue;}
                    var c=new Dictionary<string,int>(); Action<string,int> put=(s,v)=>{int prior;Need(!c.TryGetValue(s,out prior)||prior==v,e.Name+": "+p[1]+" asks for two values of "+s);c[s]=v;};
                    foreach(var part in one.Split(',')){var kv=part.Trim().Split(':');string s=kv[0];int v=1;Need(kv.Length<=2&&s.Length>0&&(kv.Length==1||int.TryParse(kv[1],out v)),e.Name+": condition "+part);
                        if(s=="empty"){put(Signal["loaded"],1-v);continue;} string full;if(Signal.TryGetValue(s,out full))s=full;put(s,v);if(s==Signal["left"])put(Signal["loaded"],v>0?1:0);}
                    mine.Add(new KeyValuePair<string,Dictionary<string,int>>(p[1],c));}
                bool counted=mine.Any(z=>z.Value.ContainsKey(Signal["left"])); if(counted)foreach(var z in mine){int v;if(z.Value.TryGetValue(Signal["loaded"],out v)&&v==0)z.Value[Signal["left"]]=0;}
                var names=new[]{"left","loaded","low","last","spare"}.Select(z=>Signal[z]).Concat(mine.SelectMany(z=>z.Value.Keys)).Where(z=>mine.Any(q=>q.Value.ContainsKey(z))).Distinct(StringComparer.OrdinalIgnoreCase).ToList(); Need(names.Count>0,e.Name+": "+group+" has no condition");
                // the template's own table: its rows for the second weapon mode (K bullets) stay, unless the package decides about that itself
                uint pick=stockTableUser(stockTable,pos,d,schema,Rec),first=cellOf(gates[0]); Table was0=null; if(Typ(first)==PICK){uint q=schema.Ref(Rec(first),"ContextDatabaseAsset");if(q!=0&&Typ(q)==TABLE){pick=first;was0=ReadTable(Rec(q));}}
                int altCol=was0==null||names.Contains(Signal["alt"])?-1:was0.Names.IndexOf(Signal["alt"]), emptyCol=was0==null||!reload?-1:was0.Names.IndexOf(Signal["loaded"]);
                var table=new Table{Head=model.Head,RowHead=model.RowHead,CellHead=model.CellHead}; var domain=new List<int>(); var any=new List<int>();
                foreach(var s in names){byte[] f;Need(signals.TryGetValue(s,out f),e.Name+": no stock table chooses by "+s);f=(byte[])f.Clone();uint kind=U(f,80);int most=mine.Where(z=>z.Value.ContainsKey(s)).Max(z=>z.Value[s]);Need(mine.All(z=>!z.Value.ContainsKey(s)||z.Value[s]>=0),e.Name+": negative value of "+s);
                    if(kind==0){Need(most<=1,s+" is either 0 or 1");domain.Add(2);any.Add(2);}
                    else if(kind==2){if(s==Signal["left"]&&reload)most++;Need(most<ushort.MaxValue,s+" exceeds the supported table encoding");P(f,84,(uint)most);P(f,88,(uint)most);domain.Add(most+1);any.Add(-1);}
                    else if(kind==3&&s==Signal["mode"]){Need(most<=7,"mode is 0 to 7");domain.Add(8);any.Add(255);}
                    else Need(false,e.Name+": "+s+" cannot be used as a condition");
                    table.Fields.Add(f);}
                Func<Dictionary<string,int>,int[]> Values=c=>{var v=new int[names.Count];for(int i=0;i<v.Length;i++){int q;v[i]=c.TryGetValue(names[i],out q)?(names[i]==Signal["mode"]?1<<q:q):any[i];}return v;};
                var made=mine.Select(z=>new KeyValuePair<string,int[]>(z.Key,Values(z.Value))).ToList();
                // every situation must have exactly one answer, because the order of rows is no rule to rely on
                int iL=names.IndexOf(Signal["left"]),iS=names.IndexOf(Signal["loaded"]),iO=names.IndexOf(Signal["last"]),iM=names.IndexOf(Signal["mode"]); long total=1;foreach(int z in domain)total=checked(total*z);Need(total<=build.Limits.Combinations,e.Name+": combination budget exceeded "+group); int fixedRows=made.Count;
                for(long x=0;x<total;x++){var v=new int[domain.Count];long y=x;for(int i=0;i<v.Length;i++){v[i]=(int)(y%domain[i]);y/=domain[i];}
                    if(iL>=0&&iS>=0&&(v[iL]>0)!=(v[iS]==1)||iO>=0&&iS>=0&&v[iO]==1&&v[iS]==0||iO>=0&&iL>=0&&(v[iO]==1)!=(v[iL]==1)||reload&&iL>=0&&v[iL]==domain[iL]-1)continue; // cannot happen
                    var hits=made.Take(fixedRows).Where(z=>{for(int i=0;i<v.Length;i++)if(z.Value[i]!=any[i]&&(i==iM?(z.Value[i]>>v[i]&1)==0:z.Value[i]!=v[i]))return false;return true;}).ToList(); string say=string.Join(", ",names.Select((z,i)=>z+"="+v[i]));
                    Need(hits.Count<2,e.Name+": "+string.Join(" and ",hits.Select(z=>z.Key))+" both fit "+say); if(hits.Count==1)continue; Need(other!=null,e.Name+": "+group+" has no clip for "+say+" (add one, or an else clip)"); var fill=(int[])v.Clone();if(iM>=0)fill[iM]=1<<v[iM];made.Add(new KeyValuePair<string,int[]>(other,fill));}
                Need(made.Count<=build.Limits.Rows,e.Name+": row budget exceeded "+group);
                if(altCol>=0)table.Fields.Add(was0.Fields[altCol]); for(int i=0;i<table.Fields.Count;i++){var f=(byte[])table.Fields[i].Clone();P(f,92,(uint)i+1);table.Fields[i]=f;} // order of importance
                var inner=new Dictionary<uint,uint>();
                Func<uint,uint> Emptied=to=>{ // An empty stock rifle asks a second table which weapon mode it is in. Its K bullet rows stay, only the rows for the plain weapon take the new clip.
                    uint done;if(emptyCol<0||iM>=0)return to;if(inner.TryGetValue(to,out done))return done; int old=was0.Rows.FindIndex(z=>z.Value[emptyCol]==0&&(altCol<0||z.Value[altCol]!=1)&&Typ(z.Key)==TABLE);if(old<0)return inner[to]=to;
                    var t=ReadTable(Rec(was0.Rows[old].Key));int mode=t.Names.IndexOf("Attachment");Need(mode>=0&&U(t.Fields[mode],80)==3,"empty-gun table of "+e.Template);int swapped=0;
                    for(int i=0;i<t.Rows.Count;i++){uint q=t.Rows[i].Key,nv;if((t.Rows[i].Value[mode]&1)!=0){q=to;swapped++;}else if(baseMap.TryGetValue(q,out nv))q=nv;t.Rows[i]=new KeyValuePair<uint,int[]>(q,t.Rows[i].Value);}
                    Need(swapped>0&&swapped<t.Rows.Count,"empty-gun rows of "+e.Template);done=next++;added.Add(WriteTable(t,done,"WL_"+e.Name+"_Empty"));return inner[to]=done;};
                uint stock=first;if(Typ(stock)==PICK){uint q=schema.Ref(Rec(stock),"ContextDatabaseAsset");if(q!=0)stock=q;} if(baseMap.ContainsKey(stock))stock=baseMap[stock]; // clip name "stock": whatever the template plays there
                foreach(var z in made){uint to=stock;Need(z.Key=="stock"||play.TryGetValue(z.Key,out to),e.Name+": pick."+group+" names an unknown clip "+z.Key);if(reload&&iS>=0&&z.Value[iS]==0)to=Emptied(to);table.Rows.Add(new KeyValuePair<uint,int[]>(to,altCol>=0?z.Value.Concat(new[]{0}).ToArray():z.Value));}
                if(altCol>=0)foreach(var q in was0.Rows)if(q.Value[altCol]==1){uint nv;table.Rows.Add(new KeyValuePair<uint,int[]>(baseMap.TryGetValue(q.Key,out nv)?nv:q.Key,any.Concat(new[]{1}).ToArray()));}
                uint tid=next++;added.Add(WriteTable(table,tid,"WL_"+e.Name+(reload?"_Rounds":"_"+group)));
                var wrap=Rec(pick);uint wid=next++;bool self=false;uint was=schema.Ref(wrap,"ContextDatabaseAsset");int stop=(int)U(wrap,12);for(int o=48;o+4<=stop;o+=4){uint v=U(wrap,o);if(v==pick){P(wrap,o,wid);self=true;}else if(v==was)P(wrap,o,tid);}Need(self,"table selector without its own id");added.Add(wrap);
                foreach(var g in gates)cells[g][w]=wid; rep.Notes.Add(group+": "+table.Rows.Count+" rows by "+string.Join(", ",names)); Need(build.Base+(uint)added.Count==next,"record ids of the table for "+group);
            }
        };
        for(int w=0;w<weapons.Count;w++){
            var e=weapons[w]; Need(!keys.ContainsKey(e.Root),"two weapons use the same root: "+e.Name);
            if(e.Native.Count>0){
                // Symbolic graph linker. No weapon lookup, slot copying or template fallback.
                var repN=new Report{Weapon=e.Name,Column=columns+newMembers.Count};
                var ids=new Dictionary<string,uint>{{"enum",en},{"state",state}};
                var nodes=new List<string>();var patches=new Dictionary<string,string>();
                var fileN=e.Records().ToDictionary(x=>Key(x,ClipId[U(x,36)]),new Bin.KeyEq());
                var signalsN=new Dictionary<uint,HashSet<string>>();var motions=new Dictionary<ulong,uint>();var proofs=new Dictionary<ulong,uint>();
                foreach(var item in e.Native){
                    string k=item.Key,v=item.Value;
                    if(k.StartsWith("bind.")){var a=v.Split('|');uint t=Convert.ToUInt32(a[0],16);
                        if(!signalsN.ContainsKey(t))signalsN[t]=new HashSet<string>();signalsN[t].Add(a[1]);}
                    if(k.StartsWith("motion.")){var a=v.Split(',');ulong sig=((ulong)Convert.ToUInt32(a[0],16)<<32)|Convert.ToUInt32(a[1],16);motions[sig]=0;Need(a.Length==(e.Universal?3:6),"invalid motion "+k);uint proof=Convert.ToUInt32(a.Last(),16);Need(!proofs.ContainsKey(sig)||proofs[sig]==proof,"conflicting motion "+k);proofs[sig]=proof;}
                }
                var named=new Dictionary<string,uint>();var matched=new Dictionary<ulong,byte[]>();
                for(int j=0;j<pos.Count;j++){
                    uint id=F+(uint)j,ty=Typ(id);
                    if(signalsN.ContainsKey(ty)){
                        var z=Rec(id);int o=schema.Find(z,"__name");string label=o>=0?schema.Name(z):"";
                        if(signalsN[ty].Contains(label)){
                            if(schema.TypeName(ty)=="LayoutHierarchyAsset"&&schema.Refs(z,"LayoutAssets").Length>0&&
                                schema.Refs(z,"LayoutAssets").All(q=>schema.Ref(Rec(q),"Slots")==0))continue;
                            var key=ty.ToString("x")+"|"+label;
                            Need(!named.ContainsKey(key),"ambiguous shared signal "+key);named.Add(key,id);
                        }
                    }
                    MatchMotion(d,pos[j],id,motions,proofs,matched,false);
                }
                if(motions.Values.Contains(0u)){
                    string stream=e.StreamName(frontend);
                    Need(library!=null&&!string.IsNullOrEmpty(stream),"missing stream provider for "+e.Name);
                    ScanLibrary(library(stream),low,motions,proofs,matched);
                }
                foreach(var item in e.Native){
                    string k=item.Key,v=item.Value;
                    if(k.StartsWith("bind.")){Need(named.ContainsKey(v),"missing shared signal "+v);ids.Add(k.Substring(5),named[v]);}
                    else if(k.StartsWith("motion.")){var a=v.Split(',');ulong sig=((ulong)Convert.ToUInt32(a[0],16)<<32)|Convert.ToUInt32(a[1],16);
                        uint id=motions[sig];
                        Need(id!=0,"motion not found "+k);
                        ids.Add(k.Substring(7),id);}
                    else if(k.StartsWith("node.")){string sym=k.Substring(5);ids.Add(sym,next++);nodes.Add(sym);}
                    else if(k.StartsWith("route."))patches.Add(k.Substring(6),v);
                }
                Need(patches.Keys.Concat(e.Inherit.Keys).All(z=>selector.Values.Count(x=>x==z)==1),"missing or ambiguous graph selector");
                foreach(var sym in nodes){
                    var a=e.Native["node."+sym].Split('|');byte[] z;
                    if(a[0]=="clip"){
                        var key=e.Clips[a[1]].Key;Need(fileN.ContainsKey(key),"clip "+a[1]);if(!schema.Has(U(fileN[key],36))){Need(e.Alt.ContainsKey(a[1]),"missing compatible graph clip "+a[1]);key=e.Alt[a[1]];}
                        Need(schema.Has(U(fileN[key],36)),"unsupported graph clip "+a[1]);z=Embed(fileN[key],ids[sym],e.Name+"/"+a[1],keys);repN.Clips++;
                    }else{
                        z=Convert.FromBase64String(a[0]);Need(z.Length>=52&&U(z,8)==z.Length&&U(z,12)<z.Length&&schema.Has(U(z,36)),"bad node "+sym);
                        foreach(var fix in a.Skip(1)){var b=fix.Split(':');int off=int.Parse(b[0]);Need(off>=48&&off+4<=U(z,12)&&U(z,off)==0,"relocation");
                            Need(ids.ContainsKey(b[1]),"unbound "+b[1]);P(z,off,ids[b[1]]);}
                    }
                    if(sym=="member"){P(z,104,(uint)(columns+newMembers.Count));newMembers.Add(ids[sym]);}
                    added.Add(z);
                }
                Need(next==build.Base+(uint)added.Count&&ids.ContainsKey("member"),"graph size");
                keys.Add(e.Root,ids["first"]);keys.Add(Bin.Hex(e.Native["world"]),ids["third"]);
                foreach(var gate in choosers){
                    string dest;var row=rows[gate];
                    if(patches.TryGetValue(selector[gate],out dest)){cells[gate][w]=ids[dest];repN.Cells++;}
                    else if(e.Universal){
                        string donorName;Need(e.Inherit.TryGetValue(selector[gate],out donorName)&&byName.ContainsKey(donorName),"no explicit inheritance for "+selector[gate]);
                        cells[gate][w]=row[byName[donorName]];
                    }
                    else{
                        // Generic locomotion and unsupported equipment use the class-independent common entry.
                        var common=row.GroupBy(v=>v).OrderByDescending(g=>g.Count()).First();Need(common.Count()>1,"no common animation for "+selector[gate]);cells[gate][w]=common.Key;
                    }
                }
                repN.Clones=nodes.Count;repN.Notes.Add("private 1P + 3P, explicit selectors "+patches.Count);
                if(reports!=null)reports.Add(repN);continue;
            }



            if(frontend){keys.Add(e.Root,roots[Column(e.Preview)]);if(reports!=null)reports.Add(new Report{Weapon=e.Name,Column=-1});continue;}
            var rep=new Report{Weapon=e.Name}; int donor=Column(e.Template); uint root=roots[donor],attr=Field(root,104);
            foreach(var u in e.Use){int c;Need(selector.ContainsValue(u.Key)&&byName.TryGetValue(u.Value,out c),"use."+u.Key+"="+u.Value);}
            Func<uint,int> Donor=c=>{string t;return e.Use.TryGetValue(selector[c],out t)?byName[t]:donor;};
            // Which nodes lead to a clip that this weapon replaces?
            var touch0=new Dictionary<uint,bool>(); var label0=new Dictionary<uint,string>();
            Func<uint,HashSet<uint>,bool> Walk=null; Walk=(id,busy)=>{
                bool t; if(touch0.TryGetValue(id,out t))return t; uint ty=Typ(id); if(Stop.Contains(ty)||!busy.Add(id))return false;
                if(ty==CTRL){string s=Text(Rec(id),64);label0[id]=s;t=e.Clips.ContainsKey(s);}
                else{t=false;foreach(var k in Kids(id))if(Walk(k,busy))t=true;}
                busy.Remove(id); return touch0[id]=t;};
            foreach(var c in choosers)Walk(rows[c][Donor(c)],new HashSet<uint>());
            foreach(var c in Vec(Rec(root)))if(Typ(c)==CTRL)Walk(c,new HashSet<uint>()); // streamed clips a root lists without a selector
            uint mid=next++; newMembers.Add(mid); var m=Rec(members[columns-1]); P(m,72,mid);P(m,104,(uint)(columns+w));Name(m,48,"WL_"+e.Name);added.Add(m);
            var order=new List<uint>{attr,root}; order.AddRange(touch0.Where(x=>x.Value).Select(x=>x.Key).OrderBy(x=>x)); Need(order.Distinct().Count()==order.Count,"clone set");
            var map0=new Dictionary<uint,uint>(); foreach(var x in order)map0[x]=next++; var late0=new List<byte[]>();
            var ctrls=order.Where(x=>Typ(x)==CTRL).ToList(); Need(ctrls.Count>0,e.Name+": none of its clips exist in template "+e.Template);
            // The clips become records of this bank, the way stock weapons without a stream of their own work. Several controllers may play the same clip.
            var file=e.Records().ToDictionary(x=>Key(x,ClipId[U(x,36)]),new Bin.KeyEq());
            var handle0=new Dictionary<string,uint>(); foreach(var c in ctrls){string s=label0[c];if(handle0.ContainsKey(s))continue;byte[] clip;Need(file.TryGetValue(e.Clips[s].Key,out clip),"clip data missing: "+e.Name+"/"+s);byte[] other;if(!schema.Has(U(clip,36)))Need(e.Alt.TryGetValue(s,out other)&&file.TryGetValue(other,out clip)&&schema.Has(U(clip,36)),"this level cannot hold clip "+e.Name+"/"+s);uint id=next++;handle0[s]=id;late0.Add(Embed(clip,id,e.Name+"/"+s,keys));}
            rep.Unused.AddRange(e.Clips.Keys.Where(x=>!handle0.ContainsKey(x)&&!e.Copies.ContainsKey(x)&&!e.Ammo.ContainsValue(x))); keys.Add(e.Root,map0[root]);
            Action<uint,Dictionary<uint,uint>,Dictionary<uint,string>,Dictionary<uint,bool>,Dictionary<string,uint>,List<byte[]>> Emit=(old,map,label,touch,handle,late)=>{
                var r=Rec(old); uint ty=U(r,36); int self=SelfField(ty), rel=(int)U(r,12); bool seen=false;
                if(ty==ATTR){Need(U(r,72)==old,"attribute id");P(r,72,map[old]);P(r,104,mid);Name(r,48,"WL_"+e.Name);added.Add(r);return;}
                if(ty==ROOT){Need(U(r,88)==old,"root id");P(r,88,map[old]);P(r,104,map[attr]);Name(r,64,"1P_"+e.Name);if(e.Class!=null){var k=Rec(roots[Column(e.Class)]);foreach(var f in new[]{"WeaponClassEnum","WeaponClassSelectSignal"}){int o=schema.Find(r,f);Need(o>0&&o==schema.Find(k,f),f);P(r,o,U(k,o));}}added.Add(SetVec(r,new uint[0]));return;}
                for(int o=48;o+4<=rel;o+=4){uint v=U(r,o),nv;if(v==old)seen=true;if(v>=F&&v<end&&map.TryGetValue(v,out nv))P(r,o,nv);}
                Need(seen,"node without its own id, type "+ty.ToString("x"));
                if(ty==CTRL){string s=label[old];var ids=Vec(r);Need(ids.Length==1,"controller with "+ids.Length+" clips: "+s);P(r,Ptr(r,56),handle[s]);int tk=e.Clips[s].Value;if(tk>0)PF(r,120,tk);}
                else if(ty==PLAYER){
                    var kids=Kids(old).Where(x=>Typ(x)==CTRL).ToList(); int L=r.Length, tk=kids.Count==1&&touch[kids[0]]?e.Clips[label[kids[0]]].Value:0;
                    string lab=kids.Count==1&&touch[kids[0]]?label[kids[0]]:null; float was=Fl(r,140);
                    if(tk>0){ // a player that cuts or stretches its clip stores the same span twice
                        int span=r[L-36]<<8|r[L-35];
                        float speed=Fl(r,L-44);
                        if(span>0&&Fl(r,140)==span&&speed>=0&&speed<10){PF(r,140,tk);r[L-36]=(byte)(tk>>8);r[L-35]=(byte)tk;PF(r,L-44,1f);}
                        else {rep.Notes.Add("player kept its stock span for "+label[kids[0]]+" (record "+L+" bytes)");Need(!e.Retimed(lab),"cannot retime "+lab);}}
                    float now=Fl(r,140);
                    if(lab!=null&&(now!=was||e.Retimed(lab)))rep.Tags+=Retime(schema,Rec,r,e,lab,was,now,ref next,late);}
                else if(ty==LOOP){
                    var lab=new HashSet<string>();var todo=new Stack<uint>();todo.Push(old);var seen2=new HashSet<uint>();while(todo.Count>0){var q=todo.Pop();if(!seen2.Add(q))continue;if(Typ(q)==CTRL)lab.Add(label.ContainsKey(q)?label[q]:"");else foreach(var k in Kids(q))todo.Push(k);}
                    if(lab.Count==1){float[] v;int tk=e.Clips[lab.First()].Value;if(e.Loops.TryGetValue(lab.First(),out v)){Need(v.Length==3&&v[0]<=v[1]&&v[1]<v[2],"loop points");for(int i=0;i<3;i++)PF(r,120+4*i,v[i]);}else if(tk>0){PF(r,120,0);PF(r,124,0);PF(r,128,tk);}}
                    else Need(!lab.Any(x=>e.Loops.ContainsKey(x)),"loop node with several clips");}
                added.Add(r);
            };
            foreach(var old in order)Emit(old,map0,label0,touch0,handle0,late0);
            added.AddRange(late0); Need(build.Base+(uint)added.Count==next,"record ids");
            foreach(var c in choosers){uint t=rows[c][Donor(c)],nv;cells[c][w]=map0.TryGetValue(t,out nv)?nv:t;if(cells[c][w]!=t)rep.Cells++;}
            if(e.Picks.Count>0||e.Copies.Count>0)Branch(e,c=>rows[c][Donor(c)],rep,map0,Emit,w);
            rep.Column=columns+w;rep.Clones+=order.Count;rep.Clips+=handle0.Count;if(reports!=null)reports.Add(rep);
        }
        build.Phase(added.Count,"1");
        for(int i=0;i<newMembers.Count;i++){
            build.Result.Column=true;
            build.DynamicColumn(newMembers[i],104);
            build.Extend(en,newMembers[i]);
            foreach(uint gate in choosers)build.Extend(gate,cells[gate][i]);
        }
        var edits=new SortedDictionary<uint,byte[]>();
        // A shared layer has no per-weapon choice. Put a weapon selector in front of the slot: stock weapons keep their movement, the weapons that ask for it get the stock "no movement" clip.
        if(!frontend)foreach(var spot in plan.Muted.SelectMany(x=>x).Distinct().OrderBy(x=>x,StringComparer.Ordinal).ToList()){
            int cut=spot.LastIndexOf('/');int slot;Need(cut>0&&int.TryParse(spot.Substring(cut+1),out slot),"mute."+spot);slot=int.Parse(spot.Substring(cut+1));string layer=spot.Substring(0,cut);
            var owner=weapons.Single();
            var neutral=owner.Role("neutral");
            var gateName=owner.Role("switch");
            uint at0=0,still=0;for(int i=0;i<pos.Count;i++){uint ty=U(d,pos[i]+36);if(ty!=LAYERS&&ty!=CTRL)continue;string t=schema.Name(Rec(F+(uint)i));if(ty==LAYERS&&t==layer){Need(at0==0,"two layers named "+layer);at0=F+(uint)i;}else if(ty==CTRL&&t==neutral){Need(still==0,"two neutral clips");still=F+(uint)i;}}
            Need(at0!=0&&still!=0,"layer not found: "+layer); var host=edits.ContainsKey(at0)?edits[at0]:Rec(at0); int f=schema.Find(host,"ControllerAssets");Need(f>0&&slot>=0&&slot<U(host,f),"layer slot "+spot);int cell=16+(int)U(host,f+12)+16*slot; uint child=U(host,cell);Need(child>=F&&child<end,"layer child "+spot);
            uint like=choosers.Single(c=>selector[c]==gateName); uint id=next++; var r=Rec(like); bool seen=false; int rel=(int)U(r,12); for(int o=48;o+4<=rel;o+=4)if(U(r,o)==like){P(r,o,id);seen=true;} Need(seen,"selector without its own id"); Name(r,64,"WL_"+layer);
            build.Phase(added.Count,"1/"+spot);
            build.Share(id,child,still);build.Set(at0,cell,id);added.Add(r);
        }
        build.Phase(added.Count,"2");
        int conditionLinks=0;
        if(!frontend && weapons.Any(x=>x.Exempt!=null)){
            var pairs=new List<uint>();var nodes=new List<uint>();
            for(uint id=F;id<end;id++){
                string t=schema.TypeName(Typ(id));
                if(t=="EnumerationEnumeratorPair"||t=="EnumerationEnumeratorPairAsset")pairs.Add(id);
                if(t=="StateFlowNodeControllerAsset"||t=="StateFlowTransitionAsset")nodes.Add(id);
            }
            for(int w=0;w<weapons.Count;w++){
                var weapon=weapons[w];if(weapon.Exempt==null)continue;
                int col=Column(weapon.Exempt);
                uint original=members.Single(x=>Field(x,104)==col);
                var copies=new Dictionary<uint,uint>();
                foreach(uint id in pairs){
                    var pair=Rec(id);if(schema.Ref(pair,"Enumerator")!=original)continue;
                    Need(schema.Ref(pair,"__guid")==id&&schema.Ref(Rec(schema.Ref(pair,"GameStateEnumeration")),"EnumerationAsset")==en,"exempt pair");
                    P(pair,schema.Find(pair,"__guid"),next);P(pair,schema.Find(pair,"Enumerator"),newMembers[w]);
                    copies.Add(id,next++);added.Add(pair);
                }
                int rules=0,cached=0;var skipped=new HashSet<uint>();var unlinked=new HashSet<uint>();
                foreach(uint id in nodes){
                    byte[] r=edits.ContainsKey(id)?edits[id]:Rec(id);
                    bool changed=false;
                    foreach(string field in new[]{"EntryConditionsRequiredFalse","ConditionsRequiredFalse","AllTransitionConditions"}){
                        uint[] v=schema.Refs(r,field);
                        foreach(uint old in v.Where(copies.ContainsKey).Distinct()){
                            if(plan.Skip(w,id,field)){
                                if(field=="AllTransitionConditions")unlinked.Add(id);else skipped.Add(id);
                                continue;
                            }
                            uint index=U(r,schema.Find(r,field));
                            int refOp=build.Push(id,schema.Find(r,field),16,copies[old]);
                            r=AppendVector(r,schema.Find(r,field),16,copies[old]);conditionLinks++;changed=true;
                            if(field!="AllTransitionConditions")rules++;
                            else{
                                // BF1 pads FlattenedTransitionData (68 bytes) to an 8-byte stride.
                                int f=schema.Find(r,"FlattenedTransitions"),baseAt=Ptr(r,f+8);
                                int oldIndex=Array.IndexOf(v,old),hits=0;
                                for(int j=0;j<U(r,f);j++){
                                    int vf=baseAt+72*j+16,q=Ptr(r,vf+8);
                                    for(int k=0;k<U(r,vf);k++){
                                        if((r[q+2*k]*256+r[q+2*k+1])!=oldIndex)continue;
                                        build.PushIndex(id,vf,refOp);r=AppendVector(r,vf,2,index);hits++;break;
                                    }
                                }
                                Need(hits>0,"exempt: missing negative cache index on "+schema.Name(r));cached+=hits;
                            }
                            if(reports!=null)reports.Last(x=>x.Weapon==weapon.Name).Notes.Add("exempt "+schema.Name(r)+" #"+id.ToString("x")+" "+field);
                        }
                    }
                    if(changed)edits[id]=r;
                }
                Need(plan.AllowEntry[w].SetEquals(skipped)&&plan.AllowCache[w].SetEquals(unlinked),"unmatched condition or transition cache "+weapon.Name);
                Need(rules+skipped.Count>0&&cached+unlinked.Count>0,weapon.Name+": no exclusion rules for "+weapon.Exempt);
                Need(build.Base+(uint)added.Count==next,"exempt record ids");
            }
        }
        if(!frontend&&plan.Sites.Count>0){
            Dispatch(plan,weapons,columns,end,schema,Rec,keys,added,edits,reports,build);
            next=build.Base+(uint)added.Count;
        }
        if(!frontend&&weapons.Any(x=>x.Ammo.Count>0)){
            build.Phase(added.Count,"4");conditionLinks+=AddAmmo(weapons,columns,state,schema,Rec,Typ,end,keys,added,edits,reports,build);
            next=build.Base+(uint)added.Count;
        }

        var entry=weapons.Single();
        build.Result.Exports.Add(entry.Root,keys[entry.Root]);
        if(entry.Native.ContainsKey("world")){
            byte[] key=Bin.Hex(entry.Native["world"]);build.Result.Exports.Add(key,keys[key]);
        }
        build.Finish(added,ClipId);
    }
}
}
