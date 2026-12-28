"""ABI 1. Editable, relocatable per-bank objects. Nothing in this module runs inside Frosty."""
import argparse,hashlib,struct,zlib,json,io,base64
from pathlib import Path
from package7 import Package,registrations,need
LOCAL=0xed000000
KINDS={1:'extend',2:'set_ref',3:'push_ref',4:'push_index',5:'push_value'}
def local(index):
 need(0<=index<0x100000,'bad symbol index')
 return LOCAL+index
def add_record(unit,data,fixups,*,group='0',column=0,name_field=0,prefix='',suffix='',links=-1,otherwise=0,choice=0):
 """Add a record. fixups maps aligned byte positions to zero-based local symbols."""
 r=bytearray(data)
 need(len(r)>=52 and r[:8]==b'GD.DATAb' and struct.unpack_from('>I',r,8)[0]==len(r),'invalid ANT record')
 for pos,ref in fixups.items():
  need(pos>=48 and pos%4==0 and pos+4<=struct.unpack_from('>I',r,12)[0],'invalid relocation')
  struct.pack_into('>I',r,pos,local(ref))
 unit['records'].append(dict(group=group,otherwise=otherwise,choice=choice,column=column,name_field=name_field,
    prefix=prefix,suffix=suffix,links=links,fix=sorted(fixups),data=base64.b64encode(r).decode()))
 return local(len(unit['records'])-1)
def edit(unit,kind,host,at,value,stride=None):
 """Append a typed operation. push_index refers to an earlier push_ref on this host."""
 if stride is None:stride={'extend':16,'set_ref':4,'push_ref':16,'push_index':2,'push_value':4}[kind]
 need(kind in KINDS.values() and 48<=at and at%4==0 and host>=0x80002 and host<LOCAL,'bad operation')
 ops=unit['ops']
 if kind=='push_index':need(0<=value<len(ops) and ops[value]['kind']=='push_ref' and ops[value]['host']==host,'bad index source')
 ops.append(dict(kind=kind,host=host,offset=at,stride=stride,value=value))
 return len(ops)-1
def decode(block):
 f=io.BytesIO(block)
 def b(n):
  x=f.read(n);need(len(x)==n,'truncated unit');return x
 def i():return struct.unpack('<I',b(4))[0]
 def text():return b(i()).decode()
 need(b(4)==b'PRO7','unknown unit ABI')
 obj=dict(name=text(),width=i(),column=bool(b(1)[0]),dependencies=[],exports=[],records=[],ops=[])
 for _ in range(i()):obj['dependencies'].append([text(),b(32).hex()])
 for _ in range(i()):obj['exports'].append([b(16).hex(),i()])
 for _ in range(i()):
  a=dict(group=text(),otherwise=i(),choice=i(),column=i(),name_field=i(),prefix=text(),suffix=text(),links=struct.unpack('<i',b(4))[0])
  a['fix']=[i() for _ in range(i())]
  n=i()
  if n:a['data']=base64.b64encode(b(n)).decode()
  else:a.update(blob=b(32).hex(),binding=i(),target=i())
  obj['records'].append(a)
 for _ in range(i()):obj['ops'].append(dict(kind=KINDS[i()],host=i(),offset=i(),stride=i(),value=i()))
 need(not f.read(1),'trailing data')
 return obj
def encode(obj):
 f=io.BytesIO();w=f.write
 def i(n):w(struct.pack('<I',n))
 def text(s):b=s.encode();i(len(b));w(b)
 def key(s,n):d=bytes.fromhex(s);need(len(d)==n,'invalid key');w(d)
 w(b'PRO7');text(obj['name']);i(obj['width']);w(bytes([int(obj['column'])]))
 i(len(obj['dependencies']))
 for k,h in obj['dependencies']:text(k);key(h,32)
 i(len(obj['exports']))
 for k,n in obj['exports']:key(k,16);i(n)
 i(len(obj['records']))
 for a in obj['records']:
  text(a['group'])
  for fld in ('otherwise','choice','column','name_field'):i(a[fld])
  text(a['prefix']);text(a['suffix']);w(struct.pack('<i',a['links']))
  i(len(a['fix']))
  for p in a['fix']:i(p)
  if 'data' in a:
   b=base64.b64decode(a['data'],validate=True);i(len(b));w(b)
  else:i(0);key(a['blob'],32);i(a['binding']);i(a['target'])
 inv={v:k for k,v in KINDS.items()};i(len(obj['ops']))
 for op in obj['ops']:
  i(inv[op['kind']])
  for name in ['host','offset','stride','value']:i(op[name])
 return f.getvalue()
def expand(src,dest,inventory):
 rows,data=registrations(Package(src));h,sep,p=data.partition(b'\0')
 need(sep and h.startswith(b'format=7\nabi=1\n'),'ABI 1 expected')
 need({r['name']for r in rows}==set(inventory),'inventory mismatch')
 dest.mkdir(parents=True,exist_ok=False)
 magic,count=struct.unpack_from('<4sI',p);need(magic==b'BWL7','bad header')
 pos=8;seen=set();units=set()
 for _ in range(count):
  key,packed,n=struct.unpack_from('<32sII',p,pos);pos+=40
  k=key.hex();need(n<=1<<28 and k not in seen,'duplicate or oversize block');seen.add(k)
  z=zlib.decompressobj(-15);b=z.decompress(p[pos:pos+packed],n+1);pos+=packed
  need(z.eof and not z.unused_data and len(b)==n,'invalid packed length')
  if k in inventory.values():
   unit=decode(b);need(encode(unit)==b,'object did not round trip')
   (dest/(k+'.unit')).write_bytes(b);units.add(k)
  else:
   need(hashlib.sha256(b).hexdigest()==k,'asset hash mismatch')
   (dest/(k+'.blob')).write_bytes(b)
 need(pos==len(p) and units==set(inventory.values()),'incomplete target set')
if __name__=='__main__':
 ap=argparse.ArgumentParser(description=__doc__)
 ap.add_argument('mode',choices=['expand','decode','encode'])
 ap.add_argument('src',type=Path);ap.add_argument('dest',type=Path)
 ap.add_argument('--inventory',type=Path,default=Path(__file__).with_name('stock.json'))
 a=ap.parse_args()
 if a.mode=='expand':expand(a.src,a.dest,json.loads(a.inventory.read_text(encoding='utf8')))
 elif a.mode=='decode':a.dest.write_text(json.dumps(decode(a.src.read_bytes()),indent=2),encoding='utf8')
 else:a.dest.write_bytes(encode(json.loads(a.src.read_text(encoding='utf-8-sig'))))
