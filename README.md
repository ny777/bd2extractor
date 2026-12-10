# BD2 PC 端立绘解包流水线

从《棕色尘埃2》PC 客户端（StandaloneWindows64）本地资源中定位、解包并打包角色 Spine 立绘。
纯离线可用，不需要联网，不依赖游戏进程运行。

脚本：[bd2_pc_illust_pipeline.py](bd2_pc_illust_pipeline.py)（单文件，工作目录默认在本文件旁的 `bd2_pc_illust_data/`）

---

## 1. 环境依赖

```powershell
python --version          # 需要 3.9+，实测 3.13
pip install UnityPy pillow          # 解包必需
pip install requests                # 仅 --allow-download 联网补包时需要
```

| 库 | 用途 |
|---|---|
| UnityPy | 解析 AssetBundle，导出 `.skel` / `.atlas` / `.png` |
| pillow | 校验 atlas 声明尺寸与 png 实际像素一致 |
| requests | 从 CDN 补下缺失 bundle（可选） |

---

## 2. 资源从哪来

PC 版是 Unity Addressables，美术资源不在安装目录，而在 Unity 的下载缓存里。脚本串联三个来源：

| 来源 | 默认位置 | 作用 |
|---|---|---|
| 资产目录 catalog | `<安装目录>\BrownDust II_Data\StreamingAssets\aa\catalog.json` | 地址 → bundle 的映射表 |
| CDN 侧 catalog（更新更快） | `%USERPROFILE%\AppData\LocalLow\Gamfs\BrownDust II\com.unity.addressables\catalog_alpha.json` | 每次启动游戏都会刷新为线上最新 |
| bundle 实体 | `D:\Gamfs_BrownDust II\<bundleHash>\<hash>\__data` | 游戏下载的资源本体 |
| 包名索引 | `%USERPROFILE%\AppData\LocalLow\Gamfs\BrownDust II\com.unity.addressables\file.json` | 可读包名 → 缓存 hash |

缓存根目录优先取注册表 `HKCU\Software\Gamfs\BrownDust II` 下的 `StandaloneCachingPathList`，取不到则兜底 `D:\Gamfs_BrownDust II`。路径不同就显式传 `--cache-dir`。

> 注意：脚本会在当前目录及其子目录里找 `BrownDust II_Data`。若工作区里存了一份旧客户端副本，会优先命中它。想强制指定用 `--game-dir` 或 `--catalog`。

---

## 3. 快速开始

```powershell
# 首次全量：spine 立绘（主立绘 / Ultimate 演出 / 约会 / 特别）
python bd2_pc_illust_pipeline.py all --kind main,cutscene,dating,special

# 看总量与本地缺包情况（不写任何文件）
python bd2_pc_illust_pipeline.py list --kind all

# 游戏更新后增量跑一遍
python bd2_pc_illust_pipeline.py --update --kind main,cutscene,dating,special
```

---

## 4. 阶段

| 阶段 | 作用 |
|---|---|
| `catalog` | 解析 catalog.json → `cache/pc-<大小>-<mtime>.assets.tsv` / `.bundles.tsv`。catalog 变了会自动重建，旧缓存保留 |
| `list` | 枚举立绘清单、统计各类型数量、报告本地缺多少个 bundle。只读 |
| `download` | 仅补缺失 bundle（默认离线，需 `--allow-download`） |
| `extract` | 解包到 `extracted/`，已有 `.done` 标记的自动跳过 |
| `pack` | 按 (角色, spine/static, 版本) 打 zip；目标 zip 已覆盖则跳过 |
| `all` | catalog → download → extract → pack 一条龙（默认阶段） |

`--update` 不是阶段，是开关，配合默认的 `all` 使用：

- catalog 自动选较新的那个（安装目录 vs LocalLow 的 `catalog_alpha.json`）
- 输出目录默认固定为 `exports/skin-packs`，从而让 pack 走增量
- 打印客户端版本（BuildPlayerVersion / bundle_catalog_version / game_data_version）
- 打印本次待解包清单（列出前 30 个）

---

## 5. 参数

### 选择范围

