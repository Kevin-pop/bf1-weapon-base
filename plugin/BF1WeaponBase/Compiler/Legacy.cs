using System.Collections.Generic;
namespace WeaponLink {
public sealed partial class AntEntry {
    // Frozen donor names for pre-6 registrations only. New packages must declare their own.
    static readonly Dictionary<string,string> LegacyRoles=new Dictionary<string,string>{
        {"table","Obrez_ReloadsContextDatabase"},
        {"neutral","IdlePoseAdditative"},
        {"switch","Wep_SprintLoopChooser"},
        {"gate","FlameThrower"},
        {"signal","Game.Weapon.NumberOfBulletsLeft"},
        {"blend","1P_TPose_Sneak_BlendArray"},
        {"mask","1P_Chauchat_BulletPhase_BlendMask"},
        {"player","MosinNagantM891_IdlePose"},
        {"driver","1P_Generic_BulletPhase_Chooser"},
        {"maskDriver","1P_Generic_BulletPhase_BlendMask_Chooser"},
        {"enabled","1P_Wep_isUsingBulletPhase"},
        {"layout","WeaponParts"},
        {"skeleton","1P_Upperbody_DOF"}
    };
    static readonly HashSet<string> Roles=new HashSet<string>(LegacyRoles.Keys);
    public string StreamName(bool menu) {
        if (!Universal) return menu?"soldierpresentationsublevel":"content";
        return menu?PreviewLibrary:Library;
    }
}
}
