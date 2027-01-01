"""Universal BF1 EBX parameter inspector & lossless scalar patcher.

Provides two capabilities built on top of ``ebx_codec`` and ``EbxScalarCodec``:
  1. **Fusion Rate-of-Fire Linkage**: Detects any weapon whose ``RateOfFire``
     changed relative to vanilla (or its introducing base mod for standalone
     weapons) and exposes per-optic-slot (ADS + Hip) shake & visual fields
     (``ShakeAmount``, ``CenterofShaking``, ``RenderFov``, ``WeaponOffsetX/Y/Z``,
     ``WeaponPitch``, etc.) with plain-Chinese explanations and presets.
  2. **Toolbox Parameter Workshop (常用推荐 + 自由模式)**: Lets users inspect
     and losslessly patch any weapon, gadget, explosion, vehicle, or map EBX
     inside any ``.fbmod`` — both via curated Chinese cards and via full
     free-form scalar browsing across all instances.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import struct
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .binary_io import FbmodReader, encode_cas, write_fbmod_streaming
from .ebx_codec import _ebx_inst_guid, find_base_ebx, parse_ebx, walk_ebx_instances
from .param_glossary import (
    explain_asset_i18n,
    explain_class_i18n,
    explain_field_i18n,
    is_boilerplate_field,
    set_extra_glossary_dirs,
    to_zh_tw,
)
from .field_decisions import (
    FTYPE_BOOL,
    FTYPE_ENUM,
    FTYPE_FLOAT32,
    FTYPE_FLOAT64,
    FTYPE_INT16,
    FTYPE_INT32,
    FTYPE_INT64,
    FTYPE_INT8,
    FTYPE_UINT16,
    FTYPE_UINT32,
    FTYPE_UINT64,
    FTYPE_UINT8,
    EbxScalarCodec,
    _SCALAR_STRUCT_FMT,
)

# Editable safe scalar types (excludes Guid & ResourceRef in free-mode editing)
_SAFE_EDITABLE_FTYPES = frozenset({
    FTYPE_ENUM,
    FTYPE_BOOL,
    FTYPE_INT8,
    FTYPE_UINT8,
    FTYPE_INT16,
    FTYPE_UINT16,
    FTYPE_INT32,
    FTYPE_UINT32,
    FTYPE_INT64,
    FTYPE_UINT64,
    FTYPE_FLOAT32,
    FTYPE_FLOAT64,
})

# Curated Chinese metadata for high-value BF1 gameplay/visual fields.
# Keys match either exact dot-path (e.g. "AnimationSettings.ShakeAmount")
# or leaf field name (e.g. "RenderFov").
PARAM_CATALOG: dict[str, dict[str, Any]] = {
    # --- WeaponZoomLevelData (Optic / Visual / Shake) ---
    "AnimationSettings.ShakeAmount": {
        "zh": "开火晃动幅度",
        "desc": "控制开火时枪身与瞄具程序化抖动强弱（1.0=原版，高射速全自动建议 0.5，0=完全不晃）",
        "category": "optic_visual",
        "order": 10,
        "presets": [
            {"label": "0.5 高射速防晃", "value": 0.5},
            {"label": "0 完全不晃", "value": 0.0},
            {"label": "1.0 原版", "value": 1.0},
        ],
    },
    "AnimationSettings.CenterofShaking": {
        "zh": "晃动支点前后位置",
        "desc": "开火左右摆动的旋转轴心 Z（越贴近镜片/准星位置，开火时准星越稳、越不会左右平移）",
        "category": "optic_visual",
        "order": 20,
        "presets": [],
    },
    "RenderFov": {
        "zh": "枪模渲染视野 (RenderFov)",
        "desc": "控制枪身和镜框看起来的大小与远近（数值越小镜框越大越近，越大视野越宽越远）",
        "category": "optic_visual",
        "order": 30,
        "presets": [],
    },
    "FieldOfView": {
        "zh": "画面缩放视野 (FOV)",
        "desc": "控制开镜时实际画面的放大倍率（数值越小放大倍数越高，越大越接近无放大）",
        "category": "optic_visual",
        "order": 35,
        "presets": [],
    },
    "AnimationSettings.WeaponOffsetX": {
        "zh": "枪身左右偏移",
        "desc": "微调枪身水平位置（+ 偏左，- 偏右）",
        "category": "optic_visual",
        "order": 40,
        "presets": [],
    },
    "AnimationSettings.WeaponOffsetY": {
        "zh": "枪身上下偏移",
        "desc": "微调枪身高低位置（+ 上移，- 下移，用于校准准星/红点高低）",
        "category": "optic_visual",
        "order": 50,
        "presets": [],
    },
    "AnimationSettings.WeaponOffsetZ": {
        "zh": "枪身前后距离",
        "desc": "微调枪身离眼睛远近（+ 推远，- 拉近，最低夹限 -1.0）",
        "category": "optic_visual",
        "order": 60,
        "presets": [],
    },
    "AnimationSettings.WeaponPitch": {
        "zh": "枪身俯仰倾角",
        "desc": "微调开镜时枪口微微上抬或下压（+ 上抬，- 下压，可解决照门遮挡镜框）",
        "category": "optic_visual",
        "order": 70,
        "presets": [],
    },
    "SwayPitchMagnitude": {
        "zh": "瞄准上下呼吸晃动",
        "desc": "不开火时瞄具的垂直呼吸摆动幅度（0 为完全静止）",
        "category": "optic_visual",
        "order": 80,
        "presets": [{"label": "0 无呼吸晃动", "value": 0.0}],
    },
    "SwayYawMagnitude": {
        "zh": "瞄准左右呼吸晃动",
        "desc": "不开火时瞄具的水平呼吸摆动幅度（0 为完全静止）",
        "category": "optic_visual",
        "order": 85,
        "presets": [{"label": "0 无呼吸晃动", "value": 0.0}],
    },
    # --- Weapon Firing & Ammo ---
    "FireLogic.RateOfFire": {
        "zh": "射速 (RPM)",
        "desc": "每分钟发射发数（调高至 ≥600 RPM 时建议同步压低反射镜 ShakeAmount）",
        "category": "weapon_fire",
        "order": 110,
        "presets": [],
    },
    "FireLogic.RateOfFireForBurst": {
        "zh": "点射/连发射速 (RPM)",
        "desc": "连发/点射模式下的射速",
        "category": "weapon_fire",
        "order": 115,
        "presets": [],
    },
    "FireLogic.FireLogicType": {
        "zh": "开火模式 (枚举)",
        "desc": "0=单发，1=点射，2=全自动",
        "category": "weapon_fire",
        "order": 120,
        "presets": [
            {"label": "0 单发", "value": 0},
            {"label": "2 全自动", "value": 2},
        ],
    },
    "Ammo.MagazineCapacity": {
        "zh": "单弹匣容量",
        "desc": "每个弹匣可装填的子弹数（或配备单次可用数量）",
        "category": "weapon_fire",
        "order": 130,
        "presets": [],
    },
    "Ammo.NumberOfMagazines": {
        "zh": "备弹匣数量",
        "desc": "初始携带的弹匣总数（-1 为无限备弹）",
        "category": "weapon_fire",
        "order": 140,
        "presets": [{"label": "-1 无限备弹", "value": -1}],
    },
    "Ammo.AutoReplenishDelay": {
        "zh": "自动补给延迟 (秒)",
        "desc": "消耗品/配备自动开始回复前的等待时间（秒）",
        "category": "gadget_explosion",
        "order": 145,
        "presets": [],
    },
    "Shot.NumberOfBulletsPerShell": {
        "zh": "单发弹丸数",
        "desc": "每次开火同时射出的弹丸数量（霰弹/特殊弹药）",
        "category": "weapon_fire",
        "order": 150,
        "presets": [],
    },
    "Shot.NumberOfBulletsPerShot": {
        "zh": "每次射击消耗弹数",
        "desc": "单次触发消耗的子弹数量",
        "category": "weapon_fire",
        "order": 155,
        "presets": [],
    },
    "Shot.InitialSpeed.z": {
        "zh": "枪口初速 (m/s)",
        "desc": "子弹离开枪口时的飞行速度（越大弹道越直、下坠越小）",
        "category": "weapon_fire",
        "order": 160,
        "presets": [],
    },
    "InitialSpeed": {
        "zh": "弹体初速 (m/s)",
        "desc": "子弹/炮弹发射初始速度（越大弹道越直、越容易命中移动目标）",
        "category": "weapon_fire",
        "order": 161,
        "presets": [],
    },
    "TimeToLive": {
        "zh": "弹体存活时间 (秒)",
        "desc": "子弹/炮弹在空中最长飞行秒数（越大最大射程越远）",
        "category": "weapon_fire",
        "order": 176,
        "presets": [],
    },
    # --- GunSwayData (Recoil & Dispersion) ---
    "FirstShotRecoilMultiplier": {
        "zh": "首发后坐倍率",
        "desc": "开火第一发子弹的镜头跳动倍率（压低可显著减轻首发猛跳）",
        "category": "weapon_sway",
        "order": 210,
        "presets": [{"label": "1.0 无放大", "value": 1.0}],
    },
    "ShootingRecoilDecreaseScale": {
        "zh": "连发后坐回正速度",
        "desc": "开火间隙镜头后坐回正速率（越大回正越快）",
        "category": "weapon_sway",
        "order": 220,
        "presets": [],
    },
    "RecoilAmplitudeIncPerShot": {
        "zh": "单发垂直后坐增量",
        "desc": "每发子弹增加的垂直上跳幅度（越小越稳）",
        "category": "weapon_sway",
        "order": 230,
        "presets": [],
    },
    "HorizontalRecoilAmplitudeIncPerShotMax": {
        "zh": "单发向右后坐增量",
        "desc": "每发子弹向右随机偏移上限（绝对值越小越稳）",
        "category": "weapon_sway",
        "order": 240,
        "presets": [],
    },
    "HorizontalRecoilAmplitudeIncPerShotMin": {
        "zh": "单发向左后坐增量",
        "desc": "每发子弹向左随机偏移下限（绝对值越小越稳）",
        "category": "weapon_sway",
        "order": 245,
        "presets": [],
    },
    "HorizontalRecoilAmplitudeMax": {
        "zh": "最大水平后坐上限",
        "desc": "连续开火累积的最大水平偏移角度",
        "category": "weapon_sway",
        "order": 250,
        "presets": [],
    },
    "MinAngle": {
        "zh": "最小基础散布",
        "desc": "静止首发的弹道最小散布角（越小越准）",
        "category": "weapon_sway",
        "order": 260,
        "presets": [],
    },
    "MaxAngle": {
        "zh": "最大散布上限",
        "desc": "持续连发时的最大扩散角（越小越准）",
        "category": "weapon_sway",
        "order": 265,
        "presets": [],
    },
    "IncreasePerShot": {
        "zh": "单发散布增量",
        "desc": "每发子弹增加的扩散角度（越小连发越聚）",
        "category": "weapon_sway",
        "order": 270,
        "presets": [],
    },
    "DecreasePerSecond": {
        "zh": "每秒散布收束速度",
        "desc": "停火或开火间隙准星扩散恢复的速度（越大收束越快）",
        "category": "weapon_sway",
        "order": 275,
        "presets": [],
    },
    "RecoilAmplitudeMax": {
        "zh": "最大垂直后坐上限",
        "desc": "连续开火累积的最大垂直上跳角度",
        "category": "weapon_sway",
        "order": 235,
        "presets": [],
    },
    "RecoilAmplitudeDecreaseFactor": {
        "zh": "垂直后坐回正系数",
        "desc": "垂直后坐力回落速度系数（越大回正越快）",
        "category": "weapon_sway",
        "order": 238,
        "presets": [],
    },
    "FirstShotDispersionMultiplier": {
        "zh": "首发散布倍率",
        "desc": "第一发子弹的散布增量倍率（越小首发越精准）",
        "category": "weapon_sway",
        "order": 268,
        "presets": [],
    },
    # --- Gadgets & Explosions ---
    "BlastDamage": {
        "zh": "爆炸核心伤害",
        "desc": "爆炸中心造成的最大伤害",
        "category": "gadget_explosion",
        "order": 310,
        "presets": [],
    },
    "BlastRadius": {
        "zh": "爆炸最大半径 (m)",
        "desc": "爆炸伤害波及的最大范围（米）",
        "category": "gadget_explosion",
        "order": 320,
        "presets": [],
    },
    "InnerBlastRadius": {
        "zh": "爆炸满伤半径 (m)",
        "desc": "此半径内承受全额爆炸伤害（米）",
        "category": "gadget_explosion",
        "order": 325,
        "presets": [],
    },
    "BlastImpulse": {
        "zh": "爆炸冲击力",
        "desc": "爆炸产生的物理击退/震飞力度",
        "category": "gadget_explosion",
        "order": 330,
        "presets": [],
    },
    "RechargeTime": {
        "zh": "充能/冷却时间 (秒)",
        "desc": "配备或技能恢复一次使用所需秒数",
        "category": "gadget_explosion",
        "order": 340,
        "presets": [],
    },
    # --- Maps & Vehicles ---
    "MeshStreamingPoolSize": {
        "zh": "网格流式内存池",
        "desc": "关卡高模加载内存上限（调高可防多载具/高模包卡低模 LOD）",
        "category": "map_vehicle",
        "order": 410,
        "presets": [],
    },
    "AutoSpawnDelay": {
        "zh": "自动刷新延迟 (秒)",
        "desc": "载具或场景物体被摧毁后重新刷新的等待时间（秒）",
        "category": "map_vehicle",
        "order": 420,
        "presets": [],
    },
    "SpawnDelay": {
        "zh": "刷新延迟 (秒)",
        "desc": "载具/目标生成延迟时间（秒）",
        "category": "map_vehicle",
        "order": 425,
        "presets": [],
    },
    "MaxCount": {
        "zh": "最大同时存在数量",
        "desc": "场上允许同时存在的最大数量上限",
        "category": "map_vehicle",
        "order": 430,
        "presets": [],
    },
    "MaxHealth": {
        "zh": "最大生命值",
        "desc": "载具或目标的总血量上限",
        "category": "map_vehicle",
        "order": 405,
        "presets": [],
    },
    # --- Projectile / Damage / Overheat / Reload ---
    "StartDamage": {
        "zh": "近距离基础伤害",
        "desc": "子弹在开始衰减前的单发命中伤害",
        "category": "weapon_fire",
        "order": 165,
        "presets": [],
    },
    "EndDamage": {
        "zh": "远距离衰减后伤害",
        "desc": "子弹超过衰减距离后的单发最低伤害",
        "category": "weapon_fire",
        "order": 168,
        "presets": [],
    },
    "DamageFalloffStartDistance": {
        "zh": "伤害开始衰减距离 (m)",
        "desc": "超过该距离后子弹伤害开始下降（米）",
        "category": "weapon_fire",
        "order": 170,
        "presets": [],
    },
    "DamageFalloffEndDistance": {
        "zh": "伤害衰减结束距离 (m)",
        "desc": "达到该距离时伤害降至远距离最低值（米）",
        "category": "weapon_fire",
        "order": 172,
        "presets": [],
    },
    "Gravity": {
        "zh": "弹道重力下坠",
        "desc": "子弹飞行时的重力加速度（0 为完全无下坠，负值越大下坠越明显）",
        "category": "weapon_fire",
        "order": 175,
        "presets": [{"label": "0 无下坠", "value": 0.0}],
    },
    "FireLogic.ReloadTime": {
        "zh": "换弹时间 (秒)",
        "desc": "常规/空仓换弹所需时间（越小换弹越快）",
        "category": "weapon_fire",
        "order": 142,
        "presets": [],
    },
    "FireLogic.ReloadTimeBulletsLeft": {
        "zh": "战术换弹时间 (秒)",
        "desc": "弹匣未打空时的战术换弹耗时（秒）",
        "category": "weapon_fire",
        "order": 143,
        "presets": [],
    },
    "OverHeat.HeatPerBullet": {
        "zh": "单发产热量",
        "desc": "机枪/载具武器每发增加的热量（越小越不容易过热，0 为永不过热）",
        "category": "weapon_fire",
        "order": 180,
        "presets": [{"label": "0 永不过热", "value": 0.0}],
    },
    "OverHeat.HeatDropPerSecond": {
        "zh": "每秒散热速度",
        "desc": "停火时枪管每秒降低的热量（越大冷却越快）",
        "category": "weapon_fire",
        "order": 182,
        "presets": [],
    },
    "OverHeat.OverHeatPenaltyTime": {
        "zh": "过热惩罚时间 (秒)",
        "desc": "过热后强制停火冷却的等待秒数",
        "category": "weapon_fire",
        "order": 184,
        "presets": [],
    },
    "ShockwaveRadius": {
        "zh": "冲击波半径 (m)",
        "desc": "爆炸震荡波影响的半径范围（米）",
        "category": "gadget_explosion",
        "order": 332,
        "presets": [],
    },
}

# Preferred field order for per-optic-slot WeaponZoomLevelData display
OPTIC_ZLD_FIELDS: tuple[str, ...] = (
    "AnimationSettings.ShakeAmount",
    "AnimationSettings.CenterofShaking",
    "RenderFov",
    "FieldOfView",
    "AnimationSettings.WeaponOffsetX",
    "AnimationSettings.WeaponOffsetY",
    "AnimationSettings.WeaponOffsetZ",
    "AnimationSettings.WeaponPitch",
    "SwayPitchMagnitude",
    "SwayYawMagnitude",
)


def _lookup_param_meta(field_path: str) -> dict[str, Any] | None:
    """Look up Chinese label/description metadata by exact path or leaf name."""
    if field_path in PARAM_CATALOG:
        return PARAM_CATALOG[field_path]
    leaf = field_path.rsplit(".", 1)[-1]
    if leaf in PARAM_CATALOG:
        return PARAM_CATALOG[leaf]
    # Also check last 2 segments (e.g. "FireLogic.RateOfFire", "Ammo.MagazineCapacity")
    parts = field_path.split(".")
    if len(parts) >= 2:
        tail2 = ".".join(parts[-2:])
        if tail2 in PARAM_CATALOG:
            return PARAM_CATALOG[tail2]
    return None


# Trilingual explanations for Frostbite / BF1 EBX classes & fields are backed by
# the standalone glossary in `split_mod_core/data/param_glossary.json` via `param_glossary.py`.
def _explain_advanced_class(class_name: str) -> tuple[str, str]:
    """Return (zh_title, zh_desc) for an EBX class name."""
    info = explain_class_i18n(class_name)
    return (info["zh"], info["desc_zh"])


def _is_adv_boilerplate(field_path: str) -> bool:
    return is_boilerplate_field(field_path)


def _explain_advanced_field_i18n(field_path: str) -> dict[str, Any]:
    """Return trilingual {zh, zh_tw, en, desc_zh, desc_tw, desc_en, is_boilerplate}."""
    g = explain_field_i18n(field_path)
    meta = _lookup_param_meta(field_path)
    if meta:
        zh = meta.get("zh") or g["zh"]
        desc_zh = meta.get("desc") or g["desc_zh"]
        return {
            "zh": zh,
            "zh_tw": meta.get("zh_tw") or to_zh_tw(zh) or g["zh_tw"],
            "en": meta.get("en") or g["en"],
            "desc_zh": desc_zh,
            "desc_tw": meta.get("desc_tw") or to_zh_tw(desc_zh) or g["desc_tw"],
            "desc_en": meta.get("desc_en") or g["desc_en"],
            "is_boilerplate": g["is_boilerplate"],
        }
    return g


def _explain_advanced_field(field_path: str) -> tuple[str, str, bool]:
    """Return (zh_name, zh_desc, is_boilerplate) for any Advanced Mode EBX scalar field."""
    info = _explain_advanced_field_i18n(field_path)
    return (info["zh"], info["desc_zh"], bool(info["is_boilerplate"]))

# Comprehensive BF1 Traditional Chinese (繁體中文) item/weapon/gadget/vehicle/map names
# Synced with BF1 official localization (`localization/fs_zh_loc.ebx` + `loc/*.chunk`).
_BF1_ITEM_ZH_TW: list[tuple[str, str]] = [
    # Assault SMGs & Shotguns
    ("hellriegel", "Hellriegel 1915"),
    ("automatico", "M1918 自動衝鋒槍"),
    ("beretta_m1918", "M1918 自動衝鋒槍"),
    ("berettam1918", "M1918 自動衝鋒槍"),
    ("mp18", "MP 18"),
    ("lmg0818", "輕機槍 08/18"),
    ("mg0818", "輕機槍 08/18"),
    ("smg0818", "SMG 08/18"),
    ("maxim_smg", "SMG 08/18"),
    ("maximsmg", "SMG 08/18"),
    ("ribeyrolles", "利貝羅勒 1918 卡賓步槍"),
    ("maschinenpistole", "M1912/P.16 衝鋒手槍"),
    ("steyrm1912p16", "M1912/P.16 衝鋒手槍"),
    ("m1919thompsonannihilator", "Annihilator 衝鋒槍"),
    ("m1919thompson", "M1919 衝鋒槍"),
    ("annihilator", "Annihilator 衝鋒槍"),
    ("thompson", "M1919 衝鋒槍"),
    ("rsc_smg", "RSC 衝鋒槍"),
    ("rscsmg", "RSC 衝鋒槍"),
    ("chauchatsmg", "紹沙衝鋒槍"),
    ("model10", "Model 10-A 霰彈槍"),
    ("remingtonm10", "Model 10-A 霰彈槍"),
    ("winchesterm1897", "M97 戰壕槍"),
    ("m97", "M97 戰壕槍"),
    ("model1900", "Model 1900 霰彈槍"),
    ("browninga5", "12g 自動霰彈槍"),
    ("12gautomatic", "12g 自動霰彈槍"),
    ("sjogren", "Sjögren Inertial 霰彈槍"),
    # Medic Self-Loading Rifles
    ("winchesterm1907", "M1907 半自動步槍"),
    ("m1907", "M1907 半自動步槍"),
    ("ceirigotti", "Cei-Rigotti"),
    ("mondragon", "蒙德拉貢步槍"),
    ("selbstlader1916", "Selbstlader M1916"),
    ("selbstlader_1916", "Selbstlader M1916"),
    ("selbstlader1906", "Selbstlader 1906 步槍"),
    ("selbstlader_1906", "Selbstlader 1906 步槍"),
    ("luger1906", "Selbstlader 1906 步槍"),
    ("autoloading8", "自動裝填步槍 8"),
    ("remingtonmodel8", "自動裝填步槍 8"),
    ("fedorovdegtyarev", "費德洛夫 Degtyarev"),
    ("fedorov", "費德洛夫自動步槍"),
    ("farquhar", "Farquhar-Hill 步槍"),
    ("howell", "Howell 自動步槍"),
    ("general_liu", "劉慶恩步槍"),
    ("generalliu", "劉慶恩步槍"),
    ("rsc1917", "RSC 1917"),
    ("rsc_1917", "RSC 1917"),
    # Support LMGs
    ("barm1918a2", "M1918A2 白朗寧自動步槍"),
    ("barm1918", "M1918 白朗寧自動步槍"),
    ("bar_m1918", "M1918 白朗寧自動步槍"),
    ("lewis", "路易士機槍"),
    ("mg15", "MG15 n.A."),
    ("madsen", "麥德森機槍"),
    ("benetmercie", "M1909 貝內特·梅西耶機槍"),
    ("m1909", "M1909 貝內特·梅西耶機槍"),
    ("huot", "Huot 自動步槍"),
    ("chauchat", "紹沙輕機槍"),
    ("parabellum", "Parabellum MG14/17"),
    ("perino", "Perino Model 1908"),
    ("m1917mg", "M1917 機槍"),
    ("browningm1917", "M1917 機槍"),
    ("burton", "波頓 LMR"),
    # Scout Sniper Rifles
    ("smle", "SMLE MKIII"),
    ("gewehr98", "Gewehr 98"),
    ("gewehr_98", "Gewehr 98"),
    ("gewehrm95", "Gewehr M.95"),
    ("gewehr_m95", "Gewehr M.95"),
    ("steyrmanm1895", "Gewehr M.95"),
    ("russian1895", "Russian 1895"),
    ("winchester1895", "Russian 1895"),
    ("winchesterm1895", "Russian 1895"),
    ("m1903", "M1903"),
    ("springfield", "M1903"),
    ("martinihenry", "馬提尼·亨利步槍"),
    ("martini_henry", "馬提尼·亨利步槍"),
    ("lebel", "勒貝爾 M1886"),
    ("mosinnagantm38", "莫辛-納甘 M38 卡賓槍"),
    ("mosin", "莫辛-納甘 M91"),
    ("vetterli", "Vetterli-Vitali M1870/87"),
    ("arisaka", "三八式步槍"),
    ("type38", "三八式步槍"),
    ("carcano", "卡爾卡諾 M91 卡賓槍"),
    ("ross", "羅斯 MKIII"),
    ("enfield1917", "M1917 Enfield"),
    ("tankgewehr", "T-Gewehr 反坦克步槍"),
    # Tanker/Pilot & Sidearms (longer / specific variants MUST precede shorter base keys)
    ("frommerstopauto", "費羅梅爾停止自動手槍"),
    ("frommerstop", "費羅梅爾停止手槍"),
    ("mauserc96autopistol", "C96 卡賓槍"),
    ("c96carbine", "C96 卡賓槍"),
    ("c96", "C96 手槍"),
    ("c93carbine", "C93 卡賓槍"),
    ("c93", "C93 手槍"),
    ("p08artillery", "P08 砲兵型"),
    ("p08", "P08 手槍"),
    ("lugerp08", "P08 手槍"),
    ("m1911extended", "M1911 加長版"),
    ("m1911", "M1911"),
    ("colt1911", "M1911"),
    ("webley_mk6", "MK VI 左輪手槍"),
    ("webleymk6", "MK VI 左輪手槍"),
    ("webfosautorev", "自動左輪手槍"),
    ("autorevolver", "自動左輪手槍"),
    ("webley", "自動左輪手槍"),
    ("no3revolver", "3 號左輪手槍"),
    ("gasser", "加塞 M1870 左輪手槍"),
    ("bodeo", "Bodeo 1889"),
    ("bulldog", "英國鬥牛犬轉輪手槍"),
    ("nagant", "納甘左輪手槍"),
    ("obrez", "Obrez 手槍"),
    ("mars", "Mars 自動手槍"),
    ("taschenpistole", "Taschenpistole M1914"),
    ("modello1915", "Modello 1915 手槍"),
    ("mle1903", "Mle 1903 手槍"),
    ("kolibri", "蜂鳥手槍 (Kolibri)"),
    ("peacekeeper", "和平締造者"),
    ("pieper", "皮珀 M1893"),
    ("sawedoff", "短管霰彈槍"),
    ("villarperosa", "維拉·佩羅薩衝鋒槍"),
    ("maximmg0815", "MG 08/15 哨兵機槍"),
    ("flamethrower", "Wex 火焰噴射器"),
    ("wex", "Wex 火焰噴射器"),
    ("infiltrator_artillery", "滲透者砲擊信號彈"),
    ("martinigrenadelauncher", "馬提尼-亨利榴彈發射器"),
    # Gadgets & Grenades
    ("atgrenade", "反坦克手榴彈"),
    ("antitankgrenade", "反坦克手榴彈"),
    ("minigrenade", "迷你手榴彈"),
    ("fraggrenade", "破片手榴彈"),
    ("impactgrenade", "衝擊手榴彈"),
    ("gasgrenade", "毒氣手榴彈"),
    ("incendiarygrenade", "燃燒手榴彈"),
    ("smokegrenade", "煙霧手榴彈"),
    ("lightatgrenade", "輕型反坦克手榴彈"),
    ("dynamite", "炸藥"),
    ("atmine", "反坦克地雷"),
    ("antitankmine", "反坦克地雷"),
    ("atrocket", "反坦克火箭炮"),
    ("rocketgun", "反坦克火箭炮"),
    ("breechgun_supported_aa", "防空火箭砲"),
    ("breechgun", "反坦克火箭砲"),
    ("limpet", "黏性炸彈"),
    ("mortar_he_firing", "迫擊砲 高爆（發射數據）"),
    ("mortar_air_firing", "迫擊砲 空爆（發射數據）"),
    ("mortar", "迫擊砲"),
    ("tripwire", "拌線炸彈"),
    ("runner_flare_unlit", "戰役信號彈（未點燃）"),
    ("flaregun", "信號槍"),
    ("flare", "信號槍"),
    ("syringe", "醫用針筒"),
    ("cavmed", "騎兵醫療包"),
    ("medkit", "醫療包"),
    ("medicbag", "醫療箱"),
    ("medicalcrate", "醫療箱"),
    ("medicalpouch", "急救包"),
    ("cavammo", "騎兵彈藥包"),
    ("ammobag", "彈藥包"),
    ("ammocrate", "彈藥箱"),
    ("ammopouch", "彈藥包"),
    ("crossbow", "十字弓發射器"),
    ("riflegrenadelauncher", "步槍榴彈發射器"),
    ("riflegrenade", "步槍手榴彈"),
    ("kbullet", "K 彈"),
    ("repairtool", "修理工具"),
    ("periscope", "戰壕潛望鏡"),
    ("sniperdecoy", "狙擊手誘餌"),
    ("snipershield", "狙擊手護盾"),
    # Vehicles & Behemoths
    ("ft17", "FT-17 輕型坦克"),
    ("lighttank", "FT-17 輕型坦克"),
    ("markv", "Mark V 巡航坦克"),
    ("landship", "Mark V 巡航坦克"),
    ("a7v", "A7V 重型坦克"),
    ("heavytank", "A7V 重型坦克"),
    ("stchamond", "聖沙蒙突擊坦克"),
    ("assaulttank", "聖沙蒙突擊坦克"),
    ("putilov", "普季洛夫-加福德突擊車"),
    ("artillerytruck", "火砲裝甲車"),
    ("armoredcar", "裝甲車"),
    ("scoutcar", "偵察車"),
    ("motorcycle", "摩托車"),
    ("fighter", "戰鬥機"),
    ("attackplane", "攻擊機"),
    ("rumpler", "魯普勒 C.I 攻擊機"),
    ("salmson", "薩姆森 2 攻擊機"),
    ("bristol", "布里斯托 F2.B 攻擊機"),
    ("halberstadt", "哈爾伯施塔特 CL.II 攻擊機"),
    ("heavybomber", "重型轟炸機"),
    ("bomber", "轟炸機"),
    ("airship", "飛船（巨獸）"),
    ("zeppelin", "飛船（巨獸）"),
    ("armoredtrain", "裝甲列車（巨獸）"),
    ("dreadnought", "無畏艦（巨獸）"),
    ("char2c", "夏爾 2C 超重型坦克"),
    ("torpedoboat", "魚雷艇"),
    ("destroyer", "驅逐艦"),
    ("horse", "騎兵戰馬"),
    ("cavalry", "騎兵"),
    # Maps
    ("mp_desert", "西奈沙漠"),
    ("mp_amiens", "亞眠"),
    ("mp_scar", "聖康坦的傷痕"),
    ("mp_mountainfort", "格拉巴山"),
    ("mp_forest", "亞爾貢森林"),
    ("mp_suez", "蘇伊士"),
    ("mp_fao", "法歐堡"),
    ("mp_italian", "帝國邊境"),
    ("mp_chateau", "流血宴廳"),
    ("mp_giant", "龐然闇影"),
    ("mp_underworld", "法烏克斯要塞"),
    ("mp_fields", "蘇瓦松"),
    ("mp_valley", "決裂"),
    ("mp_verdun", "凡爾登高地"),
    ("mp_trench", "尼維爾之夜"),
    ("mp_shoveltown", "攻佔托爾"),
    ("mp_lupkow", "魯普科夫山口"),
    ("mp_galicia", "加利西亞"),
    ("mp_tsaritsyn", "察里津"),
    ("mp_volga", "伏爾加河"),
    ("mp_brusilov", "勃魯希洛夫關口"),
    ("mp_islands", "阿爾比恩"),
    ("mp_beachhead", "海麗絲岬"),
    ("mp_ridge", "阿奇巴巴"),
    ("mp_naval", "黑爾戈蘭灣"),
    ("mp_harbor", "澤布呂赫"),
    ("mp_hell", "帕斯尚爾"),
    ("mp_river", "索姆河"),
    ("mp_blitz", "卡波雷托"),
]

_BF1_VARIANT_ZH_TW: list[tuple[str, str]] = [
    ("sweeper", "掃蕩"),
    ("trench", "壕溝"),
    ("hipfire", "壕溝"),
    ("storm", "衝鋒"),
    ("recoil", "衝鋒"),
    ("control", "衝鋒"),
    ("factory", "原廠"),
    ("stock", "原廠"),
    ("optical", "光學瞄具"),
    ("accuracy", "光學瞄具"),
    ("marksman", "射手"),
    ("sharpshooter", "射手"),
    ("sniper", "狙擊手"),
    ("scope", "瞄準鏡"),
    ("infantry", "步兵"),
    ("carbine", "卡賓"),
    ("lowweight", "輕量"),
    ("lightweight", "輕量"),
    ("bipod", "輕量"),
    ("suppressive", "壓制"),
    ("telescopic", "望遠鏡"),
    ("defensive", "防禦"),
    ("experimental", "實驗"),
    ("burst", "實驗"),
    ("hunter", "獵人"),
    ("choke", "獵人"),
    ("backbored", "擴膛"),
    ("wide", "擴膛"),
    ("slug", "獨頭彈"),
    ("patrol", "巡邏"),
    ("extended", "擴充"),
    ("emag", "擴充"),
    ("silenced", "消音"),
    ("suppressor", "消音"),
    ("tanker", "坦克手"),
    ("pilot", "飛行員"),
    ("flanker", "側翼"),
    ("howitzer", "榴彈砲"),
    ("closesupport", "近距支援"),
    ("standoff", "遠距支援"),
    ("squadsupport", "小隊支援"),
    ("tankhunter", "坦克獵手"),
    ("groundsupport", "對地支援"),
    ("dogfighter", "纏鬥"),
    ("bomberkiller", "轟炸機殺手"),
    ("trenchfighter", "戰壕"),
    ("barrage", "彈幕"),
    ("firestorm", "烈焰風暴"),
    ("strategic", "戰略"),
    ("demolition", "爆破"),
    ("airburst", "空爆"),
    ("he", "高爆"),
    ("inc", "燃燒"),
    ("gas", "毒氣"),
    ("smoke", "煙霧"),
    ("spot", "偵察"),
    ("flash", "閃光"),
]


def _match_bf1_zh_item(asset_name: str) -> str:
    """Return the matched BF1 Traditional Chinese base item name, or '' if unknown."""
    norm = asset_name.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return ""
    low = norm.lower()
    leaf_low = parts[-1].lower()
    compact = re.sub(r"[^a-z0-9]", "", low)
    leaf_compact = re.sub(r"[^a-z0-9]", "", leaf_low)
    for key, zh in _BF1_ITEM_ZH_TW:
        key_c = key.replace("_", "")
        if key in leaf_low or key_c in leaf_compact:
            return zh
    for key, zh in _BF1_ITEM_ZH_TW:
        key_c = key.replace("_", "")
        if key in low or key_c in compact:
            return zh
    return ""


_T2S_TABLE = str.maketrans(
    "掃蕩衝鋒廠學狙擊賓輕壓遠鏡禦實驗獵擴獨頭彈邏機槍砲藥醫療針號偵閃氣煙燒線發護誘餌潛戰裝車飛轟獸艦無馬騎魚驅亞聖傷爾蘇歐國邊廳龐闇烏維佔魯裡麗灣澤呂締鳥劉雙噴輪側纏鬥殺對風後與體數設載圖檔條項點選鎖級專屬網絡變換刪確認導寫夾經過熱顯隱還調較範圍離減動視準穩進退間時長寬處內質強弱極終單連斷續補給填攜帶擲毀壞復鐵鋼慶霧貝麥貢紹費頓納諾薩羅塊開綁腳參轉縮衛殲滅湯傑溝寧歲總統軍隊營團師",
    "扫荡冲锋厂学狙击宾轻压远镜御实验猎扩独头弹逻机枪炮药医疗针号侦闪气烟烧线发护诱饵潜战装车飞轰兽舰无马骑鱼驱亚圣伤尔苏欧国边厅庞暗乌维占鲁里丽湾泽吕缔鸟刘双喷轮侧缠斗杀对风后与体数设载图档条项点选锁级专属网络变换删确认导写夹经过热显隐还调较范围离减动视准稳进退间时长宽处内质强弱极终单连断续补给填携带掷毁坏复铁钢庆雾贝麦贡绍费顿纳诺萨罗块开绑脚参转缩卫歼灭汤杰沟宁岁总统军队营团师",
)


def to_zh_cn(text: str) -> str:
    """Convert BF1 Traditional Chinese item names into Simplified Chinese."""
    return text.translate(_T2S_TABLE) if text else ""


_CARRIER_QUALIFIER_ZH_TW: list[tuple[str, str, str]] = [
    ("putilov", "普梯洛夫裝甲車", "Putilov Truck"),
    ("minelayer", "佈雷載具/佈雷艇", "Minelayer"),
    ("vehicle", "載具投放版", "Vehicle"),
    ("cavalry", "騎兵版", "Cavalry"),
    ("horse", "騎兵版", "Cavalry"),
    ("airship", "飛艇版", "Airship"),
    ("zeppelin", "飛艇版", "Airship"),
    ("bomber", "轟炸機版", "Bomber"),
    ("plane", "戰機版", "Aircraft"),
    ("destroyer", "驅逐艦版", "Destroyer"),
    ("boat", "艦艇版", "Naval"),
    ("ship", "艦艇版", "Naval"),
    ("infiltrator", "入侵者精英版", "Infiltrator"),
    ("tankhunter", "坦克獵手版", "Tank Hunter"),
    ("sentry", "哨兵精英版", "Sentry"),
    ("elite", "精英兵版", "Elite"),
]


_AMMO_TYPE_QUALIFIER_ZH_TW: list[tuple[str, str, str]] = [
    ("signal", "信號/呼叫炮擊", "Signal"),
    ("flash", "閃光", "Flash"),
    ("spot", "索敵", "Spot"),
    ("airburst", "空爆", "Airburst"),
    ("incendiary", "燃燒", "Incendiary"),
    ("burn", "燃燒", "Incendiary"),
    ("inc", "燃燒", "Incendiary"),
    ("smoke", "煙霧", "Smoke"),
    ("gas", "毒氣", "Gas"),
    ("frag", "破片", "Frag"),
    ("canister", "霰彈", "Canister"),
    ("shrapnel", "榴霰彈", "Shrapnel"),
    ("he", "高爆", "HE"),
    ("ap", "穿甲", "AP"),
    ("deployed", "架設實體", "Deployed"),
    ("tripwire", "絆線觸發實體", "Tripwire Trigger"),
    ("persistentammo", "跨次部署彈藥/冷卻", "Persistent Ammo"),
    ("indirectfire", "曲射彈道配置", "Indirect Fire"),
]


def _detect_carrier_qualifier(leaf_low: str) -> tuple[str, str]:
    """Return (zh_tw_label, en_label) when a projectile/gadget leaf belongs to a specific vehicle/kit or ammo type."""
    toks = set(re.split(r"[^a-z0-9]+", leaf_low))
    zh_parts: list[str] = []
    en_parts: list[str] = []
    for key, zh_tw, en in _CARRIER_QUALIFIER_ZH_TW:
        if key in toks or (len(key) >= 5 and key in leaf_low):
            zh_parts.append(zh_tw)
            en_parts.append(en)
            break
    for key, zh_tw, en in _AMMO_TYPE_QUALIFIER_ZH_TW:
        if key in toks or (len(key) >= 3 and leaf_low.endswith(key) and key != "inc"):
            if zh_tw not in zh_parts:
                zh_parts.append(zh_tw)
                en_parts.append(en)
            break
    return " · ".join(zh_parts), " / ".join(en_parts)


def _friendly_weapon_name(asset_name: str, *, simplified: bool = True) -> str:
    """Derive a BF1 Traditional/Simplified Chinese item display name from an EBX asset path."""
    norm = asset_name.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return asset_name
    leaf = parts[-1]
    leaf_low = leaf.lower()

    # Special case: shared caliber/bullet files under /bullets/ (e.g. 8mmlebel_semi used by RSC 1917)
    if "/bullets/" in ("/" + norm.lower().strip("/") + "/"):
        out = f"彈藥 · {leaf}"
        return to_zh_cn(out) if simplified else out

    # 1. Match known BF1 Traditional Chinese item name
    base_zh = _match_bf1_zh_item(asset_name)

    # 2. Match variant suffix (only on leaf or parent folder)
    tokens = set(re.split(r"[^a-z0-9]+", leaf_low))
    if len(parts) >= 2:
        tokens.update(re.split(r"[^a-z0-9]+", parts[-2].lower()))
    var_zh = ""
    for vk, vzh in _BF1_VARIANT_ZH_TW:
        if vk in tokens or (len(vk) >= 4 and vk in leaf_low):
            var_zh = vzh
            break

    # 3. Subtype tag (in Traditional Chinese first so simplified=False stays pure 繁體中文)
    carrier_zh_tw, _ = _detect_carrier_qualifier(leaf_low)
    sub_tag = ""
    if leaf_low.startswith("ve_isdof") or "isdof" in leaf_low:
        sub_tag = " · 開鏡景深"
    elif leaf_low.startswith("ve_dof") or leaf_low.startswith("ve_"):
        sub_tag = " · 倍鏡景深"
    elif "gunsway" in leaf_low or "sway" in leaf_low:
        sub_tag = " · 後座與擴散"
    elif "explosion" in leaf_low:
        sub_tag = f" · 爆炸參數（{carrier_zh_tw}）" if carrier_zh_tw else " · 爆炸參數"
    elif "projectile" in leaf_low or "bullet" in leaf_low or "shell" in leaf_low:
        if carrier_zh_tw:
            sub_tag = f" · 彈體（{carrier_zh_tw}）"
        elif any(k in leaf_low for k in ("mine", "grenade", "dynamite", "limpet", "tripwire", "flare", "crossbow")):
            sub_tag = " · 步兵彈體"
        else:
            sub_tag = " · 彈體參數"
    elif leaf_low.startswith("zl_") or "/zooms/zl_" in norm.lower():
        sub_tag = " · 縮放檔位"
    elif leaf_low.startswith("aim_") or "/zooms/aim_" in norm.lower():
        sub_tag = " · 瞄準視角"
    elif "multiunlock" in leaf_low:
        sub_tag = " · 配件綁定"
    elif "bipod_mod" in leaf_low:
        sub_tag = " · 腳架修正"
    elif leaf_low.endswith("_proxy") or "_proxy_" in leaf_low:
        sub_tag = " · 武器代理"
    elif carrier_zh_tw and (not base_zh or carrier_zh_tw not in base_zh):
        sub_tag = f"（{carrier_zh_tw}）"

    if base_zh:
        name = f"{base_zh} {var_zh}".strip() if var_zh and var_zh not in base_zh else base_zh
        # Avoid repeating a qualifier that is already present in `name` (e.g. "迫擊砲 高爆（高爆）")
        if sub_tag and carrier_zh_tw and sub_tag == f"（{carrier_zh_tw}）" and carrier_zh_tw in name:
            sub_tag = ""
        out = f"{name}{sub_tag}"
        return to_zh_cn(out) if simplified else out

    if len(parts) >= 2 and parts[-2].lower() != leaf_low:
        out = f"{parts[-2]} / {leaf}{sub_tag}"
    else:
        out = f"{leaf}{sub_tag}"
    return to_zh_cn(out) if simplified else out


_BF1_VARIANT_EN: list[tuple[str, str]] = [
    ("experimental", "Experimental"),
    ("suppressive", "Suppressive"),
    ("telescopic", "Telescopic"),
    ("defensive", "Defensive"),
    ("lowweight", "Low Weight"),
    ("marksman", "Marksman"),
    ("infantry", "Infantry"),
    ("extended", "Extended"),
    ("backbored", "Backbored"),
    ("optical", "Optical"),
    ("factory", "Factory"),
    ("carbine", "Carbine"),
    ("sweeper", "Sweeper"),
    ("hunter", "Hunter"),
    ("patrol", "Patrol"),
    ("sniper", "Sniper"),
    ("trench", "Trench"),
    ("storm", "Storm"),
    ("slug", "Slug"),
    ("silenced", "Silenced"),
    ("hipfire", "Trench"),
    ("recoil", "Storm"),
    ("control", "Storm"),
    ("accuracy", "Optical"),
    ("bipod", "Low Weight"),
    ("emag", "Extended"),
    ("scope", "Sniper"),
    ("suppressor", "Silenced"),
]


def _friendly_weapon_name_en(asset_name: str) -> str:
    """Derive a clean English BF1 item display name from an EBX asset path."""
    norm = asset_name.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return asset_name
    leaf = parts[-1]
    leaf_low = leaf.lower()

    if "/bullets/" in ("/" + norm.lower().strip("/") + "/"):
        return f"Ammo · {leaf}"

    sub_tag = ""
    if leaf_low.startswith("ve_isdof") or "isdof" in leaf_low:
        sub_tag = " · Iron Sight DoF"
    elif leaf_low.startswith("ve_dof") or leaf_low.startswith("ve_"):
        sub_tag = " · Scope DoF"
    elif "gunsway" in leaf_low or "sway" in leaf_low:
        sub_tag = " · Recoil & Spread"
    elif "explosion" in leaf_low:
        sub_tag = " · Explosion"
    elif "projectile" in leaf_low or "bullet" in leaf_low or "shell" in leaf_low:
        sub_tag = " · Ballistics"
    elif leaf_low.startswith("zl_") or "/zooms/zl_" in norm.lower():
        sub_tag = " · Zoom Level"
    elif leaf_low.startswith("aim_") or "/zooms/aim_" in norm.lower():
        sub_tag = " · Aiming Zoom"
    elif "multiunlock" in leaf_low:
        sub_tag = " · MultiUnlock"
    elif "bipod_mod" in leaf_low:
        sub_tag = " · Bipod Mod"
    elif leaf_low.endswith("_proxy") or "_proxy_" in leaf_low:
        sub_tag = " · Weapon Proxy"

    tokens = set(re.split(r"[^a-z0-9]+", leaf_low))
    if len(parts) >= 2:
        tokens.update(re.split(r"[^a-z0-9]+", parts[-2].lower()))
    var_en = ""
    for vk, ven in _BF1_VARIANT_EN:
        if vk in tokens or (len(vk) >= 4 and vk in leaf_low):
            var_en = ven
            break

    raw_base = parts[-2] if (len(parts) >= 2 and parts[-2].lower() not in ("weapons", "gadgets", "vehicles", "firing", "bullets", "common", "shared")) else leaf
    clean_base = re.sub(r"[_\-]+", " ", raw_base).strip()
    if clean_base and clean_base.islower():
        clean_base = " ".join(w.upper() if (len(w) <= 3 and any(c.isdigit() for c in w)) else w.capitalize() for w in clean_base.split())
    if var_en and var_en.lower() not in clean_base.lower():
        return f"{clean_base} {var_en}{sub_tag}"
    return f"{clean_base or leaf}{sub_tag}"


# Complete BF1 infantry variant package_* -> exact in-game Chinese name
_BF1_PACKAGE_ZH: tuple[tuple[str, str], ...] = (
    ("package_suppression", "压制型"),
    ("package_suppressive", "压制型"),
    ("package_extensiontube", "加长型"),
    ("package_lowrecoil", "宽膛型"),
    ("package_backbored", "宽膛型"),
    ("package_choke", "猎人型"),
    ("package_hunter", "猎人型"),
    ("package_slug", "独头弹型"),
    ("package_shotshell", "霰弹型"),
    ("package_sweeper", "扫荡型"),
    ("auto_package", "扫荡型"),
    ("package_trench", "壕沟型"),
    ("trench_package", "壕沟型"),
    ("package_hipfire", "壕沟型"),
    ("package_storm", "冲锋型"),
    ("package_stability", "冲锋型"),
    ("stability_package", "冲锋型"),
    ("package_recoil", "冲锋型"),
    ("package_control", "冲锋型"),
    ("package_lowweight", "轻量型"),
    ("package_bipod", "轻量/脚架型"),
    ("package_optical", "光学瞄具型"),
    ("package_range", "光学瞄具型"),
    ("package_accuracy", "光学瞄具型"),
    ("package_medrange", "神射手型"),
    ("package_med", "卡宾型"),
    ("package_marksman", "神射手型"),
    ("package_longrange", "狙击手型 / 望远瞄具型"),
    ("package_long", "长枪管/狙击型"),
    ("package_sniper", "狙击手型"),
    ("package_scope", "望远瞄具型 / 狙击型"),
    ("package_pedersen", "实验型（佩德森装置）"),
    ("package_burst", "实验型（连发）"),
    ("package_experimental", "实验型"),
    ("package_emag", "加长/扩容型"),
    ("emag_package", "加长/扩容型"),
    ("extendedmag_package", "加长/扩容型"),
    ("package_defensive", "防御型"),
    ("package_infantry", "步兵型"),
    ("package_carbine", "卡宾型"),
    ("package_factory", "原厂型"),
    ("package_patrol", "巡逻型"),
    ("package_raider", "突袭型"),
    ("package_radium", "夜光瞄具型"),
    ("package_export", "出口型"),
    ("package_hero", "战役英雄版"),
    ("package_suppressed", "消音型"),
    ("package_suppressor", "消音型"),
    ("package_spsilencer", "消音型（战役）"),
    ("package_cavalry", "骑兵型"),
    ("package_horse", "骑兵型"),
    ("package_455webley", "韦伯利 .455 弹药型"),
    ("package_9mmg", "9mm 弹药型"),
    ("package_sppickup", "战役拾取变种"),
    ("package_splongrange", "战役远程变种"),
    ("package_spscope", "战役倍镜变种"),
)


def _friendly_optic_slot_name(unlock_asset_name: str | None, render_fov: float | None, slot_num: int) -> str:
    """Convert an UnlockAsset path into the exact BF1 in-game Chinese optic/variant name."""
    if unlock_asset_name:
        low = unlock_asset_name.lower()
        leaf = unlock_asset_name.rsplit("/", 1)[-1]
        if "zk383_reflex" in low or "reflex" in low or "nydar" in low:
            return f"BFV 反射瞄准镜 ({leaf})"
        if "float_lense" in low:
            return f"悬浮准星 ({leaf})"
        if "shotgun_rib" in low or leaf.endswith("_rib"):
            return f"霰弹枪肋条瞄具 ({leaf})"
        if "ring_sight" in low or "ringsight" in low:
            return f"环形瞄具 ({leaf})"
        if "buckhorn" in low:
            return f"鹿角瞄具 ({leaf})"
        if "radium" in low and "package_" not in low:
            return f"镭射夜光瞄具 ({leaf})"
        if "aasight" in low or ("aa" in low and ("sight" in low or "iron" in low)):
            return f"AA 防空瞄具 ({leaf})"
        if "alt_irons" in low:
            return f"备用金属瞄具 ({leaf})"
        if "kbullet_scope" in low:
            return f"K 弹倍镜 ({leaf})"
        if "kbullet" in low:
            return f"K 弹机瞄 ({leaf})"
        if "rgl_frag" in low or "riflegl_frag" in low:
            return f"步枪榴弹 · 破片{'（握把版）' if '_grip' in low else ''} ({leaf})"
        if "rgl_smoke" in low or "riflegl_smoke" in low:
            return f"步枪榴弹 · 烟雾{'（握把版）' if '_grip' in low else ''} ({leaf})"
        if "rgl_he" in low or "riflegl_he" in low:
            return f"步枪榴弹 · 高爆{'（握把版）' if '_grip' in low else ''} ({leaf})"
        if "_rgl" in low or "riflegl" in low:
            return f"步枪榴弹发射器 ({leaf})"
        for token, zh in _BF1_PACKAGE_ZH:
            if token in low:
                return f"{zh} ({leaf})"
        if "lattey" in low or "lense" in low or "optic" in low:
            return f"光学瞄具 ({leaf})"
        if "scope" in low or "telescopic" in low:
            return f"望远倍镜 ({leaf})"
        m_zoom = re.search(r"(?:^|_)(\d+)x(\d+)?(?:$|_)", leaf.lower())
        if m_zoom:
            whole, frac = m_zoom.group(1), m_zoom.group(2)
            mag = f"{whole}.{frac.rstrip('0')}" if (frac and frac.rstrip("0")) else whole
            return f"{mag} 倍镜 ({leaf})"
        if "iron" in low:
            return f"金属瞄具 ({leaf})"
        return f"专属瞄具 ({leaf})"
    fov_str = f"RenderFov={render_fov:g}" if render_fov is not None else ""
    return f"未命名瞄具槽 #{slot_num}" + (f" ({fov_str})" if fov_str else "")


_SIBLING_UNLOCK_DIR_INDEX: dict[str, dict[str, list[Path]]] = {}
_UNLOCK_FILE_GUID_CACHE: dict[str, tuple[str, str] | None] = {}


_GLOBAL_KNOWN_UNLOCK_GUIDS: dict[str, str] = {
    "ee47ae37-cb38-4025-894c-79d5fb512d59": "gameplay/weapons/common/nopackage",
    "a1ad1762-c856-f5d7-66b5-5e485460d3df": "gameplay/weapons/common/nooptics",
    "0185b2df-0d51-46a9-99c6-ab4705939638": "gameplay/weapons/common/sp_unlock",
    "64f0eeaa-f401-4a59-9b01-943a91f8de3e": "gameplay/weapons/common/sp_arditi_unlock",
    "f20de3d8-b18d-4f14-a70c-a42cc64408a7": "gameplay/weapons/common/ai_unlock",
    "8aa7314a-4c1c-476d-9a37-d7bb2f4911da": "gameplay/weapons/common/ai_unlock_sniper",
    "36d57640-1b54-4d21-afd6-bb3d79945498": "gameplay/weapons/common/ai_unlock_highammo",
    "f004fcac-cd11-4588-9519-4275c7de3a32": "gameplay/weapons/common/ai_unlock_smg_usa",
    "fbc25afe-22e8-4687-a153-acb32d9ad677": "gameplay/weapons/singleaction/lebel1886/u_lebel1886_package_scope",
    "4a74c408-cb0f-44d8-834d-9c011b7c3a48": "gameplay/weapons/semiauto/rsc1917/u_rsc1917_package_scope",
    "9d1bee08-c101-4ff3-8eca-244240171801": "gameplay/gadgets/scout/flaregun/u_flaregun_elite",
    "adad5f72-bd74-46ef-ab42-99f95d88df8e": "gameplay/gadgets/scout/flaregun/u_flaregun_flash",
    "fdb7ca63-ed12-c5e4-1f54-d2474ffc9b24": "gameplay/gadgets/support/ammopouch/u_ammopouch_cav",
    "22ce9bed-edba-fbcb-9972-57f6e3b5c801": "xpack1/gameplay/fieldkits/u_raider",
    "dbb02aa5-c2cb-441a-9fa8-c979539a4cff": "gameplay/weapons/fieldkits/antitank",
}

_CUSTOMIZATION_DIR_INDEX: dict[str, dict[str, list[Path]]] = {}
_CUSTOMIZATION_IMPORTS_CACHE: dict[str, set[str]] = {}


def _friendly_customization_variant_name(cust_stem: str) -> str:
    """Derive a clean Simplified Chinese playable variant name from a *_customization*.ebx stem."""
    low = cust_stem.lower()
    if "_customization_" not in low:
        return "基础/原厂型"
    suf = low.split("_customization_", 1)[1]
    for tok, zh in _BF1_PACKAGE_ZH:
        t_clean = tok.replace("package_", "").replace("_package", "").strip("_")
        if t_clean and (suf == t_clean or suf.startswith(t_clean + "_") or ("_" + t_clean) in ("_" + suf)):
            return zh
    for vk, vzh in _BF1_VARIANT_ZH_TW:
        if suf == vk or vk in suf.split("_"):
            return to_zh_cn(vzh) + ("型" if not vzh.endswith("型") else "")
    return suf


def _build_weapon_customization_reachability(
    base_dir: str | Path | None,
    opened_mods: list[tuple[Path, FbmodReader]] | None,
    asset_name: str,
) -> dict[str, Any]:
    """Top-down ownership resolver: scan all playable *_customization*.ebx for this weapon.

    Returns:
      {
        "has_customization": bool,
        "variants": list[str],
        "reachable_guids": set[str],
        "guid_to_variants": dict[str, list[str]],
      }
    """
    empty: dict[str, Any] = {
        "has_customization": False,
        "variants": [],
        "reachable_guids": set(),
        "guid_to_variants": {},
    }
    if not asset_name:
        return empty
    norm = asset_name.replace("\\", "/").lower().strip("/")
    parent = norm.rsplit("/", 1)[0] if "/" in norm else ""
    if not parent:
        return empty

    # 1. Collect vanilla *_customization*.ebx files in this weapon's folder
    cust_raws: dict[str, bytes | Path] = {}
    if base_dir:
        root = Path(base_dir)
        ebx_root = root / "ebx" if (root / "ebx").is_dir() else root
        if ebx_root.is_dir():
            key = str(ebx_root.resolve())
            cidx = _CUSTOMIZATION_DIR_INDEX.get(key)
            if cidx is None:
                cidx = {}
                try:
                    for entry in os.scandir(ebx_root):
                        if entry.is_file(follow_symlinks=False):
                            nm = entry.name.lower()
                            if nm.endswith(".ebx") and "_customization" in nm and ("weapons__" in nm or "xpack" in nm or "y201" in nm):
                                folder_part = nm.rsplit("__", 1)[0].replace("__", "/")
                                cidx.setdefault(folder_part, []).append(Path(entry.path))
                except OSError:
                    pass
                _CUSTOMIZATION_DIR_INDEX[key] = cidx
            for fp in cidx.get(parent, ()):
                leaf = fp.name[:-4].rsplit("__", 1)[-1].lower()
                if any(bad in leaf for bad in ("_sp", "ai_", "_ai", "test", "dummy")):
                    continue
                cust_raws[leaf] = fp
            # Also support nested directory layout
            nested_dir = ebx_root / Path(*parent.split("/"))
            if nested_dir.is_dir():
                try:
                    for entry in os.scandir(nested_dir):
                        if entry.is_file(follow_symlinks=False):
                            nm = entry.name.lower()
                            if nm.endswith(".ebx") and "_customization" in nm:
                                leaf = nm[:-4]
                                if not any(bad in leaf for bad in ("_sp", "ai_", "_ai", "test", "dummy")):
                                    cust_raws[leaf] = Path(entry.path)
                except OSError:
                    pass

    # 2. Overlay any Mod-provided *_customization*.ebx in the same folder
    for _p, rdr in (opened_mods or []):
        for rec in rdr.records:
            if rec.get("kind") != "ebx":
                continue
            rname = str(rec.get("name", "")).replace("\\", "/").lower().strip("/")
            if not rname.startswith(parent + "/") or "/" in rname[len(parent) + 1:]:
                continue
            leaf = rname[len(parent) + 1:]
            if "_customization" not in leaf or any(bad in leaf for bad in ("_sp", "ai_", "_ai", "test", "dummy")):
                continue
            if int(rec.get("index", -1)) < 0 or int(rec.get("size", 0)) < 32:
                continue
            try:
                cand = rdr.read_unpacked(rec)
                if cand and len(cand) >= 32:
                    cust_raws[leaf] = cand
            except Exception:
                continue

    if not cust_raws:
        return empty

    reachable_guids: set[str] = set()
    guid_to_variants: dict[str, list[str]] = {}
    variants: list[str] = []

    for leaf in sorted(cust_raws.keys()):
        vname = _friendly_customization_variant_name(leaf)
        if vname not in variants:
            variants.append(vname)
        src = cust_raws[leaf]
        imp_guids: set[str] | None = None
        if isinstance(src, Path):
            ckey = str(src)
            imp_guids = _CUSTOMIZATION_IMPORTS_CACHE.get(ckey)
            if imp_guids is None:
                imp_guids = set()
                try:
                    raw = src.read_bytes()
                    if len(raw) >= 48:
                        eb = parse_ebx(raw)
                        for imp in eb.get("imports", ()):
                            if isinstance(imp, (bytes, bytearray)) and len(imp) >= 32:
                                imp_guids.add(str(uuid.UUID(bytes_le=bytes(imp[16:32]))))
                except Exception:
                    pass
                _CUSTOMIZATION_IMPORTS_CACHE[ckey] = imp_guids
        else:
            imp_guids = set()
            try:
                eb = parse_ebx(src)
                for imp in eb.get("imports", ()):
                    if isinstance(imp, (bytes, bytearray)) and len(imp) >= 32:
                        imp_guids.add(str(uuid.UUID(bytes_le=bytes(imp[16:32]))))
            except Exception:
                pass
        for g in imp_guids:
            reachable_guids.add(g)
            lst = guid_to_variants.setdefault(g, [])
            if vname not in lst:
                lst.append(vname)

    return {
        "has_customization": True,
        "variants": variants,
        "reachable_guids": reachable_guids,
        "guid_to_variants": guid_to_variants,
    }


def _build_sibling_unlock_guid_map(base_dir: str | Path | None, asset_name: str) -> dict[str, str]:
    """Resolve UnlockAsset primary-instance GUIDs from sibling u_*.ebx files in base_dir (cached O(1))."""
    out: dict[str, str] = dict(_GLOBAL_KNOWN_UNLOCK_GUIDS)
    if not base_dir or not asset_name:
        return out
    root = Path(base_dir)
    ebx_root = root / "ebx" if (root / "ebx").is_dir() else root
    if not ebx_root.is_dir():
        return {}
    norm = asset_name.replace("\\", "/").lower().strip("/")
    parent = norm.rsplit("/", 1)[0] if "/" in norm else ""
    if not parent:
        return {}

    key = str(ebx_root.resolve())
    idx = _SIBLING_UNLOCK_DIR_INDEX.get(key)
    if idx is None:
        idx = {}
        try:
            # Fast single-pass index of flattened u_*.ebx files (only ~2-4k out of 123k files)
            for entry in os.scandir(ebx_root):
                if entry.is_file(follow_symlinks=False):
                    nm = entry.name.lower()
                    if nm.endswith(".ebx") and ("__u_" in nm or "weapons__common__nopackage" in nm or "weapons__common__u_" in nm or "weapons__common__ai_unlock" in nm):
                        folder_part = nm.rsplit("__", 1)[0].replace("__", "/")
                        idx.setdefault(folder_part, []).append(Path(entry.path))
        except OSError:
            pass
        _SIBLING_UNLOCK_DIR_INDEX[key] = idx

    cand_files = list(idx.get(parent, ()))
    if parent != "gameplay/weapons/common":
        cand_files.extend(idx.get("gameplay/weapons/common", ()))
    # Also support nested folder layout (<ebx_root>/<parent>/u_*.ebx)
    nested_dir = ebx_root / Path(*parent.split("/"))
    if nested_dir.is_dir():
        try:
            for entry in os.scandir(nested_dir):
                if entry.is_file(follow_symlinks=False):
                    nm = entry.name.lower()
                    if nm.startswith("u_") and nm.endswith(".ebx"):
                        cand_files.append(Path(entry.path))
        except OSError:
            pass

    for fp in cand_files:
        fp_key = str(fp)
        if fp_key in _UNLOCK_FILE_GUID_CACHE:
            cached = _UNLOCK_FILE_GUID_CACHE[fp_key]
            if cached:
                out[cached[0]] = cached[1]
            continue
        parsed_entry: tuple[str, str] | None = None
        try:
            raw = fp.read_bytes()
            if len(raw) >= 48:
                b = parse_ebx(raw)
                cl, ins = walk_ebx_instances(b)
                if ins:
                    ig = _ebx_inst_guid(b, cl, ins[0])
                    if ig:
                        stem = fp.name[:-4].replace("__", "/") if "__" in fp.name else f"{parent}/{fp.name[:-4]}"
                        parsed_entry = (str(uuid.UUID(bytes_le=ig)), stem)
        except Exception:
            parsed_entry = None
        _UNLOCK_FILE_GUID_CACHE[fp_key] = parsed_entry
        if parsed_entry:
            out[parsed_entry[0]] = parsed_entry[1]
    return out


_VARIANT_MODIFIER_CLASSES = {
    "WeaponMagazineModifier": "弹匣与备弹修正",
    "WeaponFiringDataModifier": "开火与射速修正",
    "WeaponMiscModifier": "开镜/架枪杂项修正",
    "WeaponProjectileModifier": "弹体与弹道修正",
    "WeaponShotModifier": "单发弹丸修正",
    "WeaponOverHeatModifier": "过热机制修正",
    "WeaponDispersionModifier": "扩散修正",
    "WeaponRecoilModifier": "后坐力修正",
}

_SKIP_MODIFIER_BOILERPLATE_FIELDS = {
    "ApplyCondition",
    "ApplyOrder",
    "DynamicUpdateEnabled",
}

_VARIANT_FIELD_META: dict[str, dict[str, Any]] = {
    "EnableBreathControl": {
        "zh": "允许屏息稳枪",
        "desc": "开启后开镜可按 Shift 屏息消除呼吸晃动（狙击/倍镜常用）",
        "presets": [{"label": "开启", "value": True}, {"label": "关闭", "value": False}],
    },
    "CanBeInSupportedShooting": {
        "zh": "允许架设脚架",
        "desc": "开启后趴下或靠近掩体时可自动架枪，大幅降低后坐与扩散",
        "presets": [{"label": "开启", "value": True}, {"label": "关闭", "value": False}],
    },
    "UnZoomOnBoltAction": {
        "zh": "拉栓时自动退镜",
        "desc": "关闭后栓动步枪开枪拉栓时保持开镜视角不退镜",
        "presets": [{"label": "退镜", "value": True}, {"label": "保持开镜", "value": False}],
    },
    "HoldBoltActionUntilZoomRelease": {
        "zh": "松开右键前暂缓拉栓",
        "desc": "开启后开枪按住右键可先观察弹道落点，松开右键再拉栓",
        "presets": [{"label": "开启", "value": True}, {"label": "关闭", "value": False}],
    },
    "IsSilenced": {
        "zh": "消音武器判定",
        "desc": "开启后开火触发消音效果并减少小地图暴露",
        "presets": [{"label": "消音", "value": True}, {"label": "非消音", "value": False}],
    },
    "MagazineCapacity": {
        "zh": "变种单弹匣容量",
        "desc": "仅覆盖此变种的单弹匣装弹量（例如压制型 97 发弹鼓）",
        "presets": [],
    },
    "NumberOfMagazines": {
        "zh": "变种备弹弹匣数",
        "desc": "仅覆盖此变种携带的备用弹匣数量",
        "presets": [],
    },
    "AmmoBagPickupDelayMultiplier": {
        "zh": "弹药箱补给耗时倍率",
        "desc": "在弹药箱旁补充此变种弹药的时间倍率（越小补得越快）",
        "presets": [{"label": "0.5x 快速", "value": 0.5}, {"label": "1.0x 默认", "value": 1.0}],
    },
    "MaxProjectileCount": {
        "zh": "场上最大同时弹体数",
        "desc": "允许同时飞行或存在的该弹体数量上限",
        "presets": [],
    },
    "NumberOfBulletsPerShell": {
        "zh": "单发弹丸数",
        "desc": "每次击发射出的弹丸数量（主要用于霰弹枪）",
        "presets": [],
    },
    "NumberOfBulletsPerShot": {
        "zh": "单次击发消耗弹数",
        "desc": "每次开火消耗的弹匣子弹数",
        "presets": [],
    },
    "InitialSpeed.z": {
        "zh": "变种弹体初速 (m/s)",
        "desc": "覆盖此变种的子弹出膛速度（越大弹道越平直）",
        "presets": [],
    },
}


def _friendly_variant_unlock_label(unlock_name: str | None, fallback_idx: int) -> str:
    if unlock_name:
        low = unlock_name.lower()
        leaf = unlock_name.rsplit("/", 1)[-1]
        for token, zh in _BF1_PACKAGE_ZH + (
            ("radiumsights", "镭射夜光瞄具"),
            ("radium", "镭射夜光瞄具"),
            ("cqbammo", "K 弹（穿甲弹）"),
            ("nopackage", "基础型（原厂 / 轻量 / 步兵）"),
            ("riflegl", "步枪榴弹挂载"),
            ("bayonet", "刺刀挂载"),
            ("bipod", "脚架挂载"),
            ("tankgewehr", "精英兵反坦克步枪基础配置"),
            ("villarperosa", "精英兵双管冲锋枪基础配置"),
            ("u_flaregun_elite", "精英信号枪"),
            ("u_flaregun_flash", "闪光信号枪"),
            ("u_ammopouch_cav", "骑兵弹药包"),
            ("u_raider", "战壕奇兵精英套件"),
            ("fieldkits/antitank", "精英兵种（坦克猎手/喷火兵）"),
        ):
            if token in low:
                return f"{zh} ({leaf})"
        return f"专属变种/配件 ({leaf})"
    return f"通用变种修饰器 #{fallback_idx}"


def inspect_weapon_variant_modifiers(
    raw_ebx: bytes,
    *,
    guid_to_name: dict[str, str] | None = None,
    claimed_ffd_out: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Group gameplay-relevant WeaponModifiers (Magazine/Firing/Misc/Projectile/etc.) by variant UnlockAsset.

    Also follows ``WeaponFiringDataModifier.WeaponFiring -> WeaponFiringData.PrimaryFire -> FiringFunctionData``
    so variant-exclusive firing profiles (e.g. M1907 SL Sweeper full-auto) appear directly under their variant
    instead of polluting the shared base-weapon parameter section.
    """
    try:
        ebx = parse_ebx(raw_ebx)
        classes, insts = walk_ebx_instances(ebx)
    except Exception:
        return []
    objs, body, arrays = ebx["objs"], ebx["body"], ebx["arrays"]
    gmap = guid_to_name or {}

    # Pre-index WeaponFiringData.PrimaryFire -> internal FiringFunctionData index
    wfd_primary_ffd: dict[int, int] = {}
    for w_idx, w_cidx, w_cname, w_fbase, _, _ in insts:
        if w_cname != "WeaponFiringData":
            continue
        for fn, ft, _, fdo in classes[w_cidx]["fields"]:
            if fn == "PrimaryFire" and ((ft >> 4) & 31) == 3:
                ptr = struct.unpack_from("<I", objs, w_fbase + fdo)[0]
                if ptr and not (ptr & 0x80000000):
                    ffd_i = ptr - 1
                    if 0 <= ffd_i < len(insts) and insts[ffd_i][2] == "FiringFunctionData":
                        wfd_primary_ffd[w_idx] = ffd_i
                break

    groups: list[dict[str, Any]] = []
    fallback_seq = 0
    for idx, cidx, cname, fbase, sz, is_exp in insts:
        if cname != "SoldierWeaponData":
            continue
        for fn, ft, fcls, fdo in classes[cidx]["fields"]:
            if fn != "WeaponModifierData" or ((ft >> 4) & 31) != 4:
                continue
            ai = struct.unpack_from("<I", objs, fbase + fdo)[0]
            if ai >= len(arrays):
                continue
            aoff, acnt, aci = arrays[ai]
            wmd_cls = classes[classes[aci]["fields"][0][2]]
            wmd_sz = wmd_cls["sz"]
            for j in range(acnt):
                eb = aoff + j * wmd_sz
                u_guid = ""
                mod_ai = None
                for wfn, wft, wfc, wfo in wmd_cls["fields"]:
                    if wfn == "UnlockAssetGuid":
                        u_guid = str(uuid.UUID(bytes_le=body[eb + wfo:eb + wfo + 16]))
                    elif wfn == "Modifiers":
                        mod_ai = struct.unpack_from("<I", body, eb + wfo)[0]
                if mod_ai is None or mod_ai >= len(arrays):
                    continue
                moff, mcnt, _ = arrays[mod_ai]
                mod_fields: list[dict[str, Any]] = []
                mod_kinds: list[str] = []
                for k in range(mcnt):
                    ptr = struct.unpack_from("<I", body, moff + k * 4)[0]
                    if not ptr or (ptr & 0x80000000):
                        continue
                    t_idx = ptr - 1
                    if not (0 <= t_idx < len(insts)):
                        continue
                    ti, tc, tname, tfbase, tsz, texp = insts[t_idx]
                    if tname not in _VARIANT_MODIFIER_CLASSES:
                        continue
                    kind_zh = _VARIANT_MODIFIER_CLASSES[tname]
                    if kind_zh not in mod_kinds:
                        mod_kinds.append(kind_zh)
                    tig = _ebx_inst_guid(ebx, classes, insts[t_idx])
                    tig_str = str(uuid.UUID(bytes_le=tig)) if tig else ""
                    for s in _walk_instance_scalars(ebx, classes, tc, tfbase):
                        if s["field_path"] in _SKIP_MODIFIER_BOILERPLATE_FIELDS:
                            continue
                        leaf_fp = s["field_path"].rsplit(".", 1)[-1]
                        meta = _VARIANT_FIELD_META.get(s["field_path"]) or _VARIANT_FIELD_META.get(leaf_fp) or _lookup_param_meta(s["field_path"]) or {}
                        mod_fields.append({
                            "inst_idx": t_idx,
                            "inst_guid": tig_str,
                            "class_name": tname,
                            "field_path": s["field_path"],
                            "ftype": s["ftype"],
                            "type_label": s["type_label"],
                            "value": s["value"],
                            "zh": meta.get("zh") or f"{kind_zh} · {s['field_path']}",
                            "desc": meta.get("desc") or f"仅在装备此变种/配件时生效（{tname}）",
                            "presets": list(meta.get("presets", [])),
                        })
                    # Follow WeaponFiringDataModifier.WeaponFiring -> WeaponFiringData.PrimaryFire -> FiringFunctionData
                    if tname == "WeaponFiringDataModifier":
                        for mfn, mft, _, mfdo in classes[tc]["fields"]:
                            if mfn == "WeaponFiring" and ((mft >> 4) & 31) == 3:
                                wfd_ptr = struct.unpack_from("<I", objs, tfbase + mfdo)[0]
                                if wfd_ptr and not (wfd_ptr & 0x80000000):
                                    wfd_i = wfd_ptr - 1
                                    ffd_i = wfd_primary_ffd.get(wfd_i)
                                    if ffd_i is not None:
                                        if claimed_ffd_out is not None:
                                            claimed_ffd_out.add(ffd_i)
                                        _, f_ci, f_cn, f_fb, _, _ = insts[ffd_i]
                                        f_ig = _ebx_inst_guid(ebx, classes, insts[ffd_i])
                                        f_ig_str = str(uuid.UUID(bytes_le=f_ig)) if f_ig else ""
                                        ffd_items: list[tuple[int, dict[str, Any]]] = []
                                        for fs in _walk_instance_scalars(ebx, classes, f_ci, f_fb):
                                            fmeta = _lookup_param_meta(fs["field_path"])
                                            if not fmeta or fmeta.get("category") == "optic_visual":
                                                continue
                                            ffd_items.append((
                                                int(fmeta.get("order", 999)),
                                                {
                                                    "inst_idx": ffd_i,
                                                    "inst_guid": f_ig_str,
                                                    "class_name": f_cn,
                                                    "field_path": fs["field_path"],
                                                    "ftype": fs["ftype"],
                                                    "type_label": fs["type_label"],
                                                    "value": fs["value"],
                                                    "zh": fmeta.get("zh") or fs["field_path"],
                                                    "desc": fmeta.get("desc") or "仅在装备此变种时生效的独立开火参数",
                                                    "presets": list(fmeta.get("presets", [])),
                                                },
                                            ))
                                        ffd_items.sort(key=lambda pair: pair[0])
                                        mod_fields.extend(item for _, item in ffd_items)
                                break
                if mod_fields:
                    # Skip DICE template no-op projectile modifier (e.g. u_riflegl_frag with only MaxCount == -1)
                    if len(mod_fields) == 1 and mod_fields[0]["field_path"] == "MaxCount" and mod_fields[0]["value"] == -1:
                        continue
                    unlock_name = gmap.get(u_guid)
                    # AI-only bot/campaign unlock modifiers (ai_unlock*) should NOT clutter player-facing Basic Tab
                    # (their FiringFunctionData is still recorded in claimed_ffd_out so it doesn't leak into shared base params,
                    # and remains accessible in Advanced Tab if needed)
                    if unlock_name and "ai_unlock" in unlock_name.lower():
                        continue
                    _disambiguate_field_labels(mod_fields)
                    if not unlock_name:
                        fallback_seq += 1
                    groups.append({
                        "unlock_guid": u_guid,
                        "unlock_name": unlock_name or "",
                        "variant_label": _friendly_variant_unlock_label(unlock_name, fallback_seq),
                        "modifier_kinds": mod_kinds,
                        "fields": mod_fields,
                    })
    # Put named variant packages first
    groups.sort(key=lambda g: (0 if g["unlock_name"] else 1, g["variant_label"].lower()))
    return groups


