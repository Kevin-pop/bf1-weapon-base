using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;

namespace WeaponLink {
public static class Bin {
    public static void Need(bool ok,string s){if(!ok)throw new InvalidDataException("bf1 weapon base: "+s);}
    public static byte[] Hex(string s){var o=new byte[s.Length/2];for(int i=0;i<o.Length;i++)o[i]=Convert.ToByte(s.Substring(2*i,2),16);return o;}
    public static uint U(byte[] b,int p){return (uint)(b[p]<<24|b[p+1]<<16|b[p+2]<<8|b[p+3]);}
    public static void P(byte[] b,int p,uint v){b[p]=(byte)(v>>24);b[p+1]=(byte)(v>>16);b[p+2]=(byte)(v>>8);b[p+3]=(byte)v;}
    public sealed class KeyEq:IEqualityComparer<byte[]>{
        public bool Equals(byte[] a,byte[] b){if(a.Length!=b.Length)return false;for(int i=0;i<a.Length;i++)if(a[i]!=b[i])return false;return true;}
        public int GetHashCode(byte[] a){return BitConverter.ToInt32(a,0)^BitConverter.ToInt32(a,4);}}
    public sealed class SignedOrder:IComparer<byte[]>{public int Compare(byte[] a,byte[] b){for(int i=0;i<16;i++){int c=((sbyte)a[i]).CompareTo((sbyte)b[i]);if(c!=0)return c;}return 0;}}
}
/// <summary>Field offsets from the type table that every bank carries.</summary>
public sealed class Schema{
    readonly Dictionary<uint,Dictionary<string,int>> at=new Dictionary<uint,Dictionary<string,int>>();
    readonly Dictionary<uint,string> types=new Dictionary<uint,string>();
    public string TypeName(uint t){string name;return types.TryGetValue(t,out name)?name:"";}
    public Schema(byte[] d,int rf){int n=(int)Bin.U(d,rf+20);for(int k=0;k<n;k++){int o=rf+16+(int)Bin.U(d,rf+28+8*k),z=(int)Bin.U(d,o+16),st=o+z;var f=new Dictionary<string,int>();for(int j=0;j<(z-32)/32;j++){int p=o+32+32*j,q=st+(int)Bin.U(d,p+12),e=q;while(d[e]!=0)e++;f[Encoding.ASCII.GetString(d,q,e-q)]=(int)Bin.U(d,p+8);}at[Bin.U(d,o+28)]=f;
        int last=st+1;while(d[last]!=0)last++;types[Bin.U(d,o+28)]=Encoding.ASCII.GetString(d,st+1,last-st-1);}}
    public bool Has(uint type){return at.ContainsKey(type);}
    /// Offset of a field in a record, following the inherited parts. -1 if the type does not have it.
    public int Find(byte[] r,string name){int off=0;while(true){Dictionary<string,int> f;int v;if(!at.TryGetValue(Bin.U(r,off+36),out f))return -1;if(f.TryGetValue(name,out v))return off+48+v;if(!f.TryGetValue("__base",out v))return -1;int next=(int)Bin.U(r,off+48+v+4);if(next<=off)return -1;off=next;}}
    public uint Ref(byte[] r,string name){int o=Find(r,name);return o<0?0:Bin.U(r,o);}
    public uint[] Refs(byte[] r,string name){int o=Find(r,name);if(o<0)return new uint[0];int n=(int)Bin.U(r,o),q=16+(int)Bin.U(r,o+12);var v=new uint[n];for(int i=0;i<n;i++)v[i]=Bin.U(r,q+16*i);return v;}
    public string Name(byte[] r){int o=Find(r,"__name"),n=(int)Bin.U(r,o),q=16+(int)Bin.U(r,o+12);return n<1?"":Encoding.ASCII.GetString(r,q,n-1);}
}
public static partial class Linker {
    const uint F=0x80002;
    static uint U(byte[] b,int p){return Bin.U(b,p);} static void P(byte[] b,int p,uint v){Bin.P(b,p,v);} static void Need(bool ok,string s){Bin.Need(ok,s);}
    static int Ptr(byte[] b,int p){return 16+(int)U(b,p+4);}
    static float Fl(byte[] b,int p){return BitConverter.ToSingle(BitConverter.GetBytes(U(b,p)),0);}
    static void PF(byte[] b,int p,float v){P(b,p,BitConverter.ToUInt32(BitConverter.GetBytes(v),0));}
    static uint[] Vec(byte[] r){int n=(int)U(r,48);var o=new uint[n];if(n==0)return o;int q=Ptr(r,56);Need(q+16*n<=U(r,12),"vector bounds");for(int i=0;i<n;i++)o[i]=U(r,q+16*i);return o;}
    static string Text(byte[] r,int f){int n=(int)U(r,f),q=Ptr(r,f+8);Need(n>0&&q+n<=U(r,12),"name bounds");return Encoding.ASCII.GetString(r,q,n-1);}
    static void Name(byte[] r,int f,string s){int n=(int)U(r,f),q=Ptr(r,f+8);if(s.Length+1>n)s=s.Substring(0,n-1);
        for(int i=0;i<n;i++)r[q+i]=i<s.Length?(byte)s[i]:(byte)0;P(r,f,(uint)s.Length+1);P(r,f+4,(uint)s.Length+1);}
    /// Replace the id vector at +48. In place when it already ends the data, else moved behind the data.
    static byte[] SetVec(byte[] r,uint[] v){
        int n=(int)U(r,48),rel=(int)U(r,12),q=n>0?Ptr(r,56):rel; byte[] o; int start;
        if(v.Length==0){ // like a stock weapon without streamed clips: no array, no pointer to it
            if(n==0)return r; int keep=q+16*n==rel?q:rel,k=(int)U(r,rel); var f=new List<uint>(); for(int i=0;i<k;i++)if(U(r,rel+4+4*i)!=40)f.Add(U(r,rel+4+4*i)); Need(f.Count==k-1,"relocation"); int body=keep; keep=(keep+7)/8*8;
            o=new byte[keep+4+4*f.Count]; Buffer.BlockCopy(r,0,o,0,body); for(int i=48;i<64;i++)o[i]=0; P(o,keep,(uint)f.Count); for(int i=0;i<f.Count;i++)P(o,keep+4+4*i,f[i]); P(o,12,(uint)keep); P(o,8,(uint)o.Length); return o; }
        bool inPlace=n>0&&q+16*n==rel; start=inPlace?q:rel; int end=start+16*v.Length, nrel=(int)U(r,rel); bool add=n==0;
        o=new byte[end+4+4*(nrel+(add?1:0))]; Buffer.BlockCopy(r,0,o,0,start); for(int i=0;i<v.Length;i++)P(o,start+16*i,v[i]);
        var fix=new List<uint>(); for(int i=0;i<nrel;i++)fix.Add(U(r,rel+4+4*i)); if(add){Need(!fix.Contains(40),"relocation");fix.Add(40);fix.Sort();}
        P(o,end,(uint)fix.Count); for(int i=0;i<fix.Count;i++)P(o,end+4+4*i,fix[i]);
        P(o,48,(uint)v.Length);P(o,52,(uint)v.Length);P(o,56,0);P(o,60,(uint)(start-16));P(o,12,(uint)end);P(o,8,(uint)o.Length); return o;
    }
    // Move only a reference or UInt16 vector. Offsets are relative to the 16-byte header.
    // Nested vectors (the state flow cache) keep their pointer slots in place.
    static byte[] AppendVector(byte[] r,int f,int stride,uint value){
        int rel=checked((int)U(r,12)),count=checked((int)U(r,rel));
        Need(f>=48&&f+16<=rel&&rel+4+4*count==r.Length,"vector header");
        int n=checked((int)U(r,f)),old=Ptr(r,f+8);
        Need(n==U(r,f+4)&&U(r,f+8)==0&&(n==0||old>=48&&old+(long)n*stride<=rel),"vector bounds");
        var fix=new List<uint>();
        for(int i=0;i<count;i++)fix.Add(U(r,rel+4+4*i));
        uint slot=(uint)(f+8-16);
        Need(fix.Contains(slot)==(n!=0),"vector relocation");
        if(n==0){fix.Add(slot);fix.Sort();}
        int start=(rel+7)&~7, tail=checked(start+n*stride), end=(tail+stride+7)&~7;
        byte[] b=new byte[end+4+fix.Count*4];
        Buffer.BlockCopy(r,0,b,0,rel);
        if(n!=0)Buffer.BlockCopy(r,old,b,start,n*stride);
        if(stride==16||stride==4)P(b,tail,value);
        else{Need(stride==2&&value<=65535,"transition condition index");b[tail]=(byte)(value>>8);b[tail+1]=(byte)value;}
        P(b,f,(uint)n+1);P(b,f+4,(uint)n+1);P(b,f+12,(uint)(start-16));
        P(b,8,(uint)b.Length);P(b,12,(uint)end);P(b,end,(uint)fix.Count);
        for(int i=0;i<fix.Count;i++)P(b,end+4+4*i,fix[i]);
        return b;
    }
}
}
