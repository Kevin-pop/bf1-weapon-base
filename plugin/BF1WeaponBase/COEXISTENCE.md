# 大型整包 Mod 共存与拆包使用手册

在《战地 1》（离线版，数据版本 `1386013`）中，许多大型整合包与早期新增武器包**不使用** `BF1WeaponBase` 的增量合并处理器，而是直接整份替换兵种表、网络注册表、阵营队伍表、武器菜单元数据、材质变体表、本地化文本、关卡描述/关卡数据、共享 UI 贴图图集以及 30 多个地图动画库。

本文提供**从零到一**的操作说明，涵盖两种使用方式：

| 场景 | 推荐方式 | 是否需要拆包 |
| --- | --- | --- |
| 只想启用 **1 个**整包替换 Mod + 任意 `BF1WeaponBase` 武器包 | 方式一：自动托底共存（`FbmodOverlay`） | 否 |
| 想同时启用 **2 个及以上**大型整包（如同时玩《战地 3 + 战地 4》武器移植整合包、八大英雄全图离线整合包、钢铁前线大型载具与行动整合包） | 方式二：一键导原版 + 流式拆包 + 无损合并 | 是 |

---

## 一、前置环境与安装插件

1. **运行环境**：
   - Windows 10/11 + Windows PowerShell（自带 `.NET Framework 4` 编译器 `csc.exe`）
   - Python 3.10+（拆包与导原版脚本仅依赖标准库；如输入包含 LZ4 压缩块，安装 `pip install lz4` 可显著提速）
   - 本地 Frosty Mod Manager `1.0.6.3`（安装插件与运行）与 Frosty Editor（`export_base_assets.py` 需要其中的 `FrostySdk.dll` 和 `Profiles\BF1SDK.dll`）
2. **编译并安装插件**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\plugin\BF1WeaponBase\build.ps1 `
     -Frosty "D:\FrostyTool\FrostyModManager" -Tools
   ```
   将生成的 `plugin\BF1WeaponBase\bin\BF1WeaponBase.dll` 复制到 `FrostyModManager\Plugins\BF1WeaponBase.dll`（替换旧版前先关闭游戏与 Frosty，确保目录里只有一份）。

> 拆包工具仅生成本地新 `.fbmod`，**不会**修改你的原始 `.fbmod` 或游戏本体文件。

---

## 二、方式一：单整包免拆包共存（`FbmodOverlay`）

新版 `BF1WeaponBase.dll` 内置 `FbmodOverlay`（仅读取 Frosty v5 包头元数据，不会把数 GB 资源读入内存），会自动把已启用列表中非 handler 的整包替换 Mod 作为底表进行合并。

### 必须遵守的加载顺序
由于 Frosty Mod Manager `1.0.6.3` 的资源处理机制：
1. **先放所有 `BF1WeaponBase` 武器包**（格式 4–6 自动支持）
2. **再放那 1 个整包替换 Mod**（例如未拆包的兵种强化整包）

> 如果把整包排在前面，后续同路径的 `BF1WeaponBase` 处理器项会被 Frosty 直接跳过。

### 让 U7（格式 7）单包同时兼容原版和某个整包
U7 按目标动画库 SHA-256 寻址。如需单个 U7 包同时支持原版和某个整包替换 Mod，可在打包时使用 `package7.py` 的 `--extra-units` 与 `--extra-inventory` 额外嵌入对应目标指纹的 `.unit` 块（相同的 `.blob` 会自动去重）：

```powershell
python -B .\plugin\BF1WeaponBase\tools\package7.py `
  .\source.fbmod .\output-u7.fbmod `
  .\compiled_base\weapon .\stock_targets.json `
  --extra-units .\compiled_target\weapon --extra-inventory .\target_targets.json
