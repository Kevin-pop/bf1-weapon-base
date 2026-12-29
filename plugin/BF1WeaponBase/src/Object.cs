using System;
using System.IO;
using System.IO.Compression;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using System.Security.Cryptography;

namespace WeaponLink {
// Targets emitted by the compiler are either symbols within a unit or indices into
// an exact, fingerprinted input image. Units never supply executable callbacks.
public sealed class Unit {
    public const uint Local=0xed000000;
    public string Name;
    public int Width;
    public bool Column;
    public readonly List<Record> Nodes=new List<Record>();
    public readonly List<Op> Ops=new List<Op>();
    public readonly Dictionary<byte[],uint> Exports=new Dictionary<byte[],uint>(new Bin.KeyEq());
    public readonly Dictionary<string,string> Imports=new Dictionary<string,string>(StringComparer.Ordinal);
    public uint[] Ids;
    public int Slot;
    public uint End;
    public uint Resolve(uint key) {
        if(key<Local){Bin.Need(key>0&&key<End,"out of range stock symbol "+Name);return key;}
        uint i=key-Local;
        Bin.Need(i<Ids.Length&&Ids[i]!=0,"unbound local "+Name);
        return Ids[i];
    }
}
public sealed class Record {
    public string Group="",Prefix="",Suffix="";
    public uint Otherwise,Choice;
    public int IndexAt,NameAt,ExplicitLinks=-1;
    public byte[] Data;
    public int[] Fix=new int[0];
    public bool Shared {get{return Otherwise!=0;}}
}
public sealed class Op {
    // Extend rebuilds a shared vector in one pass. Push returns an index usable by
    // later PushIndex operations in this unit, including nested parallel vectors.
    public const int Extend=1,Set=2,Push=3,PushIndex=4,Literal=5;
    public int Kind,Offset,Stride;
    public uint Host,Value;
    public Op(int kind,uint host,int offset,int stride,uint value){
        Kind=kind;Host=host;Offset=offset;Stride=stride;Value=value;
    }
}
public static class Wire {
    public static string Hex(byte[] b){return BitConverter.ToString(b).Replace("-","").ToLowerInvariant();}
    public static string Hash(byte[] b){using(var h=new SHA256CryptoServiceProvider())return Hex(h.ComputeHash(b));}
    static int Bound(int n,int max){Bin.Need(n>=0&&n<=max,"object length or count");return n;}
    static int Count(BinaryReader r){return Bound(r.ReadInt32(),Math.Min(1<<20,(int)(r.BaseStream.Length-r.BaseStream.Position)));}
    static byte[] Bytes(BinaryReader r,int n){
        Bin.Need(n>=0&&n<=r.BaseStream.Length-r.BaseStream.Position,"short unit");
        return r.ReadBytes(n);
    }
    static string Text(BinaryReader r){return new UTF8Encoding(false,true).GetString(Bytes(r,Bound(r.ReadInt32(),65536)));}
    static byte[] Inflate(byte[] source,int at,int packed,int size){
        var result=new byte[size];
        using(var input=new MemoryStream(source,at,packed,false))
        using(var z=new DeflateStream(input,CompressionMode.Decompress)){
            for(int pos=0;pos<size;){int n=z.Read(result,pos,size-pos);Bin.Need(n>0,"truncated block");pos+=n;}
            Bin.Need(z.ReadByte()==-1,"block overflow");
        }
        return result;
    }
    public static Unit Decode(byte[] source,int start,string name,string fingerprint,Func<string,string> libraryHash){
        // Directory entries are content addressed. Skip unrelated bank variants without inflating them.
        var objects=new Dictionary<string,int[]>(StringComparer.Ordinal);
        using(var r=new BinaryReader(new MemoryStream(source,false))){
            r.BaseStream.Position=start;
            Bin.Need(r.ReadUInt32()==0x374c5742,"unsupported object header");
            for(int i=Count(r);i>0;i--){
                string key=Hex(Bytes(r,32));
                int n=Bound(r.ReadInt32(),1<<28),size=Bound(r.ReadInt32(),1<<28);
                Bin.Need(n>0&&size>0&&r.BaseStream.Position+n<=source.Length,"invalid block extent");
                objects.Add(key,new[]{(int)r.BaseStream.Position,n,size});
                r.BaseStream.Position+=n;
            }
            Bin.Need(r.BaseStream.Position==source.Length,"trailing object data");
        }
        long budget=512L<<20;
        Func<string,byte[]> block=key=>{
            int[] e;Bin.Need(objects.TryGetValue(key,out e),name+": no compiled input "+key);
            budget-=e[2];Bin.Need(budget>=0,"unit decompression budget");
            return Inflate(source,e[0],e[1],e[2]);
        };
        var u=new Unit{Name=name};
        using(var r=new BinaryReader(new MemoryStream(block(fingerprint),false))){
            Bin.Need(r.ReadUInt32()==0x374f5250 && Text(r)==name,"unit identity");
            u.Width=Bound(r.ReadInt32(),1<<20);u.Column=r.ReadBoolean();
            for(int i=Count(r);i>0;i--){
                string k=Text(r),hash=Hex(Bytes(r,32));
                Bin.Need(k.Length>0&&k.All(c=>char.IsLetterOrDigit(c)||c=='_')&&libraryHash(k)==hash,name+": dependency differs "+k);
                u.Imports.Add(k,hash);
            }
            for(int i=Count(r);i>0;i--)u.Exports.Add(Bytes(r,16),r.ReadUInt32());
            for(int i=Count(r);i>0;i--){
                var a=new Record{Group=Text(r),Otherwise=r.ReadUInt32(),Choice=r.ReadUInt32(),
                    IndexAt=r.ReadInt32(),NameAt=r.ReadInt32(),Prefix=Text(r),Suffix=Text(r),ExplicitLinks=r.ReadInt32()};
                int n=Count(r);a.Fix=new int[n];for(int j=0;j<n;j++)a.Fix[j]=r.ReadInt32();
                int len=r.ReadInt32();
                if(len==0){
                    string key=Hex(Bytes(r,32));a.Data=block(key);Bin.Need(Hash(a.Data)==key,"damaged record");
                    int off=r.ReadInt32();uint channel=r.ReadUInt32();
                    Bin.Need(off>=48&&off<=a.Data.Length-4&&Bin.U(a.Data,off)==0&&a.Fix.Length==1&&a.Fix[0]>=48&&a.Fix[0]<=a.Data.Length-4,"external data relocation");
                    Bin.P(a.Data,off,channel);Bin.P(a.Data,a.Fix[0],Unit.Local+(uint)u.Nodes.Count);
                }else a.Data=Bytes(r,len);
                u.Nodes.Add(a);
            }
            for(int i=Count(r);i>0;i--)u.Ops.Add(new Op(r.ReadInt32(),r.ReadUInt32(),r.ReadInt32(),r.ReadInt32(),r.ReadUInt32()));
            Bin.Need(r.BaseStream.Position==r.BaseStream.Length,"trailing instructions");
        }
        return u;
    }
}
public sealed class Input {
    public string Name;
    byte[] bytes;
    int start;
    bool isDiff;
    public static Input Load(byte[] b){
        int cut=Array.IndexOf(b,(byte)0);
        Bin.Need(cut>0&&cut<=(1<<22),"registration header");
        var rows=new UTF8Encoding(false,true).GetString(b,0,cut).Split('\n').Select(s=>s.Trim()).ToArray();
        string name=rows.Single(l=>l.StartsWith("name=",StringComparison.Ordinal)).Substring(5).Trim();
        string version=rows.Single(l=>l.StartsWith("format=",StringComparison.Ordinal)).Substring(7).Trim();
        Bin.Need(name.Length>0&&name.Length<=255,"registration identity");
        if(version=="7"){
            Bin.Need(rows.Where(l=>l!="").All(l=>l=="format=7"||l=="name="+name||l=="abi=1")&&rows.Count(l=>l=="abi=1")==1,"unknown ABI or field");
            return new Input{Name=name,bytes=b,start=cut+1};
        }
        if(version=="8"){
            Bin.Need(rows.Where(l=>l!="").All(l=>l=="format=8"||l=="name="+name||l=="abi=1")&&rows.Count(l=>l=="abi=1")==1,"unknown ABI or field");
            return new Input{Name=name,bytes=b,start=cut+1,isDiff=true};
        }
#if COMPAT
        Bin.Need(version=="6"||version=="5"||version=="4"||version=="3","legacy format not supported "+version);
        return new Input{Name=name,bytes=b};
#else
        throw new InvalidDataException("format 7 or 8 required");
#endif
    }
    public static byte[] Merge(byte[] stock,IList<Input> entries,bool menu,Func<string,byte[]> loader){
        var uEntries=entries.Where(e=>!e.isDiff).OrderBy(e=>e.Name,StringComparer.Ordinal).ToList();
        var dEntries=entries.Where(e=>e.isDiff).OrderBy(e=>e.Name,StringComparer.Ordinal).ToList();
        byte[] current=stock;
        if(uEntries.Count>0){
            var cache=new Dictionary<string,byte[]>();var hashes=new Dictionary<string,string>();
            Func<string,byte[]> load=k=>{if(!cache.ContainsKey(k))cache[k]=loader(k);return cache[k];};
            Func<string,string> hash=k=>{if(!hashes.ContainsKey(k))hashes[k]=Wire.Hash(load(k));return hashes[k];};
            string id=Wire.Hash(stock);
            var units=new List<Unit>();
            foreach(var row in uEntries){
                try{
#if COMPAT
                    if(row.start==0){units.Add(Compiler.Compile(stock,row.bytes,menu,load));continue;}
#endif
                    units.Add(Wire.Decode(row.bytes,row.start,row.Name,id,hash));
                }catch(Exception ex){throw new InvalidDataException(row.Name+": "+ex.Message,ex);}
            }
            cache.Clear();
            current=Linker.Merge(stock,units);
        }
        if(dEntries.Count>0){
            var diffs=new List<AntDiff>();
            foreach(var row in dEntries){
                try{diffs.Add(AntDiff.Parse(row.Name,row.bytes,row.start));}
                catch(Exception ex){throw new InvalidDataException(row.Name+": "+ex.Message,ex);}
            }
            current=AntDiff.Merge(current,diffs);
        }
        return current;
    }
}
}
