using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;

namespace WeaponLink {
public static partial class Linker {
    public static byte[] Merge(byte[] d,IList<Unit> units){
        Need(U(d,0)==3&&U(d,8)==3,"not a level ANT bank"); int st=(int)U(d,4)+4; Need(U(d,st+8)==d.Length-st,"stream size");
        int tabEnd=60+(int)U(d,56);
        var keys=new Dictionary<byte[],uint>(new Bin.KeyEq());
        for(int p=60;p<tabEnd;p+=20){var k=new byte[16];Buffer.BlockCopy(d,p,k,0,16);keys.Add(k,BitConverter.ToUInt32(d,p+16));}
        var pos=new List<int>(); int rf=st+16; for(int p=rf+(int)U(d,rf+8);p<d.Length;p+=(int)U(d,p+8))pos.Add(p);
        Need(pos.Count+1==U(d,12),"record count"); uint end=F+(uint)pos.Count;
        Func<uint,byte[]> Rec=id=>{int p=pos[(int)(id-F)],z=(int)U(d,p+8);var r=new byte[z];Buffer.BlockCopy(d,p,r,0,z);return r;};
Need(units.Count>0&&units.Select(t=>t.Name).Distinct(StringComparer.OrdinalIgnoreCase).Count()==units.Count,"duplicate or missing package");
        var schema=new Schema(d,rf);
        uint low=U(d,48);
        int width=units[0].Width;
        int active=0;
        foreach(var unit in units){
            Need(unit.Width==width,"incompatible selector widths");
            unit.Ids=new uint[unit.Nodes.Count];unit.End=end;
            unit.Slot=unit.Column?width+active++:-1;
        }
        // Assign all addresses before writing any data. A shared vector has one
        // instance per group, with one optional contribution from each unit.
        var pending=units.SelectMany(t=>t.Nodes.Select((record,index)=>new {unit=t,node=record,index=index}))
                         .OrderBy(x=>x.node.Group,StringComparer.Ordinal).ThenBy(x=>x.node.Shared).ToList();
        var shared=new Dictionary<string,uint>(StringComparer.Ordinal);
        uint next=end;
        foreach(var x in pending){
            uint destination;
            if(x.node.Shared&&shared.TryGetValue(x.node.Group,out destination))x.unit.Ids[x.index]=destination;
            else{
                Need(next<Unit.Local,"record space exhausted");
                if(x.node.Shared)shared.Add(x.node.Group,next);
                x.unit.Ids[x.index]=next++;
            }
        }
        foreach(var unit in units)foreach(var pair in unit.Exports){
            Need(!keys.ContainsKey(pair.Key),"duplicate root "+unit.Name);keys.Add(pair.Key,unit.Resolve(pair.Value));
        }
        var vectors=new Dictionary<uint,uint[]>();
        var added=new List<byte[]>();
        int links=0;
        foreach(var x in pending){
            Unit owner=x.unit; Record a=x.node; uint id=owner.Ids[x.index];
            var r=(byte[])a.Data.Clone();
            Need(r.Length>=52&&Encoding.ASCII.GetString(r,0,8)=="GD.DATAb"&&U(r,8)==r.Length&&
                U(r,12)>=48&&U(r,12)<=r.Length-4&&schema.Has(U(r,36)),"unknown or damaged record "+owner.Name);
            int stop=(int)U(r,12);
            var written=new HashSet<int>();
            foreach(int destination in a.Fix){
                Need(destination>=48&&destination+4<=stop&&destination%4==0&&written.Add(destination)&&U(r,destination)>=Unit.Local,"bad relocation "+owner.Name);
                P(r,destination,owner.Resolve(U(r,destination)));
            }
            if(a.IndexAt!=0){
                Need(owner.Column&&a.IndexAt>=48&&a.IndexAt<=stop-4&&written.Add(a.IndexAt),"bad column destination");
                P(r,a.IndexAt,(uint)owner.Slot);
            }
            if(a.NameAt!=0){
                Need(owner.Column&&a.NameAt>=48&&a.NameAt<=stop-16,"bad string destination");
                Text(r,a.NameAt);
                Name(r,a.NameAt,a.Prefix+owner.Slot.ToString(System.Globalization.CultureInfo.InvariantCulture)+a.Suffix);
            }
            if(a.Shared){
                Need(owner.Column&&a.Otherwise<end&&a.Otherwise>=F&&Vec(r).Length==width,"incompatible shared vector");
                uint[] v;
                if(!vectors.TryGetValue(id,out v)){
                    v=Enumerable.Repeat(a.Otherwise,width).Concat(new uint[active]).ToArray();vectors.Add(id,v);
                }else{
                    Need(v[0]==a.Otherwise&&added[(int)(id-end)].SequenceEqual(r),"incompatible shared writers: "+a.Group);
                }
                Need(v[owner.Slot]==0,"multiple writers for one selection");
                v[owner.Slot]=owner.Resolve(a.Choice);
                if(id<end+added.Count)continue;
            }
            Need(id==end+(uint)added.Count,"record order");
            added.Add(r);
        }
        foreach(var pair in vectors){
            var v=pair.Value;for(int j=width;j<v.Length;j++)if(v[j]==0)v[j]=v[0];
            int i=(int)(pair.Key-end);added[i]=SetVec(added[i],v);
        }
        var edits=new SortedDictionary<uint,byte[]>();
        var extensions=new Dictionary<uint,List<uint>>();
        var setters=new Dictionary<Tuple<uint,int>,uint>();
        foreach(var owner in units){
            var tickets=new Dictionary<uint,uint>();var once=new HashSet<uint>();
            for(int j=0;j<owner.Ops.Count;j++){
                Op op=owner.Ops[j];uint host=op.Host;
                Need(host>=F&&host<end,"unknown host");int f=op.Offset;
                if(op.Kind==Op.Extend){
                    Need(owner.Column&&once.Add(host)&&!edits.ContainsKey(host),"overlapping vector writes");
                    List<uint> row;
                    if(!extensions.TryGetValue(host,out row)){
                        row=new List<uint>(Vec(Rec(host)));Need(row.Count==width,"wrong source width");
                        extensions.Add(host,row);
                    }
                    row.Add(owner.Resolve(op.Value));continue;
                }
                Need(!extensions.ContainsKey(host),"incompatible vector edit");
                byte[] r;if(!edits.TryGetValue(host,out r))r=Rec(host);
                Need(f>=48&&f%4==0&&f+4<=U(r,12),"invalid field");
                if(op.Kind==Op.Set){
                    uint value=owner.Resolve(op.Value),prior;var k=Tuple.Create(host,f);
                    Need(!setters.TryGetValue(k,out prior)||prior==value,"conflicting reference writes");
                    Need(U(r,f)>=F&&U(r,f)<next,"not a reference");
                    setters[k]=value;P(r,f,value);
                }else{
                    uint value=op.Value;int stride=op.Stride;
                    Need(f+16<=U(r,12),"vector header");
                    if(op.Kind==Op.PushIndex){
                        Need(stride==2&&tickets.ContainsKey(op.Value)&&owner.Ops[(int)op.Value].Host==host,"unbound vector index");
                        value=tickets[op.Value];
                    }else if(op.Kind==Op.Push){
                        Need(stride==16&&value!=0,"invalid vector reference");value=owner.Resolve(value);links++;
                        tickets.Add((uint)j,U(r,f));
                    }else Need(op.Kind==Op.Literal&&(stride==4||(stride==16&&value==0)),"invalid vector operation");
                    r=AppendVector(r,f,stride,value);
                }
                edits[host]=r;
            }
        }
        foreach(var pair in extensions){
            Need(pair.Value.Count==width+active,"missing selector column");edits[pair.Key]=SetVec(Rec(pair.Key),pair.Value.ToArray());
        }
        int addBytes=added.Sum(x=>x.Length),grow=edits.Sum(x=>x.Value.Length-(int)U(d,pos[(int)(x.Key-F)]+8)),n=added.Count;
        foreach(var x in pending){
            uint id=x.unit.Ids[x.index];
            if(x.node.Shared&&!vectors.Remove(id))continue;
            var r=added[(int)(id-end)];
            if(x.node.ExplicitLinks>=0){
                Need(x.node.ExplicitLinks<=r.Length/4,"invalid link budget");links=checked(links+x.node.ExplicitLinks);continue;
            }
            int e=(int)U(r,12);for(int o=48;o+4<=e;o+=4){uint v=U(r,o);if(v>=F&&v<next)links++;}
        }

        // The game keeps one waiting slot per reference to a clip in a library that is not loaded (Air Assault never loads "content").
        // Slots are found by id/64, then the next free one is taken without a bounds check: too few slots overwrite the key table.
        // Repeated ids stand next to each other, which the game's own lookup and resolver expect.
        var uses=new int[(int)low+1];
        Action<byte[]> count=r=>{
            if(schema.TypeName(U(r,36))!="ClipControllerAsset")return;
            foreach(uint v in schema.Refs(r,"Anims"))if(v!=0&&(v&0x80000)==0){Need(v<=low,"unknown external clip");uses[v]++;}
        };
        for(int i=0;i<pos.Count;i++){byte[] r;if(edits.TryGetValue(F+(uint)i,out r))count(r);else if(schema.TypeName(U(d,pos[i]+36))=="ClipControllerAsset")count(Rec(F+(uint)i));}
        foreach(var r in added)count(r);
        int buckets=checked(((int)low+1+63)/64),room64=64;
        if(uses.Any(x=>x>1)){
            for(int b=0;b<buckets;b++){int need=1;for(int v=Math.Max(1,b*64);v<=low&&v<b*64+64;v++)need+=Math.Max(1,uses[v]);room64=Math.Max(room64,(need+7)/8*8);}
        }
        var sorted=keys.OrderBy(x=>x.Key,new Bin.SignedOrder()).ToList(); int cap=checked(buckets*room64);
        int headLen=60+20*sorted.Count+12*cap; var o2=new byte[headLen+(d.Length-st)+addBytes+grow]; Buffer.BlockCopy(d,0,o2,0,60);
        int at=60; foreach(var k in sorted){Buffer.BlockCopy(k.Key,0,o2,at,16);Buffer.BlockCopy(BitConverter.GetBytes(k.Value),0,o2,at+16,4);at+=20;}
        if(room64==64){for(int j=0;j<cap;j++,at+=12){if(j==63||j>low){for(int i=0;i<12;i++)o2[at+i]=255;}else P(o2,at,(uint)(j+(j<63?1:0)));}}
        else{
            Need(U(d,40)==64&&U(d,44)==64,"unknown slot layout");
            for(int b=0;b<buckets;b++){
                int left=room64;
                for(int v=Math.Max(1,b*64);v<=low&&v<b*64+64;v++)for(int k=Math.Max(1,uses[v]);k>0;k--,left--,at+=12)P(o2,at,(uint)v);
                Need(left>0,"slot count");
                for(;left>0;left--,at+=12)for(int i=0;i<12;i++)o2[at+i]=255;
            }
        }
        P(o2,4,(uint)headLen-4);P(o2,12,U(d,12)+(uint)n);P(o2,16,U(d,16)+(uint)(links+n));P(o2,20,U(d,20)+(uint)(addBytes+grow+512*n));
        P(o2,28,low+1);P(o2,48,low);P(o2,44,(uint)room64);P(o2,52,(uint)cap);P(o2,56,20*(uint)sorted.Count);
        int from=st; foreach(var e in edits){int p=pos[(int)(e.Key-F)],len=(int)U(d,p+8);Buffer.BlockCopy(d,from,o2,at,p-from);at+=p-from;Buffer.BlockCopy(e.Value,0,o2,at,e.Value.Length);at+=e.Value.Length;from=p+len;}
        Buffer.BlockCopy(d,from,o2,at,d.Length-from);at+=d.Length-from; foreach(var r in added){Buffer.BlockCopy(r,0,o2,at,r.Length);at+=r.Length;}
        Need(at==o2.Length,"length"); P(o2,headLen+8,(uint)(o2.Length-headLen));
        int biggest=Math.Max(added.Count>0?added.Max(x=>x.Length):0,edits.Count>0?edits.Max(x=>x.Value.Length):0); Need(pos.All(p=>U(d,p+8)<=U(d,st+12)),"invalid input record budget");
        uint room=checked((uint)((biggest+128L)*10/9)); if(room>U(d,st+12))P(o2,headLen+12,room); // the buffer that loads one record at a time; MP_Giant, Alps, Blitz and London ship with a small one
        return o2;
    }
}
}