```

---

## 三、方式二：多整包流式拆包完整教程

当需要同时启用多个大型整包时，按下面 4 步操作即可。

### 步骤 1：一键导出游戏基准资产目录（`export_base_assets.py`）

> **避免重复导出提示**：如果你之前已经导出过基准资产参考目录（例如 `D:\bf1_base_assets_1386013`），**请直接把 `--out`（以及后续 `split_mod.py` 的 `--base-dir`）指向那个已有目录**，不要每次新建空目录重复导出数 GB 的基准数据。工具会自动扫描已有 `ebx/`、`loc/`、`ant/`、`tex/`：全部已齐时直接跳过 Frosty 启动秒级复用；若新 Mod 需要额外基准文件，只会增量补导缺失项（除非显式加 `--force`）。

先用 `--dry-run` 预检需要哪些基准资产（只读包头，10 GB 大包也能在数秒内完成）：

```powershell
python -B .\plugin\BF1WeaponBase\tools\export_base_assets.py `
  --mods ".\ModA.fbmod" ".\ModB.fbmod" ".\ModC.fbmod" `
  --out ".\base_assets_1386013" `
  --dry-run
```

确认无误后，传入 Frosty Editor 目录与《战地 1》游戏目录执行导出：

```powershell
python -B .\plugin\BF1WeaponBase\tools\export_base_assets.py `
  --mods ".\ModA.fbmod" ".\ModB.fbmod" ".\ModC.fbmod" `
  --frosty "D:\FrostyTool\FrostyEditor" `
  --game "D:\Program Files (x86)\Steam\steamapps\common\Battlefield 1" `
  --out ".\base_assets_1386013"
```

#### `export_base_assets.py` 参数说明
| 参数 | 说明 |
| --- | --- |
| `--mods <文件...>` | 必填。列出所有准备一起拆分的原始 `.fbmod`（同时传入多个时，会自动找出内容不同的共享贴图图集 chunk） |
| `--out <目录>` | 必填。输出的原版参考目录，自动生成 `ebx/`、`loc/`、`ant/`、`tex/` 四个子目录 |
| `--frosty <目录>` | 导出时必填。包含 `FrostySdk.dll` 和 `Profiles\BF1SDK.dll` 的 Frosty Editor 目录 |
| `--game <目录>` | 导出时必填。《战地 1》游戏安装根目录 |
| `--tex-chunks <GUID...>` | 可选。手动补充需要导出的共享 `TextureAsset` chunk GUID |
| `--all-ant` | 可选。一并导出全部标准多人地图与前端的 `*_win32_antstate` 动画库 |
| `--force` | 可选。强制覆盖已导出的文件（默认跳过已存在文件，支持断点续导） |
| `--dry-run` | 可选。仅扫描输入包并打印 JSON 清单，不编译 C#、不读取游戏目录 |

导出的目录结构如下：
```text
base_assets_1386013/
├─ ebx/   原版共享 EBX（兵种表、网络注册表、队伍表、菜单元数据、材质变体表、本地化 EBX、关卡描述/关卡数据）
├─ loc/   fs_*_loc 对应的原版 BinaryChunk 与 HistogramChunk
├─ ant/   <地图名>/main.bin 原版动画银行（用于提取 format=8 差量）
└─ tex/   <chunk_guid>.chunk 与同名 .json 元数据（用于提取 BWT1 共享贴图块级补丁）
```

### 步骤 2：流式拆分每个整包（`split_mod.py`）

对每个原始 `.fbmod` 执行一次拆分（采用 4 MB 缓冲区流式读写，安全处理 10 GB+ 大包）：

```powershell
python -B .\plugin\BF1WeaponBase\tools\split_mod.py `
  --input ".\ModA.fbmod" `
  --base-dir ".\base_assets_1386013" `
  --out-dir ".\split_out" `
  --report ".\split_out\ModA_report.json"
```