def _walk_instance_scalars(
    ebx: dict,
    classes: list[dict],
    cidx: int,
    base_off: int,
    *,
    prefix: str = "",
) -> list[dict[str, Any]]:
    """Walk all scalar fields of a class/struct instance with exact objs offsets."""
    objs = ebx["objs"]
    out: list[dict[str, Any]] = []
    visited_stack: set[tuple[int, int]] = set()

    def _rec(ci: int, base: int, pre: str) -> None:
        key = (ci, base)
        if key in visited_stack:
            return
        visited_stack.add(key)
        for fn, ft, fcls, fdo in classes[ci]["fields"]:
            kind = (ft >> 4) & 31
            off = base + fdo
            if kind == 0 and fn == "$":
                _rec(fcls, off, pre)
            elif kind == 2:  # ValueType struct
                _rec(fcls, off, f"{pre}{fn}.")
            elif kind in _SAFE_EDITABLE_FTYPES and kind in _SCALAR_STRUCT_FMT:
                _, width = _SCALAR_STRUCT_FMT[kind]
                if 0 <= off and off + width <= len(objs):
                    raw_val = objs[off:off + width]
                    val = EbxScalarCodec.decode(kind, raw_val)
                    if isinstance(val, float) and not math.isfinite(val):
                        continue
                    out.append({
                        "field_path": f"{pre}{fn}",
                        "ftype": kind,
                        "type_label": EbxScalarCodec.type_label(kind),
                        "offset": off,
                        "width": width,
                        "value": val,
                    })

    _rec(cidx, base_off, prefix)
    return out


