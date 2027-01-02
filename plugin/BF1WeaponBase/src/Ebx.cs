using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;

namespace WeaponLink {
/// <summary>
/// One weapon's addition to a shared EBX table. Text, one instruction per line:
///   name=...                       sort key shared by all records of the weapon
///   refs=array,stockCount,hex...   append external references (64 hex digits each: file guid + object guid)
///   row=array,size,hex[,at:text]   append one plain struct; at:text writes a string offset into it
///   item=array,first,base,size,hex[,at:text][;at/type/size/hex]   append one internal object and list it
///   max_i32=Class.Field[+off],val  raise an int32 field in-place if val is greater
///   u32set=Class.Field,hex32,...   append unique uint32 values to a struct/primitive array
///   rowset=Class.Field,size,keySize,hex[,at:text]   append a struct row if no existing row matches keySize prefix
/// </summary>
public sealed class EbxEntry {
    public string Name; public List<string[]> Ops=new List<string[]>();
    public static EbxEntry Parse(byte[] raw){var e=new EbxEntry();
        foreach(var l in Encoding.UTF8.GetString(raw).Split('\n')){int i=l.IndexOf('=');if(i<0||l[0]=='#')continue;string k=l.Substring(0,i).Trim(),v=l.Substring(i+1).TrimEnd('\r');
            if(k=="name")e.Name=v;else if(k=="refs"||k=="row"||k=="item"||k=="max_i32"||k=="u32set"||k=="rowset")e.Ops.Add(new[]{k,v});else if(k!="format")throw new InvalidDataException("bf1 weapon base: unknown field "+k);}
        Bin.Need(!string.IsNullOrEmpty(e.Name)&&e.Ops.Count>0,"empty table registration");return e;}
}
/// <summary>Byte-level editor for BF1's compiled EBX. Type descriptors and every stock value stay as shipped.</summary>
public sealed class EbxTable {
    struct Arr{public uint Off,Count,Type;}
    readonly byte[] head; List<byte[]> imports=new List<byte[]>(); byte[] des; List<Arr> arr=new List<Arr>(); List<byte> str,obj; byte[] body;
    readonly int fieldAt,classAt,instAt,expCount,classCount,fieldCount; int instCount;
    readonly Dictionary<string,int> importIndex=new Dictionary<string,int>();
    readonly Dictionary<string,uint> strIndex=new Dictionary<string,uint>();
    static uint R(byte[] b,int p){return BitConverter.ToUInt32(b,p);} static ushort R2(byte[] b,int p){return BitConverter.ToUInt16(b,p);}
    static uint ReadU32(List<byte> b,int p){return (uint)(b[p]|(b[p+1]<<8)|(b[p+2]<<16)|(b[p+3]<<24));}
    static void WriteU32(List<byte> b,int p,uint v){b[p]=(byte)v;b[p+1]=(byte)(v>>8);b[p+2]=(byte)(v>>16);b[p+3]=(byte)(v>>24);}
    static uint Djb2(string s){uint h=5381;foreach(byte b in Encoding.UTF8.GetBytes(s))h=unchecked((h*33)^b);return h;}
    static byte[] L(uint v){return BitConverter.GetBytes(v);}
    static void W(byte[] b,int p,uint v){Buffer.BlockCopy(L(v),0,b,p,4);}
    static byte[] Sub(byte[] b,int p,int n){var o=new byte[n];Buffer.BlockCopy(b,p,o,0,n);return o;}
    static int Pad(int n){return (n+15)&~15;}
    public EbxTable(byte[] x){
        Bin.Need(R(x,0)==0x0fb2d1ce,"EBX version"); int start=(int)R(x,4),n=(int)R(x,12),rep=R2(x,16),exp=R2(x,18),nc=R2(x,22),nf=R2(x,24),ns=R2(x,26),nst=(int)R(x,28),na=(int)R(x,32),nb=(int)R(x,36);
        Bin.Need(start+R(x,8)==x.Length,"EBX size"); head=Sub(x,0,64); for(int i=0;i<n;i++){imports.Add(Sub(x,64+32*i,32));importIndex[Convert.ToBase64String(imports[i])]=i;}
        int d0=64+32*n; fieldAt=ns; classAt=ns+16*nf; instAt=classAt+16*nc; instCount=rep; expCount=exp; classCount=nc; fieldCount=nf; int at=(d0+instAt+4*rep+15)&~15; des=Sub(x,d0,at-d0);
        for(int i=0;i<na;i++)arr.Add(new Arr{Off=R(x,at+12*i),Count=R(x,at+12*i+4),Type=R(x,at+12*i+8)});
        str=Sub(x,start,nst).ToList(); obj=Sub(x,start+nst,nb).ToList(); body=Sub(x,start+nst+nb,x.Length-start-nst-nb);
        var sarr=str.ToArray(); int sp=0;
        for(int i=0;i<sarr.Length;i++)if(sarr[i]==0){string tok=Encoding.UTF8.GetString(sarr,sp,i-sp);if(!strIndex.ContainsKey(tok))strIndex[tok]=(uint)sp;sp=i+1;}
        for(int i=0;i<na;i++)if(arr[i].Off!=0)Bin.Need(R(body,(int)arr[i].Off-4)==arr[i].Count,"array header");
    }
    uint Str(string s){uint p;if(strIndex.TryGetValue(s,out p))return p;p=(uint)str.Count;str.AddRange(Encoding.UTF8.GetBytes(s));str.Add(0);strIndex[s]=p;return p;}
    int FindClass(uint nameHash){for(int i=0;i<classCount;i++)if(R(des,classAt+16*i)==nameHash)return i;return -1;}
    int FindFieldOffset(int classIdx,uint fieldHash,int depth=0){
        if(depth>32||classIdx<0||classIdx>=classCount)return -1;
        int co=classAt+16*classIdx; int fstart=(int)R(des,co+4); int fcnt=des[co+8]; uint dollar=Djb2("$");
        for(int i=0;i<fcnt;i++){
            int fi=fstart+i; if(fi>=fieldCount)break;
            int fo=fieldAt+16*fi; uint fh=R(des,fo); ushort fcls=R2(des,fo+6); uint fdo=R(des,fo+8);
            if(fh==fieldHash)return (int)fdo;
            if(fh==dollar){int sub=FindFieldOffset(fcls,fieldHash,depth+1);if(sub>=0)return sub;}
        }
        return -1;
    }
    int ClassPhysSize(int cidx){
        if(cidx<0||cidx>=classCount)return -1;
        int co=classAt+16*cidx; int align=Math.Max((int)des[co+9],1); int sz=R2(des,co+12);
        if(sz<8)return -1;
        return align==4?sz-8:sz;
    }
    int ObjectEndOffset(){
        int pos=0;
        for(int r=0;r<instCount;r++){
            int cidx=R2(des,instAt+4*r),cnt=R2(des,instAt+4*r+2);
            if(cidx<0||cidx>=classCount)return -1;
            int co=classAt+16*cidx; int align=Math.Max((int)des[co+9],1); int sz=R2(des,co+12);
            if(sz<8)return -1;
            bool isExp=r<expCount;
            for(int k=0;k<cnt;k++){
                if(pos%align!=0)pos+=align-(pos%align);
                if(isExp)pos+=16;
                if(align!=4)pos+=8;
                pos+=sz-8;
            }
        }
        return pos;
    }
    List<int> FindInstanceFieldBases(int targetClassIdx){
        var res=new List<int>(); int pos=0;
        for(int r=0;r<instCount;r++){
            int cidx=R2(des,instAt+4*r),cnt=R2(des,instAt+4*r+2);
            int co=classAt+16*cidx; int align=Math.Max((int)des[co+9],1); int sz=R2(des,co+12);
            bool isExp=r<expCount; // expCount is the number of exported EbxInstance groups, not individual instances
            for(int k=0;k<cnt;k++){
                if(pos%align!=0)pos+=align-(pos%align);
                if(isExp)pos+=16;
                if(align!=4)pos+=8;
                int fbase=pos-8;
                if(cidx==targetClassIdx)res.Add(fbase);
                pos+=sz-8;
            }
        }
        return res;
    }
    void ResolveField(string spec,out List<int> bases,out int fieldOff){
        int dot=spec.IndexOf('.'); Bin.Need(dot>0&&dot<spec.Length-1,"bad field spec: "+spec);
        string clsName=spec.Substring(0,dot),fldPart=spec.Substring(dot+1); int subOff=0;
        int plus=fldPart.IndexOf('+');
        if(plus>=0){subOff=int.Parse(fldPart.Substring(plus+1));fldPart=fldPart.Substring(0,plus);}
        int cidx=FindClass(Djb2(clsName)); Bin.Need(cidx>=0,"class not found: "+clsName);
        int fo=FindFieldOffset(cidx,Djb2(fldPart)); Bin.Need(fo>=0,"field not found: "+spec);
        fieldOff=fo+subOff; bases=FindInstanceFieldBases(cidx);
    }
    void AppendRows(int ix,byte[] rows,int size){
        if(rows.Length==0)return;
        if(arr[ix].Off==0){var o=new List<byte>(body);while(o.Count%16!=0)o.Add(0);
            int writeAt=o.Count;uint cnt=(uint)(rows.Length/size);o.AddRange(L(cnt));o.AddRange(rows);while(o.Count%16!=0)o.Add(0);
            body=o.ToArray();var z=arr[ix];z.Off=(uint)writeAt+4;z.Count=cnt;arr[ix]=z;}
        else Insert(ix,rows,size);
    }
    void Insert(int index,byte[] rows,int size){
        var a=arr[index]; Bin.Need(a.Off!=0&&rows.Length%size==0,"array "+index); int end=(int)a.Off+(int)a.Count*size, used=0;
        bool last=true; foreach(var z in arr)if(z.Off>a.Off)last=false; int room=0;
        if(!last){int nextOff=int.MaxValue;foreach(var z in arr)if(z.Off>a.Off&&z.Off<nextOff)nextOff=(int)z.Off; room=nextOff-4-end; Bin.Need(room>=0,"array overlap");}
        else room=body.Length-end;
        // spend existing zero padding first, then grow in 16-byte steps so later arrays keep their alignment
        for(int i=end;i<end+room;i++)Bin.Need(body[i]==0,"array padding"); used=Math.Min(room,rows.Length); int grow=Pad(rows.Length-used);
        var o=new byte[body.Length+grow]; Buffer.BlockCopy(body,0,o,0,end); Buffer.BlockCopy(rows,0,o,end,rows.Length); Buffer.BlockCopy(body,end+room,o,end+room+grow,body.Length-end-room);
        a.Count+=(uint)(rows.Length/size); W(o,(int)a.Off-4,a.Count);
        for(int i=0;i<arr.Count;i++){var z=arr[i];if(i==index)z.Count=a.Count;else if(z.Off>a.Off)z.Off+=(uint)grow;arr[i]=z;} body=o;
    }
    uint NewArray(uint type,byte[] data,int size){ // behind everything else
        int end=0;
        foreach(var z in arr){
            if(z.Off==0)continue;
            int s;
            if(z.Count==0)end=Math.Max(end,(int)z.Off);
            else if(sizes.TryGetValue(z.Type,out s))end=Math.Max(end,(int)z.Off+(int)z.Count*s);
            else if(z.Off<LastOff())end=Math.Max(end,(int)z.Off);
            else end=Math.Max(end,body.Length);
        }
        // When a base mod ends with an unknown array element type, safely append at aligned body end.
        int at=end<body.Length?((end+15)&~15):body.Length;
        while(at<body.Length&&body[at]!=0)at++;
        if(at<end)at=body.Length;
        var o=new List<byte>(body.Take(at));while(o.Count%16!=0)o.Add(0);
        int writeAt=o.Count;o.AddRange(L((uint)(data.Length/size)));o.AddRange(data);while(o.Count%16!=0)o.Add(0);
        arr.Add(new Arr{Off=(uint)writeAt+4,Count=(uint)(data.Length/size),Type=type});body=o.ToArray();return (uint)arr.Count-1;
    }
    readonly Dictionary<uint,int> sizes=new Dictionary<uint,int>();
    uint LastOff(){uint m=0;foreach(var z in arr)m=Math.Max(m,z.Off);return m;}
    public void Apply(EbxEntry e){foreach(var op in e.Ops){var v=op[1];
        if(op[0]=="refs"){var p=v.Split(',');int ix=int.Parse(p[0]);
            Bin.Need(arr[ix].Count>=uint.Parse(p[1]),"table differs from the stock game: "+e.Name);
            var inArr=new HashSet<uint>();
            if(arr[ix].Off!=0&&arr[ix].Count>0){for(uint k=0;k<arr[ix].Count;k++)inArr.Add(R(body,(int)arr[ix].Off+(int)k*4));}
            var rows=new List<byte>();
            for(int i=2;i<p.Length;i++){var im=Bin.Hex(p[i]);Bin.Need(im.Length==32,"bad import ref: "+e.Name);
                string key=Convert.ToBase64String(im);int idx;
                if(!importIndex.TryGetValue(key,out idx)){idx=imports.Count;imports.Add(im);importIndex[key]=idx;}
                uint ptr=0x80000000u+(uint)idx;
                if(inArr.Add(ptr))rows.AddRange(L(ptr));}
            if(rows.Count==0)continue;
            AppendRows(ix,rows.ToArray(),4);}
        else if(op[0]=="max_i32"){var p=v.Split(',');List<int> bases;int fieldOff;ResolveField(p[0],out bases,out fieldOff);
            int val=int.Parse(p[1]);
            foreach(int fbase in bases){int at=fbase+fieldOff;Bin.Need(at>=0&&at+4<=obj.Count,"max_i32 bounds: "+p[0]);
                int cur=unchecked((int)ReadU32(obj,at));if(val>cur)WriteU32(obj,at,unchecked((uint)val));}}
        else if(op[0]=="u32set"){var p=v.Split(',');List<int> bases;int fieldOff;ResolveField(p[0],out bases,out fieldOff);
            foreach(int fbase in bases){int at=fbase+fieldOff;Bin.Need(at>=0&&at+4<=obj.Count,"u32set bounds: "+p[0]);
                int ix=(int)ReadU32(obj,at);Bin.Need(ix>=0&&ix<arr.Count,"u32set array index: "+p[0]);
                var seen=new HashSet<uint>();
                if(arr[ix].Off!=0&&arr[ix].Count>0){for(uint k=0;k<arr[ix].Count;k++)seen.Add(R(body,(int)arr[ix].Off+(int)k*4));}
                var rows=new List<byte>();
                for(int i=1;i<p.Length;i++){if(p[i].Length==0)continue;uint u=Convert.ToUInt32(p[i],16);if(seen.Add(u))rows.AddRange(L(u));}
                AppendRows(ix,rows.ToArray(),4);}}
        else if(op[0]=="rowset"){var p=v.Split(',');List<int> bases;int fieldOff;ResolveField(p[0],out bases,out fieldOff);
            int size=int.Parse(p[1]),keySize=int.Parse(p[2]);var tmpl=Bin.Hex(p[3]);Bin.Need(tmpl.Length==size,"rowset size");
            foreach(int fbase in bases){int at=fbase+fieldOff;Bin.Need(at>=0&&at+4<=obj.Count,"rowset bounds: "+p[0]);
                int ix=(int)ReadU32(obj,at);Bin.Need(ix>=0&&ix<arr.Count,"rowset array index: "+p[0]);
                bool exists=false;
                if(keySize>0&&arr[ix].Off!=0&&arr[ix].Count>0){
                    for(uint k=0;k<arr[ix].Count;k++){int ro=(int)arr[ix].Off+(int)k*size;bool match=true;
                        for(int j=0;j<keySize;j++)if(body[ro+j]!=tmpl[j]){match=false;break;}
                        if(match){exists=true;break;}}}
                if(exists)continue;
                var row=(byte[])tmpl.Clone();Texts(row,p.Skip(4));AppendRows(ix,row,size);}}
        else if(op[0]=="row"){var p=v.Split(',');int ix=int.Parse(p[0]),size=int.Parse(p[1]);var row=Bin.Hex(p[2]);Bin.Need(row.Length==size,"row size");Texts(row,p.Skip(3));Insert(ix,row,size);}
        else{ var half=v.Split(';');var p=half[0].Split(',');int ix=int.Parse(p[0]),cls=int.Parse(p[1]),bas=int.Parse(p[2]),size=int.Parse(p[3]);var row=Bin.Hex(p[4]);Bin.Need(row.Length==size,"item size");Texts(row,p.Skip(5));
            foreach(var s in half.Skip(1)){var q=s.Split('/');if(q[3].Length>0)sizes[uint.Parse(q[1])]=int.Parse(q[2]);}
            foreach(var s in half.Skip(1)){var q=s.Split('/');W(row,int.Parse(q[0]),NewArray(uint.Parse(q[1]),Bin.Hex(q[3]),int.Parse(q[2])));}
            int id=1;for(int i=0;i<instCount;i++)id+=R2(des,instAt+4*i+2);
            int endOff=ObjectEndOffset();
            if(endOff<0){
                Bin.Need(cls==instCount-1,"object class must be last");
                int cnt=R2(des,instAt+4*cls+2);
                int used=bas+cnt*size; Bin.Need(obj.Count>=used&&obj.Skip(used).All(b=>b==0),"object padding"); obj.RemoveRange(used,obj.Count-used); obj.AddRange(row); while(obj.Count%16!=0)obj.Add(0);
                Buffer.BlockCopy(BitConverter.GetBytes((ushort)(cnt+1)),0,des,instAt+4*cls+2,2);
            }else{
                int targetCidx=-1;
                if(cls>=0&&cls<instCount){int cand=R2(des,instAt+4*cls);if(ClassPhysSize(cand)==size)targetCidx=cand;}
                if(targetCidx<0){for(int r=instCount-1;r>=expCount;r--){int cand=R2(des,instAt+4*r);if(ClassPhysSize(cand)==size){targetCidx=cand;break;}}}
                if(targetCidx<0){for(int r=instCount-1;r>=0;r--){int cand=R2(des,instAt+4*r);if(ClassPhysSize(cand)==size){targetCidx=cand;break;}}}
                Bin.Need(targetCidx>=0,"object class not found");
                Bin.Need(obj.Count>=endOff&&obj.Skip(endOff).All(b=>b==0),"object padding");
                obj.RemoveRange(endOff,obj.Count-endOff);
                int align=Math.Max((int)des[classAt+16*targetCidx+9],1);
                while(obj.Count%align!=0)obj.Add(0);
                obj.AddRange(row);
                while(obj.Count%16!=0)obj.Add(0);
                int last=instCount-1;
                if(last>=expCount&&R2(des,instAt+4*last)==targetCidx){
                    int cnt=R2(des,instAt+4*last+2);
                    Buffer.BlockCopy(BitConverter.GetBytes((ushort)(cnt+1)),0,des,instAt+4*last+2,2);
                }else{
                    int needLen=Pad(instAt+4*(instCount+1));
                    if(des.Length<needLen){Array.Resize(ref des,needLen);}
                    Buffer.BlockCopy(BitConverter.GetBytes((ushort)targetCidx),0,des,instAt+4*instCount,2);
                    Buffer.BlockCopy(BitConverter.GetBytes((ushort)1),0,des,instAt+4*instCount+2,2);
                    instCount++;
                }
            }
            Insert(ix,L((uint)id),4);}
    }}
    void Texts(byte[] row,IEnumerable<string> t){foreach(var s in t){int i=s.IndexOf(':');W(row,int.Parse(s.Substring(0,i)),Str(s.Substring(i+1)));}}
    public byte[] Save(){
        while(str.Count%16!=0)str.Add(0); var h=new List<byte>(head); foreach(var i in imports)h.AddRange(i); h.AddRange(des); foreach(var z in arr){h.AddRange(L(z.Off));h.AddRange(L(z.Count));h.AddRange(L(z.Type));} while(h.Count%16!=0)h.Add(0);
        var bo=body.ToList(); while(bo.Count%16!=0)bo.Add(0); var o=h.ToArray(); W(o,4,(uint)o.Length);W(o,8,(uint)(str.Count+obj.Count+bo.Count));W(o,12,(uint)imports.Count);o[16]=(byte)instCount;o[17]=(byte)(instCount>>8);W(o,28,(uint)str.Count);W(o,32,(uint)arr.Count);W(o,36,(uint)obj.Count);
        return o.Concat(str).Concat(obj).Concat(bo).ToArray();
    }
    public static byte[] Merge(byte[] stock,IEnumerable<EbxEntry> entries){var t=new EbxTable(stock);foreach(var e in entries)t.Apply(e);return t.Save();}
}
}