| 参数 | 说明 |
|---|---|
| `--kind` | `all`（默认）/ `main` / `cutscene` / `dating` / `special` / `static`，逗号分隔 |
| `--variant` | `both`（默认）/ `normal` 普通版 / `censored` 审查版 |
| `--static-censored` | 静态立绘审查版取材：`all`（默认，简化+背包+技能卡）/ `simple` 仅简化 / `none` 不取 |
| `--char` | 4 位角色号（`0001`）或 6 位服装 id（`000101`），逗号分隔 |
| `--ship` | 按内置中文名过滤，如 `拉德尔,格雷` |
| `--painting` | 精确 painting 名，如 `char003501,illust_dating16` |
| `--limit` | 只处理前 N 件（试跑） |

### 路径

| 参数 | 默认 |
|---|---|
| `--game-dir` | 自动探测（含 `BrownDust II_Data` 的目录） |
| `--catalog` | `<game-dir>\BrownDust II_Data\StreamingAssets\aa\catalog.json` |
| `--cache-dir` | 注册表 → `D:\Gamfs_BrownDust II`，多个用 `;` 分隔 |
| `--file-json` | `%LocalLow%\Gamfs\BrownDust II\com.unity.addressables\file.json` |
| `--workdir` | 脚本旁 `bd2_pc_illust_data` |
| `--out` | `workdir/exports/skin-packs-<时间>`；`--update` 时为 `workdir/exports/skin-packs` |

### 行为

| 参数 | 说明 |
|---|---|
| `--force` | 重做解包并覆盖已存在 zip（不限范围时是整批重打） |
| `--update` | 更新模式，见上节 |
| `--atlas-fix` | `scale`（默认）尺寸不一致时等比修正 bounds 并改 size；`none` 只检查不改 |
| `--strict-atlas` | atlas 校验有异常时以退出码 1 结束 |
| `--skin-naming` | `painting`（默认，目录名=立绘名）/ `unknown`（主立绘目录名统一为 unknown） |
| `--names` | 自定义角色名表 JSON：`{"0042": "帕莱特"}`，覆盖内置表 |
| `--allow-download` | 允许联网补缺失 bundle |
| `--version` | CDN 版本，格式 `HD/20261202213817`，默认读注册表 |
| `--proxy` | 下载代理，如 `http://127.0.0.1:7890` |
| `--jobs` | 下载并发，默认 3 |
| `--clean-bundles` | 打包后删除 `downloads/` 缓存 |
| `--dry-run` | 只打印将要下载的缺失包 |

---

## 6. 立绘类型对照

| kind | 说明 | catalog 内的位置 |
|---|---|---|
| `main` | 主立绘 | `cutscenes/character/charXXXXXX/skeletondata/charXXXXXX/` |
| `cutscene` | Ultimate 演出 | `cutscenes/character/charXXXXXX/skeletondata/cutscene_charXXXXXX/` |
| `dating` | 约会立绘 | `skeletondata/illust_datingN/` |
| `special` | 特别立绘 | `skeletondata/specialillustN/` 或 `skeletondata/illust_specialN/` |
| `static` | 静态整图（无骨架） | `illust_1/illust_charXXXXXX_N.png` |

审查版（censored）规则：骨架目录名带 `_c` 后缀（`charXXXXXX_c/`、`illust_datingN_c/` 等），配 `censorship/` 预制体与替换贴图；静态立绘取 `illustsimple_1` / `illustinventory_1` / `illustskillcard_1` 下的 `censorship/*.png`。

---

## 7. 产物结构

```
bd2_pc_illust_data/
├─ cache/                    catalog 解析结果（可删，会自动重建）
├─ downloads/                联网补下的 bundle（可删）
├─ extracted/
│  └─ char000101/
│     ├─ normal/  char000101.skel  char000101.atlas  char000101.png  .done
│     └─ censored/...
└─ exports/skin-packs/
   ├─ 拉德尔_spine_normal.zip
   ├─ 拉德尔_static_normal.zip
   ├─ _特别立绘_spine_normal.zip      无角色归属的特别立绘
   ├─ _约会立绘_spine_normal.zip      无角色归属的约会立绘
   └─ _打包清单.csv
```

