"""Shared constants, handler hashes, and module taxonomy for split_mod_core."""
from __future__ import annotations

import re

H_TABLE = 0x6CB624BF      # InventoryData -> TableHandler
H_TEXT = 0x9478D67A       # UIItemDescriptionAsset -> TextHandler
H_FROSTY_LOC = 0xDECFF314 # Stock FsLocalizationPlugin handler -> retag to H_TEXT
H_MVDB = 0x96DCF822       # MeshVariationDatabase -> MvdbHandler
H_ANT = 0x51A3C853        # AntState -> AntHandler (format=8 binary diff)
H_TEX = 0x6BDE20BA        # TextureAsset -> TexPatchHandler (format=1 BWT1 block patch)

ANT_BASE_ID = 0x80002
ANT_LOCAL = 0xED000000
ANT_DIFF_MAGIC = 0x384C5742  # "BWL8"
TEX_PATCH_MAGIC = 0x31545742 # "BWT1"

WEAPON_RES_TYPES = {
    0x6BDE20BA,  # TextureAsset
    0x49B156D4,  # MeshSet
    0x51A3C853,  # AntState (level animation bank)
    0x91043F65,  # Havok hknp physics
    0xC611F34A,  # MeshEmitterAsset
    0x957C32B1,  # AtlasTexture
}

KIND_NAMES = ("embed", "ebx", "res", "chunk", "bundle")
KIND_CODE = {k: i for i, k in enumerate(KIND_NAMES)}

LOC_PREFIX = (
    b"FsLocalizationPlugin.ModifiedFsLocalizationAsset, FsLocalizationPlugin, "
    b"Version=1.0.0.0, Culture=neutral, PublicKeyToken=null\0"
)

# Stock BF1 localization string-table & histogram chunk GUIDs (14 languages x bin/hist).
# Converted into additive H_FROSTY_LOC patches during split/fuse, so raw chunk overlaps are convertible, not hard conflicts.
STOCK_LOC_CHUNK_GUIDS: frozenset[str] = frozenset({
    "8b60f87b-84ff-449b-c857-2fa775528013",  # fs_br_loc bin
    "94658d0a-dcf6-0b12-de41-a232586c607d",  # fs_br_loc hist
    "16445c82-110e-c915-e080-b743544ab1bf",  # fs_es_loc bin
    "2f99f5ff-836b-d921-e375-b5979009815f",  # fs_es_loc hist
    "53fd7c80-7b4a-f35a-f265-57ccb1cad57b",  # fs_fr_loc bin
    "5cfc8036-33fd-03c5-3f1c-fdb2b75b1293",  # fs_fr_loc hist
    "24a17958-70ad-714f-470b-aa8d2953b489",  # fs_ge_loc bin
    "6b104977-e8b4-0419-c53e-a8677f5da1b9",  # fs_ge_loc hist
    "be69cf2a-7159-5c93-069c-2ae750e5b6ff",  # fs_it_loc bin
    "fed160a2-e934-448a-5fad-8a7274a45e4d",  # fs_it_loc hist
    "7fa7943f-ea00-1f0f-32b7-7b73d03ffc2d",  # fs_jp_loc bin
    "c4fcd5a0-59db-55a4-d5ff-8ffb23adf89b",  # fs_jp_loc hist
    "4c84c7cf-af63-dad0-f760-834494add9e1",  # fs_mx_loc bin
    "b96165c9-56ea-c690-faa7-7f21411d8bb7",  # fs_mx_loc hist
    "68069fd3-073e-36c8-f891-dcfddf69df2f",  # fs_pl_loc bin
    "311f62a2-ce46-239a-c55b-f0cd789ff5eb",  # fs_pl_loc hist
    "7c6c9d90-8dcf-b64b-146e-3a80ddca0675",  # fs_ru_loc bin
    "1bbc6aad-15db-8881-f9f1-c49f0c861397",  # fs_ru_loc hist
    "26757c97-2e3a-a946-e449-8ce100a6ce8f",  # fs_sa_loc bin
    "6b13a593-e0ab-a118-25f1-e0687eb412cf",  # fs_sa_loc hist
    "05e57fc6-05d1-c7e7-c263-7ae362c90559",  # fs_tr_loc bin
    "4d2a05be-cc2d-f716-9ae0-a880ea2d3a43",  # fs_tr_loc hist
    "9bc7c7b8-adc3-22c8-826b-dc9e0260976f",  # fs_us_loc bin
    "7b446a0c-8bb9-a250-ccde-6b09cd6f7fa7",  # fs_us_loc hist
    "fa8ad74e-62e6-6d24-41ba-affdf7815849",  # fs_wc_loc bin
    "18c206b4-ab34-fd6b-9a25-da6032ace211",  # fs_wc_loc hist
    "1c979ce6-687c-ffc2-08e8-d790e059e23d",  # fs_zh_loc bin
    "7709084f-93ac-80bf-a790-7fff42639179",  # fs_zh_loc hist
})

