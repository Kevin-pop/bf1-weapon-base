using System;
using System.Collections.Generic;
using System.Linq;

namespace WeaponLink {
public static partial class Linker {
    static readonly string[] Vectors={"ControllerAssets","EnabledValueAssets","BlendMaskControllers","SignalAssets",
        "UpdateModes","UpdateRates","BlendModes","BranchInModes","LodDistancesNear","LodDistancesFar"};

    // Each layer vector already has a relocation slot, including vectors of null GUIDs.
    static byte[] AddLayer(byte[] r,Schema s,uint ctrl,uint gate,uint mask,Builder build,uint host){
        uint[] values={ctrl,gate,mask,0,2,0,0,0,0,0};
        var offsets=Vectors.Select(k=>s.Find(r,k)).ToArray();
        Need(offsets.All(f=>f>=48)&&offsets.Distinct().Count()==10,"ammo: missing layer fields");
        uint n=U(r,offsets[0]);
        Need(n>0&&offsets.All(f=>U(r,f)==n),"ammo: unequal layer vectors on "+s.Name(r));
        for(int j=0;j<offsets.Length;j++){
            int stride=j<4?16:4;
            build.Push(host,offsets[j],stride,values[j]);
            r=AppendVector(r,offsets[j],stride,values[j]);
        }
        return r;
    }

    // The stock two-pose BlendArray contains an array of *pointers* to embedded
    // BlendArrayItems, with a nested controller base between the pointers and the items.
    static byte[] PoseArray(byte[] src,uint id,List<uint> clips){
        int n=clips.Count, table=Ptr(src,72),parent=Ptr(src,80),item=Ptr(src,table),rel=(int)U(src,12);
        Need(U(src,36)==0x9dc42886&&U(src,64)==2&&U(src,68)==2&&U(src,104)==2&&U(src,108)==0&&
            table==136&&parent==table+16&&item==parent+88&&U(src,item+20)==0x34d356cb&&
            Ptr(src,table+8)==item+72&&rel==item+144&&U(src,rel)==5&&
            Enumerable.Range(0,5).Select(j=>U(src,rel+4+j*4)).SequenceEqual(new uint[]{40,56,64,120,128}),
            "ammo: unsupported BlendArray layout");
        int b=table+8*n,start=b+88,end=start+72*n;
        byte[] r=new byte[end+4*(4+n)];
        Buffer.BlockCopy(src,0,r,0,table);
        Buffer.BlockCopy(src,parent,r,b,88);
        P(r,8,(uint)r.Length);P(r,12,(uint)end);P(r,64,(uint)n);P(r,68,(uint)n);
        P(r,84,(uint)b-16);P(r,88,id);P(r,104,(uint)n);PF(r,112,0);PF(r,116,n-1);
        P(r,end,(uint)n+3);Buffer.BlockCopy(src,rel+4,r,end+4,12);
        for(int j=0;j<n;j++){
            int at=start+72*j;
            P(r,table+8*j+4,(uint)at-16);
            P(r,end+16+4*j,(uint)(table+8*j-16));
            Buffer.BlockCopy(src,item,r,at,72);
            P(r,at+32,clips[j]);PF(r,at+64,j);PF(r,at+68,1);
        }
        return r;
    }

    static byte[] PoseMask(Schema s,byte[] mask,byte[] layout,string[] bones,string layoutName){
        int f=s.Find(layout,"Slots"),g=s.Find(mask,"Values");
        Need(s.Name(layout)==layoutName&&f>=48&&g>=48&&U(layout,f)>0&&U(mask,g)==U(layout,f),"ammo: WeaponParts layout");
        var selected=new HashSet<string>(bones.SelectMany(x=>new[]{x+".q",x+".t"}),StringComparer.Ordinal);
        for(int j=0;j<U(layout,f);j++){
            string slot=Text(layout,Ptr(layout,f+8)+24*j);
            PF(mask,Ptr(mask,g+8)+4*j,selected.Remove(slot)?1:0);
        }
        Need(selected.Count==0,"ammo.bones: unknown WeaponParts channels "+string.Join(", ",selected));
        return mask;
    }