def build_unlock_guid_map_from_reader(reader: FbmodReader) -> dict[str, str]:
    """Build a {guid_str: ebx_asset_name} map for UnlockAssets inside an .fbmod."""
    gmap: dict[str, str] = {}
    for rec in reader.records:
        if rec.get("kind") != "ebx":
            continue
        name = str(rec.get("name", ""))
        low = name.lower()
        if "/u_" not in low and "unlock" not in low and "zoom" not in low and "optic" not in low and "sight" not in low:
            continue
        try:
            raw = reader.read_unpacked(rec)
            if len(raw) < 48:
                continue
            fg = str(uuid.UUID(bytes_le=raw[28:44]))
            gmap[fg] = name
            ebx = parse_ebx(raw)
            classes, insts = walk_ebx_instances(ebx)
            if insts:
                ig = _ebx_inst_guid(ebx, classes, insts[0])
                if ig:
                    gmap[str(uuid.UUID(bytes_le=ig))] = name
        except Exception:
            continue
    return gmap


def _resolve_playable_weapon_instances(
    ebx: dict[str, Any],
    classes: list[dict[str, Any]],
    insts: list[tuple[int, int, str, int, int, bool]],
    *,
    reachable_guids: set[str] | None = None,
) -> dict[str, set[int]]:
    """Top-down instance ownership resolver for a weapon EBX.

    Traces SoldierWeaponData -> WeaponFiring (base) and WeaponModifierData (per-unlock modifiers)
    to identify:
      - ``base_ffds``: primary FiringFunctionData indices on the weapon itself
      - ``playable_ffds``: base_ffds + modifier-owned FFDs reachable by playable variants
      - ``unplayable_insts``: instance indices owned ONLY by unreachable / SP / AI modifiers,
        plus orphan or infinite-ammo (MagazineCapacity < 0) FiringFunctionData instances
      - ``bolt_action_ffds``: FiringFunctionData indices governed by BoltAction / single-shot cycle
    """
    objs, body, arrays = ebx["objs"], ebx["body"], ebx["arrays"]

    wfd_primary_ffd: dict[int, int] = {}
    for w_idx, w_cidx, w_cname, w_fbase, _, _ in insts:
        if w_cname != "WeaponFiringData":
            continue
        for fn, ft, _, fdo in classes[w_cidx]["fields"]:
            if fn == "PrimaryFire" and ((ft >> 4) & 31) == 3:
                ptr = struct.unpack_from("<I", objs, w_fbase + fdo)[0]
                if ptr and not (ptr & 0x80000000):
                    ffd_i = ptr - 1
                    if 0 <= ffd_i < len(insts) and insts[ffd_i][2] == "FiringFunctionData":
                        wfd_primary_ffd[w_idx] = ffd_i
                break

    def _is_guid_playable(u_guid: str) -> bool:
        if not u_guid:
            return True
        if reachable_guids is not None:
            return u_guid in reachable_guids
        known = _GLOBAL_KNOWN_UNLOCK_GUIDS.get(u_guid, "").lower()
        if known and any(tok in known for tok in ("sp_unlock", "sp_arditi", "ai_unlock")):
            return False
        return True

    base_ffds: set[int] = set()
    playable_mod_insts: set[int] = set()
    dead_mod_insts: set[int] = set()
    mod_ffd_playable: set[int] = set()
    mod_ffd_dead: set[int] = set()
    has_swd = False

    for idx, cidx, cname, fbase, _, _ in insts:
        if cname != "SoldierWeaponData":
            continue
        has_swd = True
        for fn, ft, _, fdo in classes[cidx]["fields"]:
            if fn == "WeaponFiring" and ((ft >> 4) & 31) == 3:
                ptr = struct.unpack_from("<I", objs, fbase + fdo)[0]
                if ptr and not (ptr & 0x80000000):
                    w_i = ptr - 1
                    if w_i in wfd_primary_ffd:
                        base_ffds.add(wfd_primary_ffd[w_i])
            elif fn == "WeaponModifierData" and ((ft >> 4) & 31) == 4:
                ai = struct.unpack_from("<I", objs, fbase + fdo)[0]
                if ai >= len(arrays):
                    continue
                aoff, acnt, aci = arrays[ai]
                wmd_cls = classes[classes[aci]["fields"][0][2]]
                wmd_sz = wmd_cls["sz"]
                for j in range(acnt):
                    eb = aoff + j * wmd_sz
                    u_guid = ""
                    mod_ai = None
                    for wfn, _, _, wfo in wmd_cls["fields"]:
                        if wfn == "UnlockAssetGuid":
                            u_guid = str(uuid.UUID(bytes_le=body[eb + wfo:eb + wfo + 16]))
                        elif wfn == "Modifiers":
                            mod_ai = struct.unpack_from("<I", body, eb + wfo)[0]
                    if mod_ai is None or mod_ai >= len(arrays):
                        continue
                    is_ok = _is_guid_playable(u_guid)
                    moff, mcnt, _ = arrays[mod_ai]
                    for k in range(mcnt):
                        ptr = struct.unpack_from("<I", body, moff + k * 4)[0]
                        if not ptr or (ptr & 0x80000000):
                            continue
                        t_idx = ptr - 1
                        if not (0 <= t_idx < len(insts)):
                            continue
                        (playable_mod_insts if is_ok else dead_mod_insts).add(t_idx)
                        _, tc, tname, tfbase, _, _ = insts[t_idx]
                        if tname == "WeaponFiringDataModifier":
                            for mfn, mft, _, mfdo in classes[tc]["fields"]:
                                if mfn == "WeaponFiring" and ((mft >> 4) & 31) == 3:
                                    wptr = struct.unpack_from("<I", objs, tfbase + mfdo)[0]
                                    if wptr and not (wptr & 0x80000000):
                                        w_i = wptr - 1
                                        if w_i in wfd_primary_ffd:
                                            (mod_ffd_playable if is_ok else mod_ffd_dead).add(wfd_primary_ffd[w_i])
                                    break
                        elif tname == "WeaponZoomLevelModifier":
                            for mfn, mft, _, mfdo in classes[tc]["fields"]:
                                if mfn == "ZoomLevelData" and ((mft >> 4) & 31) == 3:
                                    zptr = struct.unpack_from("<I", objs, tfbase + mfdo)[0]
                                    if zptr and not (zptr & 0x80000000):
                                        z_i = zptr - 1
                                        if 0 <= z_i < len(insts):
                                            (playable_mod_insts if is_ok else dead_mod_insts).add(z_i)
                                    break

    playable_ffds: set[int] = set(base_ffds) | mod_ffd_playable
    unplayable_insts: set[int] = (dead_mod_insts - playable_mod_insts) | (mod_ffd_dead - playable_ffds)
    bolt_action_ffds: set[int] = set()

    for idx, cidx, cname, fbase, _, _ in insts:
        if cname != "FiringFunctionData":
            continue
        fire_logic_type: int | None = None
        bolt_time: float = 0.0
        mag_cap: int | None = None
        for sc in _walk_instance_scalars(ebx, classes, cidx, fbase):
            fp = sc["field_path"]
            try:
                if fp == "FireLogic.FireLogicType":
                    fire_logic_type = int(sc["value"])
                elif fp == "FireLogic.BoltAction.BoltActionTime":
                    bolt_time = float(sc["value"])
                elif fp == "Ammo.MagazineCapacity":
                    mag_cap = int(sc["value"])
            except Exception:
                pass
        if (fire_logic_type == 1) or (mag_cap == 1 and bolt_time > 0.0):
            bolt_action_ffds.add(idx)
        if mag_cap is not None and mag_cap < 0:
            unplayable_insts.add(idx)
            playable_ffds.discard(idx)
        elif has_swd and base_ffds and idx not in playable_ffds:
            # Orphan FiringFunctionData not linked from base WeaponFiring or any playable modifier
            unplayable_insts.add(idx)

    return {
        "base_ffds": base_ffds,
        "playable_ffds": playable_ffds,
        "unplayable_insts": unplayable_insts,
        "bolt_action_ffds": bolt_action_ffds,
    }


def extract_weapon_rofs(
    raw_ebx: bytes,
    *,
    reachable_guids: set[str] | None = None,
) -> list[float]:
    """Extract effective firing RPMs from playable FiringFunctionData instances in a weapon EBX."""
    try:
        ebx = parse_ebx(raw_ebx)
        classes, insts = walk_ebx_instances(ebx)
    except Exception:
        return []
    reach_info = _resolve_playable_weapon_instances(ebx, classes, insts, reachable_guids=reachable_guids)
    unplayable = reach_info["unplayable_insts"]
    bolt_ffds = reach_info["bolt_action_ffds"]

    rofs: list[float] = []
    for idx, cidx, cname, fbase, sz, is_exp in insts:
        if cname != "FiringFunctionData" or idx in unplayable:
            continue
        raw_rof: float | None = None
        bolt_time: float = 0.0
        bolt_delay: float = 0.0
        for sc in _walk_instance_scalars(ebx, classes, cidx, fbase):
            fp = sc["field_path"]
            try:
                if fp == "FireLogic.RateOfFire":
                    raw_rof = float(sc["value"])
                elif fp == "FireLogic.BoltAction.BoltActionTime":
                    bolt_time = float(sc["value"])
                elif fp == "FireLogic.BoltAction.BoltActionDelay":
                    bolt_delay = float(sc["value"])
            except Exception:
                pass
        if raw_rof is None or raw_rof <= 0:
            continue
        if idx in bolt_ffds and (bolt_time + bolt_delay) > 0.0:
            cycle_sec = max(0.0, bolt_delay) + max(0.0, bolt_time) + (60.0 / raw_rof)
            eff_rof = 60.0 / cycle_sec if cycle_sec > 0.0 else raw_rof
            rofs.append(round(eff_rof, 1))
        else:
            rofs.append(round(raw_rof, 1))
    return rofs


