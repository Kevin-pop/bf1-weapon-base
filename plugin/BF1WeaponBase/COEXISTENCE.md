# 与整包替换型 Mod 自动共存（如 `BF1_Weapon_Ports`）

部分大型新增武器或整合包（例如 `BF1_Weapon_Ports_vanilla-v0.1.1.fbmod`）**不使用** `BF1WeaponBase` 自定义处理器（`handler == 0`），而是整份替换兵种表、`Inventory`、`UIWeaponMetaData`、网络注册表、本地化块以及 33 个 `*_win32_antstate` 动画库。

新版 `BF1WeaponBase.dll` 通过内置的 `FbmodOverlay`（仅读 Frosty v5 头部元数据与偏移表，不把数 GB 的 `.fbmod` 读入内存）自动检测当前启用包中的非 handler Mod，并把它们的修改作为底文件进行合并，保留对方的武器、涂装、配备、UI、着色器与词条。

## 必须遵守的加载顺序

由于 Frosty Mod Manager `1.0.6.3` 的 `FrostyModExecutor.<ProcessModResources>b__0` 机制：

- 若整包替换 Mod 排在**前面**，后续同路径的 `BF1WeaponBase` 处理器项会因 `existing.ExtraData == null` 被 Frosty 直接跳过。
- 若 **`BF1WeaponBase` 武器包排在前面**、**整包替换 Mod 排在后面**，Frosty 会保留 `HandlerExtraData` 并正常应用对方所有非重叠资源，最后调用 `BF1WeaponBase` 的 `Modify()`。此时插件会自动读取整包替换 Mod 的对应资源作为底文件完成合并。

因此请按以下顺序启用：

1. 先放所有使用 `BF1WeaponBase` 的武器包（格式 4–6 自动支持，格式 7 见下文）
2. 再放整包替换 Mod（例如 `BF1_Weapon_Ports_vanilla-v0.1.1.fbmod`）

## 技术说明

- **EBX 表（`TableHandler`、`0x6cb624bf`）**：自动读取最后一个启用的非 handler Mod 中的 `ebx`（含 `gameplay/kits/*`、`persistence/inventory/inventory`、`ui/metadata/uiweaponmetadata`、两张网络注册表）作为底表。同时修复了 `EbxTable.NewArray` 在遇到非原版末尾数组类型（如 `BF1_Weapon_Ports` 版 `uiweaponmetadata` 末尾类型为 `7` 的 8 字节数组）时报 `unknown element size` 的问题。
- **材质变体表（`MvdbHandler`、`0x96dcf822`）**：新增 `MeshVariationDatabase` 合并处理器，按 `(Mesh, VariationAssetNameHash)` 去重追加 `Entries` 行及其 `Materials` 子数组，同样优先读取覆盖层（如 `BF1_Weapon_Ports`）中的 `meshvariationdb_win32` 作为底表。
- **本地化（`TextHandler`、`0x9478d67a`）**：检测到目标语言的 `BinaryChunk` 或 `HistogramChunk` 被整包替换 Mod 修改时，直接在该 chunk 上调用 `FsLocalizationPlugin` 的 `ModifyHistogram` / `ModifyChunk` 追加词条并写回 `RuntimeChunkResource`。未命中覆盖时完全沿用原有路径。
- **动画库（`AntHandler`）**：自动读取最后一个启用的非 handler Mod 中的 `*_win32_antstate`（以及同目录依赖子库）作为底库。
  - **格式 4–6（兼容版 `COMPAT`）**：插件直接对着新底库实时编译合并，开箱即用。
  - **格式 7（U7）**：U7 按目标动画库 SHA-256 寻址。如需单个 U7 包同时支持原版和某个整包替换 Mod，可在打包时使用 `package7.py` 的 `--extra-units` 与 `--extra-inventory` 额外嵌入对应目标指纹的 `.unit` 块（相同的 `.blob` 会自动去重）：

```powershell
python -B .\plugin\BF1WeaponBase\tools\package7.py `
  .\source.fbmod .\output-u7.fbmod `
  .\compiled_vanilla\weapon .\stock_targets.json `
  --extra-units .\compiled_ports\weapon --extra-inventory .\ports_targets.json
