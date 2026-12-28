using System;
using System.IO;
using System.Collections.Generic;
using System.Linq;
using System.Text;

namespace WeaponLink {
public sealed class Budgets {
    // Author-side work limits only. They are not part of the linker ABI.
    public int Combinations=1000000;
    public int Rows=65535;
}
internal sealed class Builder {
    public readonly Unit Result=new Unit();
    public uint Base;
    public Budgets Limits;
    readonly SortedDictionary<int,string> phases=new SortedDictionary<int,string>();
    readonly Dictionary<int,Record> meta=new Dictionary<int,Record>();
    public Builder(uint b,Budgets limits){Base=b;Limits=limits;Phase(0,"0");}
    Record At(int i){Record a;if(!meta.TryGetValue(i,out a))meta.Add(i,a=new Record());return a;}
    public void Phase(int start,string key){phases[start]=key;}
    public void DynamicColumn(uint node,int field){At((int)(node-Base)).IndexAt=field;}
    public void DynamicName(int i,int field,string prefix,string suffix){
        var a=At(i);a.NameAt=field;a.Prefix=prefix;a.Suffix=suffix;
    }
    public void Extend(uint host,uint target){Result.Ops.Add(new Op(Op.Extend,host,48,16,target));}
    public void Set(uint host,int at,uint target){Result.Ops.Add(new Op(Op.Set,host,at,4,target));}
    public int Push(uint host,int at,int stride,uint value){
        int t=Result.Ops.Count;Result.Ops.Add(new Op(stride==16&&value!=0?Op.Push:Op.Literal,host,at,stride,value));return t;
    }
    public void PushIndex(uint host,int at,int ticket){Result.Ops.Add(new Op(Op.PushIndex,host,at,2,(uint)ticket));}
    public void Share(uint id,uint original,uint picked){var a=At((int)(id-Base));a.Otherwise=original;a.Choice=picked;}
    public void Finish(List<byte[]> data,Dictionary<uint,int> clips){
        string group="0";
        for(int i=0;i<data.Count;i++){
            if(phases.ContainsKey(i))group=phases[i];
            var a=At(i);a.Group=group;a.Data=data[i];
            int offset;
            if(clips.TryGetValue(Bin.U(a.Data,36),out offset)){
                a.ExplicitLinks=2;a.Fix=new[]{offset};
                Bin.Need(Bin.U(a.Data,offset)==Base+i,"external data id");
            }
            Result.Nodes.Add(a);
        }
        Bin.Need(meta.Count==data.Count,"unbound record annotation");
    }
}
public static class Compiler {
    // Two independently based passes discover relocation sites by provenance.
    // Literal numbers equal to a record id are not mistaken for references.
    public static Unit Compile(byte[] bank,byte[] reg,bool menu,Func<string,byte[]> library,Budgets limits=null){
        var source=AntEntry.Parse(reg);
        var imports=new Dictionary<string,byte[]>();
        Func<string,byte[]> load=k=>{if(!imports.ContainsKey(k))imports[k]=library(k);return imports[k];};
        Func<uint,Unit> pass=b=>{
            var gen=new Builder(b,limits??new Budgets());
            gen.Result.Name=source.Name;
            var reports=new List<Linker.Report>();
            Linker.Lower(bank,new[]{source},menu,reports,load,gen);
            if(reports.Any(r=>r.Unused.Count!=0))Console.Error.WriteLine("Unused in "+source.Name+": "+string.Join(",",reports.SelectMany(r=>r.Unused)));
            return gen.Result;
        };
        var u=pass(Unit.Local);const uint alternate=0xda000000;
        var other=pass(alternate);
        Bin.Need(other.Nodes.Count==u.Nodes.Count&&other.Ops.Count==u.Ops.Count,"unstable unit");
        for(int i=0;i<u.Nodes.Count;i++){
            var a=u.Nodes[i];var b=other.Nodes[i];
            Bin.Need(a.Data.Length==b.Data.Length&&a.Group==b.Group,"unstable graph");
            if(a.ExplicitLinks>=0)continue;
            var offsets=new List<int>();
            for(int q=48;q+4<=Bin.U(a.Data,12);q+=4){
                uint x=Bin.U(a.Data,q),y=Bin.U(b.Data,q);
                if(x==y)continue;
                Bin.Need(x>=Unit.Local&&x-Unit.Local<u.Nodes.Count&&x-Unit.Local==y-alternate,
                    "unstable relocation "+source.Name+" #"+i+" @"+q);
                offsets.Add(q);
            }
            a.Fix=offsets.ToArray();
        }
        foreach(var x in imports)u.Imports.Add(x.Key,Wire.Hash(x.Value));
        return u;
    }
}
}
