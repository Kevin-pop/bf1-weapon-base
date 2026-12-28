using System;
using System.Text;
using System.Linq;
using System.IO;
using System.Collections.Generic;
using WeaponLink;
static class Driver {
    static void Text(BinaryWriter w,string text){var b=Encoding.UTF8.GetBytes(text);w.Write(b.Length);w.Write(b);}
    static void Save(Unit u,string path){
        using(var w=new BinaryWriter(File.Create(path))){
            w.Write(0x374f5250);Text(w,u.Name);w.Write(u.Width);w.Write(u.Column);
            w.Write(u.Imports.Count);foreach(var kv in u.Imports){Text(w,kv.Key);w.Write(Bin.Hex(kv.Value));}
            w.Write(u.Exports.Count);foreach(var kv in u.Exports){w.Write(kv.Key);w.Write(kv.Value);}
            w.Write(u.Nodes.Count);
            foreach(var a in u.Nodes){
                Text(w,a.Group);w.Write(a.Otherwise);w.Write(a.Choice);w.Write(a.IndexAt);w.Write(a.NameAt);
                Text(w,a.Prefix);Text(w,a.Suffix);w.Write(a.ExplicitLinks);
                w.Write(a.Fix.Length);foreach(int f in a.Fix)w.Write(f);
                if(a.ExplicitLinks<0){w.Write(a.Data.Length);w.Write(a.Data);continue;}
                var block=(byte[])a.Data.Clone();int at=a.Fix.Single(),binding=checked(16+(int)Bin.U(block,at-4)+72);
                uint channel=Bin.U(block,binding);Bin.P(block,at,0);Bin.P(block,binding,0);
                string hash=Wire.Hash(block);
                string dest=Path.Combine(Path.GetDirectoryName(path),hash+".blob");
                if(!File.Exists(dest)){
                    string tmp=dest+"."+Guid.NewGuid().ToString("N");File.WriteAllBytes(tmp,block);
                    try{File.Move(tmp,dest);}catch(IOException){if(!File.Exists(dest))throw;File.Delete(tmp);}
                }
                w.Write(0);w.Write(Bin.Hex(hash));w.Write(binding);w.Write(channel);
            }
            w.Write(u.Ops.Count);foreach(var a in u.Ops){
                w.Write(a.Kind);w.Write(a.Host);w.Write(a.Offset);w.Write(a.Stride);w.Write(a.Value);
            }
        }
    }
    public static int Main(string[] args){
        try{
            var bank=File.ReadAllBytes(args[1]);var menu=args[2]=="menu";
            Func<string,byte[]> load=k=>File.ReadAllBytes(Path.Combine(Path.GetDirectoryName(args[1]),k+".bin"));
            if(args[0]=="compile"){
                var units=new List<Unit>();
                var limits=new Budgets();
                if(Environment.GetEnvironmentVariable("BF1_BUILD_ROWS")!=null)limits.Rows=int.Parse(Environment.GetEnvironmentVariable("BF1_BUILD_ROWS"));
                if(Environment.GetEnvironmentVariable("BF1_BUILD_STATES")!=null)limits.Combinations=int.Parse(Environment.GetEnvironmentVariable("BF1_BUILD_STATES"));
                foreach(string p in args.Skip(4)){
                    var u=Compiler.Compile(bank,File.ReadAllBytes(p),menu,load,limits);
                    var dir=Path.Combine(args[3],Path.GetFileNameWithoutExtension(p));Directory.CreateDirectory(dir);
                    string name=Wire.Hash(bank);
                    Save(u,Path.Combine(dir,name+".unit"));
                    units.Add(u);
                }
                Console.WriteLine("units="+units.Count+" nodes="+units.Sum(q=>q.Nodes.Count)+" ops="+units.Sum(q=>q.Ops.Count));
            }else if(args[0]=="link"){
                var result=Input.Merge(bank,args.Skip(4).Select(p=>Input.Load(File.ReadAllBytes(p))).ToList(),menu,load);
                Console.WriteLine(Wire.Hash(result));if(args[3]!="-")File.WriteAllBytes(args[3],result);
            }else throw new Exception("compile|link main.bin menu|map output inputs...");
            return 0;
        }catch(Exception ex){Console.Error.WriteLine(ex);return 1;}
    }
}