STREAM_CHUNK = 4 * 1024 * 1024


_MEM_POOL_FIELDS = (
    "TextureStreamingPoolSize",
    "MeshStreamingPoolSize",
    "EmitterBaseAtlasWidth",
    "EmitterBaseAtlasHeight",
    "EmitterBaseAtlasMipmapCount",
    "EmitterNormalAtlasWidth",
    "EmitterNormalAtlasHeight",
    "EmitterNormalAtlasMipmapCount",
)


MODULE_DEFS: dict[str, dict] = {
    "weapons": {
        "num": "1",
        "label": "武器与配备相关",
        "suffix": "1_Weapons",
        "subtags": ("weapons.new", "weapons.modified"),
        "desc": "新增武器、配备、配件、槽位、皮肤及对已有武器与配备模型/逻辑的改造",
    },
    "maps": {
        "num": "2",
        "label": "地图资源相关",
        "suffix": "2_Maps",
        "subtags": ("maps.assets", "maps.config"),
        "desc": "地图场景资源、地形光照及关卡加载配置",
    },
    "characters": {
        "num": "3",
        "label": "兵种与角色相关",
        "suffix": "3_Characters",
        "subtags": ("characters.new", "characters.modified"),
        "desc": "士兵逻辑与预制体、角色模型、新建兵种槽位与共享装备、兵种天赋/专长、已有角色/兵种改造（强绑定的新增语音会自动带入）",
    },
    "voices": {
        "num": "4",
        "label": "角色语音相关",
        "suffix": "4_Voices",
        "subtags": ("voices",),
        "desc": "士兵喊话、角色台词与播报员语音",
    },
    "vehicles": {
        "num": "5",
        "label": "载具与重装备相关",
        "suffix": "5_Vehicles",
        "subtags": ("vehicles.new", "vehicles.modified"),
        "desc": "新增载具、重装备及对已有载具的改造",
    },
    "audio_ui": {
        "num": "6",
        "label": "背景音与图标/UI",
        "suffix": "6_AudioUI",
        "subtags": ("audio.bgm", "ui.icons"),
        "desc": "背景音乐、全局音效、图标与界面贴图",
    },
    "features": {
        "num": "7",
        "label": "其它功能",
        "suffix": "7_Features",
        "subtags": ("features",),
        "desc": "未选中的其它模块及全局规则、平衡与杂项",
    },
}

MODULE_ORDER = ("weapons", "maps", "characters", "voices", "vehicles", "audio_ui", "features")
SELECTABLE_MODULES = ("weapons", "maps", "characters", "voices", "vehicles", "audio_ui")

SUBTAG_DEFS: dict[str, dict] = {
    "weapons.new": {"parent": "weapons", "label": "新增武器", "suffix": "1a_WeaponsNew"},
    "weapons.modified": {"parent": "weapons", "label": "已有武器改造", "suffix": "1b_WeaponsModified"},
    "maps.assets": {"parent": "maps", "label": "地图场景资源", "suffix": "2a_MapsAssets"},
    "maps.config": {"parent": "maps", "label": "关卡加载配置", "suffix": "2b_MapsConfig"},
    "characters.new": {"parent": "characters", "label": "新增角色/兵种/逻辑", "suffix": "3a_CharactersNew"},
    "characters.modified": {"parent": "characters", "label": "已有角色/兵种改造", "suffix": "3b_CharactersModified"},
    "voices": {"parent": "voices", "label": "角色语音", "suffix": "4_Voices"},
    "vehicles.new": {"parent": "vehicles", "label": "新增载具", "suffix": "5a_VehiclesNew"},
    "vehicles.modified": {"parent": "vehicles", "label": "已有载具改造", "suffix": "5b_VehiclesModified"},
    "audio.bgm": {"parent": "audio_ui", "label": "背景音与全局音效", "suffix": "6a_AudioBGM"},
    "ui.icons": {"parent": "audio_ui", "label": "图标与界面贴图", "suffix": "6b_UIIcons"},
    "features": {"parent": "features", "label": "其它功能", "suffix": "7_Features"},
}