每个包最多生成两份输出：
- **`<原名>-Weapons.fbmod`（增量资源包）**：
  - 将兵种表、网络注册表、`BFTeamData`、`UIWeaponMetaData` 及关卡 `LevelDescription`/`LevelData` 转为 `TableHandler`（`0x6cb624bf`）
  - 将 `meshvariationdb_win32` 转为 `MvdbHandler`（`0x96dcf822`）
  - 将本地化文本转为 `TextHandler`（`0x9478d67a`）并剔除原整包 loc/histogram chunk
  - 将 `base_dir/tex/` 中存在的共享贴图图集 chunk 转为 `TexPatchHandler`（`0x6bde20ba`、`BWT1` 块级补丁）
  - 将 `base_dir/ant/` 中存在的地图动画银行转为通用 `format=8` `AntHandler`（`0x51a3c853`）差量
  - 保留所有新增武器/载具模型、贴图、Havok 物理（`0x91043f65`）、MeshEmitter（`0xc611f34a`）、AtlasTexture（`0x957c32b1`）与 bundle
- **`<原名>-Features.fbmod`（功能配套包）**：
  - 保留抽离共享表、关卡与共享图集后的其余专属功能改动，**不是可有可无的残余**，通常需要配合对应的 `-Weapons` 包一起开启：
    - 自定义菜单与库存逻辑（如武器配件槽位、加载界面、UI 图标）
    - 载具刷出点与行动模式数据（如部署点、载具列表与行动语音）
    - 英雄兵种按键绑定、视角切换、HUD 与全图受击材质判定表
    - 士兵蓝图以及对原版武器/载具的数值平衡微调
  - 若原 Mod 没有任何此类改动（例如纯单枪包），不会生成此文件。

#### `split_mod.py` 完整参数说明
| 参数 | 说明 |
| --- | --- |
| `--input <mod.fbmod>` | 待拆分的原始整包 `.fbmod` |
| `--base-dir <目录>` | 步骤 1 生成的 `base_assets_1386013` 目录 |
| `--out-dir <目录>` | 输出目录 |
| `--owner <名称>` | 可选。写入处理器登记的排序/归属键（默认取 Mod 标题清理后的名称） |
| `--weapons-name <文件名>` | 可选。自定义 `-Weapons.fbmod` 文件名 |
| `--features-name <文件名>` | 可选。自定义 `-Features.fbmod` 文件名 |
| `--report <report.json>` | 可选。输出完整 JSON 拆包/审计报告 |
| `--dry-run` | 可选。只分析并输出报告，不写入 `.fbmod` |
| `--audit-overlap <包1 包2 ...>` | 独立模式。流式扫描多个 `.fbmod` 包头，报告 handler 重叠与非 handler 冲突 |

### 步骤 3：核对报告与多包重叠审计

打开生成的 `report.json`，重点检查以下字段：
- `missing_base_assets`：应为 `[]`（若有缺失，说明 `base_dir` 不完整，重新跑 `export_base_assets.py`）
- `has_antstate`：应为 `false`（表示所有地图动画库都已转为 `format=8` 差量，不再整库覆盖）
- `uppercase_no_bundle`：记录原包里带大写字符且无 bundle 的条目（Frosty 会静默跳过这类条目，拆分工具已强制将输出的 handler 条目转为全小写）
- `shuffled_ebx`：应为 `[]`（若非空，说明原包里存在字段表乱序的 EBX，可能引发游戏内异常）
- `converted`：确认 `refs`、`ui`、`mvdb`、`level`、`loc`、`ant`、`tex` 数量符合预期

接着用 `--audit-overlap` 检查所有准备一起启用的 `-Weapons` 包（以及 U7 武器包）之间是否还有非 handler 冲突：

```powershell
python -B .\plugin\BF1WeaponBase\tools\split_mod.py `
  --audit-overlap .\split_out\*-Weapons.fbmod .\U7Gun.fbmod `
  --report .\split_out\overlap_audit.json
```

理想结果是 `non_handler_overlap_count` 为 `0`（或仅剩完全相同的 U7 共享音效 chunk），而共享表/关卡/图集/动画库均出现在 `handler_overlaps` 中自动合并。