zip 内布局：

```
char000101/char000101.skel
char000101/char000101.atlas
char000101/char000101.png
_skin_manifest.json     来源 bundle 列表、角色号、类别、版本
_atlas_check.json       每个图集页的声明尺寸 / 实际像素 / 校验状态
```

`_打包清单.csv` 列：角色名、类别、版本、zip文件名、立绘数、文件数、原始体积MB、zip体积MB、立绘列表。

截至 2026-12-10 的全库基线（客户端 2.40.16）：548 件立绘（主 213 / 演出 179 / 约会 25 / 特别 45 / 静态 86），普通版 540 + 审查版 20；spine 打包为 97 个 zip、1894 个文件、约 2.6 GB。

---

## 8. 增量规则

| 情况 | 自动行为 | 需要干预 |
|---|---|---|
| 新增角色 / 立绘 | 只解新项，只新建或合并对应角色 zip | 否 |
| 某角色多了立绘 | 该角色 zip 立绘集合变大，重打并保留旧条目 | 否 |
| 官方重制了同名立绘 | `.done` 命中 → extract 跳过；zip 覆盖判定按名字 → pack 跳过 | 是，见下 |
| 立绘被删除 | 旧目录与旧 zip 条目保留 | 手动清理 |

重制同名立绘时定点强刷，不影响其他角色：

```powershell
python bd2_pc_illust_pipeline.py all --char 0042 --force
python bd2_pc_illust_pipeline.py all --painting char003501,cutscene_char003501 --force
```

只想让单件重新解包，也可以删标记后重跑：

```powershell
Remove-Item bd2_pc_illust_data\extracted\char004201\normal\.done
```

---

## 9. atlas 与 png 尺寸校验

Spine 要求 `.atlas` 里 `size:W,H` 与贴图实际像素一致，否则整体缩放错位。脚本在打包时逐页比对：

| 状态 | 含义 | 处理 |
|---|---|---|
| `ok` | 一致 | — |
| `fixed_size` | 比例一致、尺寸不同 | 改写 `size` |
| `fixed_scale` | 比例一致但超出画布 | 改写 `size` 并等比缩放 `bounds/size/orig/offset` |
| `aspect_mismatch` / `ambiguous` | 宽高比不符或无法判定 | 不改，计入异常，写进 `_atlas_check.json` |
| `missing_png` / `png_unreadable` | 缺图或读不了 | 计入异常 |

`--atlas-fix none` 只检查不改；`--strict-atlas` 让异常变成退出码 1，便于 CI 卡口。

---

## 10. 常见问题

**`list` 显示“本地缺 N 个”**
客户端还没把这批包下载完。先启动游戏让它下完；或加 `--allow-download` 直接补（需注册表里有 `bundle_catalog_version`，也可 `--version HD/<版本号>` 指定）。

**找不到安装目录**
工作区里有旧客户端副本时会命中旧的那份。用 `--game-dir "D:\Neowiz\Browndust2\BrownDust2_10000002"` 或 `--catalog <catalog_alpha.json 路径>` 指定。

**解包出 0 个文件 / 某件立绘为空**
bundle 内资产名与 painting 名不一致导致的。脚本已内置回退：严格匹配失败时只拾取同包的 `.skel` / `.atlas` 与贴图。已知案例：`illust_special3` 内部名为 `storypack2_2`，`illust_special311` / `illust_special80` 内部名为 `specialillust*`。

**打包后每个 zip 都重打了**
`--out` 用了时间戳目录就会全量重打。固定 `--out` 或直接用 `--update`，才能命中“跳过已存在”。

**压缩率几乎为 100%**
贴图是已压缩的 PNG，zip 里用 STORED 存储，只有 `.atlas` / `.json` 走 deflate，属正常。

**退出码**

| 码 | 含义 |
|---|---|
| 0 | 正常完成 |
| 1 | pack 阶段没有可打包项；或开启 `--strict-atlas` 且存在校验异常 |
| 2 | 环境/参数问题：找不到安装目录、catalog 不存在、`--kind` 拼错、无法确定 CDN 版本、缺 UnityPy/pillow |
