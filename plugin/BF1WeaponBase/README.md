# bf1 weapon base · 0.7.1-lab1

[返回项目首页](../../README.md) · [下载与安装](../../README.md#玩家安装) · [武器包登记格式](REGISTRATION.md) · [整包 Mod 共存](COEXISTENCE.md) · [更新记录](CHANGELOG.md)

插件供 BF1Offline 和 Frosty Mod Manager 1.0.6.3 使用。它在 Frosty 应用 Mod 时处理武器包的登记记录。当前核对的数据版本为 1386013。

| 输入 | 插件行为 |
| --- | --- |
| 地图和前端的动作登记 | 为各武器追加独立动画入口，在 32 张地图及前端合并可用片段。可按剩余弹数、开镜、奔跑等状态选动作，也可让零件随余弹保持姿势。 |
| 装备、库存和菜单登记 | 按武器键排序，将新增项目合并到共用表。 |
| 本地化 | 通过 Frosty 本地化插件处理 13 种语言的名称与说明。 |

## 升级

关闭游戏和 Frosty，备份旧 DLL 和已启用的包。用常规版 DLL 替换 `Plugins` 中的旧文件，重新应用。格式 4、5、6 的兼容包可以保留，U7 需要支持 ABI 1 的新版前置。

作者在本机把动作、控制器、条件及武器专属改动编译到包中。新增可用现有指令表达的行为时，只需更新受影响的武器包。新的底层指令、序列化方式或 Frosty 接口改动仍可能需要更新 DLL。见[制作与迁移](../../skills/bf1-weapon-mod/references/u7.md)。

从 Weapon Link 升级时，先关闭游戏和 Frosty，把旧的 `BF1WeaponLink.dll` 移出 `Plugins`，再放入 `BF1WeaponBase.dll`。保留 `FsLocalizationPlugin.dll`。启动后在 **Installed Plugins** 核对 `bf1 weapon base`、`cainiao524` 和 `0.7.1-lab1`，重新应用现有武器包。DLL 应直接放入插件目录，**Add Mod(s)** 只用于导入武器包。

## 冲突与回退

- 从 0.7.1-lab1 退回旧版前，先停用重复引用原版片段的包（坑表 D27），否则进入空战模式可能闪退。
- 使用 `ammo.` 的包需要 0.3-lab3，使用 `exempt=Knife` 的包需要 0.2beta 或更新。换回旧版 DLL 前先停用这些包，否则合并会报未知字段。
- 新旧插件会争用同一组处理器，插件目录中只能保留一份。
- 直接覆盖整份 `*_win32_antstate`、`Persistence/Inventory/Inventory`、`UI/MetaData/UIWeaponMetaData`、兵种清单或武器网络登记表的其他 Mod 可能造成冲突。逐个停用冲突包并重新应用。
- 用了 0.2 新字段的武器包不能搭配 0.1beta，合并会报未知字段。回退前先停用这些包。
- 回退时先关闭游戏与 Frosty，将不受旧版支持的包停用或换回备份，随后恢复匹配的 DLL 和启用顺序，重新应用。彻底移除时先停用依赖此前置的所有包。

## 验证范围

Windows 文件版本为 `0.7.1.1`。发布 DLL 为 125,440 字节，SHA-256 为 `1493cb5a03d717cb06863fe28e0fd36fd0a1a4d826aff9f81e453fff5fa1318b`。本次源码重编的 DLL 和命令行工具，剔除 PE 时间戳与模块标识后均与发行件一致。

- 0.7.1-lab1 按实际引用次数准备片段等待格。用闪退时的组合合并 33 个动画库，28 个与旧前置的结果逐字节相同，其余五个（`frontend`、`mp_alps`、`mp_blitz`、`mp_london`、`mp_giant`）只增加等待格，动画记录和入口键不变。用游戏自身的查询代码离线回放，溢出和查不到的键均为 0。旧前置在同一组合下，`mp_alps` 有 22 格溢出、22 个键查不到，与两份闪退转储一致。2026-12-30 实机确认：13 个模组同时启用，含重复引用 28 个片段的 MW4 莫辛 0.2.15，空战模式可正常进入。未逐张实测三张空战地图。
- 0.7.0-lab1 的核对范围如下。BF1Offline 1386013 的 32 张地图及前端共 33 个目标。旧格式 4/5 组合回归 33 份。格式 6、格式 6 与 7 混用、纯 U7 三组共 99 份离线结果与基线一致。
- 用十个现用 U7 包重新合并，包含 MW4 莫辛 0.2.12 的部署自订修订。33 份结果逐一匹配修订后的记录。修订位于武器包内。
- 武器样本仍有共用刺刀实例、第三人称声音路径和登记名差异需复核。离线验证不涵盖玩家实际看到的姿势、进图稳定性、命中反馈或语音与音乐试听。发行件不含武器包与游戏资源。

## 编译与测试

在这个目录下打开 Windows PowerShell。使用 Windows 自带的 .NET Framework 4 编译器和本地 Frosty 1.0.6.3 文件。

```powershell
.\build.ps1 -Frosty 'D:\FrostyModManager' -Tools
```

默认生成 `bin\BF1WeaponBase.dll` 和 `bin\BankTool.exe`。可用 `-Out` 指定构建目录。`-Tools` 额外保留 `AntTool.exe` 的旧参数形式，新输出为合并结果 SHA-256。`-CoreOnly` 仅验证纯 U7 路径，请输出到另一目录。它不包含旧包适配器，不适合作为常规发行件。

`BankTool.exe link` 读取原版库及一个或多个登记，输出路径传 `-` 只打印结果散列。原版库所需的辅助库与主库放在一起。以下示例中的 `.reg` 是提取的登记载荷。

```powershell
.\bin\BankTool.exe link .\main.bin map - .\gun_a.reg .\gun_b.reg
.\bin\AntTool.exe .\stock_antstate.bin .\merged.bin 0 .\gun_a.bin .\gun_b.bin
```

`AntTool.exe` 的第三个参数为 `0` 时处理地图，为 `1` 时处理前端。登记生成器和检查方法见[格式文档](REGISTRATION.md)。从仓库根目录执行 `python -B -m unittest discover -s tests -v` 即可运行合成数据测试。

在仓库根目录执行以下命令，可将已编译的 DLL 与技能整理到一个新目录。脚本只生成本地文件，不上传。

```powershell
python -B .\plugin\BF1WeaponBase\tools\package_release.py .\plugin\BF1WeaponBase\bin\BF1WeaponBase.dll .\dist\0.7.1-lab1
```
