"""Compile a directory of independent .reg sources against the supplied stock banks."""
import argparse,concurrent.futures,subprocess,os,sys,hashlib,tempfile,shutil
from pathlib import Path
def compile_all(tool,banks,reg,out,jobs=3):
 regs=sorted(reg.glob('*.reg'));stock=sorted(banks.glob('*/main.bin'))
 if not regs or not stock:raise ValueError('empty bank or registration directory')
 out.mkdir(exist_ok=True,parents=True)
 if any(out.iterdir()):raise ValueError('use a new or empty output directory')
 def one(p):
  with p.open('rb')as f:finger=hashlib.file_digest(f,'sha256').hexdigest()
  mode='menu' if p.parent.name=='frontend' else 'map'
  # Identical main banks can occur on different maps. Do not let concurrent
  # compilers race or silently coalesce incompatible secondary libraries.
  with tempfile.TemporaryDirectory(dir=out) as tmp:
   r=subprocess.run([tool,'compile',p,mode,tmp,*regs],capture_output=True)
   if r.returncode:raise RuntimeError(p.parent.name+' '+r.stderr.decode(errors='replace'))
   for q in regs:
    directory=Path(tmp)/q.stem
    if not (directory/(finger+'.unit')).exists():raise ValueError('missing unit '+str(q))
    (out/q.stem).mkdir(exist_ok=True)
    for child in directory.iterdir():
     dest=out/q.stem/child.name
     try:os.link(child,dest)
     except FileExistsError:
      if child.read_bytes()!=dest.read_bytes():raise ValueError('ambiguous unit for '+str(p))
  print('PASS',p.parent.name,finger,r.stdout.decode().strip(),r.stderr.decode(errors='replace').strip(),flush=True)
 with concurrent.futures.ThreadPoolExecutor(max_workers=jobs)as pool:list(pool.map(one,stock))
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__)
 for arg in ('tool','banks','reg','out'):p.add_argument(arg,type=Path)
 p.add_argument('--jobs',type=int,default=3)
 compile_all(**vars(p.parse_args()))