def inspect_weapon_optic_slots(
    raw_ebx: bytes,
    *,
    base_raw_ebx: bytes | None = None,
    guid_to_name: dict[str, str] | None = None,
    merged_rof: float | None = None,
) -> list[dict[str, Any]]:
    """Inspect a weapon EBX and group all WeaponZoomLevelData by optic slot (ADS + Hip)."""
    try:
        ebx = parse_ebx(raw_ebx)
        classes, insts = walk_ebx_instances(ebx)
    except Exception:
        return []

    objs = ebx["objs"]
    body = ebx["body"]
    arrays = ebx["arrays"]
    gmap = guid_to_name or {}

    # Optional base EBX map for base_value comparisons: keyed by inst_guid or inst_idx
    base_zld_by_guid: dict[str, dict[str, Any]] = {}
    base_zld_by_idx: dict[int, dict[str, Any]] = {}
    if base_raw_ebx:
        try:
            b_ebx = parse_ebx(base_raw_ebx)
            b_classes, b_insts = walk_ebx_instances(b_ebx)
            for b_idx, b_cidx, b_cname, b_fbase, b_sz, b_exp in b_insts:
                if b_cname != "WeaponZoomLevelData":
                    continue
                b_sc = {s["field_path"]: s["value"] for s in _walk_instance_scalars(b_ebx, b_classes, b_cidx, b_fbase)}
                base_zld_by_idx[b_idx] = b_sc
                bg = _ebx_inst_guid(b_ebx, b_classes, (b_idx, b_cidx, b_cname, b_fbase, b_sz, b_exp))
                if bg:
                    base_zld_by_guid[str(uuid.UUID(bytes_le=bg))] = b_sc
        except Exception:
            pass

    def _build_zld_block(z_idx: int) -> dict[str, Any] | None:
        if not (0 <= z_idx < len(insts)):
            return None
        idx, cidx, cname, fbase, sz, is_exp = insts[z_idx]
        if cname != "WeaponZoomLevelData":
            return None
        ig = _ebx_inst_guid(ebx, classes, insts[z_idx])
        ig_str = str(uuid.UUID(bytes_le=ig)) if ig else ""
        scalars = _walk_instance_scalars(ebx, classes, cidx, fbase)
        sc_map = {s["field_path"]: s for s in scalars}
        b_map = base_zld_by_guid.get(ig_str) or base_zld_by_idx.get(z_idx) or {}

        render_fov = sc_map.get("RenderFov", {}).get("value")
        fields_out: list[dict[str, Any]] = []
        for fpath in OPTIC_ZLD_FIELDS:
            s = sc_map.get(fpath)
            if s is None:
                continue
            meta = _lookup_param_meta(fpath) or {}
            recommend_hint = ""
            if (
                fpath == "AnimationSettings.ShakeAmount"
                and merged_rof is not None
                and merged_rof >= 600
                and isinstance(s["value"], (int, float))
                and float(s["value"]) >= 0.85
            ):
                recommend_hint = "高射速建议压低至 0.5"
            fields_out.append({
                "inst_idx": z_idx,
                "inst_guid": ig_str,
                "class_name": "WeaponZoomLevelData",
                "field_path": fpath,
                "ftype": s["ftype"],
                "type_label": s["type_label"],
                "value": s["value"],
                "base_value": b_map.get(fpath),
                "zh": meta.get("zh", fpath),
                "desc": meta.get("desc", ""),
                "presets": list(meta.get("presets", [])),
                "recommend_hint": recommend_hint,
            })
        return {
            "inst_idx": z_idx,
            "inst_guid": ig_str,
            "render_fov": render_fov,
            "fields": fields_out,
        }

    # Parse WeaponZoomLevelModifier instances: zlm_idx -> (zoom_level_index, zld_idx)
    zlm_map: dict[int, tuple[int, int]] = {}
    for idx, cidx, cname, fbase, sz, is_exp in insts:
        if cname != "WeaponZoomLevelModifier":
            continue
        z_level_idx = 1
        zld_idx = -1
        for fn, ft, fcls, fdo in classes[cidx]["fields"]:
            kind = (ft >> 4) & 31
            off = fbase + fdo
            if fn == "ZoomLevelIndex" and kind in (FTYPE_INT32, FTYPE_UINT32):
                z_level_idx = struct.unpack_from("<i", objs, off)[0]
            elif fn == "WeaponZoomLevel" and kind == 3:  # PointerRef
                ptr = struct.unpack_from("<I", objs, off)[0]
                if ptr and not (ptr & 0x80000000):
                    zld_idx = ptr - 1
        if 0 <= zld_idx < len(insts) and insts[zld_idx][2] == "WeaponZoomLevelData":
            zlm_map[idx] = (z_level_idx, zld_idx)

    slots: list[dict[str, Any]] = []
    seen_zld_indices: set[int] = set()

    # 1. Default ZoomLevels from SoldierWeaponData
    default_hip = None
    default_ads = None
    wmd_slots: list[tuple[str, str | None, list[tuple[int, int]]]] = []

    for idx, cidx, cname, fbase, sz, is_exp in insts:
        if cname != "SoldierWeaponData":
            continue
        for fn, ft, fcls, fdo in classes[cidx]["fields"]:
            kind = (ft >> 4) & 31
            off = fbase + fdo
            if fn == "ZoomLevels" and kind == 4:  # Array
                ai = struct.unpack_from("<I", objs, off)[0]
                if ai < len(arrays):
                    aoff, acnt, _ = arrays[ai]
                    for j in range(acnt):
                        ptr = struct.unpack_from("<I", body, aoff + j * 4)[0]
                        if ptr and not (ptr & 0x80000000):
                            z_idx = ptr - 1
                            blk = _build_zld_block(z_idx)
                            if blk is None:
                                continue
                            seen_zld_indices.add(z_idx)
                            rfov = blk.get("render_fov")
                            if j == 0 or (isinstance(rfov, (int, float)) and rfov >= 50):
                                if default_hip is None:
                                    default_hip = blk
                            else:
                                if default_ads is None:
                                    default_ads = blk
            elif fn == "WeaponModifierData" and kind == 4:  # Array of structs
                ai = struct.unpack_from("<I", objs, off)[0]
                if ai < len(arrays):
                    aoff, acnt, aci = arrays[ai]
                    elem_f = classes[aci]["fields"][0]
                    wmd_cls = classes[elem_f[2]]
                    wmd_sz = wmd_cls["sz"]
                    for j in range(acnt):
                        eb = aoff + j * wmd_sz
                        u_guid = ""
                        mod_ai = None
                        for wfn, wft, wfc, wfo in wmd_cls["fields"]:
                            if wfn == "UnlockAssetGuid":
                                u_guid = str(uuid.UUID(bytes_le=body[eb + wfo:eb + wfo + 16]))
                            elif wfn == "Modifiers":
                                mod_ai = struct.unpack_from("<I", body, eb + wfo)[0]
                        if mod_ai is not None and mod_ai < len(arrays):
                            moff, mcnt, _ = arrays[mod_ai]
                            found_zlms: list[tuple[int, int]] = []
                            for k in range(mcnt):
                                ptr = struct.unpack_from("<I", body, moff + k * 4)[0]
                                if ptr and not (ptr & 0x80000000):
                                    t_idx = ptr - 1
                                    if t_idx in zlm_map:
                                        found_zlms.append(zlm_map[t_idx])
                            if found_zlms:
                                wmd_slots.append((u_guid, gmap.get(u_guid), found_zlms))

    # Build named/mod optic slots FIRST (put BFV Reflex / named custom optics at top!)
    # When SoldierWeaponData.WeaponModifierData has duplicate entries for the same UnlockAssetGuid,
    # Frostbite applies them in order so the LAST entry wins; keep the last entry per unlock GUID.
    dedup_wmd_slots: list[tuple[str, str | None, list[tuple[int, int]]]] = []
    last_idx_by_guid: dict[str, int] = {}
    for u_guid, unlock_name, zlm_pairs in wmd_slots:
        if u_guid and u_guid in last_idx_by_guid:
            dedup_wmd_slots[last_idx_by_guid[u_guid]] = (u_guid, unlock_name, zlm_pairs)
        else:
            if u_guid:
                last_idx_by_guid[u_guid] = len(dedup_wmd_slots)
            dedup_wmd_slots.append((u_guid, unlock_name, zlm_pairs))

    named_slots: list[dict[str, Any]] = []
    other_wmd_slots: list[dict[str, Any]] = []
    seen_slot_keys: set[tuple[str, int | None, int | None]] = set()
    slot_counter = 0
    for u_guid, unlock_name, zlm_pairs in dedup_wmd_slots:
        slot_hip = None
        slot_ads = None
        for zl_index, z_idx in zlm_pairs:
            blk = _build_zld_block(z_idx)
            if blk is None:
                continue
            seen_zld_indices.add(z_idx)
            rfov = blk.get("render_fov")
            if zl_index == 0 or (isinstance(rfov, (int, float)) and rfov >= 50):
                slot_hip = blk
            else:
                slot_ads = blk
        if slot_ads is None and slot_hip is None:
            continue
        dedup_key = (
            u_guid,
            slot_ads["inst_idx"] if slot_ads else None,
            slot_hip["inst_idx"] if slot_hip else None,
        )
        if dedup_key in seen_slot_keys:
            continue
        seen_slot_keys.add(dedup_key)
        slot_counter += 1
        rfov_hint = slot_ads.get("render_fov") if slot_ads else (slot_hip.get("render_fov") if slot_hip else None)
        label = _friendly_optic_slot_name(unlock_name, rfov_hint, slot_counter)
        slot_obj = {
            "slot_id": f"wmd_{u_guid[:8]}",
            "slot_label": label,
            "unlock_guid": u_guid,
            "unlock_asset": unlock_name or "",
            "is_custom_optic": bool(unlock_name),
            "ads": slot_ads,
            "hip": slot_hip,
        }
        if unlock_name:
            named_slots.append(slot_obj)
        else:
            other_wmd_slots.append(slot_obj)

    # Order: custom/named optics first -> default iron sight -> other vanilla magnification slots
    slots.extend(named_slots)
    if default_ads is not None or default_hip is not None:
        slots.append({
            "slot_id": "default",
            "slot_label": "金属瞄具（基础默认开镜）",
            "unlock_guid": "",
            "unlock_asset": "",
            "is_custom_optic": False,
            "ads": default_ads,
            "hip": default_hip,
        })
    slots.extend(other_wmd_slots)

    # Fallback: any remaining unreferenced WeaponZoomLevelData instances
    for idx, cidx, cname, fbase, sz, is_exp in insts:
        if cname == "WeaponZoomLevelData" and idx not in seen_zld_indices:
            blk = _build_zld_block(idx)
            if blk is None:
                continue
            rfov = blk.get("render_fov")
            is_hip = isinstance(rfov, (int, float)) and rfov >= 50
            slots.append({
                "slot_id": f"zld_{idx}",
                "slot_label": f"独立缩放配置 #{idx}" + (f" (RenderFov={rfov:g})" if rfov is not None else ""),
                "unlock_guid": "",
                "unlock_asset": "",
                "is_custom_optic": False,
                "ads": None if is_hip else blk,
                "hip": blk if is_hip else None,
            })

    return slots


def detect_rof_changed_weapon(
    asset_name: str,
    merged_raw: bytes,
    base_raw: bytes | None,
    *,
    guid_to_name: dict[str, str] | None = None,
    is_standalone_new: bool = False,
) -> dict[str, Any] | None:
    """Return a tuning suggestion dict if a weapon's RateOfFire differs from base_raw."""
    if not base_raw:
        return None
    base_rofs = extract_weapon_rofs(base_raw)
    merged_rofs = extract_weapon_rofs(merged_raw)
    if not base_rofs or not merged_rofs:
        return None

    # Compare primary / max ROF and sorted multiset of ROFs (Frosty Editor reorders EBX
    # FiringFunctionData instances on save, so unsorted zip() causes false positives).
    changed = False
    base_main = max(base_rofs)
    merged_main = max(merged_rofs)
    if abs(merged_main - base_main) > 0.05:
        changed = True
    else:
        for b, m in zip(sorted(base_rofs, reverse=True), sorted(merged_rofs, reverse=True)):
            if abs(m - b) > 0.05:
                changed = True
                base_main, merged_main = b, m
                break
    if not changed:
        return None

    slots = inspect_weapon_optic_slots(
        merged_raw,
        base_raw_ebx=base_raw,
        guid_to_name=guid_to_name,
        merged_rof=merged_main,
    )
    if not slots:
        return None

    needs_shake_attention = merged_main >= 600 and any(
        any(
            f["field_path"] == "AnimationSettings.ShakeAmount"
            and isinstance(f["value"], (int, float))
            and float(f["value"]) >= 0.85
            for f in (s.get("ads") or {}).get("fields", [])
        )
        for s in slots
    )
    return {
        "asset": asset_name,
        "weapon_label": _friendly_weapon_name(asset_name),
        "base_rof": base_main,
        "merged_rof": merged_main,
        "is_standalone_new": is_standalone_new,
        "needs_shake_attention": needs_shake_attention,
        "slots": slots,
    }


_SKIP_TOP_DIRS = {
    "sound", "audio", "fx", "vfx", "ui", "animations", "anim", "characters",
    "props", "objects", "textures", "meshes", "materials", "shaders", "lighting",
    "environments", "debris", "destruction", "persistence", "awards", "dogtags",
    "codex", "battlepacks", "cinematics", "localization", "voice", "music",
    "foliage", "water", "sky", "weather", "decals", "particles", "sp", "campaign",
    "frontend", "menus", "credits", "tutorials", "network", "ai", "ant",
}

_SKIP_PATH_FRAGMENTS = (
    "/sound/", "/audio/", "/fx/", "/vfx/", "/ui/", "/animations/", "/anim/",
    "/meshes/", "/mesh/", "/textures/", "/materials/", "/shaders/", "/lighting/",
    "/props/", "/objects/", "/terrain/", "/debris/", "/destruction/",
    "/cinematics/", "/localization/", "/codex/", "/dogtags/", "/awards/",
    "/persistence/", "/voice/", "/music/", "/vo/", "/icons/", "/thumbnails/",
    "/sublevels/", "/prefabs/", "/foliage/", "/water/", "/sky/", "/weather/",
    "/decals/", "/particles/", "/emitters/", "/skins/", "/visuals/",
    "/customization/", "/unlocks/", "/attachments/", "/reticles/", "/materials_",
    "/blueprint/", "/blueprints/", "/cameras/", "/camera/", "/sp/",
    "/bundling/", "/silencer/", "/bipod/", "/bayonet/", "/optics/",
    "/sights/", "/scopes/", "/camos/", "/networkregistry/", "/shared/",
    "/common/textures/", "/common/meshes/", "/common/materials/",
    "/artassets/", "/characters/", "/gameplay/input/", "/blueprintbundles/",
)

_SKIP_STEM_PREFIXES = (
    "t_", "m_", "u_", "v_", "s_", "fx_", "vfx_", "bp_", "ant_",
    "cam_", "ui_", "hud_", "mat_", "tex_", "mesh_", "sk_", "sm_",
)

_SKIP_STEM_SUFFIXES = (
    "_mesh", "_blueprint", "_bp", "_ant", "_anim", "_sound", "_sfx", "_vo",
    "_fx", "_vfx", "_material", "_mat", "_texture", "_tex", "_icon", "_ui",
    "_skin", "_visual", "_camo", "_1p", "_3p", "_lod", "_physics", "_ragdoll",
    "_skeleton", "_rig", "_pose", "_desc", "_unlock", "_customization",
    "_schematic", "_logic", "_camera", "_hud", "_reticle", "_scope_mesh",
    "_cs", "_nrm", "_norm", "_diff", "_spec", "_msk", "_mask", "_ao",
    "_rough", "_metal", "_emissive", "_alpha", "_detail", "_tile",
    "_win32", "_networkregistry", "_bundle", "_part", "_attachment", "_preview", "_shader", "_wire",
)


def _describe_asset_role(asset_name: str, category: str) -> str:
    """Return a concise 1-line Simplified Chinese explanation of what this item controls in-game."""
    low = asset_name.lower().replace("\\", "/")
    leaf = low.rsplit("/", 1)[-1]
    if leaf.startswith("ve_isdof") or "isdof" in leaf:
        return "视觉效果：机械瞄具开镜景深虚化与焦距（不含射速/伤害，高级模式可调）"
    if leaf.startswith("ve_dof") or leaf.startswith("ve_"):
        return "视觉效果：倍镜开镜景深虚化与环境滤镜（不含射速/伤害，高级模式可调）"
    if "gunsway" in leaf or "sway" in leaf:
        return "可调：首发/垂直/水平后坐力、开镜与腰射扩散"
    if "explosion" in leaf:
        return "可调：爆炸伤害、杀伤半径、内外圈衰减与冲击波"
    if "projectile" in leaf or "bullet" in leaf or "shell" in leaf or "rocket" in leaf or "/bullets/" in ("/" + low.strip("/") + "/"):
        carrier_zh_tw, _ = _detect_carrier_qualifier(leaf)
        carrier_cn = to_zh_cn(carrier_zh_tw) if carrier_zh_tw else ""
        if "mine" in leaf:
            if carrier_cn:
                return f"可调：{carrier_cn}投放地雷的落地实体、触发与伤害（不影响步兵地雷）"
            return "可调：步兵手放地雷的落地实体、触发与爆炸关联"
        if "grenade" in leaf:
            if carrier_cn:
                return f"可调：{carrier_cn}抛出手榴弹的抛物线、引信与伤害（不影响步兵手榴弹）"
            return "可调：步兵手扔手榴弹的抛物线、引信与伤害"
        if carrier_cn:
            return f"可调：{carrier_cn}专用弹体的初速、下坠与伤害"
        return "可调：弹体初速、飞行下坠与单发命中伤害"
    if leaf.startswith("zl_") or "/zooms/zl_" in low:
        return "可调：独立倍镜缩放档位的开镜视野 (FOV)、晃动幅度与镜头偏移"
    if leaf.startswith("aim_") or "/zooms/aim_" in low:
        return "可调：独立瞄准档位的视角过渡与镜头参数"
    if "bipod_mod" in leaf:
        return "可调：架设脚架时的后坐力与扩散减免修正"
    if "multiunlock" in leaf:
        return "配置结构：武器变体与配件/瞄具槽位的解锁绑定（不含常规数值）"
    if leaf.endswith("_proxy") or "_proxy_" in leaf:
        return "配置结构：武器 1P/3P 挂载代理引用（不含常规数值）"
    if "hguard" in leaf or leaf.endswith("_pivot"):
        return "配置结构：武器护木/弹匣挂点组件位置（不含常规数值）"
    if "firing" in leaf:
        return "可调：射速 (RPM)、开火模式、弹匣与备弹数量"
    if category == "weapons":
        return "可调：各瞄具槽位开镜/腰射晃动与视角、射速、弹匣与备弹"
    if category == "gadgets":
        if leaf.startswith("persistentammo_") or "persistentammo" in leaf:
            return "可调：迫击炮收起/重架时的跨次部署弹药留存与自动补满冷却"
        if leaf.startswith("indirectfire_") or "indirectfire" in leaf:
            return "可调：曲射火控俯瞰视角与抛物线落点参数"
        if leaf.endswith("_deployed"):
            return "可调：架设后实体的血量、装填/射速、射界与开火配置"
        if leaf.endswith("_tripwire"):
            return "可调：绊线拉发实体的触发与引爆判定"
        if leaf == "mortar" or leaf.startswith("mortar_"):
            return "可调：手持部署的携带数量与重新架设冷却（开火参数见“架设实体”）"
        if any(k in low for k in ("grenade", "dynamite", "mine", "limpet", "tripwire", "mortar", "c4", "tnt")):
            return "可调：携带数量、引信/冷却时间、爆炸伤害与半径"
        if any(k in low for k in ("med", "ammo", "syringe", "repair", "flare", "periscope")):
            return "可调：携带数量、补给/冷却间隔与生效范围"
        return "可调：配备数量、冷却时间与使用效能"
    if category == "maps_vehicles":
        if "/levels/" in ("/" + low.strip("/") + "/"):
            return "可调：地图对局规则、载具/精英刷新与兵力配置"
        return "可调：载具血量、机动手感、武器射速与弹药"
    return "点击查看此资产内的可调数值"


def _describe_asset_role_en(asset_name: str, category: str) -> str:
    """Return a concise 1-line English explanation of what this item controls in-game."""
    low = asset_name.lower().replace("\\", "/")
    leaf = low.rsplit("/", 1)[-1]
    if leaf.startswith("ve_isdof") or "isdof" in leaf:
        return "Visual: Iron sight depth-of-field blur & focus (no RPM/damage; Advanced mode)"
    if leaf.startswith("ve_dof") or leaf.startswith("ve_"):
        return "Visual: Scope depth-of-field & environment filter (no RPM/damage; Advanced mode)"
    if "gunsway" in leaf or "sway" in leaf:
        return "Tunable: First-shot / vertical / horizontal recoil, ADS & hipfire spread"
    if "explosion" in leaf:
        return "Tunable: Blast damage, inner/outer radius, falloff & shockwave"
    if "projectile" in leaf or "bullet" in leaf or "shell" in leaf or "rocket" in leaf or "/bullets/" in ("/" + low.strip("/") + "/"):
        return "Tunable: Muzzle velocity, bullet drop & single-hit damage"
    if leaf.startswith("zl_") or "/zooms/zl_" in low:
        return "Tunable: Standalone zoom level FOV, sway & camera offset"
    if leaf.startswith("aim_") or "/zooms/aim_" in low:
        return "Tunable: Standalone aiming zoom transition & camera settings"
    if "bipod_mod" in leaf:
        return "Tunable: Deployed bipod recoil & spread reduction modifier"
    if "multiunlock" in leaf:
        return "Structure: Variant & attachment/optic unlock bindings (no standard tuning)"
    if leaf.endswith("_proxy") or "_proxy_" in leaf:
        return "Structure: 1P/3P weapon mount proxy reference (no standard tuning)"
    if "hguard" in leaf or leaf.endswith("_pivot"):
        return "Structure: Handguard / magazine pivot component (no standard tuning)"
    if "firing" in leaf:
        return "Tunable: Fire rate (RPM), fire mode, magazine & reserve ammo"
    if category == "weapons":
        return "Tunable: Optic sway/FOV per slot, fire rate (RPM), magazine & ammo"
    if category == "gadgets":
        if any(k in low for k in ("grenade", "dynamite", "mine", "limpet", "tripwire", "mortar", "c4", "tnt")):
            return "Tunable: Carry count, fuse/cooldown, blast damage & radius"
        if any(k in low for k in ("med", "ammo", "syringe", "repair", "flare", "periscope")):
            return "Tunable: Carry count, resupply/cooldown interval & effect radius"
        return "Tunable: Gadget count, cooldown & effectiveness"
    if category == "maps_vehicles":
        if "/levels/" in ("/" + low.strip("/") + "/"):
            return "Tunable: Map rules, vehicle/elite spawns & ticket settings"
        return "Tunable: Vehicle health, handling, weapon RPM & ammo"
    return "Click to inspect tunable values in this asset"


_SKIP_AI_AND_NOISE_TOKENS = (
    "ai_", "_ai", "/ai/", "aiweapon", "aidata", "_fog", "_sp_", "/sp/",
    "singleplayer", "tutorial", "debug", "test_", "_test", "noisetest", "srm_", "proto", "dummy",
    "bot_", "template", "generic_", "default_", "base_", "unarmed",
    "piercearrow", "wreck", "destroyed", "cockpit", "shellcasing",
    "_magazine", "_bolt", "_barrel", "_muzzle",
    "_clip", "_reload", "_eject", "_holster", "_sling",
    "_receiver", "_trigger", "_grip", "_handguard",
    "_rail", "_mount", "_prop", "_wheel", "_track", "_door", "_hatch",
    "_wing", "_propeller", "_collision", "_state", "_camera",
    # Substring tokens so *_customization_emag / *_blueprint_* / *_mesh_* / *_unlock_* are always filtered!
    "customization", "_blueprint", "blueprint_", "_unlock", "unlock_",
    "_visual", "visual_", "_skin", "skin_", "_camo", "camo_",
    "_mesh", "mesh_", "_material", "material_", "_texture", "texture_",
    "_sound", "_sfx", "_anim", "_ant_", "_1p_", "_3p_", "_lod",
    "_physics", "_ragdoll", "_skeleton", "_schematic", "_logic",
    "_reticle", "_hud", "_icon", "_part_", "_attachment",
    "_silencer", "_buckhorn", "_radium", "_lattey", "_reflex",
    "_float_lense", "_iron_", "_aa_sight",
    # Non-tunable unlock/pickup/variation/widget/mesh-pivot/VFX noise across all categories
    "_multiunlock", "_pickup", "_proxypickup", "_objectvariations", "_areawidget",
    "npxasset", "weathering", "_pivot", "longhguard", "_hguard", "_deployed_",
    "_arc_", "_graph", "_exhaust", "_departure", "_impact", "speedmodifier",
    # Audio / VFX / non-combat preview & dummy stems commonly added by vanilla & custom mods
    "_hit_dust", "_hit_flame", "_hit_sparks", "_flyby", "_rpm_", "_backfire",
    "_ignition", "_preview", "preview_", "_ghost", "ghost_", "_dummy", "_fake",
    "_placeholder", "_muzzleflash", "_decal", "_casing", "_shader", "shader_",
    "/effects/", "/sounds/",
)

_VEHICLE_KEYWORDS = (
    "/vehicles/", "vehicle", "tank", "landship", "markv", "a7v", "ft17",
    "stchamond", "putilov", "artillerytruck", "airplane", "bomber",
    "fighter", "attackplane", "behemoth", "zeppelin", "airship",
    "armoredtrain", "dreadnought", "char2c", "torpedoboat", "destroyer",
    "horse", "cavalry", "armoredcar", "scoutcar", "motorcycle",
    "stationary", "fieldgun", "aa_gun", "turret",
)


def _is_experience_tunable_asset(asset_name: str, category: str, *, is_from_mod: bool = False) -> bool:
    """Keep only real player-facing gameplay assets (no AI/SP/mesh/sound/component noise)."""
    if category == "other":
        return False
    low = asset_name.lower().replace("\\", "/")
    padded = "/" + low.strip("/") + "/"
    if any(frag in padded for frag in _SKIP_PATH_FRAGMENTS):
        return False
    if any(tok in padded for tok in _SKIP_AI_AND_NOISE_TOKENS):
        return False
    stem = low.rsplit("/", 1)[-1]
    if any(stem.startswith(pre) for pre in _SKIP_STEM_PREFIXES):
        return False
    if any(stem.endswith(suf) for suf in _SKIP_STEM_SUFFIXES):
        return False
    if "networkregistry" in stem or "meshvariation" in stem or "bundling" in padded:
        return False
    if category == "weapons":
        # Skip top-level elite fieldkit container EBX (e.g. gameplay/weapons/fieldkits/sentry, not sub-folder weapons)
        if re.search(r"/weapons/fieldkits/[^/]+$", low):
            return False
    # For maps/vehicles, skip standalone visual environment DoF files and keep only real vehicle/gamemode configs
    if category == "maps_vehicles":
        if stem.startswith("ve_") or "/vehiclespawnerprefabs/" in padded or "/weapons/fieldkits/" in padded:
            return False
        if "/levels/" in padded:
            if not any(k in low for k in ("gamemode", "spawner", "conquest", "operations", "rush", "domination", "tdm", "behemoth")):
                return False
    # For vanilla game base files, require a recognized BF1 Traditional Chinese player item
    # so the list stays clean (~hundreds of real items instead of 8,000+ obscure internal files)
    if not is_from_mod and not _match_bf1_zh_item(asset_name):
        return False
    return True


def _classify_ebx_category(asset_name: str) -> str:
    low = asset_name.lower().replace("\\", "/")
    padded = "/" + low.strip("/") + "/"
    # 0. Tanker/pilot personal weapons & cavalry rifles under gameplay/weapons/ belong to weapons (not vehicles!)
    if "/weapons/vehiclekits/" in padded or "/weapons/singleaction/" in padded:
        return "weapons"
    # 1. Vehicles & Maps FIRST (so tank/plane/fieldgun weapons don't get misfiled as infantry weapons!)
    if "/levels/" in padded or any(k in padded for k in _VEHICLE_KEYWORDS):
        # Exception: anti-tank infantry weapons/gadgets belong to gadgets or weapons
        if not any(k in low for k in ("atgrenade", "antitankgrenade", "atmine", "antitankmine", "atrocket", "tankgewehr", "lightatgrenade")):
            return "maps_vehicles"
    # 2. Gadgets, Grenades & Explosions
    if any(k in padded for k in ("/gadgets/", "/grenades/", "/explosions/", "explosion", "gadget", "dynamite", "atmine", "antitankmine", "atgrenade", "atrocket", "rocketgun", "syringe", "medkit", "medicalcrate", "medicalpouch", "ammobag", "ammocrate", "ammopouch", "flare", "mortar", "tripwire", "limpet", "crossbow", "riflegrenade", "kbullet", "repairtool", "periscope", "sniperdecoy", "snipershield")):
        return "gadgets"
    # 3. Infantry Weapons & GunSway
    if any(k in padded for k in ("/weapons/", "/weapon/", "_gunsway", "/semiauto/", "/assault/", "/smg/", "/lmg/", "/sniper/", "/shotgun/", "/sidearm/", "/pistols/", "/rifles/")):
        return "weapons"
    return "other"


def list_tunable_assets_in_fbmod(mod_path: str | Path) -> dict[str, Any]:
    """Scan an .fbmod and return all EBX assets categorized for the Parameter Workshop."""
    p = Path(mod_path)
    rdr = FbmodReader(str(p))
    items: list[dict[str, Any]] = []
    counts = {"weapons": 0, "gadgets": 0, "maps_vehicles": 0, "other": 0}
    for rec in rdr.records:
        if rec.get("kind") != "ebx":
            continue
        name = str(rec.get("name", ""))
        cat = _classify_ebx_category(name)
        counts[cat] += 1
        items.append({
            "asset": name,
            "label": _friendly_weapon_name(name),
            "category": cat,
            "size": int(rec.get("size", 0)),
        })
    # Sort weapons/gadgets/maps cleanly
    cat_order = {"weapons": 0, "gadgets": 1, "maps_vehicles": 2, "other": 3}
    items.sort(key=lambda x: (cat_order.get(x["category"], 9), x["asset"].lower()))
    return {
        "mod_path": str(p),
        "mod_name": p.name,
        "mod_title": (rdr.details.get("title") if isinstance(rdr.details, dict) else "") or p.stem,
        "counts": counts,
        "total_ebx": len(items),
        "items": items,
    }


_SKIP_RECOMMENDED_CLASSES = {
    "PointOfInterestComponentData",
    "EmitterEntityData",
    "EffectComponentData",
    "SoundComponentData",
    "LightComponentData",
    "VisualEnvironmentComponentData",
    "LensFlareEntityData",
    "CameraTrackData",
}

_REC_INST_CLASS_LABEL: dict[str, str] = {
    "VeniceExplosionEntityData": "爆炸配置",
    "ExplosionEntityData": "爆炸配置",
    "FiringFunctionData": "开火配置",
    "BulletEntityData": "弹体配置",
    "MissileEntityData": "导弹配置",
    "GrenadeEntityData": "手榴弹配置",
    "VehicleEntityData": "载具配置",
    "ChassisComponentData": "底盘配置",
    "EngineComponentData": "引擎配置",
}


_STRUCT_CONTEXT_ZH: dict[str, str] = {
    "StandDispersion": "站姿",
    "CrouchDispersion": "蹲姿",
    "ProneDispersion": "趴姿",
    "JumpDispersion": "跳跃",
    "Stand": "站姿",
    "Crouch": "蹲姿",
    "Prone": "趴姿",
    "NoZoom": "腰射",
    "Zoom": "开镜",
    "BaseValue": "静止",
    "Moving": "移动",
    "Jumping": "跳跃",
    "Sprinting": "冲刺",
    "Supported": "架枪",
    "Bipod": "脚架",
    "FrontHealthZone": "正面装甲",
    "RearHealthZone": "尾部装甲",
    "LeftHealthZone": "左侧装甲",
    "RightHealthZone": "右侧装甲",
    "TopHealthZone": "顶部装甲",
    "BottomHealthZone": "底部装甲",
    "TurretHealthZone": "炮塔装甲",
    "EngineHealthZone": "引擎部位",
    "TrackHealthZone": "履带部位",
    "LeftTrackHealthZone": "左履带",
    "RightTrackHealthZone": "右履带",
    "WingHealthZone": "机翼部位",
    "LeftWingHealthZone": "左机翼",
    "RightWingHealthZone": "右机翼",
    "TailHealthZone": "尾翼部位",
    "Shot": "发射阶段",
    "FireLogic": "开火逻辑",
    "Ammo": "弹药",
    "OverHeat": "过热",
    "PrimaryFire": "主开火",
    "SecondaryFire": "副开火",
}

_SKIP_CONTEXT_SEGMENTS = {"WeaponDispersion", "Recoil", "GunSway", "Modifier", "Settings", "Data"}