    static void ValidatePose(byte[] r,string label,bool raw,Dictionary<byte[],uint> keys,Func<uint,byte[]> rec){
        uint ty=U(r,36);
        Need(ty==0xe614683a||(!raw&&ty==0x13fc15f6),label+" needs a RAW pose or FRAM with RAW alt");
        int desc=Ptr(r,ClipId[ty]-8);
        Need(desc>=48&&desc+104==U(r,12)&&desc+104<=r.Length&&r[desc+100]==0&&r[desc+101]==0&&
            keys.ContainsKey(Key(r,desc+72)),
            label+" needs a single frame pose");
        var binding=rec(keys[Key(r,desc+72)]);uint count=U(binding,48);
        Need(count>0&&U(binding,36)==0xbd0ef73c,label+" missing rig");
        if(ty==0xe614683a){
            Need(U(r,48)==1&&U(r,64)==count&&U(r,80)==count&&U(r,96)==4*count&&U(r,168)==1&&
                U(r,172)+(U(r,176)>>16)==count,label+" invalid RAW channels");
        }else Need(U(r,48)==4*count&&U(r,108)+U(r,112)==count,label+" invalid FRAM channels");
    }

    static int AddAmmo(IList<AntEntry> weapons,int columns,uint state,Schema s,Func<uint,byte[]> rec,
        Func<uint,uint> type,uint end,Dictionary<byte[],uint> keys,List<byte[]> added,
        SortedDictionary<uint,byte[]> edits,List<Report> reports,Builder build){
        var client=weapons.Single();
        Func<string,string> role=k=>client.Role(k);
        var need=new Dictionary<string,string>{
            {role("gate"),"EnumBoolAsset"},{role("signal"),"FloatAsset"},
            {role("blend"),"SignalBlendArrayControllerAsset"},
            {role("mask"),"BlendMaskListAsset"},{role("player"),"ClipControllerAsset"}};
        // Ridge has no passenger stack. Discover the actual stock routes in each schema.
        need.Add(role("driver"),"IndexChooserControllerAsset");
        need.Add(role("maskDriver"),"BlendMaskChooserControllerAsset");
        var stackIds=new List<uint>();
        var nodes=new Dictionary<string,uint>();
        var kinds=new HashSet<string>(need.Values);
        for(uint i=F;i<end;i++){
            string kind=s.TypeName(type(i));
            if(kind=="LodLayersControllerAsset")stackIds.Add(i);
            if(!kinds.Contains(kind))continue;
            string name=s.Name(rec(i)),expected;
            if(!need.TryGetValue(name,out expected)||kind!=expected)continue;
            Need(!nodes.ContainsKey(name),"ammo: ambiguous "+name);nodes.Add(name,i);
        }
        Need(need.Count==nodes.Count,"ammo: missing "+string.Join(", ",need.Keys.Except(nodes.Keys)));
        Func<byte[],uint> emit=r=>{uint id=build.Base+(uint)added.Count;int f=s.Find(r,"__guid");
            Need(f>=48,"ammo: missing node id");P(r,f,id);added.Add(r);return id;};
        var targets=new List<uint>();
        foreach(uint i in stackIds){
            var stack=rec(i);var kids=s.Refs(stack,"ControllerAssets");
            int slot=Array.IndexOf(kids,nodes[role("driver")]);
            if(slot<0)continue;
            Need(Array.LastIndexOf(kids,kids[slot])==slot&&
                s.Refs(stack,"BlendMaskControllers")[slot]==nodes[role("maskDriver")]&&
                s.Name(rec(s.Refs(stack,"EnabledValueAssets")[slot]))==role("enabled"),
                "ammo: unexpected stock BulletPhase row on "+s.Name(stack));
            targets.Add(i);
        }
        var names=targets.Select(i=>s.Name(rec(i))).ToList();
        Need(names.Count>0&&names.Distinct().Count()==names.Count,
            "ammo: missing or duplicate 1P stack");
        int links=0;
        for(int w=0;w<weapons.Count;w++){
            var entry=weapons[w];if(entry.Ammo.Count==0)continue;
            uint col=(uint)(columns+w);
            byte[] gate=rec(nodes[role("gate")]);
            Need(s.Ref(gate,"Source")==state,"ammo: unexpected gate source");
            build.DynamicName(added.Count,48,"Ammo","");build.DynamicColumn(build.Base+(uint)added.Count,s.Find(gate,"Value"));P(gate,s.Find(gate,"Value"),col);
            uint enabled=emit(gate);
            var list=rec(nodes[role("mask")]);
            var mask=rec(s.Refs(list,"MaskKeys").Single());
            uint layout=s.Ref(mask,"DofSetKey");
            Need(s.TypeName(type(layout))=="LayoutAsset"&&s.Name(rec(s.Ref(list,"DofSetListKey")))==role("skeleton")&&
                Enumerable.Range(0,12).All(j=>U(list,Ptr(list,56)+4*j)==0)&&U(list,48)==12&&U(list,80)==12,"ammo: mask defaults");
            uint weight=emit(PoseMask(s,mask,rec(layout),entry.AmmoBones,role("layout")));
            P(list,Ptr(list,s.Find(list,"MaskKeys")+8),weight);
            build.DynamicName(added.Count,96,"AmmoMask","");uint masked=emit(list);
            var file=entry.Records().ToDictionary(r=>Key(r,ClipId[U(r,36)]),new Bin.KeyEq());
            var poses=new List<uint>();
            foreach(var pair in entry.Ammo){
                string label=pair.Value,where=entry.Name+"/ammo."+pair.Key+" "+label;
                byte[] r;
                Need(file.TryGetValue(entry.Clips[label].Key,out r),where+" missing clip record");
                ValidatePose(r,where,false,keys,rec);
                if(U(r,36)!=0xe614683a){
                    byte[] key,alt=null;
                    Need(entry.Alt.TryGetValue(label,out key)&&key.Length==16&&file.TryGetValue(key,out alt),where+" missing RAW alt."+label);
                    ValidatePose(alt,where+" alt",true,keys,rec);
                    if(!s.Has(U(r,36)))r=alt;
                }
                Need(s.Has(U(r,36)),where+" unsupported codec");
                uint data=build.Base+(uint)added.Count;
                added.Add(Embed(r,data,entry.Name+"/ammo/"+pair.Key+"/"+label,keys));
                var player=rec(nodes[role("player")]);
                Need(U(player,48)==1&&Fl(player,120)==1&&s.Ref(player,"Target")==s.Ref(list,"DofSetListKey")
                    &&s.Ref(player,"TagCollectionSet")==0&&player[141]==0,"ammo: static clip layout");
                P(player,Ptr(player,56),data);build.DynamicName(added.Count,64,"Ammo","_"+pair.Key);poses.Add(emit(player));
            }
            var ctrl=rec(nodes[role("blend")]);
            Need(s.Ref(ctrl,"MasterController")==0&&s.Ref(ctrl,"TagCollectionSet")==0,"ammo: linked master controller");
            var arr=rec(s.Ref(ctrl,"BlendArray"));
            uint arrayId=build.Base+(uint)added.Count;
            added.Add(PoseArray(arr,arrayId,poses));
            P(ctrl,s.Find(ctrl,"BlendArray"),arrayId);P(ctrl,s.Find(ctrl,"BlendSignal"),nodes[role("signal")]);
            foreach(var key in new[]{"ClampMax","PositiveDamping","NegativeDamping"})PF(ctrl,s.Find(ctrl,key),poses.Count-1);
            PF(ctrl,s.Find(ctrl,"ClampMin"),0);build.DynamicName(added.Count,48,"AmmoCount","");
            uint driver=emit(ctrl);
            foreach(uint host in targets){
                byte[] r;if(!edits.TryGetValue(host,out r))r=rec(host);
                edits[host]=AddLayer(r,s,driver,enabled,masked,build,host);links+=3;
            }
            if(reports!=null){
                var rep=reports.Single(x=>x.Column==col);rep.Clips+=poses.Count;rep.Clones+=poses.Count+5;
                rep.Notes.Add("ammo: "+poses.Count+" poses, "+targets.Count+" layers");
            }
        }
        return links;
    }
}
}
