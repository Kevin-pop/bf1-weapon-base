"""Read a Frosty BF1 v5 package without loading the complete file into RAM."""
import hashlib, struct, uuid, json, pathlib, lz4.block, zlib, sys
HOME=pathlib.Path(__file__).resolve().parent
def unpack_cas(c):
    parts=[]; off=0
    while off<len(c):
        size,codec,flags,n=struct.unpack_from(">IBBH", c, off)
        off+=8; n|=(flags&15)<<16
        raw=c[off:off+n];off+=n
        if codec==9: raw=lz4.block.decompress(raw,uncompressed_size=size)
        elif codec==2: raw=zlib.decompress(raw)
        elif codec!=0: raise ValueError((codec,flags,size,n))
        if len(raw)!=size: raise ValueError((len(raw),size))
        parts.append(raw)
    if off!=len(c): raise ValueError('truncated')
    return b''.join(parts)
class Package:
    def __init__(self,mod):
        self.path=mod
        with mod.open('rb') as f:
            magic,version,off,n=struct.unpack('<8sIQI',f.read(24))
            if magic!=b'FROSTY\0\1' or version!=5: raise ValueError(magic,version)
            f.seek(0);m=f.read(off); self.meta=m
            self.table=list(struct.iter_unpack('<QQ',f.read(n*16))); self.payload=off+n*16
        p=25+m[24]+4
        def read(fmt):
            nonlocal p
            result=struct.unpack_from('<'+fmt,m,p);p+=struct.calcsize('<'+fmt)
            return result
        def nul():
            nonlocal p
            j=m.index(0,p); s=m[p:j];p=j+1
            return s.decode()
        self.details=[nul() for _ in range(6)]
        self.records=[]
        for idx in range(read('I')[0]):
            d=dict(number=idx,position=p)
            k,i=read('Bi');name=nul()
            d.update(kind=['embed','ebx','res','chunk','bundle'][k],index=i,name=name)
            if i>=0:
                sha,n,flags,handler=read('20sQBI')
                d.update(sha1=sha.hex(),size=n,flags=flags,handler=handler,user_data=nul(),file_offset=self.payload+self.table[i][0],stored_size=self.table[i][1])
            d.update(bundles=read(str(read('I')[0])+'I'))
            if k==2:
                typ,rid,ms=read('IQI');d.update(resType=hex(typ),resRid=hex(rid),resMeta=read(str(ms)+'s')[0].hex())
            if k==3:
                d.update(zip('rangeStart rangeEnd logicalOffset logicalSize h32 firstMip'.split(),read('IIIIIi')))
            if k==4:
                d.update(bundle=nul(),superBundle=read('I')[0])
            d['end']=p
            self.records.append(d)
        if p!=off: raise ValueError((p,off))
    def payload_bytes(self,d):
        with self.path.open('rb') as f:
            f.seek(d['file_offset']);b=f.read(d['stored_size'])
        if hashlib.sha1(b).hexdigest()!=d['sha1']: raise ValueError('bad digest '+d['name'])
        return b
    def raw(self,d):
        return unpack_cas(self.payload_bytes(d))