def _describe_struct_context(field_path: str) -> str:
    """Translate parent struct segments of a field_path into a concise Chinese scope label."""
    parts = [p for p in (field_path or "").split(".") if p]
    if len(parts) <= 1:
        return ""
    parent_parts = parts[:-1]
    labels: list[str] = []
    for seg in parent_parts:
        if seg in _STRUCT_CONTEXT_ZH:
            zh = _STRUCT_CONTEXT_ZH[seg]
            if zh not in labels:
                labels.append(zh)
        elif seg in _SKIP_CONTEXT_SEGMENTS:
            continue
    if labels:
        return " · ".join(labels)
    # Fallback: keep non-trivial parent segment names
    clean = [s for s in parent_parts if s not in _SKIP_CONTEXT_SEGMENTS]
    return ".".join(clean) if clean else ".".join(parent_parts)


def _disambiguate_field_labels(fields: list[dict[str, Any]]) -> None:
    """Guarantee that no two rows in a field list share the exact same visible (zh, inst_tag) label."""
    if len(fields) <= 1:
        return
    # Step 1: Detect duplicate field_paths across different instances (e.g. 2-3 VeniceExplosionEntityData)
    fp_insts: dict[str, list[int]] = {}
    for rf in fields:
        lst = fp_insts.setdefault(rf["field_path"], [])
        if rf["inst_idx"] not in lst:
            lst.append(rf["inst_idx"])
    dup_inst_classes: dict[str, list[int]] = {}
    for rf in fields:
        if len(fp_insts.get(rf["field_path"], ())) > 1:
            clst = dup_inst_classes.setdefault(rf["class_name"], [])
            if rf["inst_idx"] not in clst:
                clst.append(rf["inst_idx"])
    for clst in dup_inst_classes.values():
        clst.sort()
    for rf in fields:
        if len(fp_insts.get(rf["field_path"], ())) > 1:
            clst = dup_inst_classes.get(rf["class_name"], [])
            ord_no = (clst.index(rf["inst_idx"]) + 1) if rf["inst_idx"] in clst else 1
            base_lbl = _REC_INST_CLASS_LABEL.get(rf["class_name"]) or _explain_advanced_class(rf["class_name"])[0] or rf["class_name"]
            rf["inst_tag"] = f"{base_lbl} #{ord_no}"

    # Step 2: Detect duplicate visible (zh, inst_tag) across different struct paths (e.g. Stand/Crouch/Prone, NoZoom/Zoom, Armor zones)
    vis_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rf in fields:
        key = (str(rf.get("zh") or rf["field_path"]), str(rf.get("inst_tag") or ""))
        vis_groups.setdefault(key, []).append(rf)
    for (_, existing_tag), grp in vis_groups.items():
        if len(grp) <= 1:
            continue
        for rf in grp:
            ctx = _describe_struct_context(rf["field_path"])
            if not ctx:
                # Distinguishing a top-level field from a nested struct sibling (e.g. SpawnDelay vs Shot.SpawnDelay)
                ctx = "默认"
            rf["inst_tag"] = f"{existing_tag} · {ctx}" if existing_tag else ctx

    # Step 3: Final safety net if any (zh, inst_tag) still collides (e.g. same struct path in different classes or same class)
    vis_groups2: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rf in fields:
        key = (str(rf.get("zh") or rf["field_path"]), str(rf.get("inst_tag") or ""))
        vis_groups2.setdefault(key, []).append(rf)
    for (_, existing_tag), grp in vis_groups2.items():
        if len(grp) <= 1:
            continue
        for seq_i, rf in enumerate(grp, 1):
            suffix = rf["field_path"].rsplit(".", 1)[0] if "." in rf["field_path"] else f"#{seq_i}"
            if existing_tag and suffix in existing_tag:
                suffix = f"#{seq_i}"
            rf["inst_tag"] = f"{existing_tag} ({suffix})" if existing_tag else suffix


def _scalar_values_differ(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) != bool(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) > 1e-5
    return a != b


def _build_base_scalar_lookup(
    base_raw_ebx: bytes,
) -> tuple[
    dict[tuple[str, str], Any],
    dict[tuple[str, int, str], Any],
    dict[tuple[str, int, str], Any],
]:
    """Index vanilla EBX scalar values by (inst_guid, field_path), (class_name, inst_idx, field_path), and (class_name, class_occ_idx, field_path)."""
    by_guid: dict[tuple[str, str], Any] = {}
    by_idx: dict[tuple[str, int, str], Any] = {}
    by_class_occ: dict[tuple[str, int, str], Any] = {}
    occ_counter: dict[str, int] = {}
    try:
        bebx = parse_ebx(base_raw_ebx)
        bclasses, binsts = walk_ebx_instances(bebx)
        for bidx, bcidx, bcname, bfbase, _bsz, _bexp in binsts:
            occ = occ_counter.get(bcname, 0)
            occ_counter[bcname] = occ + 1
            big = _ebx_inst_guid(bebx, bclasses, binsts[bidx])
            big_str = str(uuid.UUID(bytes_le=big)) if big else ""
            for bs in _walk_instance_scalars(bebx, bclasses, bcidx, bfbase):
                fp = bs["field_path"]
                val = bs["value"]
                if big_str:
                    by_guid[(big_str, fp)] = val
                by_idx[(bcname, bidx, fp)] = val
                by_class_occ[(bcname, occ, fp)] = val
    except Exception:
        pass
    return by_guid, by_idx, by_class_occ


def _enrich_i18n_field_list(fields: list[dict[str, Any]]) -> None:
    """Ensure curated fields in optic_slots / variant_modifiers also carry zh_tw / en / desc_tw / desc_en."""
    for f in fields:
        if not isinstance(f, dict):
            continue
        fp = str(f.get("field_path") or "")
        info = _explain_advanced_field_i18n(fp) if fp else {}
        zh = str(f.get("zh") or info.get("zh") or "")
        desc = str(f.get("desc") or info.get("desc_zh") or "")
        f.setdefault("zh", zh)
        f["zh_tw"] = str(f.get("zh_tw") or "") or to_zh_tw(zh) or info.get("zh_tw", "")
        f["en"] = str(f.get("en") or "") or info.get("en", "")
        f.setdefault("desc", desc)
        f["desc_tw"] = str(f.get("desc_tw") or "") or to_zh_tw(desc) or info.get("desc_tw", "")
        f["desc_en"] = str(f.get("desc_en") or "") or info.get("desc_en", "")