### 步骤 4：推荐加载顺序（Frosty Mod Manager 从上到下）

1. **所有 Handler 武器/模块化包**：拆出来的 `*-Weapons.fbmod` 以及所有 `BF1WeaponBase` U7/兼容武器包（不要把同一把枪的旧版与新版同时勾选）。
2. **`*-Features.fbmod` 功能配套包**：仅在少数无法自动合并的文件（如士兵蓝图）上可能重叠，更希望保留谁的效果就把谁放更靠后。
3. **局部微调小 Mod**：不碰共享表的改数值、改准镜、配备等单文件小 Mod 放在 `-Features` 之后，避免被功能包里的原版平衡微调覆盖。
4. **（可选）至多 1 个未拆包的兵种整包**：放在最底部，由内置 `FbmodOverlay` 自动读取其 `kits/*` 作底表并叠加全部新武器。

> 若后续还会拆其他整包 Mod，建议保留并长期复用这个固定的 `base_assets_1386013` 目录（下次直接把 `--out` 和 `--base-dir` 指向它即可增量复用）；不再需要时可随时删除以释放磁盘空间（拆包产物本身不依赖它）。

---

## 四、内置合并机制与安全检查

- **共享表与关卡动态合并（`TableHandler`、`0x6cb624bf`）**：
  - 兵种表、网络注册表、`BFTeamData`、`UIWeaponMetaData`：支持跨数组复用 `import` 索引、引用幂等去重、向原版空数组追加引用，并修复非原版尾数组扩容边界。
  - 关卡 `LevelDescription` / `LevelData`：按 `Class.Field` 反射定位（`r < expCount` 精确遍历导出组）并去重字符串表，支持 `max_i32`（显存/图集池取最大值）、`rowset`（`OnDemandBundles` 按 `BundleHash` 去重追加）、`u32set`（`UnlockIdTable` 去重并集）。若遇结构性变化或未知改动，安全回退保留至 `-Features.fbmod`，不会静默丢弃。
- **材质变体表合并（`MvdbHandler`、`0x96dcf822`）**：按 `(Mesh, VariationAssetNameHash)` 去重追加 `Entries` 及 `Materials` 子数组（修正 BF1 编译 EBX 的 8 字节偏移）。
- **本地化合并（`TextHandler`、`0x9478d67a`）**：遇到覆盖层修改了目标语言的 `BinaryChunk`/`HistogramChunk` 时直接在该 chunk 上调用 `FsLocalizationPlugin` 追加词条；拆包时自动保留并重标记原包已有的 `0xdecff314` handler。
- **通用地图动画银行三方合并（`AntHandler`、`format=8, abi=1, BWL8`）**：基于 `GD.REFLb` 反射表自动重定位引用，无需反编译 `weapon.reg`，单图动画库体积通常可缩小 **88%–97%**：
  - `mode=1`：改动落在同一 `Guid`/`AssetRef` 列表时，自动无损合并多包的原位修改与末尾追加。
  - `mode=0`：若某条原版记录无法拆成单一列表改动则保存整条覆盖（单包正常生效；多包同时修改同一条记录时明确报错并列出记录 ID 与冲突包名）。
  - 支持可选 `NewRefl` 类型超集（兼容部分 DLC 地图新增 `FrameAnimationAsset`）。
  - 执行顺序为先跑 `format=4..7` 再叠加 `format=8`，与现有 U7 武器包完全兼容。