NUM_TO_MODULE = {v["num"]: k for k, v in MODULE_DEFS.items()}
CODE_TO_SUBTAG = {v["suffix"].split("_", 1)[0].casefold(): k for k, v in SUBTAG_DEFS.items() if k != "features"}
DUP_SIZE_WARN_BYTES = 100 * 1024 * 1024


_ABSORBABLE_TAGS = frozenset({"ui.icons", "audio.bgm", "features"})
_PRIMARY_SUBJECT_PARENTS = frozenset({"weapons", "vehicles", "characters", "maps"})


_FBPROJECT_MAGIC = b"FROSTY\0\0"
_FBPROJECT_PATH_RE = re.compile(
    rb"(?:gameplay|weapons|vehicles|characters|soldiers|sound|ui|levels|terrain|props|architecture|"
    rb"environments|sky|lighting|animations|localization|stationary|emplacements|shared|fx)/"
    rb"[A-Za-z0-9_/\-.]{2,180}"
)


_HANDLER_LABELS = {
    H_TABLE: "TableHandler（共享表/关卡配置合并）",
    H_MVDB: "MvdbHandler（材质变体合并）",
    H_TEXT: "TextHandler（本地化词条合并）",
    H_TEX: "TexPatchHandler（共享贴图块级合并）",
    H_ANT: "AntHandler（动画银行差量合并）",
}

_HANDLER_ASCII_LABELS = {
    H_TABLE: "TableHandler",
    H_MVDB: "MvdbHandler",
    H_TEXT: "TextHandler",
    H_TEX: "TexPatchHandler",
    H_ANT: "AntHandler",
}

_FROSTY_PUNCT_MAP = str.maketrans({
    "「": "[", "」": "]", "『": "[", "』": "]",
    "【": "[", "】": "]", "（": "(", "）": ")",
    "：": ": ", "；": "; ", "，": ", ", "、": ", ",
    "。": ".", "·": " - ", "—": "-", "–": "-",
    "×": "x", "“": '"', "”": '"', "‘": "'", "’": "'",
})


_EBX_SAFE_VALUE_WIDTHS: dict[int, int] = {
    6: 32,   # Fixed String
    8: 4,    # Enum
    10: 1,   # Boolean
    11: 1,   # Int8
    12: 1,   # UInt8
    13: 2,   # Int16
    14: 2,   # UInt16
    15: 4,   # Int32
    16: 4,   # UInt32
    17: 8,   # Int64
    18: 8,   # UInt64
    19: 4,   # Float32
    20: 8,   # Float64
    21: 16,  # Guid
    22: 20,  # Sha1
    23: 8,   # ResourceRef
}

_EBX_ELEM_WIDTH: dict[int, int] = {
    **_EBX_SAFE_VALUE_WIDTHS,
    3: 4,    # Pointer
    4: 4,    # Array
    7: 4,    # CString
    9: 8,    # FileRef
}


_FUSE_CONFLICT_REASON_ZH = {
    "direct_override": "直接覆盖冲突（同名资源内容不同）",
    "handler_mismatch": "处理器类型不一致",
    "stock_conflict": "动画库原版记录冲突",
    "n_van_mismatch": "动画库基线版本不一致",
    "refl_conflict": "动画库反射表扩展冲突",
    "tex_incompatible": "贴图块尺寸或 GUID 不一致",
    "loc_incompatible": "本地化处理器格式不兼容",
    "unknown_handler": "未知处理器冲突",
    "ebx_base_missing": "直接覆盖冲突（缺少原版 EBX 对照，请先导出原版资产后再融合）",
    "ebx_field_conflict": "同名 EBX 同一字段数值冲突（双方修改了相同参数）",
    "ebx_structural_conflict": "同名 EBX 结构冲突（双方均修改了实例/数组结构，无法自动合并）",
    "ebx_merge_error": "同名 EBX 解析或三方合并失败",
}


def _fuse_reason_label(reason: str) -> str:
    return _FUSE_CONFLICT_REASON_ZH.get(reason, reason)

