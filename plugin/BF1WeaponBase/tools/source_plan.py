"""Prepare author inputs from an existing v4-v6 mod or edited plan and stream."""
import argparse,struct,zlib
from pathlib import Path
from package7 import Package,registrations,need
def main():
 ap=argparse.ArgumentParser(description=__doc__)
 ap.add_argument('source',type=Path)
 ap.add_argument('dest',type=Path)
 ap.add_argument('--plan',type=Path);ap.add_argument('--stream',type=Path)
 a=ap.parse_args()
 rows,data=registrations(Package(a.source))
 head,sep,compressed=data.partition(b'\0')
 if head.startswith(b'format=7'):
  need(a.plan and a.stream,'use units.py expand for U7 or supply the original author plan and stream')
 if a.plan:head=a.plan.read_text(encoding='utf-8-sig').encode()
 if a.stream:
  stream=a.stream.read_bytes()
  compressed=zlib.compress(stream,9,wbits=-15)
 else:stream=zlib.decompress(compressed,-15)
 need(stream[28:36]==b'GD.STRMb' and stream[44:52]==b'GD.REFLb' and struct.unpack_from('>I',stream,36)[0]==len(stream)-28,'bad ANT stream')
 need(b'\0'not in head and any(s in head.splitlines()for s in (b'format=4',b'format=5',b'format=6')),'unknown source dialect')
 a.dest.mkdir(exist_ok=False,parents=True)
 (a.dest/'plan.txt').write_bytes(head)
 (a.dest/'stream.ant').write_bytes(stream)
 (a.dest/'weapon.reg').write_bytes(head+b'\0'+compressed)
 print('source ready',len(rows),'routes')
if __name__=='__main__':main()