- **共享贴图图集块级合并（`TexPatchHandler`、`0x6bde20ba`、`BWT1`）**：将共享 UI 图集（如 `ui/static/lineartstatictextureswin32`）的改动压成几 KB 的块级补丁，按包名顺序无损写回 `RuntimeChunkResource`；若两个补丁在同一字节写入不同值，明确报错防止静默花图。
- **工程安全检查**：借鉴 [maomaojiexiang/SteelFront](https://github.com/maomaojiexiang/SteelFront)（GPL-3.0），内置无 bundle handler 条目强制全小写、`check_ebx_layout`（移植自 `Layout.cs`，检测字段表乱序）和 `--audit-overlap` 流式审计。

---

## 六、多模块自由拆包、冲突体检与本地 UI 工具

除经典的“武器 + 功能”二分模式外，工具现已支持**入库前冲突体检 + 1~7 功能模块自由拆包 + 零依赖本地 Web UI**。

### 1. 启动本地可视化界面（推荐）
- **免安装 Python 自动启动（方案 A）**：直接双击运行 `plugin\BF1WeaponBase\tools\split_mod_gui.bat`。若电脑上已安装 Python（自动跳过 Microsoft Store 占位符）会直接秒开；若未安装 Python，首次运行会自动从官方/镜像源下载约 11 MB 的绿色免安装版 Python `3.12.10` 解压到同级 `_py_embed\` 目录（不写注册表、不修改系统，`_py_embed\` 不会进入 Git 仓库），之后双击即可直接启动。
- **打包独立单文件 EXE（方案 B，适合 Release 分发）**：普通玩家也可直接分发无依赖的 `BF1ModSplitter.exe`，由开发者执行以下命令生成：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\plugin\BF1WeaponBase\tools\build_gui_exe.ps1 -InstallPyInstaller
  ```
- **命令行直接启动**：
  ```powershell
  python -B .\plugin\BF1WeaponBase\tools\split_mod_gui.py
  ```

界面会自动在默认浏览器打开（仅依赖 Python 标准库，配置记忆保存在 `%LOCALAPPDATA%\BF1WeaponBase\gui_prefs.json`），提供完整流程：
1. **路径配置与批量选择**：支持原生文件/目录选择框填写 Frosty Mod Manager 安装目录（自动读取其中的 `Mods\bf1`）、战地 1 `ModData` 目录（例如 `D:\Program Files (x86)\Steam\steamapps\common\Battlefield 1\ModData`）、单个文件或**整个待处理文件夹**（可选包含子目录，批量勾选 `.fbmod` 与 `.fbproject`）、游戏基准资产目录与拆包输出目录。
   - `.fbproject` **两级支持**：无需 Frosty Editor 即可直接参与冲突体检与 1~7 模块扫描；如另行填写 Frosty Editor 目录与《战地 1》游戏目录，工具会通过 [ProjectExport.cs](tools/ProjectExport.cs) 自动编译导出为 `.fbmod` 并无缝完成直放或拆包。
2. **Mod Manager 已有模组列表与冲突体检**：支持 4 种比对范围：
   - Mod Manager 目录下全部 `.fbmod`
   - `Default` 预设已启用的 `.fbmod`（自动读取 Frosty 配置）
   - `ModData` 下的其它预设目录（自动列出 `ModData` 子目录与 Frosty 预设名，选中如 `ModData\Editor` 或自定义预设后会自动映射并勾选该预设启用的 `.fbmod`；也支持直接选择含 `.fbmod` 的自定义目录）
   - 从完整列表（显示 `文件名 (ModTitle)` 及启用状态）中手动勾选比对，提供全选/全不选按钮且切换模式时自动同步勾选状态
   - **若无冲突**：显示绿色提示并提供「无需拆包，直接复制到 Mod Manager 目录」一键直放按钮。
3. **模块扫描与自由勾选导出**：展示 1~7 模块内容统计与跨模块硬耦合提醒，支持勾选主模块或展开勾选 `.new` / `.modified` 子标签。
4. **标题后缀、文件说明、输出 `README.md` 与防冲突提醒**：拆出的每个 `.fbmod` 内部 `ModTitle` 均自动追加 `[模块后缀 - 模块名]`（如 `[1_Weapons - 武器与配备相关]`），内部 `Description` 写入该包的功能与处理器说明；每次拆包同时会在输出目录自动生成 `README.md` 详述所有导出结果，并在界面和终端醒目提醒你**移除或取消勾选原始 Mod**，避免原包与拆分包同时启用导致冲突。

### 2. 1~7 模块分类与子标签

| 编号 | 模块键名 | 名称 | 子标签 | 说明 |
| :---: | --- | --- | --- | --- |
| 1 | `weapons` | 武器与配备相关 | `weapons.new` / `weapons.modified` | 新增武器、配备、配件、槽位、皮肤、枪声/专属图标及对已有武器与配备模型/逻辑的改造 |
| 2 | `maps` | 地图资源相关 | `maps.assets` / `maps.config` | 地图场景资源、地形光照及关卡加载配置 |
| 3 | `characters` | 兵种与角色模型相关 | `characters.new` / `characters.modified` | 新增角色模型、新建兵种槽位与英雄单位、兵种天赋/专长及对已有角色模型的改造 |
| 4 | `voices` | 角色语音相关 | `voices` | 士兵喊话、角色台词与播报员语音 |
| 5 | `vehicles` | 载具与重装备相关 | `vehicles.new` / `vehicles.modified` | 新增载具、重装备及对已有载具的改造 |
| 6 | `audio_ui` | 背景音与图标/UI | `audio.bgm` / `ui.icons` | 背景音乐、全局音效、图标与界面贴图 |
| 7 | `features` | 其它功能 | `features` | 未勾选的模块以及全局规则、平衡与杂项（兜底） |

**拆分的两种常见用法**：
- **只让其中几项生效**：例如只想要某个 Mod 的武器或兵种与角色模型，拆包时只勾选 `1` 或 `3` 并加上 `--no-features`（不生成 `7_Features` 兜底包），导出后在 Mod Manager 仅启用对应子包，其余功能完全不生效。
- **剔除 1~6 中的某几项功能**：勾选全部 `1~6` 导出后，在 Frosty Mod Manager 中**取消勾选不需要的那几个子包**即可剔除（或拆包时直接不勾对应项并配合 `--no-features`）。

> 跨模块依赖默认使用 `--shared-policy duplicate`（每个模块独立自洽，并自动广播幂等的 `max_i32` 显存/图集池提升，保证在 Mod Manager 中只启用任意单个拆分包、不启用 `7_Features` 也能正常运行）；若检测到重复体积超过 100 MB，会提示可切换为 `--shared-policy shared`（抽离 `0_Shared.fbmod`）。硬耦合的新增依赖（例如新增角色硬引用的新增语音）会在单选源模块时自动保留，同时**不会**拉入其它模块对已有资产的修改。

### 3. 新增 CLI 参数速查

```powershell
# 透视整包模块构成与跨模块硬耦合依赖
python -B .\plugin\BF1WeaponBase\tools\split_mod.py --inspect --input ".\ModA.fbmod"

# 列出 Mod Manager 目录下所有文件名 + (ModTitle) 与 Default 启用状态
python -B .\plugin\BF1WeaponBase\tools\split_mod.py --list-mods --manager-dir "D:\FrostyTool\FrostyModManager"

# 入库前冲突体检（无冲突时自动直接复制进 Mods\bf1）
python -B .\plugin\BF1WeaponBase\tools\split_mod.py `
  --check-conflicts --copy-if-clean `
  --input ".\NewMod.fbmod" `
  --manager-dir "D:\FrostyTool\FrostyModManager" `
  --compare-mode default

# 多模块自由拆包（示例：只导出纯新增武器与角色语音，其余归入 7_Features）
python -B .\plugin\BF1WeaponBase\tools\split_mod.py `
  --input ".\ModA.fbmod" `
  --base-dir ".\base_1386013" `
  --out-dir ".\split_out" `
  --modules "weapons.new,voices" `
  --shared-policy duplicate

# 多包融合（无冲突 Mod 融合成 7 类包；冲突 Mod 整包隔离单独输出；超 2 GB 自动分片 _1 / _2）
python -B .\plugin\BF1WeaponBase\tools\split_mod.py `
  --fuse --inputs ".\ModA.fbmod" ".\ModB.fbmod" ".\ModC.fbmod" `
  --base-dir ".\base_1386013" `
  --out-dir ".\fused_out" `
  --fuse-name Fused `
  --max-part-mb 2048
```

| 参数 | 说明 |
| --- | --- |
| `--base-dir` | 游戏基准资产目录 |
| `--inspect` | 只读扫描模块 1~7 分布与硬耦合依赖 |
| `--modules <列表>` | 逗号分隔的编号/模块键名/子标签或 `all`；不传则保持经典二分模式 |
| `--no-features` | 不输出 `7_Features.fbmod` 兜底包 |
| `--shared-policy <策略>` | 跨模块共享只读资产策略：`duplicate`（默认）/ `shared` / `fallback` |
| `--fuse` / `--inputs` | 多包融合模式 / 指定多个输入 `.fbmod`；自动无损合并 `H_TABLE`/`H_MVDB`/`H_TEXT`/`BWT1`/`BWL8`，遇到不可合并冲突则将该 Mod **整包隔离**（其全部功能不进入融合包，单独输出为「冲突独立包」） |
| `--fuse-name` | `--fuse` 模式的输出文件名前缀（默认 `Fused`） |
| `--max-part-mb` | `--fuse` 模式的单包体积上限（MB，`0` 为不限制；超限时自动拆分为 `_1.fbmod`、`_2.fbmod` ...，`bundle` 与合并处理器保留在第 1 片） |
| `--manager-dir` / `--mods-dir` | Frosty Mod Manager 安装目录 / 《战地 1》模组目录 |
| `--compare-mode` | 冲突比对范围：`all` / `default` / `custom` / `selected` |
| `--compare-dir` / `--compare-files` | `custom` 模式的自定义目录 / `selected` 模式的指定文件 |
| `--check-conflicts` / `--copy-if-clean` | 冲突体检 / 无冲突时直接复制到模组目录 |
| `--list-mods` | 列出模组目录下所有 `文件名 (ModTitle)` 及启用状态 |

> **输出说明文件**：每次拆包或融合都会在 `--out-dir` 自动生成 `README.md`。融合模式下会明确列出「✅ 无冲突已融合」与「⚠️ 存在冲突已整包隔离」两份名单，并附带完整冲突位置明细表（资源类型、路径、中文冲突原因、涉及 Mod），Web UI 结果区也会同步展示。

---

## 七、已知限制与排错速查

| 现象 / 报错 | 原因与处理 |
| --- | --- |
| `conflicting full override on stock record 0x... by ModA, ModB` | 两个 `format=8` Mod 以 `mode=0`（整条覆盖）同时改了同一条原版动画记录；需停用其一或手动合入单一记录 |
| `conflicting texture patch at 0x... (ModA vs ModB)` | 两个 `BWT1` 贴图补丁在同一字节处写入了不同值（改到了同一个图标像素区域） |
| 某 `-Features` 包里仍有关卡 EBX | 说明该关卡存在结构变化或无法归类的改动，工具已安全回退保留，请检查 `report.json` 中的 `levels` 字段 |
| 多包同开后出现模型卡低精度 LOD 或丢图标/丢音效 | 即使文件 0 冲突，运行时内存预算也可能吃紧；可适当提高关卡 `MeshStreamingPoolSize` 或配合无侵入 `dsound.dll` 扩容声音内存上限 |
| 仅有 `Mods/<profile>/` 下的标准 Frosty v5 `.fbmod` 会被 `FbmodOverlay` 索引 | 非标准封装或压缩格式暂不支持；同一资源的多个非 handler Mod 覆盖时按启用顺序以最后一个为准 |