def _build_asset_capability_summary(
    info: dict[str, Any],
    companion_groups: list[dict[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Auto-derive trilingual gameplay capability tags directly from inspected EBX values."""
    tags_zh: list[str] = []
    tags_en: list[str] = []

    def _add(zh: str, en: str) -> None:
        if zh and zh not in tags_zh:
            tags_zh.append(zh)
            tags_en.append(en)

    # Collect all scalar fields across main asset + folded companions
    all_insts = list(info.get("all_instances") or [])
    for cg in (companion_groups or []):
        all_insts.extend(cg.get("all_instances") or [])

    rof = info.get("max_rof")
    if isinstance(rof, (int, float)) and rof > 1:
        _add(f"最高射速 {int(round(rof))} RPM", f"Max ROF {int(round(rof))} RPM")

    mag_cap = None
    fire_logic = None
    has_overheat = False
    blast_dmg = None
    blast_rad = None
    muzzle_spd = None
    supply_rad = None
    veh_hp = None
    has_angle_dmg = False
    has_persistent = False
    has_indirect = False

    for inst in all_insts:
        cname = str(inst.get("class_name") or "")
        if cname == "PersistentAmmoData":
            has_persistent = True
        elif cname == "IndirectFireWeaponData":
            has_indirect = True
        elif cname == "AngleDamageEntityData":
            has_angle_dmg = True
        for f in (inst.get("fields") or []):
            fp = str(f.get("field_path") or "")
            leaf = fp.rsplit(".", 1)[-1]
            val = f.get("value")
            if leaf == "MagazineCapacity" and isinstance(val, (int, float)) and val > 0:
                if mag_cap is None or val > mag_cap:
                    mag_cap = int(round(val))
            elif leaf == "FireLogicType" and fire_logic is None and isinstance(val, int):
                fire_logic = val
            elif leaf == "HeatPerBullet" and isinstance(val, (int, float)) and val > 0:
                has_overheat = True
            elif leaf == "BlastDamage" and isinstance(val, (int, float)) and val > 0:
                if blast_dmg is None or val > blast_dmg:
                    blast_dmg = val
            elif leaf == "BlastRadius" and isinstance(val, (int, float)) and val > 0:
                if blast_rad is None or val > blast_rad:
                    blast_rad = val
            elif (fp.endswith("InitialSpeed.z") or leaf == "InitialSpeed") and isinstance(val, (int, float)) and val > 5:
                if muzzle_spd is None or val > muzzle_spd:
                    muzzle_spd = val
            elif leaf == "SupplyRadius" and isinstance(val, (int, float)) and val > 0:
                if supply_rad is None or val > supply_rad:
                    supply_rad = val
            elif cname == "VehicleEntityData" and leaf == "MaxHealth" and isinstance(val, (int, float)) and val > 0:
                veh_hp = val

    fl_map = {
        0: ("单发/半自动", "Semi-Auto"),
        1: ("栓动单发", "Bolt-Action"),
        2: ("单发/半自动", "Single-Shot"),
        3: ("全自动", "Full-Auto"),
        4: ("点射", "Burst"),
    }
    if fire_logic in fl_map:
        _add(*fl_map[fire_logic])
    if mag_cap is not None and mag_cap < 9999:
        _add(f"弹匣 {mag_cap} 发", f"Mag {mag_cap} rds")
    if has_overheat:
        _add("过热机制", "Overheat Mechanic")
    if muzzle_spd is not None:
        _add(f"初速 {int(round(muzzle_spd))} m/s", f"Velocity {int(round(muzzle_spd))} m/s")
    if blast_dmg is not None:
        if blast_rad is not None:
            _add(f"含爆炸溅射 ({int(round(blast_dmg))} 伤 / {blast_rad:.1f}m)", f"Explosive ({int(round(blast_dmg))} dmg / {blast_rad:.1f}m)")
        else:
            _add(f"含爆炸溅射 ({int(round(blast_dmg))} 伤)", f"Explosive ({int(round(blast_dmg))} dmg)")
    if supply_rad is not None:
        _add(f"补给半径 {supply_rad:.1f}m", f"Supply Radius {supply_rad:.1f}m")
    if veh_hp is not None:
        _add(f"载具血量 {int(round(veh_hp))}", f"Vehicle HP {int(round(veh_hp))}")
    if has_angle_dmg:
        _add("含装甲跳弹角", "Armor Angle / Ricochet")
    if has_indirect:
        _add("曲射火控", "Indirect Fire")
    if has_persistent:
        _add("跨次部署弹药留存", "Persistent Ammo")

    return {
        "zh": tags_zh[:6],
        "zh_tw": [to_zh_tw(t) for t in tags_zh[:6]],
        "en": tags_en[:6],
    }


def inspect_ebx_tunable_params(
    raw_ebx: bytes,
    asset_name: str,
    *,
    base_raw_ebx: bytes | None = None,
    guid_to_name: dict[str, str] | None = None,
    include_all_scalars: bool = True,
) -> dict[str, Any]:
    """Inspect any EBX for both curated trilingual parameter cards and full free-mode scalars."""
    ebx = parse_ebx(raw_ebx)
    classes, insts = walk_ebx_instances(ebx)

    rofs = extract_weapon_rofs(raw_ebx)
    max_rof = max(rofs) if rofs else None

    # Build vanilla baseline scalar index for Mod-vs-Vanilla Diff highlighting
    has_diff_base = bool(base_raw_ebx is not None and base_raw_ebx != raw_ebx)
    base_by_guid: dict[tuple[str, str], Any] = {}
    base_by_idx: dict[tuple[str, int, str], Any] = {}
    base_by_class_occ: dict[tuple[str, int, str], Any] = {}
    if has_diff_base and base_raw_ebx is not None:
        base_by_guid, base_by_idx, base_by_class_occ = _build_base_scalar_lookup(base_raw_ebx)

    # 1. Per-optic-slot WeaponZoomLevelData (for weapons)
    optic_slots = inspect_weapon_optic_slots(
        raw_ebx,
        base_raw_ebx=base_raw_ebx,
        guid_to_name=guid_to_name,
        merged_rof=max_rof,
    )
    for slot in optic_slots:
        _enrich_i18n_field_list(slot.get("fields") or [])
    claimed_ffd_indices: set[int] = set()
    variant_modifiers = inspect_weapon_variant_modifiers(
        raw_ebx,
        guid_to_name=guid_to_name,
        claimed_ffd_out=claimed_ffd_indices,
    )
    for vm in variant_modifiers:
        _enrich_i18n_field_list(vm.get("fields") or [])
    total_ffd_count = sum(1 for _, _, cn, _, _, _ in insts if cn == "FiringFunctionData")
    # Never hide the only FiringFunctionData in an asset
    if total_ffd_count <= 1:
        claimed_ffd_indices.clear()

    # 2. Curated recommended fields (Fire, Ammo, Sway/Recoil, Explosion, Map/Vehicle)
    recommended: list[dict[str, Any]] = []
    all_instances: list[dict[str, Any]] = []
    total_mod_diff_count = 0
    class_occ_counter: dict[str, int] = {}

    for idx, cidx, cname, fbase, sz, is_exp in insts:
        occ = class_occ_counter.get(cname, 0)
        class_occ_counter[cname] = occ + 1
        ig = _ebx_inst_guid(ebx, classes, insts[idx])
        ig_str = str(uuid.UUID(bytes_le=ig)) if ig else ""
        scalars = _walk_instance_scalars(ebx, classes, cidx, fbase)
        if not scalars:
            continue

        inst_fields: list[dict[str, Any]] = []
        inst_diff_count = 0
        for s in scalars:
            fp = s["field_path"]
            meta = _lookup_param_meta(fp)
            adv_i18n = _explain_advanced_field_i18n(fp)
            mod_changed = False
            mod_added_field = False
            base_val: Any = None
            if has_diff_base:
                found_base = False
                if ig_str and (ig_str, fp) in base_by_guid:
                    base_val = base_by_guid[(ig_str, fp)]
                    found_base = True
                elif (cname, idx, fp) in base_by_idx:
                    base_val = base_by_idx[(cname, idx, fp)]
                    found_base = True
                elif (cname, occ, fp) in base_by_class_occ:
                    base_val = base_by_class_occ[(cname, occ, fp)]
                    found_base = True
                if found_base:
                    if _scalar_values_differ(s["value"], base_val):
                        mod_changed = True
                        inst_diff_count += 1
                        total_mod_diff_count += 1
                elif (meta is not None) or (not adv_i18n["is_boilerplate"]):
                    # Mod added a new component/field that does not exist in vanilla (e.g. ExplosionEntityData on a bullet)
                    mod_changed = True
                    mod_added_field = True
                    inst_diff_count += 1
                    total_mod_diff_count += 1
            entry = {
                "inst_idx": idx,
                "inst_guid": ig_str,
                "class_name": cname,
                "field_path": fp,
                "ftype": s["ftype"],
                "type_label": s["type_label"],
                "value": s["value"],
                "zh": adv_i18n["zh"],
                "zh_tw": adv_i18n["zh_tw"],
                "en": adv_i18n["en"],
                "desc": adv_i18n["desc_zh"],
                "desc_tw": adv_i18n["desc_tw"],
                "desc_en": adv_i18n["desc_en"],
                "category": meta["category"] if meta else "",
                "presets": list(meta.get("presets", [])) if meta else [],
                "is_boilerplate": adv_i18n["is_boilerplate"],
                "mod_changed": mod_changed,
                "mod_added_field": mod_added_field,
            }
            if mod_changed and not mod_added_field:
                entry["base_value"] = base_val
            if include_all_scalars:
                inst_fields.append(entry)
            if meta and meta.get("category") != "optic_visual":
                if (
                    cname not in _VARIANT_MODIFIER_CLASSES
                    and cname not in _SKIP_RECOMMENDED_CLASSES
                    and not (cname == "FiringFunctionData" and idx in claimed_ffd_indices)
                ):
                    recommended.append(entry)

        if include_all_scalars and inst_fields:
            # Sort Mod-changed & meaningful gameplay fields first; sink engine boilerplate to the bottom
            inst_fields.sort(key=lambda f: (
                0 if f.get("mod_changed") else 1,
                1 if f.get("is_boilerplate") else 0,
                0 if f.get("desc") else (1 if f.get("zh") else 2),
            ))
            c_i18n = explain_class_i18n(cname)
            all_instances.append({
                "inst_idx": idx,
                "inst_guid": ig_str,
                "class_name": cname,
                "class_zh": c_i18n["zh"],
                "class_zh_tw": c_i18n["zh_tw"],
                "class_en": c_i18n["en"],
                "class_desc": c_i18n["desc_zh"],
                "class_desc_tw": c_i18n["desc_tw"],
                "class_desc_en": c_i18n["desc_en"],
                "mod_diff_count": inst_diff_count,
                "field_count": len(inst_fields),
                "fields": inst_fields,
            })

    _disambiguate_field_labels(recommended)

    recommended.sort(key=lambda x: (
        0 if x.get("mod_changed") else 1,
        (_lookup_param_meta(x["field_path"]) or {}).get("order", 999),
        x["inst_idx"],
    ))

    asset_ov = explain_asset_i18n(asset_name)
    out = {
        "asset": asset_name,
        "label": asset_ov["zh"] or _friendly_weapon_name(asset_name, simplified=True),
        "label_tw": asset_ov["zh_tw"] or _friendly_weapon_name(asset_name, simplified=False),
        "label_en": asset_ov["en"] or _friendly_weapon_name_en(asset_name),
        "asset_desc_zh": asset_ov["desc_zh"],
        "asset_desc_tw": asset_ov["desc_tw"],
        "asset_desc_en": asset_ov["desc_en"],
        "category": _classify_ebx_category(asset_name),
        "max_rof": max_rof,
        "mod_diff_count": total_mod_diff_count,
        "optic_slots": optic_slots,
        "variant_modifiers": variant_modifiers,
        "recommended_fields": recommended,
        "all_instances": all_instances,
    }
    caps = _build_asset_capability_summary(out)
    out["capability_tags_zh"] = caps["zh"]
    out["capability_tags_tw"] = caps["zh_tw"]
    out["capability_tags_en"] = caps["en"]
    return out


# Curated BF1 projectile 32-byte EBX import GUIDs (file_guid + instance_guid, 64 hex chars).
# Adapted with credit from B站 UP主 @BlueVitriol (BF1-WeaponEditor-Beta2.9).
# where == "w": infantry/support projectile (available on every map, zero extra vehicle bundle needed).
# where == "v": vehicle/artillery projectile (requires a map containing that vehicle/cannon bundle).
_PROJECTILE_SWAP_CATALOG: list[dict[str, str]] = [
    {"id": "0c763aabaff9f045af8ca0145f05dccc2aea8516b2ef154bb191985bdd992741", "name": "反坦克火箭炮 · 140 m/s", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "0c763aabaff9f045af8ca0145f05dccc3d23fa1f6278cd48af9550a77ef53133", "name": "反坦克火箭炮 · 30 m/s", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "076fba9ebbb51849a952af60346b59cf6ef19b907d9f474d9b6629bfc296487f", "name": "防空火箭炮", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "e353def79544da41bd524c19223861cd2cb6c4877000b243ac7b00668fd04304", "name": "迫击炮 · 高爆弹", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "de60961fcac3c94ea6f36dc05f014ffd4a5d91201e5eca43add0d5fddc08a75c", "name": "迫击炮 · 空爆弹", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "1ed00bedb9d03f4186f7ff77ac2e73def2bc6357942b4045bdcbb67ca8f2237f", "name": "迫击炮 · 烟雾弹", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "76cf8d6dd4f5c1488c7daa478628273014f2fa3037b8aa4dad680d7f9c5c0b63", "name": "步枪榴弹 · 高爆", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "c8d4fc22bfabf54880c0b372edfa09af41eec2f276641e41aac7beab781348bc", "name": "步枪榴弹 · 破片", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "820c24af8a5c2d4cba4463eb1c30b7a6cb8bf2a6001b634391be0d38b1d91e83", "name": "步枪榴弹 · 烟雾", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "559821e74bf9994b87f8bcb7dda913d5ee1ed3752ac11c4ba4f3a51256942cb9", "name": "马提尼榴弹发射器", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "c3b7f6fe38de664d8fbe37c502eae76cba00a152c87b6048a2f7543a4f927ce6", "name": "入侵者 · 呼叫炮击弹体", "category": "步兵支援（全图可用）", "where": "w"},
    {"id": "edde275aec78694d99b3406332ecd3ac94cc4392d79bd14eb8d433e0d01bedb2", "name": "野战炮", "category": "载具/火炮（需地图含该载具）", "where": "v"},
    {"id": "da406935d0fe524da0632da432e315995b45fd1e0e6b3d4483cf267087eb1a7e", "name": "防空炮", "category": "载具/火炮（需地图含该载具）", "where": "v"},
    {"id": "d8f83654809fdb4e88452b695f4ccd8298673a0f925aae48a1f0bb750037516a", "name": "A7V · 高爆弹", "category": "载具/火炮（需地图含该载具）", "where": "v"},
    {"id": "f50a65c98587874e966fbb8cb4c9ebb64fbda9f8cf7aeb4cb0be09cd33ae8434", "name": "FT-17 · 37 mm 高爆弹", "category": "载具/火炮（需地图含该载具）", "where": "v"},
    {"id": "e23acdd781e7b94fa828d070f0fbbad8d55ff939fc2b5a45b25e27182ce2137c", "name": "机载 37 mm 炮", "category": "载具/火炮（需地图含该载具）", "where": "v"},
    {"id": "e1b0eb1a899f1e438b0351fdc2f3cbd1dbfdc76369d51045ac2becc28b688ded", "name": "贝克尔 20 mm 机炮", "category": "载具/火炮（需地图含该载具）", "where": "v"},
    {"id": "388c37cd304ee4119b7fc3cd6a7ab2e95433fce706f8f9f2bac5a24e6a7ab2e9", "name": "勒普里厄火箭", "category": "载具/火炮（需地图含该载具）", "where": "v"},
    {"id": "491b7040a22a45458d5bf3e9fe89711ea3d76f7c1b7b1d46aee10b638298f168", "name": "信鸽 · 呼叫炮击弹体", "category": "载具/火炮（需地图含该载具）", "where": "v"},
]
_PROJECTILE_CATALOG_BY_ID: dict[str, dict[str, str]] = {item["id"]: item for item in _PROJECTILE_SWAP_CATALOG}


def validate_tuner_patches(asset_patches: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Pre-export safety validation for scalar & import-swap patches.

    Blocks values known to cause instant crash, reload deadlock, or divide-by-zero
    in BF1, and surfaces non-blocking advisories for extreme values.
    """
    errors: list[str] = []
    warnings: list[str] = []
    for asset, plist in (asset_patches or {}).items():
        if not isinstance(plist, list):
            continue
        leaf = str(asset).rsplit("/", 1)[-1]
        for p in plist:
            if not isinstance(p, dict):
                continue
            op = str(p.get("op") or "").strip().lower()
            if op == "replace_import":
                imp_idx = p.get("import_idx")
                hex_val = str(p.get("value") or "").strip().lower()
                if not isinstance(imp_idx, int) or imp_idx < 0:
                    errors.append(f"{leaf}: 弹体替换缺少有效的 import_idx")
                elif len(hex_val) != 64 or not re.fullmatch(r"[0-9a-f]{64}", hex_val):
                    errors.append(f"{leaf}: 弹体替换 GUID 必须为 64 位十六进制字符串")
                continue

            fp = str(p.get("field_path") or "").strip()
            val = p.get("value")
            if fp in ("Ammo.MagazineCapacity", "Shot.NumberOfBulletsPerShell", "Shot.NumberOfBulletsPerBurst"):
                try:
                    iv = int(float(val))
                except (TypeError, ValueError):
                    errors.append(f"{leaf}.{fp}: 必须为正整数（当前 {val!r}）")
                    continue
                if iv <= 0:
                    errors.append(f"{leaf}.{fp}: 不能 ≤ 0（当前 {iv}，会导致换弹卡死或闪退）")
                elif fp == "Ammo.MagazineCapacity" and iv > 250:
                    warnings.append(f"{leaf}.Ammo.MagazineCapacity={iv} 较大，HUD 弹药数字可能溢出显示")
            elif fp in ("FireLogic.RateOfFire", "FireLogic.RateOfFireForBurst"):
                try:
                    fv = float(val)
                except (TypeError, ValueError):
                    errors.append(f"{leaf}.{fp}: 必须为正数（当前 {val!r}）")
                    continue
                if fv <= 0:
                    errors.append(f"{leaf}.{fp}: 射速不能 ≤ 0（当前 {fv}，会导致无法开火或除零异常）")
                elif fv > 3000:
                    warnings.append(f"{leaf}.{fp}={fv:g} 过高，可能导致枪声或后坐异常")
            elif fp == "FireLogic.FireLogicType":
                try:
                    iv = int(float(val))
                except (TypeError, ValueError):
                    errors.append(f"{leaf}.{fp}: 必须为 0~3 的整数")
                    continue
                if iv not in (0, 1, 2, 3):
                    errors.append(f"{leaf}.{fp}: 无效的开火模式值 {iv}（仅支持 0=单发, 1=栓动, 2=全自动, 3=点射）")
    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}


def _find_shot_projectile_import_idx(
    ebx: dict[str, Any],
    classes: list[dict[str, Any]],
    cidx: int,
    fbase: int,
) -> int | None:
    """Resolve ``FiringFunctionData.Shot.ProjectileData`` external import index, if any."""
    def _find_field(ci: int, target_name: str, base_off: int = 0) -> tuple[int, int, int] | None:
        if ci < 0 or ci >= len(classes):
            return None
        for fn, ft, fcls, fdo in classes[ci]["fields"]:
            if fn == "$":
                hit = _find_field(fcls, target_name, base_off + fdo)
                if hit is not None:
                    return hit
            elif fn == target_name:
                return ft, fcls, base_off + fdo
        return None

    shot_hit = _find_field(cidx, "Shot")
    if shot_hit is None:
        return None
    _, shot_cls, shot_off = shot_hit
    proj_hit = _find_field(shot_cls, "ProjectileData", shot_off)
    if proj_hit is None:
        return None
    proj_ft, _, proj_abs_off = proj_hit
    if ((proj_ft >> 4) & 31) != 3:
        return None
    off = fbase + proj_abs_off
    if off < 0 or off + 4 > len(ebx["objs"]):
        return None
    ptr = struct.unpack_from("<I", ebx["objs"], off)[0]
    if (ptr & 0x80000000) == 0:
        return None
    imp_idx = ptr & 0x7FFFFFFF
    if 0 <= imp_idx < len(ebx.get("imports") or ()):
        return imp_idx
    return None


def inspect_weapon_quick_controls(
    raw_ebx: bytes,
    *,
    reachable_guids: set[str] | None = None,
    guid_to_name: dict[bytes, str] | None = None,
) -> dict[str, Any] | None:
    """Extract primary playable FiringFunctionData controls for the Weapon Quick-Workbench Strip.

    Returns a compact dict covering magazine capacity / reload-fix fields, fire-mode fields,
    and the ``Shot.ProjectileData`` import slot (if external), or ``None`` for non-firing EBX.
    """
    try:
        ebx = parse_ebx(raw_ebx)
        classes, insts = walk_ebx_instances(ebx)
    except Exception:
        return None

    unplay: set[int] = set()
    if reachable_guids:
        try:
            unplay = _resolve_playable_weapon_instances(ebx, classes, insts, reachable_guids=reachable_guids)["unplayable_insts"]
        except Exception:
            unplay = set()

    ffd_candidates = [inst for inst in insts if inst[2] == "FiringFunctionData" and inst[0] not in unplay]
    if not ffd_candidates:
        ffd_candidates = [inst for inst in insts if inst[2] == "FiringFunctionData"]
    if not ffd_candidates:
        return None

    wanted = {
        "Ammo.MagazineCapacity",
        "Ammo.NumberOfMagazines",
        "Ammo.StripperClipSize",
        "FireLogic.FireLogicType",
        "FireLogic.RateOfFire",
        "FireLogic.RateOfFireForBurst",
        "FireLogic.BurstsPerMinute",
        "FireLogic.BoltAction.BoltActionDelay",
        "FireLogic.BoltAction.BoltActionTime",
        "FireLogic.ReloadLogic",
        "FireLogic.ReloadInfoIgnoreAmmoToFillMagCheck",
        "FireLogic.OnlyReloadStripperClipSize",
        "Shot.NumberOfBulletsPerShell",
        "Shot.NumberOfBulletsPerBurst",
    }

    chosen = None
    chosen_scalars: dict[str, Any] = {}
    for cand in ffd_candidates:
        idx, cidx, cname, fbase, sz, is_exp = cand
        smap = {s["field_path"]: s["value"] for s in _walk_instance_scalars(ebx, classes, cidx, fbase) if s["field_path"] in wanted}
        if "Ammo.MagazineCapacity" in smap or "FireLogic.RateOfFire" in smap:
            chosen = cand
            chosen_scalars = smap
            break
    if chosen is None:
        return None

    idx, cidx, cname, fbase, sz, is_exp = chosen
    ig = _ebx_inst_guid(ebx, classes, chosen)
    inst_guid = str(uuid.UUID(bytes_le=ig)).lower() if ig else ""

    proj_info: dict[str, Any] | None = None
    imp_idx = _find_shot_projectile_import_idx(ebx, classes, cidx, fbase)
    if imp_idx is not None:
        imp_bytes = ebx["imports"][imp_idx]
        imp_hex = imp_bytes.hex().lower()
        cat_hit = _PROJECTILE_CATALOG_BY_ID.get(imp_hex)
        if cat_hit:
            cur_name = cat_hit["name"]
        elif guid_to_name and imp_bytes[:16] in guid_to_name:
            cur_name = guid_to_name[imp_bytes[:16]].rsplit("/", 1)[-1]
        else:
            cur_name = f"原装弹体 ({imp_hex[:8]}…)"
        proj_info = {
            "import_idx": imp_idx,
            "current_hex": imp_hex,
            "current_name": cur_name,
        }

    return {
        "inst_idx": idx,
        "inst_guid": inst_guid,
        "class_name": cname,
        "fields": chosen_scalars,
        "projectile": proj_info,
    }


def apply_scalar_patches_to_ebx(raw_ebx: bytes, patches: list[dict[str, Any]]) -> tuple[bytes, int, list[str]]:
    """Apply lossless in-place scalar & import-swap patches to an unpacked Frosty EBX v2 binary.

    Each patch dict expects either:
      - Scalar edit: ``class_name``, ``field_path``, ``value``, optional ``inst_guid``/``inst_idx``
      - Import swap: ``op == "replace_import"``, ``import_idx`` (int), ``value`` (64-char hex)

    Returns ``(patched_raw_ebx, applied_count, warnings)``.
    """
    if not patches:
        return raw_ebx, 0, []

    ebx = parse_ebx(raw_ebx)
    classes, insts = walk_ebx_instances(ebx)
    buf = bytearray(raw_ebx)
    objs_start = len(raw_ebx) - len(ebx["body"]) - len(ebx["objs"])
    warnings: list[str] = []
    applied = 0

    # Index instances by GUID and by (class_name, idx)
    inst_by_guid: dict[str, tuple[int, int, str, int, int, bool]] = {}
    for inst in insts:
        ig = _ebx_inst_guid(ebx, classes, inst)
        if ig:
            inst_by_guid[str(uuid.UUID(bytes_le=ig)).lower()] = inst

    for p in patches:
        if str(p.get("op") or "").strip().lower() == "replace_import":
            imp_idx = p.get("import_idx")
            hex_val = str(p.get("value") or "").strip().lower()
            imports = ebx.get("imports") or ()
            if not isinstance(imp_idx, int) or imp_idx < 0 or imp_idx >= len(imports):
                warnings.append(f"弹体替换 import_idx 越界: {imp_idx!r}")
                continue
            if len(hex_val) != 64:
                warnings.append(f"弹体替换 GUID 长度错误: {hex_val!r}")
                continue
            try:
                raw_imp = bytes.fromhex(hex_val)
            except ValueError:
                warnings.append(f"弹体替换 GUID 含非法十六进制字符: {hex_val!r}")
                continue
            imp_off = 64 + 32 * imp_idx
            if imp_off + 32 > len(buf):
                warnings.append(f"弹体替换偏移越界: import[{imp_idx}]")
                continue
            buf[imp_off:imp_off + 32] = raw_imp
            applied += 1
            continue

        target_guid = str(p.get("inst_guid", "") or "").strip().lower()
        target_idx = p.get("inst_idx")
        target_cls = str(p.get("class_name", "") or "").strip()
        target_fpath = str(p.get("field_path", "") or "").strip()
        new_val = p.get("value")
        if not target_fpath:
            continue

        matched_inst = None
        if target_guid and target_guid in inst_by_guid:
            matched_inst = inst_by_guid[target_guid]
        elif isinstance(target_idx, int) and 0 <= target_idx < len(insts):
            cand = insts[target_idx]
            if not target_cls or cand[2] == target_cls:
                matched_inst = cand
        if matched_inst is None:
            warnings.append(f"未找到目标实例: {target_cls}[{target_idx or target_guid[:8]}].{target_fpath}")
            continue

        idx, cidx, cname, fbase, sz, is_exp = matched_inst
        scalars = _walk_instance_scalars(ebx, classes, cidx, fbase)
        hit = next((s for s in scalars if s["field_path"] == target_fpath), None)
        if hit is None:
            warnings.append(f"未找到字段: {cname}[{idx}].{target_fpath}")
            continue

        try:
            encoded = EbxScalarCodec.encode(hit["ftype"], new_val, expected_len=hit["width"])
        except Exception as exc:
            warnings.append(f"编码失败 {cname}[{idx}].{target_fpath}={new_val!r}: {exc}")
            continue

        abs_off = objs_start + hit["offset"]
        if abs_off < 0 or abs_off + hit["width"] > len(buf):
            warnings.append(f"偏移越界 {cname}[{idx}].{target_fpath}")
            continue

        buf[abs_off:abs_off + hit["width"]] = encoded
        applied += 1

    return bytes(buf), applied, warnings


def patch_fbmod_params(
    src_fbmod: str | Path,
    out_fbmod: str | Path,
    asset_patches: dict[str, list[dict[str, Any]]],
    *,
    make_backup: bool = True,
) -> dict[str, Any]:
    """Stream-patch one or more EBX records inside an .fbmod losslessly."""
    src_p = Path(src_fbmod)
    out_p = Path(out_fbmod)
    norm_patches = {k.lower(): v for k, v in asset_patches.items() if v}
    if not norm_patches:
        return {"ok": False, "error": "没有任何待写入的参数修改"}

    val_res = validate_tuner_patches(norm_patches)
    if not val_res["ok"]:
        return {"ok": False, "error": "参数安全校验未通过：" + "；".join(val_res["errors"]), "warnings": val_res["warnings"]}

    rdr = FbmodReader(str(src_p))
    total_applied = 0
    patched_assets: list[str] = []
    all_warnings: list[str] = []
    specs: list[dict[str, Any]] = []

    for rec in rdr.records:
        r_kind = rec.get("kind")
        r_name = str(rec.get("name", ""))
        if r_kind == "ebx" and r_name.lower() in norm_patches:
            raw = rdr.read_unpacked(rec)
            new_raw, cnt, warns = apply_scalar_patches_to_ebx(raw, norm_patches[r_name.lower()])
            all_warnings.extend(warns)
            if cnt > 0:
                total_applied += cnt
                patched_assets.append(r_name)
                specs.append({
                    "kind": "ebx",
                    "name": r_name,
                    "size": len(new_raw),
                    "flags": int(rec.get("flags", 0)),
                    "handler": int(rec.get("handler", 0)),
                    "user_data": rec.get("user_data", ""),
                    "bundles": tuple(rec.get("bundles", ())),
                    "extra_bytes": rec.get("extra_bytes", b""),
                    "payload_bytes": encode_cas(new_raw),
                })
                continue
        # Copy untouched record verbatim from source .fbmod
        specs.append({
            "kind": r_kind,
            "name": r_name,
            "size": int(rec.get("size", 0)),
            "flags": int(rec.get("flags", 0)),
            "handler": int(rec.get("handler", 0)),
            "user_data": rec.get("user_data", ""),
            "bundles": tuple(rec.get("bundles", ())),
            "extra_bytes": rec.get("extra_bytes", b""),
            "payload_slice": (
                (str(rdr.path), rec["file_offset"], rec["stored_size"], rec["sha1"])
                if rec.get("index", -1) >= 0
                else None
            ),
        })

    if total_applied == 0:
        return {"ok": False, "error": "没有成功应用任何参数修改", "warnings": all_warnings}

    in_place = src_p.resolve() == out_p.resolve()
    backup_path = ""
    if in_place and make_backup:
        bak = src_p.with_suffix(src_p.suffix + ".bak")
        if not bak.exists():
            shutil.copy2(src_p, bak)
            backup_path = str(bak)

    out_p.parent.mkdir(parents=True, exist_ok=True)
    if in_place:
        fd, tmp_name = tempfile.mkstemp(suffix=".fbmod", dir=str(out_p.parent))
        os.close(fd)
        tmp_p = Path(tmp_name)
        try:
            slots, fsize = write_fbmod_streaming(tmp_p, rdr.profile, rdr.head, rdr.details, specs)
            os.replace(str(tmp_p), str(out_p))
        except Exception:
            if tmp_p.exists():
                tmp_p.unlink(missing_ok=True)
            raise
    else:
        slots, fsize = write_fbmod_streaming(out_p, rdr.profile, rdr.head, rdr.details, specs)

    return {
        "ok": True,
        "output_path": str(out_p),
        "backup_path": backup_path,
        "applied_fields": total_applied,
        "patched_assets": patched_assets,
        "slots": slots,
        "size": fsize,
        "warnings": all_warnings,
    }


def _sort_mods_by_fmm_order(
    mod_paths: list[str | Path] | None,
    *,
    config_path: str | Path | None = None,
) -> list[Path]:
    """Sort .fbmod paths to match Frosty Mod Manager's active BF1 Profile load order (earlier -> later).

    Mods not listed in the active FMM pack retain their relative order after listed mods.
    """
    valid: list[Path] = []
    for mp in (mod_paths or []):
        p = Path(mp)
        if p.is_file() and p.suffix.lower() == ".fbmod":
            valid.append(p)
    if len(valid) <= 1:
        return valid
    try:
        import json as _json
        cfg_path = Path(config_path) if config_path is not None else Path(
            os.path.expandvars(r"%LOCALAPPDATA%\Frosty\manager_config.json")
        )
        if not cfg_path.is_file():
            return valid
        cfg = _json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        bf1 = (cfg.get("Games") or {}).get("bf1") or {}
        sel = ((bf1.get("Options") or {}).get("SelectedPack")) or "Default"
        packs = bf1.get("Packs") or {}
        raw_pack = packs.get(sel) or packs.get("Default") or ""
        if not isinstance(raw_pack, str) or not raw_pack.strip():
            return valid
        rank: dict[str, tuple[int, int]] = {}
        for idx_p, entry in enumerate(raw_pack.split("|")):
            entry = entry.strip()
            if not entry:
                continue
            fname, _, enabled_s = entry.rpartition(":")
            if not fname:
                fname = entry
                enabled_s = "True"
            is_enabled = enabled_s.strip().lower() == "true"
            # Enabled mods in FMM order first (tier 0), disabled FMM mods next (tier 1), unlisted last (tier 2)
            rank[fname.strip().lower()] = (0 if is_enabled else 1, idx_p)
        indexed = list(enumerate(valid))
        indexed.sort(key=lambda pair: (rank.get(pair[1].name.lower(), (2, pair[0])), pair[0]))
        return [p for _, p in indexed]
    except Exception:
        return valid


def _load_effective_ebx_map(
    assets: list[str],
    *,
    base_dir: str | Path | None = None,
    mod_paths: list[str | Path] | None = None,
) -> dict[str, bytes]:
    """Load effective EBX bytes (selected Mods overlay in FMM load order > Base) for a list of asset paths."""
    wanted = {a.lower(): a for a in assets if a}
    out: dict[str, bytes] = {}
    if base_dir:
        broot = Path(base_dir)
        for low, orig in wanted.items():
            sp = find_base_ebx(broot, orig)
            if sp is not None and sp.is_file():
                try:
                    out[low] = sp.read_bytes()
                except OSError:
                    pass
    for p in _sort_mods_by_fmm_order(mod_paths):
        try:
            rdr = FbmodReader(str(p))
        except Exception:
            continue
        for rec in rdr.records:
            if rec.get("kind") != "ebx":
                continue
            nm = str(rec.get("name", "")).lower()
            if nm not in wanted:
                continue
            if int(rec.get("index", -1)) < 0 or int(rec.get("size", 0)) < 32:
                continue
            try:
                raw = rdr.read_unpacked(rec)
                if raw and len(raw) >= 32:
                    out[nm] = raw
            except Exception:
                pass
    return out


def batch_filter_weapons(
    cached_items: list[dict[str, Any]],
    *,
    base_dir: str | Path | None = None,
    mod_paths: list[str | Path] | None = None,
    min_rof: float | None = None,
    max_rof: float | None = None,
    source: str = "all",
    keyword: str = "",
    lang: str = "zh_cn",
) -> list[dict[str, Any]]:
    """Filter main weapon EBX assets by source, keyword, and optional ROF range."""
    kw_raw = (keyword or "").strip().lower()
    kw_cn = to_zh_cn(kw_raw)
    candidates: list[dict[str, Any]] = []
    for it in cached_items:
        if it.get("category") != "weapons":
            continue
        if source == "mod" and it.get("source") == "vanilla":
            continue
        if source == "vanilla" and it.get("source") != "vanilla":
            continue
        asset_low = str(it.get("asset") or "").lower()
        leaf = asset_low.rsplit("/", 1)[-1]
        # Only main weapon files (skip gunsway, bullets, visual DoF, proxy, multiunlock, zooms)
        if (
            "/bullets/" in ("/" + asset_low.strip("/") + "/")
            or "/zooms/" in ("/" + asset_low.strip("/") + "/")
            or "gunsway" in leaf
            or leaf.startswith("ve_")
            or "isdof" in leaf
            or "multiunlock" in leaf
            or leaf.endswith("_proxy")
            or "bipod_mod" in leaf
        ):
            continue
        if kw_raw:
            hay_cn = str(it.get("label") or "").lower()
            hay_tw = str(it.get("label_tw") or "").lower()
            hay_en = str(it.get("label_en") or "").lower()
            hay_mod = str(it.get("source_mod") or "").lower()
            if (
                kw_raw not in asset_low
                and kw_raw not in hay_cn
                and kw_cn not in hay_cn
                and kw_raw not in hay_tw
                and kw_raw not in hay_en
                and kw_raw not in hay_mod
            ):
                continue
        candidates.append(it)

    raw_map = _load_effective_ebx_map([c["asset"] for c in candidates], base_dir=base_dir, mod_paths=mod_paths)
    base_p = Path(base_dir) if base_dir else None
    opened_mods_bf: list[tuple[Path, FbmodReader]] = []
    for mp in (mod_paths or []):
        p = Path(mp)
        if p.is_file() and p.suffix.lower() == ".fbmod":
            try:
                opened_mods_bf.append((p, FbmodReader(str(p))))
            except Exception:
                pass
    matched: list[dict[str, Any]] = []
    for it in candidates:
        raw = raw_map.get(it["asset"].lower())
        if not raw:
            continue
        reach_bf = _build_weapon_customization_reachability(base_p, opened_mods_bf, it["asset"])
        r_guids_bf = reach_bf["reachable_guids"] if reach_bf.get("has_customization") and reach_bf.get("reachable_guids") else None
        rofs = extract_weapon_rofs(raw, reachable_guids=r_guids_bf)
        w_rof = max(rofs) if rofs else None
        if min_rof is not None:
            if w_rof is None or w_rof < min_rof:
                continue
        if max_rof is not None:
            if w_rof is None or w_rof > max_rof:
                continue
        lbl = it.get("label_en") if lang == "en" else (it.get("label_tw") if lang == "zh_tw" else it.get("label"))
        matched.append({
            "asset": it["asset"],
            "label": lbl or it.get("label") or it["asset"],
            "source": it.get("source", "vanilla"),
            "source_mod": it.get("source_mod", ""),
            "max_rof": round(w_rof, 1) if w_rof is not None else None,
        })
    matched.sort(key=lambda x: (-(x["max_rof"] or 0), x["label"].lower()))
    return matched


def batch_build_field_patches(
    assets: list[str],
    *,
    base_dir: str | Path | None = None,
    mod_paths: list[str | Path] | None = None,
    field_path: str,
    op: str = "set",
    value: float = 0.5,
    only_ads: bool = True,
) -> dict[str, Any]:
    """Build scalar patches for a target field across a batch of weapon EBX assets."""
    fp_target = (field_path or "").strip()
    if not fp_target:
        return {"asset_patches": {}, "weapon_count": 0, "field_count": 0, "summary": []}
    raw_map = _load_effective_ebx_map(assets, base_dir=base_dir, mod_paths=mod_paths)
    base_p = Path(base_dir) if base_dir else None
    opened_mods_bp: list[tuple[Path, FbmodReader]] = []
    for p in _sort_mods_by_fmm_order(mod_paths):
        try:
            opened_mods_bp.append((p, FbmodReader(str(p))))
        except Exception:
            pass
    asset_patches: dict[str, list[dict[str, Any]]] = {}
    summary: list[dict[str, Any]] = []
    total_fields = 0

    for asset in assets:
        raw = raw_map.get(asset.lower())
        if not raw:
            continue
        try:
            ebx = parse_ebx(raw)
            classes, insts = walk_ebx_instances(ebx)
        except Exception:
            continue
        reach_bp = _build_weapon_customization_reachability(base_p, opened_mods_bp, asset)
        r_guids_bp = reach_bp["reachable_guids"] if reach_bp.get("has_customization") and reach_bp.get("reachable_guids") else None
        reach_info = _resolve_playable_weapon_instances(ebx, classes, insts, reachable_guids=r_guids_bp)
        unplayable = reach_info["unplayable_insts"]
        bolt_ffds = reach_info["bolt_action_ffds"]

        plist: list[dict[str, Any]] = []
        for idx, cidx, cname, fbase, sz, is_exp in insts:
            if idx in unplayable:
                continue
            scalars = _walk_instance_scalars(ebx, classes, cidx, fbase)
            if not scalars:
                continue
            if only_ads and cname == "WeaponZoomLevelData" and fp_target.startswith("AnimationSettings."):
                rfov = next((s["value"] for s in scalars if s["field_path"] == "RenderFov"), None)
                if isinstance(rfov, (int, float)) and rfov >= 50:
                    continue
            ig = _ebx_inst_guid(ebx, classes, insts[idx])
            ig_str = str(uuid.UUID(bytes_le=ig)) if ig else ""
            for s in scalars:
                sfp = s["field_path"]
                if sfp != fp_target and not sfp.endswith("." + fp_target):
                    continue
                if cname == "FiringFunctionData" and idx in bolt_ffds and sfp in ("FireLogic.RateOfFire", "FireLogic.RateOfFireForBurst"):
                    continue
                orig = s["value"]
                if not isinstance(orig, (int, float)) or isinstance(orig, bool):
                    continue
                new_val: int | float = (orig * value) if op == "mul" else value
                if s["ftype"] in (FTYPE_INT8, FTYPE_UINT8, FTYPE_INT16, FTYPE_UINT16, FTYPE_INT32, FTYPE_UINT32, FTYPE_INT64, FTYPE_UINT64):
                    new_val = int(round(new_val))
                else:
                    new_val = round(float(new_val), 4)
                if new_val == orig:
                    continue
                plist.append({
                    "inst_idx": idx,
                    "inst_guid": ig_str,
                    "class_name": cname,
                    "field_path": sfp,
                    "value": new_val,
                    "orig": orig,
                })
        if plist:
            asset_patches[asset] = plist
            total_fields += len(plist)
            summary.append({"asset": asset, "label": _friendly_weapon_name(asset, simplified=True), "count": len(plist)})
    return {
        "asset_patches": asset_patches,
        "weapon_count": len(asset_patches),
        "field_count": total_fields,
        "summary": summary,
    }


def batch_dampen_high_rof_shake_in_fbmod(
    mod_path: str | Path,
    *,
    rof_threshold: float = 600.0,
    target_shake: float = 0.5,
    only_custom_optics: bool = False,
) -> dict[str, Any]:
    """Scan all weapons in an .fbmod and build patches for ShakeAmount on high-RPM guns."""
    rdr = FbmodReader(str(mod_path))
    gmap = build_unlock_guid_map_from_reader(rdr)
    asset_patches: dict[str, list[dict[str, Any]]] = {}
    summary: list[dict[str, Any]] = []

    for rec in rdr.records:
        if rec.get("kind") != "ebx":
            continue
        name = str(rec.get("name", ""))
        if _classify_ebx_category(name) != "weapons" or name.lower().endswith("_gunsway"):
            continue
        try:
            raw = rdr.read_unpacked(rec)
            rofs = extract_weapon_rofs(raw)
            if not rofs or max(rofs) < rof_threshold:
                continue
            slots = inspect_weapon_optic_slots(raw, guid_to_name=gmap, merged_rof=max(rofs))
            patches: list[dict[str, Any]] = []
            for s in slots:
                if only_custom_optics and not s.get("is_custom_optic"):
                    continue
                ads = s.get("ads")
                if not ads:
                    continue
                for f in ads.get("fields", []):
                    if (
                        f["field_path"] == "AnimationSettings.ShakeAmount"
                        and isinstance(f["value"], (int, float))
                        and float(f["value"]) > target_shake + 1e-4
                    ):
                        patches.append({
                            "inst_idx": f["inst_idx"],
                            "inst_guid": f["inst_guid"],
                            "class_name": "WeaponZoomLevelData",
                            "field_path": "AnimationSettings.ShakeAmount",
                            "value": float(target_shake),
                        })
            if patches:
                asset_patches[name] = patches
                summary.append({
                    "asset": name,
                    "label": _friendly_weapon_name(name),
                    "max_rof": max(rofs),
                    "slot_count": len(patches),
                })
        except Exception:
            continue

    return {
        "asset_patches": asset_patches,
        "summary": summary,
        "weapon_count": len(summary),
        "field_count": sum(len(v) for v in asset_patches.values()),
    }


def _iter_base_dir_ebx(base_dir: Path) -> list[tuple[str, Path]]:
    """Enumerate all vanilla .ebx files under base_dir, returning (asset_name, file_path)."""
    if not base_dir or not base_dir.is_dir():
        return []
    ebx_root = base_dir / "ebx" if (base_dir / "ebx").is_dir() else base_dir
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    root_str = str(ebx_root)
    stack = [(root_str, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                        stack.append((entry.path, sub_rel))
                    elif name.lower().endswith(".ebx") and entry.is_file(follow_symlinks=False):
                        rel = f"{rel_prefix}/{name}" if rel_prefix else name
                        stem = rel[:-4]
                        asset = stem.replace("__", "/").lower() if "/" not in stem and "__" in stem else stem.lower()
                        if asset and asset not in seen:
                            seen.add(asset)
                            out.append((asset, Path(entry.path)))
        except OSError:
            continue
    return out


def _classify_weapon_companion_kind(asset_name: str, *, category: str = "weapons") -> str | None:
    """Classify a weapon/gadget sub-asset as a foldable companion ('gunsway' / 'bullet' / 'visual' / 'aux') or None."""
    leaf = asset_name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if (
        leaf.endswith("_gunsway")
        or "gunsway" in leaf
        or leaf.startswith("gsmod_")
        or leaf.startswith("sway_")
        or leaf.endswith("_recoil")
        or leaf.endswith("_dispersion")
    ):
        return "gunsway"
    if category in ("gadgets", "maps_vehicles") and (
        "projectile" in leaf
        or "explosion" in leaf
        or leaf.endswith("_bullet")
        or leaf.endswith("_shell")
    ):
        return "bullet"
    if leaf.startswith("ve_") or "dof" in leaf:
        return "visual"
    if any(
        leaf.endswith(suf) or suf in leaf
        for suf in ("_zoomlevel", "_zoom", "_bipod", "_modifier", "_proxy", "_camera")
    ):
        return "aux"
    return None


_NON_TUNABLE_PRIMARY_CLASS_PREFIXES = (
    "Sound",
    "NewWave",
    "WaveAsset",
    "Audio",
    "VoiceOver",
    "Mixer",
    "ImpulseResponse",
    "Emitter",
    "Particle",
    "EffectBlueprint",
    "EffectEntity",
    "VisualEnvironment",
    "LensFlare",
    "Decal",
    "Shader",
    "SurfaceShader",
    "Texture",
    "RigidMesh",
    "SkinnedMesh",
    "CompositeMesh",
    "MeshAsset",
    "MeshVariation",
    "ObjectVariation",
    "Skeleton",
    "AntState",
    "AntPackage",
    "AntProject",
    "Ragdoll",
    "Cloth",
    "Havok",
    "PhysicsResource",
    "NetworkRegistry",
    "ColorGrading",
    "Enlighten",
    "LightProbe",
    "BlueprintBundle",
    "UnlockAsset",
    "ValueUnlock",
    "SoldierWeaponUnlock",
    "CustomizationUnlock",
    "VisualUnlock",
    "AwardData",
    "DogTag",
    "Codex",
    "Battlepack",
)

_TUNABLE_GAMEPLAY_CLASS_SUBSTRINGS = (
    "Weapon",
    "Firing",
    "GunSway",
    "Bullet",
    "Missile",
    "Grenade",
    "Projectile",
    "Explosion",
    "Vehicle",
    "Chassis",
    "Engine",
    "Gearbox",
    "AeroDynamic",
    "Wing",
    "Propeller",
    "Turret",
    "Armor",
    "Health",
    "Damage",
    "SupplySphere",
    "Gadget",
    "Medkit",
    "Ammo",
    "ZoomLevel",
    "Aiming",
    "SoldierAim",
    "Recoil",
    "Dispersion",
    "GameMode",
    "Spawner",
    "Ticket",
    "Reinforcement",
    "Behemoth",
    "Modifier",
)


def _read_ebx_instance_classes(raw_ebx: bytes) -> list[str]:
    """Return the list of EBX instance class names (primary first), or [] if unreadable."""
    try:
        ebx = parse_ebx(raw_ebx)
        _, insts = walk_ebx_instances(ebx)
        return [str(it[2] or "") for it in insts if it and len(it) >= 3]
    except Exception:
        return []


def _read_ebx_primary_class(raw_ebx: bytes) -> str:
    """Return the root/primary EBX instance class name, or '' if unreadable."""
    classes = _read_ebx_instance_classes(raw_ebx)
    return classes[0] if classes else ""


def _is_non_tunable_ebx_primary_class(raw_ebx: bytes) -> bool:
    """Return True when an EBX is purely audio/VFX/mesh/texture/animation or has no gameplay instances."""
    classes = _read_ebx_instance_classes(raw_ebx)
    if not classes:
        return False
    root_cls = classes[0]
    if root_cls.startswith(_NON_TUNABLE_PRIMARY_CLASS_PREFIXES) or "UnlockAsset" in root_cls:
        return True
    # Require at least one real gameplay/tunable instance class inside the EBX so
    # custom-named ObjectBlueprint/SpatialPrefabBlueprint VFX or sound wrappers are excluded.
    return not any(
        any(tok in cls_name for tok in _TUNABLE_GAMEPLAY_CLASS_SUBSTRINGS)
        for cls_name in classes
    )


def _classify_ebx_by_primary_class(raw_ebx: bytes) -> str | None:
    """Fallback classifier using EBX root/primary class type when filepath heuristics return 'other'."""
    root_cls = _read_ebx_primary_class(raw_ebx)
    if not root_cls:
        return None
    if root_cls in ("SoldierWeaponBlueprint", "SoldierWeaponData", "WeaponFiringData", "GunSwayData", "BulletEntityData"):
        return "weapons"
    if root_cls in ("VehicleBlueprint", "VehicleEntityData", "ChassisComponentData"):
        return "maps_vehicles"
    return None


def _fold_weapon_bullets_by_imports(
    by_asset: dict[str, dict[str, Any]],
    *,
    base_dir: Path | None = None,
    mod_ebx_raw: dict[str, bytes] | None = None,
) -> None:
    """Fold shared bullet EBX assets (e.g. gameplay/weapons/bullets/*) into weapons that actually import them."""
    bullet_guids: dict[bytes, str] = {}
    bullet_items: dict[str, dict[str, Any]] = {}
    for low, item in list(by_asset.items()):
        if item.get("category") != "weapons":
            continue
        padded = "/" + low.strip("/") + "/"
        leaf_b = low.rsplit("/", 1)[-1]
        if "/bullets/" not in padded and not leaf_b.endswith("_bullet"):
            continue
        raw: bytes | None = (mod_ebx_raw or {}).get(low)
        if raw is None and base_dir is not None:
            sp = find_base_ebx(base_dir, item["asset"])
            if sp is not None and sp.is_file():
                try:
                    with open(sp, "rb") as fh:
                        raw = fh.read(64)
                except OSError:
                    raw = None
        if raw and len(raw) >= 56:
            bullet_guids[raw[40:56]] = low
            bullet_items[low] = item

    if not bullet_guids:
        return

    folded_bullets: set[str] = set()
    for low, item in list(by_asset.items()):
        if item.get("category") != "weapons" or low in bullet_items:
            continue
        if _classify_weapon_companion_kind(item["asset"]) is not None:
            continue
        raw_w: bytes | None = (mod_ebx_raw or {}).get(low)
        if raw_w is None and base_dir is not None:
            sp = find_base_ebx(base_dir, item["asset"])
            if sp is not None and sp.is_file():
                try:
                    raw_w = sp.read_bytes()
                except OSError:
                    raw_w = None
        if not raw_w or len(raw_w) < 64:
            continue
        try:
            ebx_w = parse_ebx(raw_w)
        except Exception:
            continue
        existing_comps = {c["asset"].lower() for c in (item.get("companion_assets") or [])}
        for imp in ebx_w.get("imports") or ():
            b_low = bullet_guids.get(imp[:16])
            if not b_low or b_low in existing_comps:
                continue
            b_item = bullet_items[b_low]
            item.setdefault("companion_assets", []).append({
                "asset": b_item["asset"],
                "kind": "bullet",
                "label": b_item["label"],
                "label_tw": b_item.get("label_tw", b_item["label"]),
                "label_en": b_item.get("label_en", b_item["label"]),
                "source": b_item.get("source", "vanilla"),
                "source_mod": b_item.get("source_mod", "游戏本体"),
            })
            existing_comps.add(b_low)
            folded_bullets.add(b_low)

    for b_low in folded_bullets:
        by_asset.pop(b_low, None)


_VEH_DIR_RE = re.compile(
    r"^(?P<prefix>(?:xpack[^/]*/)?gameplay/vehicles/(?P<vdir>[^/]+)/)",
    re.IGNORECASE,
)

_VEH_TOKEN_ALIASES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("ft-17", "ft17", "renault-ft17", "renault_ft17"), ("fra_renault-ft17", "ft17", "ft-17")),
    (("a7v",), ("ger_a7v", "a7v")),
    (("putilov", "garford"), ("ru_putilovgarford", "putilov")),
    (("bristol", "spbristol"), ("gbr_bristol_f2b", "bristol")),
    (("markv", "mk5", "mark5"), ("gbr_markv", "markv")),
    (("rumpler",), ("ahu_rumpler_ci", "rumpler")),
    (("salmson",), ("fra_salmson_2", "salmson")),
    (("halberstadt",), ("ger_halberstadt_clii", "halberstadt")),
    (("zeppelin",), ("ger_zeppelin_l30", "zeppelin")),
    (("char-2c", "char_2c", "char2c"), ("fra_char_2c", "fra_char-2c", "char_2c")),
    (("armoredtrain", "armouredtrain"), ("rus_armoredtrain", "armoredtrain")),
    (("rollsroyce",), ("gbr_rollsroyce_armoredcar", "rollsroyce")),
    (("dodgescoutcar", "scoutcar"), ("usa_dodgescoutcar", "dodgescoutcar")),
    (("astratorres",), ("astratorresairship", "astratorres")),
    (("horse",), ("horse",)),
)


def _classify_vehicle_sub_group(asset_path: str, root_cls: str = "") -> str:
    """Classify a top-level maps_vehicles item into land / air / behemoth_static / map / vehicle_other."""
    low = asset_path.replace("\\", "/").lower()
    padded = "/" + low.strip("/") + "/"
    if "/levels/" in padded or "/gamemodes/" in padded or root_cls in ("SubWorldData", "WorldPartData"):
        return "map"
    if any(k in low for k in (
        "zeppelin", "armoredtrain", "armouredtrain", "dreadnought", "behemoth",
        "char_2c", "char-2c", "astratorres", "stationary", "fieldgun", "fk96",
        "howitzer", "qf1", "coastal", "aa_gun", "aagun",
    )):
        return "behemoth_static"
    if any(k in low for k in (
        "rumpler", "salmson", "bristol", "halberstadt", "bomber", "fighter",
        "attackplane", "airplane", "aircraft", "plane", "dr1", "fokker",
        "spad", "sopwith", "albatros", "gotha", "caproni", "ilya", "wings",
    )):
        return "air"
    if any(k in low for k in (
        "ft17", "ft-17", "renault", "a7v", "markv", "mk5", "putilov",
        "rollsroyce", "dodgescoutcar", "stchamond", "artillerytruck",
        "landship", "tank", "armoredcar", "scoutcar", "horse", "cavalry",
        "motorcycle", "boat", "torpedoboat", "destroyer", "landingcraft",
    )):
        return "land"
    return "vehicle_other"


def _classify_vehicle_companion_kind(asset_path: str, root_cls: str = "") -> str:
    """Classify a folded vehicle companion asset into veh_weapon / bullet / veh_config."""
    low = asset_path.replace("\\", "/").lower()
    padded = "/" + low.strip("/") + "/"
    leaf = low.rsplit("/", 1)[-1]
    if (
        root_cls == "WeaponFiringDataAsset"
        or "/weapondata/" in padded
        or "_firing" in leaf
        or leaf.endswith("_gun")
        or "cannon" in leaf
        or "lmg_" in leaf
        or "hmg_" in leaf
    ):
        return "veh_weapon"
    if (
        root_cls in ("ProjectileBlueprint", "BulletEntityData")
        or any(tok in leaf for tok in ("_bomb", "_damage", "_shell", "_projectile", "_explosion", "_grenade", "_rocket", "_torpedo"))
    ):
        return "bullet"
    return "veh_config"


def _fold_vehicle_companions(
    by_asset: dict[str, dict[str, Any]],
    *,
    base_dir: Path | None = None,
    mod_ebx_raw: dict[str, bytes] | None = None,
) -> None:
    """Fold vehicle weapons, bombs/projectiles, wing configs, and sub-variants into their canonical VehicleBlueprint parent."""
    def _read_raw(asset: str, low: str) -> bytes | None:
        raw = (mod_ebx_raw or {}).get(low)
        if raw is None and base_dir is not None:
            sp = find_base_ebx(base_dir, asset)
            if sp is not None and sp.is_file():
                try:
                    raw = sp.read_bytes()
                except OSError:
                    raw = None
        return raw

    mv_items: dict[str, dict[str, Any]] = {
        low: it for low, it in by_asset.items() if it.get("category") == "maps_vehicles"
    }
    if not mv_items:
        return

    root_cls_cache: dict[str, str] = {}
    file_guid_to_low: dict[bytes, str] = {}
    imports_cache: dict[str, list[bytes]] = {}
    for low, it in mv_items.items():
        raw = _read_raw(it["asset"], low)
        if raw and len(raw) >= 64:
            file_guid_to_low[raw[40:56]] = low
            try:
                p = parse_ebx(raw)
                imports_cache[low] = [imp[:16] for imp in (p.get("imports") or ())]
                _, insts = walk_ebx_instances(p)
                if insts:
                    root_cls_cache[low] = str(insts[0][2] or "")
            except Exception:
                pass

    # Step 1: Identify canonical parent VehicleBlueprint per gameplay/vehicles/<vdir>/ folder
    vdir_buckets: dict[str, list[str]] = {}
    standalone_parents: set[str] = set()
    for low in mv_items:
        m = _VEH_DIR_RE.match(low)
        if m:
            vdir = m.group("vdir").lower()
            if vdir != "common":
                vdir_buckets.setdefault(m.group("prefix").lower(), []).append(low)
                continue
        if root_cls_cache.get(low) == "VehicleBlueprint":
            standalone_parents.add(low)

    def _is_subvariant_leaf(leaf: str) -> bool:
        return (
            leaf.endswith(("_sp", "_prologue", "_short", "_snow", "_gasmask", "_aa", "_alt", "_broken"))
            or "_short_" in leaf
        )

    parent_by_vprefix: dict[str, str] = {}
    all_parents: set[str] = set(standalone_parents)
    for vprefix, lows in vdir_buckets.items():
        vdir = vprefix.rstrip("/").rsplit("/", 1)[-1]
        vdir_norm = vdir.replace("-", "_")

        def _parent_rank(cand_low: str) -> tuple[int, int, int, int, str]:
            leaf = cand_low.rsplit("/", 1)[-1]
            leaf_norm = leaf.replace("-", "_")
            is_vbp = 0 if root_cls_cache.get(cand_low) == "VehicleBlueprint" else 1
            is_sub = 1 if _is_subvariant_leaf(leaf) else 0
            exact = 0 if (leaf_norm == vdir_norm or leaf_norm.endswith("_" + vdir_norm)) else 1
            depth = cand_low.count("/")
            return (is_vbp, is_sub, exact, depth, len(leaf), cand_low)

        best_low = min(lows, key=_parent_rank)
        parent_by_vprefix[vprefix] = best_low
        all_parents.add(best_low)

    folded_lows: set[str] = set()

    def _attach(parent_low: str, child_low: str) -> None:
        if parent_low == child_low or child_low in all_parents:
            return
        parent = by_asset.get(parent_low)
        child = mv_items.get(child_low)
        if not parent or not child:
            return
        existing = {c["asset"].lower() for c in (parent.get("companion_assets") or [])}
        if child_low in existing:
            return
        ckind = _classify_vehicle_companion_kind(child["asset"], root_cls_cache.get(child_low, ""))
        parent.setdefault("companion_assets", []).append({
            "asset": child["asset"],
            "kind": ckind,
            "label": child["label"],
            "label_tw": child.get("label_tw", child["label"]),
            "label_en": child.get("label_en", child["label"]),
            "source": child.get("source", "vanilla"),
            "source_mod": child.get("source_mod", "游戏本体"),
        })
        folded_lows.add(child_low)

    # Step 2: Fold all assets inside each vehicle's own folder into its canonical parent
    for vprefix, lows in vdir_buckets.items():
        p_low = parent_by_vprefix[vprefix]
        for cand_low in lows:
            if cand_low != p_low:
                _attach(p_low, cand_low)

    # Step 3a: 2-hop import closure from each vehicle parent (+ its same-folder companions)
    # pulls in shared common/weapondata, common/configs/wings, common/equipmentdata, and *_projectile_vehicle
    for p_low in list(all_parents):
        p_item = by_asset.get(p_low)
        if not p_item:
            continue
        frontier = [p_low] + [c["asset"].lower() for c in (p_item.get("companion_assets") or [])]
        visited: set[str] = set(frontier)
        for _hop in range(2):
            next_frontier: list[str] = []
            for cur_low in frontier:
                for imp_fg in imports_cache.get(cur_low, ()):
                    dep_low = file_guid_to_low.get(imp_fg)
                    if not dep_low or dep_low in visited or dep_low in all_parents:
                        continue
                    # Never fold map SubWorldData/levels into a vehicle
                    if "/levels/" in ("/" + dep_low + "/") or root_cls_cache.get(dep_low) in ("SubWorldData", "WorldPartData"):
                        continue
                    visited.add(dep_low)
                    _attach(p_low, dep_low)
                    next_frontier.append(dep_low)
            frontier = next_frontier
            if not frontier:
                break

    # Step 3b: Token fallback for common/weapondata, common/configs, and *_putilov/*_ft-17 assets
    # linked indirectly through filtered-out UnlockAssets
    for cand_low in list(mv_items.keys()):
        if cand_low in all_parents or cand_low in folded_lows:
            continue
        if "/levels/" in ("/" + cand_low + "/") or "/gamemodes/" in ("/" + cand_low + "/"):
            continue
        if root_cls_cache.get(cand_low) in ("SubWorldData", "WorldPartData"):
            continue
        for child_tokens, parent_tokens in _VEH_TOKEN_ALIASES:
            if any(tok in cand_low for tok in child_tokens):
                matched_parents = [
                    p_low for p_low in all_parents
                    if any(ptok in p_low for ptok in parent_tokens)
                ]
                for p_low in matched_parents:
                    _attach(p_low, cand_low)
                if matched_parents:
                    break

    # Step 3c: Group remaining orphan common/ sibling families that lack a VehicleBlueprint in base_dir
    # (e.g., bomber_body + bomber_elevator/aileron/rudder + bomber_*_firing; heavybomber_*; dreadnought_shell_*;
    #  and same-folder common/weapondata/<veh_sub>/* such as fra_saint-chamond or gbr_bl9)
    orphan_families: dict[str, list[str]] = {}
    for cand_low in list(mv_items.keys()):
        if cand_low in all_parents or cand_low in folded_lows:
            continue
        padded = "/" + cand_low + "/"
        if "/levels/" in padded or "/gamemodes/" in padded:
            continue
        leaf = cand_low.rsplit("/", 1)[-1]
        fam_key: str | None = None
        if leaf.startswith("heavybomber_"):
            fam_key = "fam:heavybomber"
        elif leaf.startswith("bomber_") or "_firing_bomber" in leaf:
            fam_key = "fam:bomber"
        elif leaf.startswith("dreadnought_"):
            fam_key = "fam:dreadnought"
        elif "/common/weapondata/" in padded:
            tail = cand_low.split("/common/weapondata/", 1)[1]
            if "/" in tail:
                fam_key = "fam:wd:" + tail.rsplit("/", 1)[0]
        if fam_key:
            orphan_families.setdefault(fam_key, []).append(cand_low)

    for fam_key, lows in orphan_families.items():
        if len(lows) < 2:
            continue
        def _orphan_rank(cl: str) -> tuple[int, int, str]:
            lf = cl.rsplit("/", 1)[-1]
            is_body = 0 if lf.endswith(("_body", "_shell_firing")) else 1
            is_broken = 1 if lf.endswith(("_broken", "_uidata")) else 0
            return (is_broken, is_body, len(lf), cl)
        rep_low = min(lows, key=_orphan_rank)
        all_parents.add(rep_low)
        for cl in lows:
            if cl != rep_low:
                _attach(rep_low, cl)

    for fl in folded_lows:
        by_asset.pop(fl, None)

    # Step 4: Tag sub_group on all remaining maps_vehicles items
    for low, it in by_asset.items():
        if it.get("category") == "maps_vehicles":
            it["sub_group"] = _classify_vehicle_sub_group(it["asset"], root_cls_cache.get(low, ""))


def _fold_weapon_companions(
    by_asset: dict[str, dict[str, Any]],
    *,
    base_dir: Path | None = None,
    mod_ebx_raw: dict[str, bytes] | None = None,
) -> None:
    """Fold weapon, gadget & vehicle companion sub-assets (gunsway, projectiles/explosions, bullets via imports, ve_dof, aux) into their parent."""
    for target_cat in ("weapons", "gadgets", "maps_vehicles"):
        main_by_dir: dict[str, list[tuple[str, str]]] = {}
        main_by_exact: dict[str, dict[str, Any]] = {}
        companions: list[tuple[str, str, dict[str, Any]]] = []

        for low, item in list(by_asset.items()):
            if item.get("category") != target_cat:
                continue
            ckind = _classify_weapon_companion_kind(item["asset"], category=target_cat)
            if ckind is None:
                folder = low.rsplit("/", 1)[0] if "/" in low else ""
                leaf = low.rsplit("/", 1)[-1]
                main_by_dir.setdefault(folder, []).append((low, leaf))
                main_by_exact[low] = item
            else:
                companions.append((low, ckind, item))

        for low, ckind, item in companions:
            folder = low.rsplit("/", 1)[0] if "/" in low else ""
            leaf = low.rsplit("/", 1)[-1]
            candidates = main_by_dir.get(folder)
            if not candidates:
                # Cross-folder fallback for shared gsmod_* files (e.g. gsmod_underbarrel_monogrip_sips_maximsmg -> maximsmg)
                if target_cat == "weapons" and ckind == "gunsway" and leaf.startswith("gsmod_"):
                    cross = [(len(mlow.rsplit("/", 1)[-1]), mlow) for mlow in main_by_exact if mlow.rsplit("/", 1)[-1] and mlow.rsplit("/", 1)[-1] in leaf]
                    if cross:
                        cross.sort(reverse=True)
                        candidates = [(cross[0][1], cross[0][1].rsplit("/", 1)[-1])]
                if not candidates:
                    continue

            parent_low: str | None = None
            # 1. Exact stem match after stripping known prefix/suffix
            stripped = leaf
            for pre in ("ve_isdof_", "ve_dof_", "gsmod_", "sway_"):
                if stripped.startswith(pre):
                    stripped = stripped[len(pre):]
                    break
            for suf in ("_gunsway", "_projectile", "_explosion", "_zoomlevel", "_zoom", "_bipod", "_modifier", "_proxy", "_camera", "_recoil", "_dispersion", "_dof"):
                if stripped.endswith(suf):
                    stripped = stripped[:-len(suf)]
                    break
            if stripped:
                exact_cand = f"{folder}/{stripped}" if folder else stripped
                if exact_cand in main_by_exact:
                    parent_low = exact_cand

            # 2. Longest main leaf contained in companion leaf (e.g. barm1918a2_trench_gunsway -> barm1918a2)
            if parent_low is None:
                matched_cands = [(len(mleaf), mlow) for mlow, mleaf in candidates if mleaf and mleaf in leaf]
                if matched_cands:
                    matched_cands.sort(reverse=True)
                    parent_low = matched_cands[0][1]

            # 3. Folder-name main fallback, else shortest main leaf in folder
            if parent_low is None:
                folder_leaf = folder.rsplit("/", 1)[-1] if folder else ""
                for mlow, mleaf in candidates:
                    if mleaf == folder_leaf:
                        parent_low = mlow
                        break
            if parent_low is None:
                candidates_sorted = sorted(candidates, key=lambda x: (len(x[1]), x[1]))
                parent_low = candidates_sorted[0][0]

            parent = by_asset.get(parent_low)
            if not parent:
                continue
            comp_list = parent.setdefault("companion_assets", [])
            comp_list.append({
                "asset": item["asset"],
                "kind": ckind,
                "label": item["label"],
                "label_tw": item.get("label_tw", item["label"]),
                "label_en": item.get("label_en", item["label"]),
                "source": item.get("source", "vanilla"),
                "source_mod": item.get("source_mod", "游戏本体"),
            })
            by_asset.pop(low, None)

    _fold_weapon_bullets_by_imports(by_asset, base_dir=base_dir, mod_ebx_raw=mod_ebx_raw)
    _fold_vehicle_companions(by_asset, base_dir=base_dir, mod_ebx_raw=mod_ebx_raw)

    # Track shared companion assets (e.g. shared bullet/projectile EBX referenced by multiple weapons)
    comp_users: dict[str, list[str]] = {}
    for item in by_asset.values():
        parent_lbl = str(item.get("label") or item.get("asset") or "")
        for c in (item.get("companion_assets") or []):
            c_low = str(c.get("asset") or "").lower()
            if c_low:
                users = comp_users.setdefault(c_low, [])
                if parent_lbl and parent_lbl not in users:
                    users.append(parent_lbl)

    kind_rank_all = {"gunsway": 0, "veh_weapon": 0, "bullet": 1, "veh_config": 2, "aux": 3, "visual": 4}
    for item in by_asset.values():
        comps = item.get("companion_assets")
        if not comps:
            continue
        # If any folded companion (e.g. bullet/projectile/gunsway/veh_weapon) was modified by a Mod,
        # promote a vanilla parent weapon/gadget/vehicle so Mod-only tweaks are never buried under vanilla.
        if item.get("source") == "vanilla":
            for c in comps:
                if c.get("source") in ("mod_override", "mod_added"):
                    item["source"] = "mod_override"
                    if c.get("source_mod") and c.get("source_mod") != "游戏本体":
                        item["source_mod"] = c["source_mod"]
                    item["mod_via_companion"] = True
                    break
        for c in comps:
            c_low = str(c.get("asset") or "").lower()
            c["shared_by"] = list(comp_users.get(c_low, []))
        comps.sort(key=lambda c: (kind_rank_all.get(c["kind"], 9), c["asset"].lower()))
        has_gunsway = any(c["kind"] == "gunsway" for c in comps)
        has_visual = any(c["kind"] == "visual" for c in comps)
        if item.get("category") == "maps_vehicles":
            n_wep = sum(1 for c in comps if c["kind"] == "veh_weapon")
            n_bul = sum(1 for c in comps if c["kind"] == "bullet")
            n_cfg = sum(1 for c in comps if c["kind"] in ("veh_config", "aux"))
            parts_cn = []
            parts_en = []
            if n_wep:
                parts_cn.append(f"{n_wep} 武器")
                parts_en.append(f"{n_wep} weapon")
            if n_bul:
                parts_cn.append(f"{n_bul} 弹药/炸弹")
                parts_en.append(f"{n_bul} ordnance")
            if n_cfg:
                parts_cn.append(f"{n_cfg} 配置/变体")
                parts_en.append(f"{n_cfg} config")
            if parts_cn:
                item["role_desc"] = f"可调：车体与机动 · 已归并 {' / '.join(parts_cn)}"
                item["role_desc_en"] = f"Tunable: chassis & mobility · folded {' / '.join(parts_en)}"
        else:
            if has_gunsway and "后座" not in (item.get("role_desc") or ""):
                item["role_desc"] = (item.get("role_desc") or "可调：开镜/腰射晃动、射速与弹药") + "、后座与扩散"
                if item.get("role_desc_en") and "recoil" not in item["role_desc_en"].lower():
                    item["role_desc_en"] = item["role_desc_en"] + ", recoil & dispersion"
            if has_visual and "景深" not in (item.get("role_desc") or ""):
                item["role_desc"] = (item.get("role_desc") or "") + "（含景深附属）"


def list_tunable_assets_combined(
    *,
    base_dir: str | Path | None = None,
    mod_paths: list[str | Path] | None = None,
    include_base: bool = True,
    progress_cb: Any = None,
) -> dict[str, Any]:
    """Merge vanilla base_dir EBX and one or more selected .fbmod files into one unified list.

    Optional ``progress_cb(percent: int, stage: str, message: str)`` receives real-time updates.
    """
    def _emit(pct: int, stage: str, msg: str) -> None:
        if callable(progress_cb):
            try:
                progress_cb(max(0, min(100, int(pct))), stage, msg)
            except Exception:
                pass

    by_asset: dict[str, dict[str, Any]] = {}
    base_p = Path(base_dir) if base_dir else None
    base_count = 0

    valid_mods = _sort_mods_by_fmm_order(mod_paths)
    if valid_mods:
        set_extra_glossary_dirs([p.parent for p in valid_mods])
    mod_ebx_raw: dict[str, bytes] = {}

    has_base = bool(include_base and base_p is not None and base_p.is_dir())
    # Progress budget: base_dir 0..65% (if enabled), mods 65..92%, sort/classify 92..100%
    base_end_pct = 65 if (has_base and valid_mods) else (90 if has_base else 0)
    mod_start_pct = base_end_pct
    mod_end_pct = 92

    if has_base and base_p is not None:
        ebx_root = base_p / "ebx" if (base_p / "ebx").is_dir() else base_p
        _emit(3, "scan_base", f"正在扫描游戏本体目录：{ebx_root.name}…")
        try:
            top_entries = list(os.scandir(str(ebx_root)))
        except OSError:
            top_entries = []
        top_total = max(1, len(top_entries))
        seen_base: set[str] = set()

        for top_idx, top_entry in enumerate(top_entries):
            top_name = top_entry.name
            top_low = top_name.lower()
            if top_entry.is_dir(follow_symlinks=False) and top_low in _SKIP_TOP_DIRS:
                pct = 3 + int((base_end_pct - 3) * (top_idx + 1) / top_total)
                _emit(pct, "scan_base", f"跳过非玩法目录 {top_idx + 1}/{top_total}（{top_name}）…")
                continue
            if top_entry.is_file(follow_symlinks=False):
                if top_name.lower().endswith(".ebx"):
                    stem = top_name[:-4]
                    asset = stem.replace("__", "/").lower() if "__" in stem else stem.lower()
                    cat = _classify_ebx_category(asset)
                    if asset and asset not in seen_base and _is_experience_tunable_asset(asset, cat):
                        try:
                            raw_b = Path(top_entry.path).read_bytes()
                            if len(raw_b) >= 32 and _is_non_tunable_ebx_primary_class(raw_b):
                                continue
                            fsize = len(raw_b)
                        except OSError:
                            fsize = 0
                        seen_base.add(asset)
                        base_count += 1
                        by_asset[asset] = {
                            "asset": asset,
                            "label": _friendly_weapon_name(asset, simplified=True),
                            "label_tw": _friendly_weapon_name(asset, simplified=False),
                            "label_en": _friendly_weapon_name_en(asset),
                            "role_desc": _describe_asset_role(asset, cat),
                            "role_desc_en": _describe_asset_role_en(asset, cat),
                            "category": cat,
                            "size": fsize,
                            "source": "vanilla",
                            "source_mod": "游戏本体",
                        }
            elif top_entry.is_dir(follow_symlinks=False):
                stack = [(top_entry.path, top_name)]
                while stack:
                    cur_dir, rel_prefix = stack.pop()
                    try:
                        with os.scandir(cur_dir) as it:
                            for entry in it:
                                ename = entry.name
                                if entry.is_dir(follow_symlinks=False):
                                    sub_low = f"/{rel_prefix}/{ename}/".lower()
                                    if ename.lower() in _SKIP_TOP_DIRS or any(frag in sub_low for frag in _SKIP_PATH_FRAGMENTS):
                                        continue
                                    stack.append((entry.path, f"{rel_prefix}/{ename}"))
                                elif ename.lower().endswith(".ebx") and entry.is_file(follow_symlinks=False):
                                    rel = f"{rel_prefix}/{ename}"
                                    stem = rel[:-4]
                                    asset = stem.lower()
                                    cat = _classify_ebx_category(asset)
                                    if asset and asset not in seen_base and _is_experience_tunable_asset(asset, cat):
                                        try:
                                            raw_b = Path(entry.path).read_bytes()
                                            if len(raw_b) >= 32 and _is_non_tunable_ebx_primary_class(raw_b):
                                                continue
                                            fsize = len(raw_b)
                                        except OSError:
                                            fsize = 0
                                        seen_base.add(asset)
                                        base_count += 1
                                        by_asset[asset] = {
                                            "asset": asset,
                                            "label": _friendly_weapon_name(asset, simplified=True),
                                            "label_tw": _friendly_weapon_name(asset, simplified=False),
                                            "label_en": _friendly_weapon_name_en(asset),
                                            "role_desc": _describe_asset_role(asset, cat),
                                            "role_desc_en": _describe_asset_role_en(asset, cat),
                                            "category": cat,
                                            "size": fsize,
                                            "source": "vanilla",
                                            "source_mod": "游戏本体",
                                        }
                                        if base_count % 200 == 0:
                                            pct = 3 + int((base_end_pct - 3) * (top_idx + 0.5) / top_total)
                                            _emit(pct, "scan_base", f"正在扫描游戏本体（{top_name}）… 已筛选 {base_count:,} 条可调玩法资产")
                    except OSError:
                        continue
            pct = 3 + int((base_end_pct - 3) * (top_idx + 1) / top_total)
            _emit(pct, "scan_base", f"已扫描目录 {top_idx + 1}/{top_total}（{top_name}），已筛选 {base_count:,} 条可调资产")

    mod_names: list[str] = []
    mod_count = 0
    total_mods = len(valid_mods)
    for m_idx, p in enumerate(valid_mods):
        pct = mod_start_pct + int((mod_end_pct - mod_start_pct) * m_idx / max(1, total_mods))
        _emit(pct, "scan_mods", f"正在解析 Mod ({m_idx + 1}/{total_mods})：{p.name}…")
        try:
            rdr = FbmodReader(str(p))
        except Exception:
            continue
        mod_names.append(p.name)
        for rec in rdr.records:
            if rec.get("kind") != "ebx":
                continue
            # Skip empty / bundle-only / handler-only records that have no unpacked EBX bytes
            if int(rec.get("index", -1)) < 0 or int(rec.get("size", 0)) < 32:
                continue
            name = str(rec.get("name", ""))
            cat = _classify_ebx_category(name)
            rec_raw: bytes | None = None
            if cat == "other":
                try:
                    rec_raw = rdr.read_unpacked(rec)
                    if rec_raw and len(rec_raw) >= 32:
                        cls_cat = _classify_ebx_by_primary_class(rec_raw)
                        if cls_cat:
                            cat = cls_cat
                except Exception:
                    rec_raw = None
            if not _is_experience_tunable_asset(name, cat, is_from_mod=True):
                continue
            # Filter out Mod-added audio/VFX/mesh/texture/animation EBX assets placed inside
            # vehicle/weapon folders (e.g. custom jet RPM audio, hit_dust/hit_flame VFX).
            try:
                if rec_raw is None:
                    rec_raw = rdr.read_unpacked(rec)
                if rec_raw and len(rec_raw) >= 32 and _is_non_tunable_ebx_primary_class(rec_raw):
                    continue
            except Exception:
                pass
            low = name.lower()
            if cat == "weapons" and ("/bullets/" in ("/" + low + "/") or _classify_weapon_companion_kind(name) is None):
                try:
                    if rec_raw is None:
                        rec_raw = rdr.read_unpacked(rec)
                    if rec_raw and len(rec_raw) >= 64:
                        mod_ebx_raw[low] = rec_raw
                except Exception:
                    pass
            existed_in_base = low in by_asset and by_asset[low]["source"] == "vanilla"
            is_added = bool(int(rec.get("flags", 0)) & 0x08) or (include_base and base_count > 0 and not existed_in_base and low not in by_asset)
            src_kind = "mod_added" if is_added else "mod_override"
            if low not in by_asset or by_asset[low]["source"] == "vanilla":
                mod_count += 1
            by_asset[low] = {
                "asset": name,
                "label": _friendly_weapon_name(name, simplified=True),
                "label_tw": _friendly_weapon_name(name, simplified=False),
                "label_en": _friendly_weapon_name_en(name),
                "role_desc": _describe_asset_role(name, cat),
                "role_desc_en": _describe_asset_role_en(name, cat),
                "category": cat,
                "size": int(rec.get("size", 0)),
                "source": src_kind,
                "source_mod": p.name,
            }
        pct_done = mod_start_pct + int((mod_end_pct - mod_start_pct) * (m_idx + 1) / max(1, total_mods))
        _emit(pct_done, "scan_mods", f"已解析 Mod ({m_idx + 1}/{total_mods})：{p.name}（累计叠加 {mod_count:,} 条 Mod EBX）")

    _emit(95, "finalize", f"正在归并同枪附属文件与弹药引用并分类排序 {len(by_asset):,} 条可调资产…")
    _fold_weapon_companions(by_asset, base_dir=base_p, mod_ebx_raw=mod_ebx_raw)
    counts = {"weapons": 0, "gadgets": 0, "maps_vehicles": 0, "other": 0}
    src_counts = {"vanilla": 0, "mod_override": 0, "mod_added": 0}
    items = list(by_asset.values())
    # Apply optional user/Mod *.glossary.json asset name/description overrides
    for it in items:
        ov = explain_asset_i18n(it["asset"])
        if ov["zh"]:
            it["label"] = ov["zh"]
        if ov["zh_tw"]:
            it["label_tw"] = ov["zh_tw"]
        if ov["en"]:
            it["label_en"] = ov["en"]
        if ov["desc_zh"]:
            it["role_desc"] = ov["desc_zh"]
        if ov["desc_en"]:
            it["role_desc_en"] = ov["desc_en"]
    # Disambiguate any items sharing the exact same (category, label) so users never see identical duplicate rows
    label_freq: dict[tuple[str, str], int] = {}
    for it in items:
        key = (it["category"], it["label"])
        label_freq[key] = label_freq.get(key, 0) + 1
    for it in items:
        key = (it["category"], it["label"])
        if label_freq.get(key, 0) > 1:
            leaf = it["asset"].replace("\\", "/").rsplit("/", 1)[-1]
            it["label"] = f"{it['label']} ({leaf})"
            if it.get("label_tw"):
                it["label_tw"] = f"{it['label_tw']} ({leaf})"
            if it.get("label_en"):
                it["label_en"] = f"{it['label_en']} ({leaf})"
    for it in items:
        counts[it["category"]] = counts.get(it["category"], 0) + 1
        src_counts[it["source"]] = src_counts.get(it["source"], 0) + 1

    # Prioritize mod assets before vanilla within each category so active mod tweaks surface first
    cat_order = {"weapons": 0, "gadgets": 1, "maps_vehicles": 2, "other": 3}
    src_order = {"mod_override": 0, "mod_added": 1, "vanilla": 2}
    items.sort(key=lambda x: (cat_order.get(x["category"], 9), src_order.get(x["source"], 9), x["asset"].lower()))
    _emit(99, "finalize", f"整理完成，共 {len(items):,} 条可调资产…")
    return {
        "base_dir": str(base_p) if base_p else "",
        "base_ebx_count": base_count,
        "mod_names": mod_names,
        "counts": counts,
        "source_counts": src_counts,
        "total_ebx": len(items),
        "items": items,
    }


_GSMOD_GUID_INDEX: dict[str, dict[bytes, str]] = {}
_GSMOD_WEAPON_USAGE: dict[str, dict[str, set[str]]] = {}

_GSMOD_NAME_ZH: tuple[tuple[str, str], ...] = (
    ("barrel_compensator", "制退器 · 后坐力倍率"),
    ("barrel_standard", "原厂枪管 · 后坐/散布回正倍率"),
    ("barrel_heavy", "重枪管 · 精度与散布倍率"),
    ("barrel_bayonett", "刺刀/枪口 · 手感倍率"),
    ("barrel_bayonet", "刺刀/枪口 · 手感倍率"),
    ("underbarrel_lmg_telescopic", "望远瞄具型 · 机枪稳定倍率"),
    ("underbarrel_lmg_optical", "光学瞄具型 · 机枪稳定倍率"),
    ("underbarrel_monogrip", "握把 · 后坐/散布倍率"),
    ("underbarrel_ergogrip", "握把 · 腰射散布倍率"),
    ("underbarrel_foregrip", "前握把 · 后坐控制倍率"),
    ("underbarrel_nounderbarrel", "无握把 · 首发/基准修正"),
    ("accessory_bipod", "脚架 · 架枪稳定倍率"),
    ("accessory_cheekriser", "腮托 · 开镜稳定倍率"),
    ("shotshell", "霰弹模式 · 手感修正"),
    ("recoiloffset_0l", "后坐方向 · 偏左切换"),
    ("recoiloffset_0r", "后坐方向 · 偏右切换"),
    ("recoiloffset", "后坐方向偏移"),
    ("suppression", "压制状态倍率"),
)

_GSMOD_FIELD_ZH: dict[str, tuple[str, str]] = {
    "RecoilMagnitudeMod": ("后坐力幅度倍率", "乘算此变种的垂直/综合后坐力幅度（<1 更稳，如 0.8 = 降 20% 后坐）"),
    "RecoilAngleMod": ("后坐角度倍率", "乘算开火时的后坐偏转角度"),
    "RecoilAmplitudeDecreaseFactorMod": ("后坐回正速度倍率", "乘算停火/射击间隙的后坐回复速度（>1 回正更快，如 1.75）"),
    "FirstShotRecoilMultiplierMod": ("首发后坐倍率修正", "乘算第一发子弹的额外跳动倍率"),
    "IncreasePerShotModifier": ("单发散布增量倍率", "乘算每发子弹增加的扩散角度（<1 连发更聚，如 0.5 = 减半）"),
    "MinAngleModifier": ("最小基础散布倍率", "乘算首发的最小散布角"),
    "MaxAngleModifier": ("最大散布上限倍率", "乘算持续连发时的最大散布角"),
    "DecreasePerSecondModifier": ("散布收束速度倍率", "乘算停火后准星收束速度（>1 收束更快）"),
    "ShootingRecoilDecreaseScaleMod": ("连发后坐回正倍率", "乘算连发过程中的后坐衰减速率"),
    "RecoilHorizontalOffsetMod": ("水平后坐偏移修正", "调整开火时左右偏转的倾向"),
}

_GSMOD_SCOPE_ZH: dict[str, str] = {
    "StandZoomModifier": "站姿 · 开镜",
    "StandNoZoomModifier": "站姿 · 腰射",
    "CrouchZoomModifier": "蹲姿 · 开镜",
    "CrouchNoZoomModifier": "蹲姿 · 腰射",
    "ProneZoomModifier": "趴姿 · 开镜",
    "ProneNoZoomModifier": "趴姿 · 腰射",
    "MovingDispersionMod": "移动",
    "DispersionMod": "静止",
    "JumpingDispersionMod": "跳跃",
    "SprintingDispersionMod": "冲刺",
}


def _build_gsmod_guid_index(base_dir: Path | None) -> dict[bytes, str]:
    """Cache {file_guid_bytes_16: asset_name} for all *gsmod*.ebx files under base_dir."""
    if not base_dir:
        return {}
    ebx_root = base_dir / "ebx" if (base_dir / "ebx").is_dir() else base_dir
    if not ebx_root.is_dir():
        return {}
    key = str(ebx_root.resolve())
    cached = _GSMOD_GUID_INDEX.get(key)
    if cached is not None:
        return cached
    out: dict[bytes, str] = {}
    try:
        for entry in os.scandir(ebx_root):
            if not entry.is_file(follow_symlinks=False):
                continue
            nm = entry.name.lower()
            if not nm.endswith(".ebx") or "gsmod" not in nm:
                continue
            try:
                with open(entry.path, "rb") as fh:
                    hdr = fh.read(64)
                if len(hdr) >= 56:
                    asset_name = entry.name[:-4].replace("__", "/")
                    out[hdr[40:56]] = asset_name
            except OSError:
                continue
    except OSError:
        pass
    _GSMOD_GUID_INDEX[key] = out
    return out


def _build_gsmod_weapon_usage(base_dir: Path | None) -> dict[str, set[str]]:
    """Cache {gsmod_asset: set_of_gunsway_assets_importing_it} across all weapon *_gunsway.ebx files."""
    if not base_dir:
        return {}
    ebx_root = base_dir / "ebx" if (base_dir / "ebx").is_dir() else base_dir
    if not ebx_root.is_dir():
        return {}
    key = str(ebx_root.resolve())
    cached = _GSMOD_WEAPON_USAGE.get(key)
    if cached is not None:
        return cached
    gs_idx = _build_gsmod_guid_index(base_dir)
    usage: dict[str, set[str]] = {}
    if not gs_idx:
        _GSMOD_WEAPON_USAGE[key] = usage
        return usage
    try:
        for entry in os.scandir(ebx_root):
            if not entry.is_file(follow_symlinks=False):
                continue
            nm = entry.name.lower()
            if not (nm.endswith("_gunsway.ebx") and nm.startswith("gameplay__weapons__")):
                continue
            try:
                raw = Path(entry.path).read_bytes()
                sw = parse_ebx(raw)
                sw_asset = entry.name[:-4].replace("__", "/")
                for imp in sw.get("imports") or ():
                    g_asset = gs_idx.get(imp[:16])
                    if g_asset:
                        usage.setdefault(g_asset, set()).add(sw_asset)
            except Exception:
                continue
    except OSError:
        pass
    _GSMOD_WEAPON_USAGE[key] = usage
    return usage


def _friendly_gsmod_name(asset_name: str) -> str:
    leaf = (asset_name or "").rsplit("/", 1)[-1]
    low = leaf.lower()
    base_zh = leaf
    for tok, zh in _GSMOD_NAME_ZH:
        if tok in low:
            base_zh = zh
            break
    cls_tag = ""
    if "_semi" in low:
        cls_tag = "（半自动）"
    elif "_lmg" in low:
        cls_tag = "（轻机枪）"
    elif "_smg" in low:
        cls_tag = "（冲锋枪）"
    elif "_medic" in low:
        cls_tag = "（医疗兵）"
    elif "_sniper" in low:
        cls_tag = "（狙击）"
    elif "_shotgun" in low:
        cls_tag = "（霰弹枪）"
    return f"{base_zh}{cls_tag} ({leaf})"


def _explain_gsmod_field(field_path: str) -> tuple[str, str, str]:
    parts = [p for p in (field_path or "").split(".") if p]
    leaf = parts[-1] if parts else field_path
    scopes: list[str] = []
    for seg in parts[:-1]:
        if seg in _GSMOD_SCOPE_ZH:
            scopes.append(_GSMOD_SCOPE_ZH[seg])
    inst_tag = " · ".join(scopes)
    if leaf in _GSMOD_FIELD_ZH:
        zh, desc = _GSMOD_FIELD_ZH[leaf]
        return zh, desc, inst_tag
    adv_zh, adv_desc, _ = _explain_advanced_field(field_path)
    return adv_zh or leaf, adv_desc or "变种外链倍率修正字段", inst_tag


def inspect_gunsway_modifier_unlocks(
    raw_gunsway_ebx: bytes,
    *,
    base_dir: Path | None,
    guid_to_name: dict[str, str] | None = None,
    opened_mods: list[tuple[Path, FbmodReader]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve GunSwayData.ModifierUnlocks -> external GunSwayModifierData templates grouped by variant."""
    if not base_dir:
        return []
    try:
        sw = parse_ebx(raw_gunsway_ebx)
        sc, si = walk_ebx_instances(sw)
    except Exception:
        return []
    gsd = next((x for x in si if x[2] == "GunSwayData"), None)
    if not gsd:
        return []
    mod_ai = None
    for fn, ft, _, fdo in sc[gsd[1]]["fields"]:
        if fn == "ModifierUnlocks" and ((ft >> 4) & 31) == 4:
            mod_ai = struct.unpack_from("<I", sw["objs"], gsd[3] + fdo)[0]
            break
    if mod_ai is None or mod_ai >= len(sw["arrays"]):
        return []
    aoff, acnt, aci = sw["arrays"][mod_ai]
    if acnt <= 0:
        return []
    ecls = sc[sc[aci]["fields"][0][2]]
    u_off = next((fdo for fn, _, _, fdo in ecls["fields"] if fn == "UnlockAssetGuid"), None)
    m_off = next((fdo for fn, _, _, fdo in ecls["fields"] if fn == "Modifier"), None)
    if u_off is None or m_off is None:
        return []

    gmap = guid_to_name or {}
    gsmod_idx = _build_gsmod_guid_index(base_dir)
    gsmod_usage = _build_gsmod_weapon_usage(base_dir)
    imports = sw.get("imports") or []

    # Group resolved gsmod assets by variant unlock
    by_variant: dict[str, dict[str, Any]] = {}
    parsed_gsmod_cache: dict[str, dict[str, Any] | None] = {}

    def _load_gsmod_entry(gs_asset: str) -> dict[str, Any] | None:
        if gs_asset in parsed_gsmod_cache:
            return parsed_gsmod_cache[gs_asset]
        gs_low = gs_asset.lower()
        eff_raw: bytes | None = None
        src_mod = "游戏本体"
        for mp, rdr in (opened_mods or []):
            for rec in rdr.records:
                if rec.get("kind") == "ebx" and str(rec.get("name", "")).lower() == gs_low:
                    if int(rec.get("index", -1)) >= 0 and int(rec.get("size", 0)) >= 32:
                        cand = rdr.read_unpacked(rec)
                        if cand and len(cand) >= 32:
                            eff_raw = cand
                            src_mod = mp.name
                    break
        if eff_raw is None:
            sp = find_base_ebx(base_dir, gs_asset)
            if sp is not None and sp.is_file():
                try:
                    eff_raw = sp.read_bytes()
                except OSError:
                    eff_raw = None
        if not eff_raw:
            parsed_gsmod_cache[gs_asset] = None
            return None
        try:
            gebx = parse_ebx(eff_raw)
            gcl, gins = walk_ebx_instances(gebx)
        except Exception:
            parsed_gsmod_cache[gs_asset] = None
            return None
        fields: list[dict[str, Any]] = []
        for idx, cidx, cname, fbase, _, _ in gins:
            if cname != "GunSwayModifierData":
                continue
            ig = _ebx_inst_guid(gebx, gcl, gins[idx])
            ig_str = str(uuid.UUID(bytes_le=ig)) if ig else ""
            for s in _walk_instance_scalars(gebx, gcl, cidx, fbase):
                val = s["value"]
                # Keep only active multipliers (skip untouched identity 1.0 / 0.0 / False)
                if val in (0, 0.0, 1, 1.0, False):
                    continue
                zh, desc, itag = _explain_gsmod_field(s["field_path"])
                fields.append({
                    "inst_idx": idx,
                    "inst_guid": ig_str,
                    "class_name": cname,
                    "field_path": s["field_path"],
                    "ftype": s["ftype"],
                    "type_label": s["type_label"],
                    "value": val,
                    "zh": zh,
                    "desc": desc,
                    "inst_tag": itag,
                    "presets": [],
                })
        _disambiguate_field_labels(fields)
        entry = {
            "asset": gs_asset,
            "label": _friendly_gsmod_name(gs_asset),
            "source_mod": src_mod,
            "is_global_shared": False,
            "fields": fields,
        }
        parsed_gsmod_cache[gs_asset] = entry
        return entry

    for j in range(acnt):
        eb = aoff + j * ecls["sz"]
        u_guid = str(uuid.UUID(bytes_le=sw["body"][eb + u_off:eb + u_off + 16]))
        ptr = struct.unpack_from("<I", sw["body"], eb + m_off)[0]
        if not (ptr & 0x80000000):
            continue
        imp_i = ptr & 0x7FFFFFFF
        if imp_i >= len(imports):
            continue
        gs_asset = gsmod_idx.get(imports[imp_i][:16])
        if not gs_asset:
            continue
        # Only expose gsmod templates that are ACTUALLY exclusive to this single weapon (<= 1 weapon imports it);
        # hide genuinely shared multi-weapon templates so editing a single gun never mutates other weapons!
        used_by = gsmod_usage.get(gs_asset)
        if used_by is not None and len(used_by) > 1:
            continue
        unlock_name = gmap.get(u_guid) or ""
        if unlock_name and "ai_unlock" in unlock_name.lower():
            continue
        # Skip unnamed recoil-direction toggle unlocks (left/right recoil selector) when not bound to a named variant
        if not unlock_name and "recoiloffset" in gs_asset.lower():
            continue
        gs_entry = _load_gsmod_entry(gs_asset)
        if not gs_entry or not gs_entry["fields"]:
            continue
        vkey = unlock_name or u_guid
        vgrp = by_variant.get(vkey)
        if vgrp is None:
            vlabel = _friendly_variant_unlock_label(unlock_name or None, len(by_variant) + 1)
            vgrp = {
                "unlock_guid": u_guid,
                "unlock_name": unlock_name,
                "variant_label": vlabel,
                "templates": [],
                "_seen_assets": set(),
            }
            by_variant[vkey] = vgrp
        if gs_asset not in vgrp["_seen_assets"]:
            vgrp["_seen_assets"].add(gs_asset)
            vgrp["templates"].append(gs_entry)

    out_list: list[dict[str, Any]] = []
    for vgrp in by_variant.values():
        vgrp.pop("_seen_assets", None)
        if vgrp["templates"]:
            out_list.append(vgrp)
    out_list.sort(key=lambda g: (0 if g["unlock_name"] else 1, g["variant_label"].lower()))
    return out_list


def inspect_combined_ebx_params(
    asset: str,
    *,
    base_dir: str | Path | None = None,
    mod_paths: list[str | Path] | None = None,
    include_all_scalars: bool = True,
    companion_assets: list[Any] | None = None,
) -> dict[str, Any]:
    """Inspect an EBX from the combined Game Base + Selected Mods stack, plus optional folded companion sub-assets."""
    low = asset.lower()
    base_p = Path(base_dir) if base_dir else None
    base_raw: bytes | None = None
    if base_p:
        sp = find_base_ebx(base_p, asset)
        if sp is not None and sp.is_file():
            base_raw = sp.read_bytes()

    # Register Mod parent folders for optional *.glossary.json overlays
    if mod_paths:
        set_extra_glossary_dirs([Path(p).parent for p in mod_paths if p])

    effective_raw: bytes | None = None
    effective_name = asset
    source_mod = "游戏本体"
    source_mod_meta: dict[str, str] | None = None
    gmap: dict[str, str] = {}
    if base_p:
        gmap.update(_build_sibling_unlock_guid_map(base_p, asset))

    # Pre-open valid mod readers in FMM load order so both the main asset and any folded companions share them
    opened_mods: list[tuple[Path, FbmodReader]] = []
    for p in _sort_mods_by_fmm_order(mod_paths):
        try:
            rdr = FbmodReader(str(p))
        except Exception:
            continue
        opened_mods.append((p, rdr))
        gmap.update(build_unlock_guid_map_from_reader(rdr))
        for rec in rdr.records:
            if rec.get("kind") == "ebx" and str(rec.get("name", "")).lower() == low:
                if int(rec.get("index", -1)) < 0 or int(rec.get("size", 0)) < 32:
                    continue
                cand = rdr.read_unpacked(rec)
                if cand and len(cand) >= 32:
                    effective_raw = cand
                    effective_name = str(rec["name"])
                    source_mod = p.name
                    det = list(getattr(rdr, "details", []) or [])
                    source_mod_meta = {
                        "file": p.name,
                        "title": (det[0] if len(det) > 0 else "").strip() or p.stem,
                        "author": (det[1] if len(det) > 1 else "").strip(),
                        "category": (det[2] if len(det) > 2 else "").strip(),
                        "version": (det[3] if len(det) > 3 else "").strip(),
                        "description": (det[4] if len(det) > 4 else "").strip(),
                    }
                break

    if effective_raw is None:
        effective_raw = base_raw
    if effective_raw is None:
        raise FileNotFoundError(f"在游戏本体缓存与所选 Mod 中均未找到 EBX：{asset}")

    info = inspect_ebx_tunable_params(
        effective_raw,
        effective_name,
        base_raw_ebx=base_raw,
        guid_to_name=gmap,
        include_all_scalars=include_all_scalars,
    )
    info["source_mod"] = source_mod
    info["source_mod_meta"] = source_mod_meta
    info["has_base"] = base_raw is not None

    # Top-down customization reachability: keep only optic_slots / variant_modifiers actually
    # equipped by at least one playable *_customization*.ebx variant (auto-pruning dead/SP/AI GUIDs).
    reach = _build_weapon_customization_reachability(base_p, opened_mods, effective_name)
    if reach.get("has_customization") and reach.get("reachable_guids"):
        r_guids: set[str] = reach["reachable_guids"]
        g2v: dict[str, list[str]] = reach["guid_to_variants"]
        pruned_optics: list[dict[str, Any]] = []
        for slot in (info.get("optic_slots") or []):
            ug = str(slot.get("unlock_guid") or "")
            if ug and ug not in r_guids:
                continue
            if ug and ug in g2v:
                slot["equipped_by_variants"] = g2v[ug]
                sl = str(slot.get("slot_label") or "")
                if any(k in sl for k in ("未命名瞄具槽", "基础无包", "nopackage", "nooptics")):
                    v_str = " / ".join(g2v[ug])
                    u_leaf = str(slot.get("unlock_asset") or "").rsplit("/", 1)[-1]
                    slot["slot_label"] = f"{v_str} ({u_leaf})" if u_leaf else v_str
            pruned_optics.append(slot)
        info["optic_slots"] = pruned_optics

        pruned_vars: list[dict[str, Any]] = []
        for vm in (info.get("variant_modifiers") or []):
            ug = str(vm.get("unlock_guid") or "")
            if ug and ug not in r_guids:
                continue
            if ug and ug in g2v:
                vm["equipped_by_variants"] = g2v[ug]
                vl = str(vm.get("variant_label") or "")
                if any(k in vl for k in ("通用变种修饰器", "基础无包", "nopackage", "nooptics")):
                    v_str = " / ".join(g2v[ug])
                    u_leaf = str(vm.get("unlock_name") or "").rsplit("/", 1)[-1]
                    vm["variant_label"] = f"{v_str} ({u_leaf})" if u_leaf else v_str
            pruned_vars.append(vm)
        info["variant_modifiers"] = pruned_vars
        info["playable_variants"] = reach.get("variants") or []
        eff_rofs = extract_weapon_rofs(effective_raw, reachable_guids=r_guids)
        if eff_rofs:
            info["max_rof"] = max(eff_rofs)
        # Also prune orphan / SP / AI FiringFunctionData instances from recommended_fields
        try:
            _ebx_r = parse_ebx(effective_raw)
            _cls_r, _inst_r = walk_ebx_instances(_ebx_r)
            _unplay = _resolve_playable_weapon_instances(_ebx_r, _cls_r, _inst_r, reachable_guids=r_guids)["unplayable_insts"]
            if _unplay and info.get("recommended_fields"):
                info["recommended_fields"] = [
                    f for f in info["recommended_fields"] if f.get("inst_idx") not in _unplay
                ]
        except Exception:
            pass
    else:
        # For gadgets / vehicles / weapons without *_customization*.ebx:
        # prune Single-Player/AI-only unlocks and unresolvable dead/cut GUIDs from Basic Tab.
        def _is_non_mp_or_dead_unlock(ug: str, uname: str) -> bool:
            if not ug:
                return False
            ul = (uname or "").lower()
            if not ul:
                return True
            leaf_u = ul.rsplit("/", 1)[-1]
            if (
                leaf_u.startswith(("sp_", "ai_"))
                or "_sp_" in leaf_u
                or leaf_u.endswith("_sp")
                or "/sp/" in ("/" + ul + "/")
            ):
                return True
            return False

        info["optic_slots"] = [
            slot for slot in (info.get("optic_slots") or [])
            if not _is_non_mp_or_dead_unlock(
                str(slot.get("unlock_guid") or ""),
                str(slot.get("unlock_asset") or ""),
            )
        ]
        info["variant_modifiers"] = [
            vm for vm in (info.get("variant_modifiers") or [])
            if not _is_non_mp_or_dead_unlock(
                str(vm.get("unlock_guid") or ""),
                str(vm.get("unlock_name") or ""),
            )
        ]

    # Inspect folded companion sub-assets (gunsway / ve_dof / ve_isdof / aux) so they render inline under this weapon
    comp_groups: list[dict[str, Any]] = []
    seen_comp: set[str] = {low}
    for comp in (companion_assets or []):
        if isinstance(comp, dict):
            c_asset = str(comp.get("asset") or "").strip()
            c_kind = str(comp.get("kind") or _classify_weapon_companion_kind(c_asset) or "aux")
            c_shared_by = list(comp.get("shared_by") or [])
        else:
            c_asset = str(comp or "").strip()
            c_kind = _classify_weapon_companion_kind(c_asset) or "aux"
            c_shared_by = []
        c_low = c_asset.lower()
        if not c_asset or c_low in seen_comp:
            continue
        seen_comp.add(c_low)

        c_base_raw: bytes | None = None
        if base_p:
            csp = find_base_ebx(base_p, c_asset)
            if csp is not None and csp.is_file():
                c_base_raw = csp.read_bytes()
        c_eff_raw: bytes | None = None
        c_eff_name = c_asset
        c_src_mod = "游戏本体"
        c_src_mod_meta: dict[str, str] | None = None
        for p, rdr in opened_mods:
            for rec in rdr.records:
                if rec.get("kind") == "ebx" and str(rec.get("name", "")).lower() == c_low:
                    if int(rec.get("index", -1)) < 0 or int(rec.get("size", 0)) < 32:
                        continue
                    cand = rdr.read_unpacked(rec)
                    if cand and len(cand) >= 32:
                        c_eff_raw = cand
                        c_eff_name = str(rec["name"])
                        c_src_mod = p.name
                        det = list(getattr(rdr, "details", []) or [])
                        c_src_mod_meta = {
                            "file": p.name,
                            "title": (det[0] if len(det) > 0 else "").strip() or p.stem,
                            "author": (det[1] if len(det) > 1 else "").strip(),
                            "category": (det[2] if len(det) > 2 else "").strip(),
                            "version": (det[3] if len(det) > 3 else "").strip(),
                            "description": (det[4] if len(det) > 4 else "").strip(),
                        }
                    break
        if c_eff_raw is None:
            c_eff_raw = c_base_raw
        if not c_eff_raw:
            continue
        try:
            c_info = inspect_ebx_tunable_params(
                c_eff_raw,
                c_eff_name,
                base_raw_ebx=c_base_raw,
                guid_to_name=gmap,
                include_all_scalars=include_all_scalars,
            )
            sway_variant_mods: list[dict[str, Any]] = []
            if c_kind == "gunsway" and base_p:
                sway_variant_mods = inspect_gunsway_modifier_unlocks(
                    c_eff_raw,
                    base_dir=base_p,
                    guid_to_name=gmap,
                    opened_mods=opened_mods,
                )
            c_diff_count = int(c_info.get("mod_diff_count") or 0)
            comp_groups.append({
                "asset": c_eff_name,
                "kind": c_kind,
                "label": c_info.get("label") or _friendly_weapon_name(c_eff_name, simplified=True),
                "label_tw": c_info.get("label_tw") or _friendly_weapon_name(c_eff_name, simplified=False),
                "label_en": c_info.get("label_en") or _friendly_weapon_name_en(c_eff_name),
                "source_mod": c_src_mod,
                "source_mod_meta": c_src_mod_meta,
                "mod_diff_count": c_diff_count,
                "shared_by": c_shared_by,
                "recommended_fields": c_info.get("recommended_fields") or [],
                "sway_variant_mods": sway_variant_mods,
                "all_instances": c_info.get("all_instances") or [],
            })
        except Exception:
            continue

    info["companion_groups"] = comp_groups
    # Promote parent weapon's Mod origin info when only a folded companion (e.g. bullet/gunsway) was modified by a Mod
    if info.get("source_mod") == "游戏本体" or not info.get("source_mod_meta"):
        for cg in comp_groups:
            if cg.get("source_mod") and cg.get("source_mod") != "游戏本体":
                info["source_mod"] = cg["source_mod"]
                if cg.get("source_mod_meta"):
                    info["source_mod_meta"] = cg["source_mod_meta"]
                info["mod_via_companion"] = True
                break
    # Recompute capability tags with folded companions included (e.g. bullet/explosion stats)
    caps_all = _build_asset_capability_summary(info, comp_groups)
    info["capability_tags_zh"] = caps_all["zh"]
    info["capability_tags_tw"] = caps_all["zh_tw"]
    info["capability_tags_en"] = caps_all["en"]
    info["mod_diff_count"] = int(info.get("mod_diff_count") or 0) + sum(
        int(cg.get("mod_diff_count") or 0) for cg in comp_groups
    )
    r_guids_qc = reach.get("reachable_guids") if reach.get("has_customization") else None
    qc = inspect_weapon_quick_controls(
        effective_raw,
        reachable_guids=r_guids_qc,
        guid_to_name=gmap,
    )
    if qc is not None:
        # Include Shot.ProjectileData import swap in Mod Diff tracking
        if qc.get("projectile") and base_raw is not None and base_raw != effective_raw:
            base_qc = inspect_weapon_quick_controls(
                base_raw,
                reachable_guids=r_guids_qc,
                guid_to_name=gmap,
            )
            if base_qc and base_qc.get("projectile"):
                cur_hex = str(qc["projectile"].get("current_hex") or "").lower()
                base_hex = str(base_qc["projectile"].get("current_hex") or "").lower()
                if cur_hex and base_hex and cur_hex != base_hex:
                    qc["projectile"]["mod_changed"] = True
                    qc["projectile"]["base_hex"] = base_hex
                    qc["projectile"]["base_name"] = base_qc["projectile"].get("current_name") or (base_hex[:10] + "…")
                    info["mod_diff_count"] = int(info.get("mod_diff_count") or 0) + 1
        info["quick_controls"] = qc
        info["projectile_catalog"] = _PROJECTILE_SWAP_CATALOG
    return info


def export_tuned_fbmod(
    out_fbmod: str | Path,
    asset_patches: dict[str, list[dict[str, Any]]],
    *,
    base_dir: str | Path | None = None,
    mod_paths: list[str | Path] | None = None,
    mod_title: str = "BF1 Custom Param Tune",
) -> dict[str, Any]:
    """Build a standalone lightweight .fbmod containing only the user-tuned EBX records.

    Works seamlessly for pure vanilla base-game assets, Mod-overridden assets,
    or a mix of both! Adds the 5 mandatory Frosty embed slots and enforces
    lowercase names on bundle-less vanilla override entries.
    """
    norm_patches = {k.lower(): v for k, v in asset_patches.items() if v}
    if not norm_patches:
        return {"ok": False, "error": "没有任何待导出的参数修改"}

    val_res = validate_tuner_patches(norm_patches)
    if not val_res["ok"]:
        return {"ok": False, "error": "参数安全校验未通过：" + "；".join(val_res["errors"]), "warnings": val_res["warnings"]}

    # Pre-open selected mod readers in FMM load-order priority (later mod wins)
    readers: list[FbmodReader] = []
    for mp in _sort_mods_by_fmm_order(mod_paths or []):
        p = Path(mp)
        if p.is_file() and p.suffix.lower() == ".fbmod":
            try:
                readers.append(FbmodReader(str(p)))
            except Exception:
                continue

    profile = readers[0].profile if readers else "bf1"
    head = readers[0].head if readers else 1386013

    # Mandatory 5 embed placeholders (Icon + Screenshot0..3) so FMM never throws AggregateException
    specs: list[dict[str, Any]] = [
        {
            "kind": "embed",
            "name": name,
            "size": 0,
            "flags": 0,
            "handler": 0,
            "user_data": "",
            "bundles": (),
            "extra_bytes": b"",
            "payload_bytes": b"",
        }
        for name in ("Icon", "Screenshot0", "Screenshot1", "Screenshot2", "Screenshot3")
    ]

    total_applied = 0
    patched_assets: list[str] = []
    all_warnings: list[str] = []

    for low_asset, patches in norm_patches.items():
        src_rec = None
        src_raw: bytes | None = None
        for rdr in reversed(readers):
            hit = next((r for r in rdr.records if r.get("kind") == "ebx" and str(r.get("name", "")).lower() == low_asset), None)
            if hit is not None:
                src_rec = hit
                src_raw = rdr.read_unpacked(hit)
                break
        if src_raw is None and base_dir:
            sp = find_base_ebx(Path(base_dir), low_asset)
            if sp is not None and sp.is_file():
                src_raw = sp.read_bytes()
        if src_raw is None:
            all_warnings.append(f"未找到原始 EBX：{low_asset}")
            continue

        new_raw, cnt, warns = apply_scalar_patches_to_ebx(src_raw, patches)
        all_warnings.extend(warns)
        if cnt <= 0:
            continue

        total_applied += cnt
        bundles = tuple(src_rec.get("bundles", ())) if src_rec else ()
        flags = int(src_rec.get("flags", 0)) if src_rec else 0
        handler = int(src_rec.get("handler", 0)) if src_rec else 0
        user_data = src_rec.get("user_data", "") if src_rec else ""
        extra_bytes = src_rec.get("extra_bytes", b"") if src_rec else b""
        # Frosty rule: entries with empty bundles list MUST be all-lowercase!
        rec_name = (str(src_rec["name"]) if (src_rec and bundles) else low_asset)
        patched_assets.append(rec_name)
        specs.append({
            "kind": "ebx",
            "name": rec_name,
            "size": len(new_raw),
            "flags": flags,
            "handler": handler,
            "user_data": user_data,
            "bundles": bundles,
            "extra_bytes": extra_bytes,
            "payload_bytes": encode_cas(new_raw),
        })

    if total_applied == 0:
        return {"ok": False, "error": "没有成功应用任何参数修改", "warnings": all_warnings}

    out_p = Path(out_fbmod)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    safe_title = re.sub(r"[^\x20-\x7E]+", "", mod_title).strip() or "BF1 Param Tune"
    meta = [safe_title, "BF1WeaponBase Tuner", "Gameplay", "1.0", f"Tuned {total_applied} param(s) across {len(patched_assets)} EBX.", ""]
    slots, fsize = write_fbmod_streaming(out_p, profile, head, meta, specs)
    return {
        "ok": True,
        "output_path": str(out_p),
        "applied_fields": total_applied,
        "patched_assets": patched_assets,
        "slots": slots,
        "size": fsize,
        "warnings": all_warnings,
    }
