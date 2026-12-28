using System;
using System.IO;
using System.Linq;
using System.Collections.Generic;
using WeaponLink;
static class Verify {
    static int Main(string[] args){
        try{
            string dir=args[0];var bank=File.ReadAllBytes(Path.Combine(dir,"main.bin"));
            var input=args.Skip(2).Select(p=>Input.Load(File.ReadAllBytes(p))).ToList();
            var data=Input.Merge(bank,input,Path.GetFileName(dir)=="frontend",
                key=>File.ReadAllBytes(Path.Combine(dir,key+".bin")));
            Console.WriteLine(Wire.Hash(data));
            if(args[1]!="-")File.WriteAllBytes(args[1],data);
            return 0;
        }catch(Exception e){Console.Error.WriteLine(e);return 1;}
    }
}
