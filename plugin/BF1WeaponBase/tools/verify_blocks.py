"""Validate ABI 1 directory, per-target programs, relocation tables and required audio registrations."""
import argparse,tempfile,json,hashlib,base64,struct
from pathlib import Path
from package7 import Package,registrations,need,blockset,audio_check
from units import expand,decode,LOCAL
def check(mod,inventory):
 p=Package(mod);rows,data=registrations(p)
 with tempfile.TemporaryDirectory() as td:
  root=Path(td)/'objects'
  expand(mod,root,inventory)
  for file in root.glob('*.unit'):
   obj=decode(file.read_bytes());records=obj['records']
   need('name='+obj['name'] in data.split(b'\0',1)[0].decode().splitlines(),'identity')
   def resolve(n):need(0<n<LOCAL+len(records),'reference out of range')
   for key,ref in obj['exports']:resolve(ref)
   for a in records:
    if a['otherwise']:resolve(a['choice'])
    if 'blob' in a:
     blob=root/(a['blob']+'.blob');need(blob.is_file()and len(a['fix'])==1,'missing blob')
    else:
     r=base64.b64decode(a['data'],validate=True)
     need(r[:8]==b'GD.DATAb'and struct.unpack_from('>I',r,8)[0]==len(r),'record size')
     for off in a['fix']:
      n=struct.unpack_from('>I',r,off)[0];need(n>=LOCAL,'nonlocal fixup');resolve(n)
   for j,op in enumerate(obj['ops']):
    if op['kind']=='push_index':
     need(op['value']<j and obj['ops'][op['value']]['kind']=='push_ref','unbound ticket')
    elif op['kind']!='push_value':resolve(op['value'])
 return len(rows),len(set(inventory.values())),audio_check(p)
if __name__=='__main__':
 a=argparse.ArgumentParser(description=__doc__)
 a.add_argument('files',type=Path,nargs='+')
 a.add_argument('--inventory',type=Path,default=Path(__file__).with_name('stock.json'))
 args=a.parse_args();inv=json.loads(args.inventory.read_text(encoding='utf-8'))
 for p in args.files:print('PASS',p.name,'routes, units, owned audio chunks',check(p,inv),flush=True)