```

## 拆分整包替换 Mod（`split_mod.py`）

当用户同时启用**两个**整包替换 Mod 时，两个包都会整份替换兵种表、`UIWeaponMetaData`、网络注册表、`meshvariationdb_win32` 与本地化文本，无法靠加载顺序直接合并。

可以使用 `plugin/BF1WeaponBase/tools/split_mod.py` 将整包 `.fbmod` 流式拆分为两份（4 MB 缓冲区，适用于 10 GB+ 大包）：

- **`<原名>-Weapons.fbmod`**：将兵种表/网络注册表/`BFTeamData`/`UIWeaponMetaData` 及关卡 `LevelDescription`/`LevelData` 转为 `TableHandler`（`0x6cb624bf`）、`meshvariationdb_win32` 转为 `MvdbHandler`（`0x96dcf822`）、本地化文本转为 `TextHandler`（`0x9478d67a` 并剔除原整包 loc/histogram chunk）、共享 `TextureAsset` 贴图图集 chunk（若在 `vanilla_dir/tex/` 中提供了原版 chunk 与 `.json` 元数据）转为 `TexPatchHandler`（`0x6bde20ba`、`BWT1` 块级补丁），保留所有新增武器/载具资源、物理/特效、`*_win32_antstate`（支持转 `format=8` 差量）与 bundle。
- **`<原名>-Features.fbmod`**：保留抽离共享表与关卡后的其余非武器原版覆盖——通常包括**自定义菜单/库存 UI 逻辑**（如 `inventory`、`uiweaponaccessorymetadata`、`weaponsocketsconfiguration`）、**载具部署点与元数据/图标**（如 `vehicles_spawnable_all`、`spawnerprefab_*`、`uivehiclemetadata`、行动模式语音）、**英雄输入/视角/HUD 与受击材质表**（`gameplay/input/*`、`cameratransition_*`、`materialgrid_win32`）、**士兵蓝图**（`mpsoldier*`）以及**原版武器/载具数值微调**。它并非“可有可无的残余”，配合 `-Weapons.fbmod` 启用才能获得完整的菜单、部署、图标与机制（纯单枪 Mod 无此类改动时不会生成）。

### 推荐加载顺序（Frosty Mod Manager 从上到下）

1. **所有 Handler 武器/模块化包**：拆分后的 `*-Weapons.fbmod` 以及所有 `BF1WeaponBase` U7/兼容武器包（不要同时启用同一把枪的旧版与新版）。
2. **`*-Features.fbmod` 功能配套包**：仅在极少数无法动态合并的资产（如士兵蓝图 `mpsoldier*`）上可能重叠，把更希望保留的那个放更靠后。
3. **局部微调小 Mod**：不碰共享表的改数值、改镜、配备等单文件小 Mod 放在 `-Features` 之后，避免被其原版平衡改动覆盖。
4. **（可选）至多 1 个未拆包的兵种整包**：放在最底部，由内置 `FbmodOverlay` 自动读取其 `kits/*` 作底表并叠加全部 Handler 武器。

```powershell
python -B .\plugin\BF1WeaponBase\tools\split_mod.py `
  --input .\YourMod.fbmod `
  --vanilla-dir .\vanilla_1386013 `
  --out-dir .\split_out `
  --report .\split_out\report.json
```

`vanilla_1386013` 目录需提供对应的原版共享 EBX（`ebx/<path_with___>.ebx` 或 `ebx/<path>.ebx`）与原版 `fs_*_loc` 对应的 `loc/<guid>.chunk`。

同时，新版 `EbxTable` 支持跨数组复用已有 import 索引、对已存在引用幂等去重，以及向原版空数组（`Off == 0`）追加引用，使多份拆分后的 `-Weapons.fbmod` 与 U7 武器包可以自由叠加。

## 通用 ANT 银行三方合并（`format=8` / `AntDiff`）

当 `vanilla_dir/ant/`（或 `vanilla_dir/vanilla_banks/`）中提供原版 `*_win32_antstate` 银行文件时，`split_mod.py` 会直接基于银行自带的 `GD.REFLb` 反射表自动提取通用二进制差量（`format=8, abi=1, BWL8`）：

- **无需反编译 `weapon.reg`**：提取新增 `GD.DATAb` 记录（按 `GD.REFLb` 递归找出 `__base`、`DataRef` 与 `Guid`/`AssetRef` 字段偏移并做局部 ID 重定位）、新增 `Exports` GUID 映射，以及原版记录差量（`mode=1` 单向量原位修改/追加差量，`mode=0` 整条记录覆盖）。
- **体积骤降 & 自由叠加**：单张地图 `antstate` 体积通常可缩小 **88%–97%**（例如 `BF1_Weapon_Ports` 的 `mp_amiens` 从 `167.6 MB` 压到 `5.6 MB`，`EightHeroes` 从 `179.2 MB` 压到 `20.6 MB`）。
- **兼容 U7**：`Input.Merge` 会先执行 `format=4..7`（确保 U7 指纹校验直接命中原版），再在其上按包名顺序叠加所有 `format=8` 差量，并自动三方合并同一个 `Guid` 向量的原位修改与追加元素。

## 兼容载具 / 综合 Mod（如 `SteelFront`）与安全检查

`split_mod.py` 同时吸收了 [SteelFront](https://github.com/maomaojiexiang/SteelFront)（GPL-3.0）的多包工程检查与兼容规则：

- **`BFTeamData` 增量合并**：自动将 `gameplay/teams/bfteamdata_*` 转为 `TableHandler`（`0x6cb624bf`）`refs=` 增量，使载具 Mod（如 `SteelFront` 追加载具数组）与精英兵/英雄 Mod（如 `EightHeroes` 追加兵种数组）互不覆盖。
- **`LevelDescription` / `LevelData` 动态合并**：自动将 `*/description` 与关卡主 EBX（`levels/frontend/frontend`、`*levels/*/<map>/<map>`）转为 `TableHandler`（`0x6cb624bf`）增量指令（同时在 `EbxTable` 中按 `Class.Field` 反射定位并复用字符串表）：
  - `max_i32=Class.Field[+off],val`：对 `MemoryLevelDescriptionComponent` 全部 8 个 `PlatformScalableInt`（如 `TextureStreamingPoolSize`、`MeshStreamingPoolSize`）的 9 个平台槽位取最大值合并。
  - `rowset=Class.Field,size,keySize,hex[,at:text]`：对 `LevelDescriptionAsset.OnDemandBundles` 按 4 字节 `BundleHash` 去重追加。
  - `u32set=Class.Field,hex32,...`：对 `LevelData.UnlockIdTable` 做 `uint32` 去重并集。
  - 若目标关卡 EBX 存在结构性变更（`rep`/`exp`/`nc`/import/array 数量变化）或存在无法归类的非空修改，会安全回退保留在 `-Features.fbmod` 而不会静默丢弃。
- **复用已有本地化处理器**：遇到已使用原版 `FsLocalizationPlugin`（`0xdecff314`）的 `fs_*_loc`（如 `SteelFront` 的 `fs_zh_loc` / `fs_wc_loc`）时，直接保留原始 `ModifiedFsLocalizationAsset` 载荷并重标记为 `TextHandler`（`0x9478d67a`）。
- **物理与特效资源随武器/载具包保留**：`0x91043f65`（Havok `hknp` 物理）、`0xc611f34a`（MeshEmitter）、`0x957c32b1`（AtlasTexture）随模型/贴图保留在 `-Weapons.fbmod`。
- **Frosty 安全检查**：
  - 无 bundle 列表的 handler 条目强制输出为**全小写**（避免 Frosty 静默跳过），并在报告中列出输入包里的大写无 bundle 条目。
  - 内置 `check_ebx_layout`（移植自 `SteelFront` `Layout.cs`，GPL-3.0），检测非 enum 类型字段表乱序并在报告 `shuffled_ebx` 中预警。
  - 支持多包流式重叠审计：

```powershell
python -B .\plugin\BF1WeaponBase\tools\split_mod.py `
  --audit-overlap .\ModA-Weapons.fbmod .\ModB-Weapons.fbmod .\U7Gun.fbmod
```

- **运行时预算提醒**：同时叠加大量武器、英雄与载具 Mod 后，即使文件 0 冲突，也建议留意关卡 `Description` 的 `MeshStreamingPoolSize`（模型卡低精度 LOD）以及声音内存上限（丢图标/丢音效，可配合 `SteelFront` 的无侵入 `dsound.dll` 扩容）。

## 共享贴图图集块级合并（`TexPatchHandler`、`0x6bde20ba`、`BWT1`）

当两个大型 Mod 同时修改同一张共享 UI 图集（例如 `ui/static/lineartstatictextureswin32`，其 8 MB chunk `e19eafe8-9625-accd-40e9-bc5026c243ff` 包含 `524,288` 个 16 字节 BC 块，Steel Front 1.1.0 改 `1,024` 块，Eight Heroes 0.3.10 改 `13,097` 块，二者零重叠）时，`split_mod.py` 可基于 `vanilla_dir/tex/<guid>.chunk` 与 `<guid>.json`（含 `res_name`、`res_type`、`res_rid`、`res_meta_hex`）将其转换为紧凑的 `BWT1` 块级差量补丁（通常仅几 KB）。

插件端 `TexPatchHandler` 会在运行时按包名顺序把各包的互不冲突块合并写回 `RuntimeChunkResource`；若两个补丁在同一字节处写入了不同值，则明确抛出 `conflicting texture patch` 报错，避免静默花图。

## 限制

- 若两个 `format=8` Mod 以 `mode=0`（整条记录覆盖）同时修改了同一条原版 ANT 记录，插件会明确报错并列出冲突记录 ID 与双方包名。
- 仅索引 `Mods/<profile>/` 下的标准 Frosty v5 `.fbmod` 文件（且 `handler == 0`）。
- 同一资源的多个非 handler Mod 覆盖时，按启用列表顺序以最后一个为准。
- 本机 `Overlay.cs` 不引用 Frosty SDK，可单独随 `BankTool.exe` 编译和复用。
