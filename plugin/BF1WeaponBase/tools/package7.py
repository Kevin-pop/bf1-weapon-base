"""Assemble ABI 1 blocks and replace just the animation registrations of a weapon mod."""
from pathlib import Path
import struct,hashlib,zlib,os,tempfile,argparse,json,uuid
from package import Package
ANT=0x51a3c853
def need(ok,why):
 if not ok:raise ValueError(why)
def sha(f):
 with f.open('rb')as h:return hashlib.file_digest(h,'sha256').hexdigest()
def registrations(p):
 rr=[r for r in p.records if r.get('handler')==ANT]
 need(rr and len(set(x['sha1']for x in rr))==1,'expected one shared registration')
 return rr,p.payload_bytes(rr[0])
def blockset(folder,name,expected,extra=()):
 sets=[(folder,expected),*extra]
 files_by_key={}
 for f,exp in sets:
  units={p.stem:p for p in f.glob('*.unit')}
  need(set(units)==set(exp),'compiled bank inventory differs from target')
  for p in sorted([*units.values(),*f.glob('*.blob')]):
   key=bytes.fromhex(p.stem)
   need(len(key)==32,'duplicate unit key')
   b=p.read_bytes()
   if p.suffix=='.blob':need(hashlib.sha256(b).digest()==key,'bad animation blob')
   else:
    n=struct.unpack_from('<I',b,4)[0];need(b[:4]==b'PRO7'and b[8:8+n].decode()==name,'owner does not match')
   if key in files_by_key:
    need(files_by_key[key]==b,'conflicting block for key '+p.stem)
   else:
    files_by_key[key]=b
 out=bytearray(('format=7\nabi=1\nname='+name+'\n\0').encode()+struct.pack('<4sI',b'BWL7',len(files_by_key)))
 for key in sorted(files_by_key):
  b=files_by_key[key]
  z=zlib.compress(b,6,wbits=-15)
  out+=key+struct.pack('<II',len(z),len(b))+z
 return bytes(out)
def audio_check(pkg):
 # Conservative independent guard. Compare declared SoundWave asset bytes with
 # the package-owned chunk IDs. The post-merge check decodes the complete list.
 chunks={uuid.UUID(r['name']).bytes_le:r for r in pkg.records if r['kind']=='chunk' and r['index']>=0}
 found=set()
 for r in pkg.records:
  if r['kind']!='ebx' or r.get('handler') or r['index']<0:continue
  b=pkg.raw(r)
  if b'SoundWaveAsset\0' in b:
   found.update(k for k in chunks if k in b)
 for k in found:
  need(0x5c4c462d in chunks[k]['bundles'],'audio chunk missing global registration: '+chunks[k]['name'])
 return len(found)
def pack(src,dest,folder,expected,version=None,extra=()):
 need(src.resolve()!=dest.resolve(),'use a separate destination')
 p=Package(src);rows,old=registrations(p)
 name=next(s[5:]for s in old.partition(b'\0')[0].decode().splitlines()if s.startswith('name='))
 need(len(rows)==len(expected) and {r['name']for r in rows}==expected.keys(),'source bank routes do not match')
 for _,einv in extra:
  need(len(rows)==len(einv) and {r['name']for r in rows}==einv.keys(),'extra target bank routes do not match')
 data=blockset(folder,name,expected.values(),extra=extra)
 header=bytearray(p.meta);indexes={r['index']for r in rows}
 need(all(r.get('handler')==ANT or r['index']not in indexes for r in p.records),'shared payload index')
 for r in rows:
  pos=header.index(0,r['position']+5)+1
  need(header[pos:pos+20].hex()==r['sha1'],'record hash offset')
  header[pos:pos+20]=hashlib.sha1(data).digest();struct.pack_into('<Q',header,pos+20,len(data))
 meta=list(p.details);previous=meta[3]
 if version is None:
  head,last=previous.rsplit('.',1);version=head+'.'+str(int(last)+1)
 need(previous!=version,'must increment version')
 meta[0]=meta[0].replace(previous,version);meta[3]=version
 meta[4]='BF1 Weapon Base 0.7.0-lab1+ | Link format 7 | Offline | '+meta[0]
 header[25+header[24]+4:p.records[0]['position']-4]=b''.join(s.encode()+b'\0'for s in meta)
 struct.pack_into('<Q',header,12,len(header))
 dest.parent.mkdir(exist_ok=True,parents=True)
 with tempfile.TemporaryDirectory(dir=dest.parent)as td:
  path=Path(td)/dest.name;table=[];at=0
  with path.open('wb')as f,src.open('rb')as g:
   f.write(header);f.write(bytes(16*len(p.table)))
   for i,(pos,n)in enumerate(p.table):
    g.seek(p.payload+pos);b=data if i in indexes else g.read(n)
    need(i in indexes or len(b)==n,'short payload')
    table.append((at,len(b)));f.write(b);at+=len(b)
   f.seek(len(header));f.write(b''.join(struct.pack('<QQ',*q)for q in table))
  q=Package(path)
  need(registrations(q)[1]==data and q.details==meta,'invalid package')
  for a,b in zip(p.records,q.records,strict=True):
   ignore={'position','end','file_offset'}
   if a.get('handler')==ANT:ignore.update(('sha1','stored_size','size'))
   need({k:x for k,x in a.items()if k not in ignore}=={k:x for k,x in b.items()if k not in ignore},'unexpected resource change '+a['name'])
   if b['index']>=0 and b.get('handler')!=ANT:q.payload_bytes(b)
  sound=audio_check(q)
  os.replace(path,dest)
 return dict(name=name,source=src.name,installedSHA256=sha(src),mod=dest.name,version=version,sha256=sha(dest),registration=len(data),banks=len(rows),carriedSoundChunks=sound)
if __name__=='__main__':
 ap=argparse.ArgumentParser(description=__doc__)
 for arg in ['src','dest','units','inventory']:ap.add_argument(arg,type=Path)
 ap.add_argument('--version')
 ap.add_argument('--extra-units',action='append',default=[],type=Path)
 ap.add_argument('--extra-inventory',action='append',default=[],type=Path)
 a=ap.parse_args()
 need(len(a.extra_units)==len(a.extra_inventory),'pair each --extra-units with --extra-inventory')
 extra=[(u,json.loads(i.read_text(encoding='utf-8'))) for u,i in zip(a.extra_units,a.extra_inventory)]
 print(pack(a.src,a.dest,a.units,json.loads(a.inventory.read_text(encoding='utf-8')),a.version,extra=extra))
