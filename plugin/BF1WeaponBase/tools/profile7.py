"""Build a route to input-bank fingerprint map from a weapon package and local vanilla banks."""
from pathlib import Path
import argparse,json
from package7 import Package,registrations,need,sha
def make_profile(source,banks):
 rows,_=registrations(Package(source))
 result={};levels=set()
 for row in sorted(rows,key=lambda r:r['name']):
  path=row['name'];leaf=path.rsplit('/',1)[-1]
  level=leaf.removesuffix('_win32_antstate')
  need(level!=leaf and level.replace('_','').isalnum(),'invalid ANT route '+path)
  need(level not in levels and path not in result,'multiple routes for '+level)
  levels.add(level)
  result[path]=sha(banks/level/'main.bin')
 return result
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__)
 for arg in ['source','banks','output']:p.add_argument(arg,type=Path)
 args=p.parse_args();result=make_profile(args.source,args.banks)
 with args.output.open('x',encoding='utf8')as f:json.dump(result,f,indent=2)
 print('PROFILE',len(result),'routes,',len(set(result.values())),'distinct banks')
