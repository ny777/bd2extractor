# -*- coding: utf-8 -*-
r"""BD2 PC 端立绘流水线：本地 catalog → 本地缓存优先 → 解包 → 按角色打包 ZIP。

**独立单文件**：不 import 本项目的任何模块，也不读取项目 metadata。
针对 PC 客户端（StandaloneWindows64）设计，与安卓/CDN 版脚本的差异：

  1. catalog 直接用安装目录里的
     ``BrownDust II_Data\StreamingAssets\aa\catalog.json``（无需联网握手）。
  2. bundle 优先从游戏自己的 Unity 缓存读取：
     ``<cache>\<bundleName>\<hash>\__data``，
     通过 ``%LocalAppDataLow%\Gamfs\BrownDust II\com.unity.addressables\file.json``
     把 catalog 里的可读包名反查成 bundleName/hash。
  3. 默认 **纯离线**：只有显式 ``--allow-download`` 才联网补包。
  4. 立绘同时产出 **普通版 normal** 与 **审查版 censored**：
     - 普通版：原骨架/图集/贴图（或 illust_1 整身大图）
     - 审查版：``*_c`` 骨架套装、``censorship/`` 预制体与替换贴图，
       以及 censorcloud 云遮挡 JSON

依赖：
    pip install UnityPy pillow requests   # 纯离线可不用 requests

流程：
    catalog   解析本地 catalog → assets.tsv / bundles.tsv（缓存）
    list      枚举立绘（5 类 × normal/censored），打印清单
    download  只补缺失 bundle（默认关闭，需 --allow-download）
    extract   抽 .skel / .atlas / .png / censorcloud.json
    pack      按 (类别, 角色, 版本) 打独立 zip；打包前校验 atlas 与 png 尺寸/缩放，防止 Spine 错位
    all       一条龙

立绘类型（kind）：
    main      主立绘      charXXXXXX            cutscenes/character/charXXXXXX/skeletondata/charXXXXXX/
    cutscene  Ultimate    cutscene_charXXXXXX  cutscenes/character/charXXXXXX/skeletondata/cutscene_charXXXXXX/
    dating    约会立绘    illust_datingN        skeletondata/illust_datingN/
    special   特别立绘    specialillustN        skeletondata/specialillustN/ 或 illust_specialN/
    static    静态立绘    illust_charXXXXXX_N   illust_1/illust_charXXXXXX_N.png

审查版规则（已用本机 catalog 实测）：
    dating       skeletondata/illust_datingN_c/
    cutscene     .../skeletondata/cutscene_charXXXXXX_c/（在 common-censorship_assets_cutscenes 组）
    main         .../skeletondata/charXXXXXX_c/
    special      skeletondata/<name>_c/（若存在）
    预制体       .../illust/censorship/*.prefab、char/datingillust/censorship/*.prefab、
                 ui/prefabs/spine/illustspecial/censorship/*.prefab
    静态图       illustsimple_1 / illustinventory_1 / illustskillcard_1 下的 censorship/*.png
    云遮挡       censorcloud/entries/<skeletonName>.json

用法：
    python bd2_pc_illust_pipeline.py catalog
    python bd2_pc_illust_pipeline.py list --kind dating
    python bd2_pc_illust_pipeline.py all --char 0001
    python bd2_pc_illust_pipeline.py all --kind dating --variant both
    python bd2_pc_illust_pipeline.py all --allow-download --char 0042
    python bd2_pc_illust_pipeline.py pack --out D:\packs
    python bd2_pc_illust_pipeline.py --update            # 游戏更新后增量跑一遍

目录：
    <workdir>/cache/       catalog 解析结果
    <workdir>/downloads/   联网补下的 bundle（离线跑时为空）
    <workdir>/extracted/   <painting>/normal|censored/<文件>
    <workdir>/exports/skin-packs-<时间>/
        <角色>_spine_normal.zip     spine 立绘普通版（main/cutscene/dating/special）
        <角色>_spine_censored.zip   spine 立绘审查版
        <角色>_static_normal.zip    静态立绘普通版（单独成包，不混入 spine）
        <角色>_static_censored.zip  静态立绘审查版
        _打包清单.csv
    zip 内布局：<立绘名>/<文件>（版本已由包名区分，不再建 normal/censored 子目录）
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import re
import shutil
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

try:  # Windows 控制台中文
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
UNITY_VERSION = "2022.3.62f2"  # PC 客户端实测；bundle 内版本头被抹成 5.x.x，必须设 fallback
CDN_HOST = "https://cdn.bd2.pmang.cloud/ServerData"
PLATFORM_DIR = "StandaloneWindows64"
DEFAULT_RESOLUTION = "HD"

BUNDLE_PROVIDER = "UnityEngine.ResourceManagement.ResourceProviders.AssetBundleProvider"
CHUNK = 256 * 1024
ATTEMPTS = 3
UA = f"UnityPlayer/{UNITY_VERSION} (UnityWebRequest/1.0, libcurl/8.5.0-DEV)"

KINDS = ("main", "cutscene", "dating", "special", "static")
KIND_LABEL = {
    "main": "主立绘",
    "cutscene": "Ultimate 演出",
    "dating": "约会立绘",
    "special": "特别立绘",
    "static": "静态立绘",
}
VARIANTS = ("normal", "censored")
VARIANT_LABEL = {"normal": "普通版", "censored": "审查版"}

# 静态立绘审查版：资源组前缀 → 输出文件名
STATIC_CENSOR_KINDS = {
    "illustsimple": ("simple", "简化立绘"),
    "illustinventory": ("inventory", "背包立绘"),
    "illustskillcard": ("skillcard", "技能卡立绘"),
}

# catalog key 匹配规则（全部按小写比较；已用 PC catalog 实测）
RE_MAIN_PREFAB = re.compile(
    r"^cutscenes/character/char(\d{6})/illust/(censorship/)?illust_char\d{6}(?:_\d+)?\.prefab$"
)
RE_MAIN_SKEL = re.compile(r"^cutscenes/character/char(\d{6})/skeletondata/(char\d{6})(_c)?/")
RE_CUT_SKEL = re.compile(
    r"^cutscenes/character/char\d{6}/skeletondata/(cutscene_char\d{6})(_c)?/"
)
RE_DATING_DIR = re.compile(r"^skeletondata/(illust_dating\d+(?:_\d+)?)(_c)?/")
RE_DATING_PREFAB = re.compile(r"^char/datingillust/(censorship/)?(illust_dating\d+)\.prefab$")
RE_SPECIAL_DIR = re.compile(
    r"^skeletondata/((?:specialillust|illust_special)\d+(?:_\d+)?)(_c)?/"
)
RE_SPECIAL_PREFAB = re.compile(
    r"^ui/prefabs/spine/illustspecial/(censorship/)?(specialillust\d+)\.prefab$"
)
RE_STATIC_PNG = re.compile(r"^illust_1/(illust_char(\d{6})_(\d+))\.png$")
RE_STATIC_C = re.compile(
    r"^(illustsimple|illustinventory|illustskillcard)_1/censorship/"
    r"(illust_(?:simple|inven|skill)_char(\d{6})_(\d+))\.png$"
)
RE_CENSORCLOUD = re.compile(r"^censorcloud/entries/(.+)\.json$")

_DEFLATED_SUFFIX = {".atlas", ".json", ".txt", ".bytes"}
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')

# 4 位角色标识号 → 简体角色名（沿用参照脚本内置表，可用 --names 覆盖）
DEFAULT_CHAR_NAMES = {
    "0001": "拉德尔", "0002": "悠丝缇亚", "0003": "莎赫拉查德", "0004": "格雷",
    "0005": "鲁", "0006": "奥尔施塔因", "0007": "伊柯利普斯", "0008": "露比雅",
    "0009": "雷南特", "0010": "席比雅", "0011": "泰瑞丝", "0012": "莉亚特里斯",
    "0013": "君特", "0014": "弗雷德", "0015": "莉西安", "0016": "维尔尼",
    "0024": "黛安娜", "0030": "蕾拉", "0031": "厄尔比斯", "0032": "罗安",
    "0033": "内布利斯", "0034": "墨菲亚", "0035": "神圣悠丝缇亚", "0036": "奥利维耶",
    "0037": "布莱德", "0038": "黎维塔", "0039": "索尼娅", "0040": "达丽安",
    "0041": "提尔", "0042": "帕莱特", "0043": "内肯达莉亚",
    "0200": "艾莉丝", "0201": "洛琪希", "0202": "咏", "0203": "夜樱",
    "0204": "雪泉", "0205": "日影", "0206": "哥布林杀手", "0207": "女神官",
    "0208": "妖精弓手", "0209": "剑之圣女", "0210": "斑鸠", "0211": "羽前京香",
    "0212": "出云天花", "0213": "山城恋",
    "0601": "威格", "0602": "卢克雷齐亚", "0603": "艾瑞克", "0604": "西利亚",
    "0605": "安娜塔西亚", "0606": "莱克莉斯", "0607": "拉菲娜", "0608": "爱丽洁",
    "0609": "赛尔", "0610": "海伦娜", "0611": "艾尼尔", "0613": "达非",
    "0614": "杰尼斯", "0619": "莎美", "0620": "安德鲁", "0621": "克莱",
    "0625": "玛丽亚", "0626": "阿里内斯", "0627": "杰登", "0628": "艾玛",
    "0630": "英格利得", "0633": "辛西亚", "0634": "茱莉", "0647": "卡森",
    "0648": "黎迪雅", "0649": "莉兹内", "0650": "比阿特丽丝", "0651": "尤里",
    "0658": "纳罗达斯", "0664": "安洁莉卡", "0668": "芮彼泰雅", "0669": "克蕾西亚",
    "0670": "班塔纳", "0671": "格兰希特", "0672": "贝那卡", "0673": "莱维亚",
    "0674": "米卡艾拉", "0675": "卢班希亚", "0676": "威廉明娜", "0677": "葛拉娜德",
    "0678": "马莫尼勒", "0679": "阿奇拉",
}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def human(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024 or unit == "GB":
            return f"{num:.1f}{unit}" if unit != "B" else f"{int(num)}B"
        num /= 1024
    return f"{num:.1f}GB"


def sanitize(name: str, fallback: str = "未命名") -> str:
    s = _BAD_CHARS.sub("_", (name or "").strip()).strip(" .")
    return s or fallback


def parse_list(text: str) -> set[str]:
    return {x.strip().lower() for x in (text or "").split(",") if x.strip()}


# ---------------------------------------------------------------------------
# 1) PC 端路径发现
# ---------------------------------------------------------------------------
def _is_install_root(p: Path) -> bool:
    return (p / "BrownDust II_Data" / "StreamingAssets" / "aa" / "catalog.json").is_file()


def find_game_dir(arg: str = "") -> Path | None:
    """定位安装根目录（含 BrownDust II_Data/StreamingAssets/aa/catalog.json）。"""
    cands: list[Path] = []
    if arg:
        p = Path(arg)
        cands += [p, p / "BrownDust2_10000002"]
        if p.is_dir():
            cands += [d for d in p.iterdir() if d.is_dir()]
    cwd = Path.cwd()
    cands += [cwd] + [d for d in cwd.iterdir() if d.is_dir()]
    for p in cands:
        try:
            if _is_install_root(p):
                return p.resolve()
        except OSError:
            continue
    return None


def _prefs_value(prefix: str):
    """读 HKCU\\Software\\Gamfs\\BrownDust II 下 PlayerPrefs 值（名称带 _hXXXX 后缀）。"""
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Gamfs\BrownDust II") as k:
            n = winreg.QueryInfoKey(k)[1]
            for i in range(n):
                name, val, _typ = winreg.EnumValue(k, i)
                if name.startswith(prefix):
                    if isinstance(val, bytes):
                        return val.decode("utf-8", "ignore").rstrip("\x00")
                    return val
    except OSError:
        return None
    return None


def detect_cache_roots(arg: str = "") -> list[Path]:
    """Unity AssetBundle 缓存根目录：命令行 > 注册表 > 默认路径。"""
    if arg:
        return [Path(x) for x in arg.split(os.pathsep) if x.strip()]
    raw = _prefs_value("StandaloneCachingPathList")
    if raw:
        try:
            roots = [Path(x) for x in json.loads(raw) if x]
            if roots:
                return roots
        except Exception:  # noqa: BLE001
            pass
    for guess in (Path(r"D:\Gamfs_BrownDust II"),):
        if guess.is_dir():
            return [guess]
    return []


def detect_cdn_version(resolution: str = DEFAULT_RESOLUTION) -> str:
    """注册表 bundle_catalog_version 形如 'HD/20261202213817'。"""
    raw = _prefs_value("bundle_catalog_version") or ""
    if "/" in raw:
        res, ver = raw.split("/", 1)
        if res.upper() != resolution.upper():
            return f"{resolution}/{ver}"
        return raw
    return ""


def default_file_json() -> Path:
    return (
        Path(os.path.expanduser("~"))
        / "AppData" / "LocalLow" / "Gamfs" / "BrownDust II"
        / "com.unity.addressables" / "file.json"
    )


# ---------------------------------------------------------------------------
# 2) catalog 解析（本地 catalog.json → assets.tsv / bundles.tsv）
# ---------------------------------------------------------------------------
class _OT:
    AsciiString = 0
    UnicodeString = 1
    UInt16 = 2
    UInt32 = 3
    Int32 = 4
    Hash128 = 5
    Type = 6
    JsonObject = 7


def _i32(buf: bytes, off: int) -> int:
    return struct.unpack_from("<i", buf, off)[0]


def _read_object(buf: bytes, idx: int):
    t = buf[idx]
    idx += 1
    if t == _OT.AsciiString:
        n = _i32(buf, idx)
        idx += 4
        return buf[idx:idx + n].decode("ascii"), idx + n
    if t == _OT.UnicodeString:
        n = _i32(buf, idx)
        idx += 4
        return buf[idx:idx + n].decode("utf-16"), idx + n
    if t == _OT.JsonObject:
        n3 = buf[idx]
        idx += 1 + n3
        n4 = buf[idx]
        idx += 1 + n4
        n5 = _i32(buf, idx)
        idx += 4
        return json.loads(buf[idx:idx + n5].decode("utf-16")), idx + n5
    sizes = {_OT.UInt16: 2, _OT.UInt32: 4, _OT.Int32: 4}
    if t in sizes:
        return "<int>", idx + sizes[t]
    if t == _OT.Hash128:
        return "<hash128>", idx + 16
    if t == _OT.Type:
        return "<type>", idx + 4
    raise ValueError(f"unknown SerializationUtilities object type {t}")


class Catalog:
    """本地 Addressables catalog → assets.tsv / bundles.tsv（带缓存）。"""

    def __init__(self, workdir: Path, catalog_json: Path):
        self.src = catalog_json
        self.cache = workdir / "cache"
        tag = catalog_json.stat().st_mtime_ns
        stem = f"pc-{catalog_json.stat().st_size}-{tag}"
        self.assets_path = self.cache / f"{stem}.assets.tsv"
        self.bundles_path = self.cache / f"{stem}.bundles.tsv"

    def ensure(self) -> None:
        self.cache.mkdir(parents=True, exist_ok=True)
        if (self.assets_path.exists() and self.assets_path.stat().st_size > 0
                and self.bundles_path.exists() and self.bundles_path.stat().st_size > 0):
            return
        print(f"[catalog] 解析本地 catalog: {self.src}")
        self._parse(self.src)

    def stats(self) -> tuple[int, int]:
        self.ensure()
        a = sum(1 for _ in open(self.assets_path, "r", encoding="utf-8"))
        b = sum(1 for _ in open(self.bundles_path, "r", encoding="utf-8"))
        return a, b

    def _parse(self, path: Path) -> None:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        bucket_arr = base64.b64decode(data["m_BucketDataString"])
        num_buckets = _i32(bucket_arr, 0)
        dep_map: list[list[int]] = []
        key_offsets: list[int] = []
        i = 4
        for _ in range(num_buckets):
            off = _i32(bucket_arr, i)
            i += 4
            n = _i32(bucket_arr, i)
            i += 4
            dep_map.append([_i32(bucket_arr, i + 4 * k) for k in range(n)])
            i += 4 * n
            key_offsets.append(off)

        key_arr = base64.b64decode(data["m_KeyDataString"])
        keys: list = []
        for off in key_offsets:
            try:
                v, _ = _read_object(key_arr, off)
            except Exception:  # noqa: BLE001
                v = None
            keys.append(v)

        entry_arr = base64.b64decode(data["m_EntryDataString"])
        n_entries = _i32(entry_arr, 0)
        extra = base64.b64decode(data["m_ExtraDataString"])
        provider_ids = data.get("m_ProviderIds") or []
        try:
            bpi = provider_ids.index(BUNDLE_PROVIDER)
        except ValueError as e:
            raise RuntimeError("catalog 中找不到 AssetBundleProvider") from e

        bundles_by_entry: dict[int, tuple[str, int]] = {}
        key_idx_of = [0] * n_entries
        dep_idx_of = [0] * n_entries
        i = 4
        for m in range(n_entries):
            i += 4
            provider_idx = _i32(entry_arr, i)
            i += 4
            dep_idx = _i32(entry_arr, i)
            i += 4
            i += 4
            extra_off = _i32(entry_arr, i)
            i += 4
            key_idx = _i32(entry_arr, i)
            i += 4
            i += 4
            key_idx_of[m] = key_idx
            dep_idx_of[m] = dep_idx
            if provider_idx == bpi and extra_off >= 0:
                try:
                    obj, _ = _read_object(extra, extra_off)
                except Exception:  # noqa: BLE001
                    obj = None
                if isinstance(obj, dict) and obj.get("m_BundleSize") is not None:
                    bkey = keys[key_idx] if 0 <= key_idx < len(keys) else None
                    if bkey:
                        bundles_by_entry[m] = (str(bkey), int(obj["m_BundleSize"]))

        rows = sorted(bundles_by_entry.values(), key=lambda r: r[0])
        tmp_b = self.bundles_path.with_name(self.bundles_path.name + ".part")
        with open(tmp_b, "w", encoding="utf-8", newline="\n") as f:
            for bkey, size in rows:
                f.write(f"{bkey}\t{size}\n")
        os.replace(tmp_b, self.bundles_path)

        tmp_a = self.assets_path.with_name(self.assets_path.name + ".part")
        written = 0
        with open(tmp_a, "w", encoding="utf-8", newline="\n") as f:
            for m in range(n_entries):
                if m in bundles_by_entry:
                    continue
                ki = key_idx_of[m]
                if not (0 <= ki < len(keys)):
                    continue
                k = keys[ki]
                if not isinstance(k, str) or not k:
                    continue
                resolved = self._resolve_bundle(m, dep_idx_of, dep_map, bundles_by_entry)
                if resolved is None:
                    continue
                bkey, size = resolved
                f.write(f"{k}\t{bkey}\t{size}\n")
                written += 1
        os.replace(tmp_a, self.assets_path)
        print(f"[catalog] 完成: entries={n_entries:,} bundles={len(rows):,} assets={written:,}")

    @staticmethod
    def _resolve_bundle(entry_idx, dep_idx_of, dep_map, bundles_by_entry):
        d = dep_idx_of[entry_idx] if 0 <= entry_idx < len(dep_idx_of) else -1
        if not (0 <= d < len(dep_map)):
            return None
        for b in dep_map[d]:
            if b in bundles_by_entry:
                return bundles_by_entry[b]
        return None


# ---------------------------------------------------------------------------
# 3) 立绘数据模型 + 枚举
# ---------------------------------------------------------------------------
@dataclass
class Variant:
    name: str                      # normal / censored
    base: str                      # 资源名过滤（spine）
    bundles: dict[str, int] = field(default_factory=dict)
    tex_targets: dict[str, str] = field(default_factory=dict)  # static: 资源名 → 输出文件名
    prefabs: dict[str, int] = field(default_factory=dict)

    @property
    def size(self) -> int:
        return sum(self.bundles.values())


@dataclass
class Skin:
    painting: str
    kind: str
    char_id: str | None = None
    variants: dict[str, Variant] = field(default_factory=dict)

    @property
    def prefix(self) -> str | None:
        if self.char_id:
            return self.char_id[:4]
        m = re.search(r"char(\d{6})", self.painting, re.I)
        return m.group(1)[:4] if m else None

    @property
    def size(self) -> int:
        return sum(v.size for v in self.variants.values())

    def variant(self, name: str, base: str) -> Variant:
        v = self.variants.get(name)
        if v is None:
            v = Variant(name=name, base=base)
            self.variants[name] = v
        return v


def _skin(found: dict[str, Skin], painting: str, kind: str,
          char_id: str | None = None) -> Skin:
    s = found.get(painting)
    if s is None:
        s = Skin(painting=painting, kind=kind, char_id=char_id)
        found[painting] = s
    return s


def discover(assets_path: Path, static_censored: str = "all") -> dict[str, Skin]:
    """扫 assets.tsv 枚举立绘，normal / censored 双版本。"""
    found: dict[str, Skin] = {}
    pending_prefabs: list[tuple[str, str, str, str, int]] = []  # painting,variant,base,bkey,size
    static_best: dict[str, tuple[int, str, str, int]] = {}
    static_censored_rows: list[tuple[str, str, str, str, str, int]] = []

    def each_line():
        with open(assets_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                t1 = line.find("\t")
                if t1 < 0:
                    continue
                key = line[:t1]
                rest = line[t1 + 1:].rstrip("\n")
                t2 = rest.find("\t")
                bkey = rest[:t2] if t2 >= 0 else rest
                tail = rest[t2 + 1:] if t2 >= 0 else ""
                size = int(tail) if tail.isdigit() else 0
                yield key, bkey, size

    # 第一遍：骨架/贴图目录（真正的 .skel/.atlas/.png 载体）
    for key, bkey, size in each_line():
        low = key.lower()

        m = RE_CUT_SKEL.match(low)
        if m:
            name, c = m.group(1), bool(m.group(2))
            s = _skin(found, name, "cutscene", re.search(r"(\d{6})", name).group(1))
            v = s.variant("censored" if c else "normal", name if not c else f"{name}_c")
            v.bundles[bkey] = max(size, v.bundles.get(bkey, 0))
            continue

        m = RE_MAIN_SKEL.match(low)
        if m:
            cid, name, c = m.group(1), m.group(2), bool(m.group(3))
            painting = name[:-2] if c and name.endswith("_c") else name
            s = _skin(found, painting, "main", cid)
            v = s.variant("censored" if c else "normal", f"{name}_c" if c else name)
            v.bundles[bkey] = max(size, v.bundles.get(bkey, 0))
            continue

        m = RE_DATING_DIR.match(low)
        if m:
            name, c = m.group(1), bool(m.group(2))
            s = _skin(found, name[:-2] if c and name.endswith("_c") else name, "dating")
            v = s.variant("censored" if c else "normal", f"{name}_c" if c else name)
            v.bundles[bkey] = max(size, v.bundles.get(bkey, 0))
            continue

        m = RE_SPECIAL_DIR.match(low)
        if m:
            name, c = m.group(1), bool(m.group(2))
            s = _skin(found, name[:-2] if c and name.endswith("_c") else name, "special")
            v = s.variant("censored" if c else "normal", f"{name}_c" if c else name)
            v.bundles[bkey] = max(size, v.bundles.get(bkey, 0))
            continue

        m = RE_STATIC_PNG.match(low)
        if m:
            full, cid, num = m.group(1), m.group(2), int(m.group(3))
            cur = static_best.get(cid)
            if cur is None or num > cur[0]:
                static_best[cid] = (num, full, bkey, size)
            continue

        m = RE_STATIC_C.match(low)
        if m:
            group, full, cid, num = m.group(1), m.group(2), m.group(3), int(m.group(4))
            static_censored_rows.append((group, full, cid, num, bkey, size))
            continue

        m = RE_MAIN_PREFAB.match(low)
        if m:
            cid, censored = m.group(1), bool(m.group(2))
            pending_prefabs.append((f"char{cid}", "censored" if censored else "normal",
                                    f"char{cid}_c" if censored else f"char{cid}", bkey, size))
            continue

        m = RE_DATING_PREFAB.match(low)
        if m:
            censored, name = bool(m.group(1)), m.group(2)
            pending_prefabs.append((name, "censored" if censored else "normal",
                                    f"{name}_c" if censored else name, bkey, size))
            continue

        m = RE_SPECIAL_PREFAB.match(low)
        if m:
            censored, name = bool(m.group(1)), m.group(2)
            pending_prefabs.append((name, "censored" if censored else "normal",
                                    f"{name}_c" if censored else name, bkey, size))
            continue

    # 静态立绘普通版：每个服装只留编号最大的一张
    for cid, (_num, full, bkey, size) in static_best.items():
        s = _skin(found, full, "static", cid)
        v = s.variant("normal", full)
        v.tex_targets[full] = "painting.png"
        v.bundles[bkey] = max(size, v.bundles.get(bkey, 0))

    # 静态立绘审查版：能配上普通版的并入同一件，配不上单独成件
    norm_by_char_num: dict[tuple[str, str], str] = {}
    for cid, (_num, full, _b, _s) in static_best.items():
        m = re.match(r"illust_char(\d{6})_(\d+)$", full)
        if m:
            norm_by_char_num[(m.group(1), m.group(2))] = full
    for group, full, cid, num, bkey, size in static_censored_rows:
        tag, _label = STATIC_CENSOR_KINDS.get(group, ("censor", "审查"))
        if static_censored == "none":
            continue
        if static_censored == "simple" and tag != "simple":
            continue
        target = norm_by_char_num.get((cid, str(num)))
        if target is None:
            target = full
            s = _skin(found, target, "static", cid)
        else:
            s = _skin(found, target, "static", cid)
        v = s.variant("censored", full)
        v.tex_targets[full] = f"{tag}.png"
        v.bundles[bkey] = max(size, v.bundles.get(bkey, 0))

    # 第二遍：预制体挂到已存在的变体（不因只有 prefab 就凭空造出空变体）
    for painting, vname, base, bkey, size in pending_prefabs:
        s = found.get(painting)
        if s is None:
            continue
        v = s.variants.get(vname)
        if v is None:
            continue
        v.prefabs[bkey] = max(size, v.prefabs.get(bkey, 0))

    return found


def match_skin(s: Skin, kinds: set[str], variants: set[str],
               chars: set[str], paintings: set[str]) -> bool:
    if kinds and s.kind not in kinds:
        return False
    if paintings and s.painting.lower() not in paintings:
        return False
    if variants and not (set(s.variants) & variants):
        return False
    if chars:
        for c in chars:
            if len(c) == 4 and s.prefix == c:
                return True
            if len(c) == 6 and s.char_id == c:
                return True
        return False
    return True


def filter_skins(skins: dict[str, Skin], kinds: set[str], variants: set[str],
                 chars: set[str], paintings: set[str]) -> list[Skin]:
    out = [s for s in skins.values() if match_skin(s, kinds, variants, chars, paintings)]
    out.sort(key=lambda s: (KINDS.index(s.kind), s.painting))
    return out


# ---------------------------------------------------------------------------
# 4) bundle 定位（本地缓存优先）
# ---------------------------------------------------------------------------
class Locator:
    """catalog bundle key → 本地 Unity 缓存 __data 或 downloads/ 文件。"""

    def __init__(self, workdir: Path, file_json: Path | None, cache_roots: list[Path]):
        self.downloads = workdir / "downloads"
        self.cache_roots = [p for p in cache_roots if p.is_dir()]
        self.by_name: dict[str, dict] = {}
        self.source = "无"
        if file_json and file_json.is_file():
            try:
                data = json.loads(file_json.read_text(encoding="utf-8"))
                self.by_name = {b["readableName"]: b for b in data.get("bundles", [])}
                self.source = str(file_json)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] file.json 解析失败: {e}")

    def rel_name(self, key: str) -> str:
        return key[:-7] if key.lower().endswith(".bundle") else key

    def _candidates(self, key: str):
        """catalog 的 bundle key 可能带 _<32hex> 后缀，而 file.json 的 readableName 不一定带。"""
        rel = self.rel_name(key)
        yield rel
        stripped = re.sub(r"_[0-9a-f]{32}$", "", rel, flags=re.I)
        if stripped != rel:
            yield stripped

    def cached_path(self, key: str) -> Path | None:
        ent = None
        for rel in self._candidates(key):
            ent = self.by_name.get(rel)
            if ent:
                break
        if not ent:
            return None
        for root in self.cache_roots:
            p = root / ent["bundleName"] / ent["hash"] / "__data"
            if p.is_file():
                return p
        return None

    def downloaded_path(self, key: str) -> Path | None:
        p = self.downloads / key
        return p if p.is_file() else None

    def path(self, key: str) -> Path | None:
        return self.cached_path(key) or self.downloaded_path(key)

    def missing(self, keys) -> list[str]:
        return [k for k in keys if self.path(k) is None]


# ---------------------------------------------------------------------------
# 5) 联网补包（默认关闭）
# ---------------------------------------------------------------------------
class Downloader:
    def __init__(self, workdir: Path, base_url: str, proxy: str = ""):
        self.dir = workdir / "downloads"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.base = base_url.rstrip("/")
        self.proxy = proxy

    def _kw(self) -> dict:
        return {"proxies": {"http": self.proxy, "https": self.proxy}} if self.proxy else {}

    def fetch(self, key: str, size: int) -> tuple[bool, str]:
        import requests

        dest = self.dir / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        if dest.exists() and (size <= 0 or dest.stat().st_size == size):
            return True, "cached"

        current = key
        for attempt in range(ATTEMPTS):
            headers = {"User-Agent": UA}
            if part.exists() and part.stat().st_size > 0:
                headers["Range"] = f"bytes={part.stat().st_size}-"
            url = f"{self.base}/{current}"
            try:
                with requests.get(url, headers=headers, stream=True,
                                  timeout=(15, 120), **self._kw()) as r:
                    if r.status_code == 416:
                        if part.exists() and part.stat().st_size > 0:
                            os.replace(part, dest)
                        return True, "resumed"
                    if r.status_code in (403, 404):
                        alt = re.sub(r"_[a-f0-9]+(?=\.bundle)", "", current)
                        if alt and alt != current:
                            current = alt
                            continue
                        return False, f"HTTP {r.status_code}"
                    if r.status_code not in (200, 206):
                        if attempt < ATTEMPTS - 1:
                            time.sleep(1 + attempt * 2)
                            continue
                        return False, f"HTTP {r.status_code}"
                    mode = "ab" if r.status_code == 206 else "wb"
                    with open(part, mode) as f:
                        for chunk in r.iter_content(CHUNK):
                            f.write(chunk)
            except Exception as e:  # noqa: BLE001
                if attempt < ATTEMPTS - 1:
                    time.sleep(1 + attempt * 2)
                    continue
                return False, f"{type(e).__name__}: {e}"

            if part.exists() and (size <= 0 or part.stat().st_size == size):
                os.replace(part, dest)
                return True, "ok"
            if attempt < ATTEMPTS - 1:
                time.sleep(1 + attempt * 2)
        return False, "大小校验失败"

    def run(self, items: dict[str, int], jobs: int = 3) -> dict[str, tuple[bool, str]]:
        results: dict[str, tuple[bool, str]] = {}
        if not items:
            return results
        total, done, lock = len(items), 0, threading.Lock()
        print(f"[download] {total} 个 bundle，合计 {human(sum(items.values()))}")
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
            futs = {ex.submit(self.fetch, k, s): (k, s) for k, s in items.items()}
            for fut in as_completed(futs):
                key, size = futs[fut]
                try:
                    ok, msg = fut.result()
                except Exception as e:  # noqa: BLE001
                    ok, msg = False, f"{type(e).__name__}: {e}"
                results[key] = (ok, msg)
                with lock:
                    done += 1
                    idx = done
                print(f"  [{idx}/{total}] {'OK ' if ok else 'FAIL'} "
                      f"{human(size):>8s} {msg:6s} {key[:96]}")
        bad = [k for k, (ok, _) in results.items() if not ok]
        print(f"[download] 完成 {total - len(bad)}/{total}")
        for k in bad:
            print(f"  ✗ {k}  {results[k][1]}")
        return results


# ---------------------------------------------------------------------------
# 6) 解包
# ---------------------------------------------------------------------------
def _unitypy():
    import UnityPy

    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION
    return UnityPy


def _script_bytes(obj) -> bytes:
    """TextAsset 原始字节：UnityPy 把 m_Script 解成 str，需用 surrogateescape 还原。"""
    d = obj.read()
    s = d.m_Script
    if isinstance(s, (bytes, bytearray)):
        return bytes(s)
    try:
        return s.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace")


def _open_env(bundle: Path):
    UnityPy = _unitypy()
    return UnityPy.load(str(bundle))


def extract_variant(skin: Skin, variant: Variant, locator: Locator, out_dir: Path) -> int:
    """解包一个变体 → out_dir。返回写出的文件数。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    if variant.tex_targets:
        return _extract_static(variant, locator, out_dir)

    base = variant.base.lower()

    def run(strict: bool) -> int:
        seen: set[tuple[str, str]] = set()
        n = 0
        for bkey in sorted(variant.bundles):
            src = locator.path(bkey)
            if src is None:
                continue
            try:
                env = _open_env(src)
            except Exception as e:  # noqa: BLE001
                print(f"    [warn] 打开失败 {bkey[:70]}: {e}")
                continue
            for obj in env.objects:
                tname = obj.type.name
                if tname not in ("TextAsset", "Texture2D"):
                    continue
                try:
                    d = obj.read()
                    name = (d.m_Name or "").lower()
                    if strict:
                        if base and base not in name:
                            continue
                    elif not (tname == "Texture2D" or name.endswith((".skel", ".atlas"))):
                        # 资产名与 painting 不一致（如 storypack2_2 / specialillust311）时，
                        # 只收骨架/图集与贴图，避免混入同包里的其它资源
                        continue
                    if (tname, name) in seen:
                        continue
                    seen.add((tname, name))
                    if tname == "TextAsset":
                        (out_dir / d.m_Name).write_bytes(_script_bytes(obj))
                    else:
                        img = d.image
                        if img is None:
                            continue
                        img.save(out_dir / f"{d.m_Name}.png")
                    n += 1
                except Exception:  # noqa: BLE001
                    continue
        return n

    n = run(True)
    if n == 0 and base:
        n = run(False)
    return n


def _extract_static(variant: Variant, locator: Locator, out_dir: Path) -> int:
    targets = {k.lower(): v for k, v in variant.tex_targets.items()}
    done: set[str] = set()
    n = 0
    for bkey in sorted(variant.bundles):
        src = locator.path(bkey)
        if src is None:
            continue
        try:
            env = _open_env(src)
        except Exception:  # noqa: BLE001
            continue
        for obj in env.objects:
            if obj.type.name != "Texture2D":
                continue
            try:
                d = obj.read()
                name = (d.m_Name or "").lower()
                target = targets.get(name)
                if not target or name in done:
                    continue
                img = d.image
                if img is None:
                    continue
                img.save(out_dir / target)
                done.add(name)
                n += 1
            except Exception:  # noqa: BLE001
                continue
    return n


def extract_skin(skin: Skin, locator: Locator, out_root: Path,
                 variants: set[str], force: bool) -> dict[str, str]:
    """解包一件立绘的所有选中变体，返回 {variant: ok/skip/empty/缺失}。"""
    status: dict[str, str] = {}
    for vname, v in skin.variants.items():
        if variants and vname not in variants:
            continue
        out = out_root / skin.painting / vname
        marker = out / ".done"
        if marker.exists() and not force:
            status[vname] = "skip"
            continue
        out.mkdir(parents=True, exist_ok=True)
        marker.unlink(missing_ok=True)
        n = extract_variant(skin, v, locator, out)
        if n > 0:
            marker.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
            status[vname] = "ok"
        else:
            status[vname] = "empty" if not v.bundles else "缺失"
    return status


# ---------------------------------------------------------------------------
# 7) 打包
# ---------------------------------------------------------------------------
def load_names(path: str) -> dict[str, str]:
    names = dict(DEFAULT_CHAR_NAMES)
    if not path:
        return names
    p = Path(path)
    if not p.exists():
        print(f"[warn] 名字表不存在: {p}")
        return names
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 名字表解析失败: {e}")
        return names
    for k, v in (data or {}).items():
        if isinstance(v, str) and v.strip():
            names[str(k).zfill(4) if str(k).isdigit() else str(k)] = v.strip()
    return names


def group_name(skin: Skin, names: dict[str, str]) -> str:
    prefix = skin.prefix
    if prefix:
        return names.get(prefix) or f"未知角色-char{prefix}"
    return f"_{KIND_LABEL.get(skin.kind, skin.kind)}"


# ---------------------------------------------------------------------------
# atlas / png 缩放一致性检查（避免 Spine 错位）
# ---------------------------------------------------------------------------
_ATLAS_REGION_KEYS = ("xy", "size", "orig", "offset")


def _int_pair(value: str) -> tuple[int, int]:
    a, b = value.split(",")[:2]
    return int(float(a)), int(float(b))


def _replace_after_key(line: str, value: str) -> str:
    m = re.match(r"^(\s*)([A-Za-z][A-Za-z0-9_]*)\s*:\s*.*$", line)
    return f"{m.group(1)}{m.group(2)}: {value}" if m else line


def parse_atlas(text: str):
    """解析 spine atlas 文本，返回 (lines, pages)，保留字段行号以便原位改写。

    atlas 结构：页名行（如 xxx.png，顶格无冒号）→ 顶格 `size:` 等页属性 →
    区域名行（顶格无冒号）→ 缩进的 `xy/size/orig/offset`。
    页名与区域名的区分靠“下一行是否为顶格 size:”。
    """
    lines = text.splitlines()
    pages: list[dict] = []
    cur: dict | None = None
    region: dict | None = None
    n = len(lines)

    def next_nonempty(idx: int) -> str:
        for j in range(idx + 1, n):
            s = lines[j].strip()
            if s and not s.startswith("#"):
                return s
        return ""

    for i, raw in enumerate(lines):
        body = raw.strip()
        if not body or body.startswith("#"):
            continue
        indented = raw[0] in " \t"
        if not indented and ":" in body and not body.endswith(":"):
            # 顶格属性行（页级）
            if cur is None:
                continue
            key, _, val = body.partition(":")
            key, val = key.strip(), val.strip()
            if key == "size":
                try:
                    cur["size"] = _int_pair(val)
                except ValueError:
                    continue
                cur["size_line"] = i
            elif key == "scale":
                try:
                    cur["scale"] = float(val)
                except ValueError:
                    pass
            continue
        if not indented:
            nxt = next_nonempty(i)
            is_page = bool(re.match(r"size\s*:", nxt)) or not nxt
            if is_page:
                cur = {"name": body, "size": None, "scale": None,
                       "size_line": None, "regions": []}
                pages.append(cur)
                region = None
            else:
                region = {"name": body, "lines": {}, "values": {}}
                cur["regions"].append(region)
            continue
        if ":" not in body or cur is None:
            continue
        key, _, val = body.partition(":")
        key, val = key.strip(), val.strip()
        if region is not None:
            if key in _ATLAS_REGION_KEYS:
                try:
                    region["values"][key] = _int_pair(val)
                except ValueError:
                    continue
                region["lines"][key] = i
        elif key == "size":
            try:
                cur["size"] = _int_pair(val)
            except ValueError:
                continue
            cur["size_line"] = i
    return lines, pages


def _bounds_fit(page: dict, w: int, h: int) -> bool:
    for region in page["regions"]:
        xy = region["values"].get("xy")
        sz = region["values"].get("size")
        if not xy or not sz:
            continue
        if xy[0] < 0 or xy[1] < 0 or xy[0] + sz[0] > w or xy[1] + sz[1] > h:
            return False
    return True


def _find_png(folder: Path, page_name: str) -> Path | None:
    p = folder / page_name
    if p.is_file():
        return p
    p = folder / Path(page_name).name
    if p.is_file():
        return p
    stem = Path(page_name).stem
    for cand in folder.glob(stem + ".*"):
        if cand.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            return cand
    return None


def audit_atlas(folder: Path, fix: str = "scale") -> dict:
    """校验 atlas 页面 size 与 png 实际像素，按需等比修正，避免 Spine 区域错位。

    返回 {"pages": [...], "changed": bool, "bad": int}；status 取值：
        ok / fixed_size / fixed_scale / ambiguous / aspect_mismatch
        / missing_png / png_unreadable / no_size
    """
    from PIL import Image

    reports: list[dict] = []
    changed = False
    for atlas in sorted(folder.glob("*.atlas")):
        try:
            text = atlas.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines, pages = parse_atlas(text)
        if not pages:
            continue
        dirty = False
        for page in pages:
            rec = {"atlas": atlas.name, "page": page["name"],
                   "declared": list(page["size"]) if page["size"] else None,
                   "scale": page["scale"], "regions": len(page["regions"])}
            png = _find_png(folder, page["name"])
            if png is None:
                rec["status"] = "missing_png"
                reports.append(rec)
                continue
            try:
                with Image.open(png) as im:
                    actual = im.size
            except Exception:  # noqa: BLE001
                rec["status"] = "png_unreadable"
                reports.append(rec)
                continue
            rec["png"] = png.name
            rec["actual"] = list(actual)
            if not page["size"]:
                rec["status"] = "no_size"
                reports.append(rec)
                continue
            dw, dh = page["size"]
            aw, ah = actual
            if (dw, dh) == (aw, ah):
                rec["status"] = "ok"
                reports.append(rec)
                continue
            sx, sy = aw / dw, ah / dh
            rec["ratio"] = [round(sx, 6), round(sy, 6)]
            if abs(sx - sy) > 0.002:
                rec["status"] = "aspect_mismatch"
                reports.append(rec)
                continue
            if fix == "none" or page["size_line"] is None:
                rec["status"] = "ambiguous"
                reports.append(rec)
                continue
            fits_declared = _bounds_fit(page, dw, dh)
            fits_actual = _bounds_fit(page, aw, ah)
            if fits_actual and fits_declared:
                lines[page["size_line"]] = _replace_after_key(
                    lines[page["size_line"]], f"{aw}, {ah}")
                rec["status"] = "fixed_size"
                dirty = True
            elif fits_actual and not fits_declared:
                lines[page["size_line"]] = _replace_after_key(
                    lines[page["size_line"]], f"{aw}, {ah}")
                rec["status"] = "fixed_size"
                dirty = True
            elif fits_declared and not fits_actual:
                lines[page["size_line"]] = _replace_after_key(
                    lines[page["size_line"]], f"{aw}, {ah}")
                for region in page["regions"]:
                    for key in _ATLAS_REGION_KEYS:
                        if key not in region["values"]:
                            continue
                        a, b = region["values"][key]
                        lines[region["lines"][key]] = _replace_after_key(
                            lines[region["lines"][key]],
                            f"{int(round(a * sx))}, {int(round(b * sy))}")
                rec["status"] = "fixed_scale"
                dirty = True
            else:
                rec["status"] = "ambiguous"
            reports.append(rec)
        if dirty:
            tmp = atlas.with_name(atlas.name + ".tmp")
            tail = "\n" if text.endswith("\n") else ""
            tmp.write_text("\n".join(lines) + tail, encoding="utf-8")
            os.replace(tmp, atlas)
            changed = True
    bad = [r for r in reports if r["status"] not in ("ok", "fixed_size", "fixed_scale")]
    return {"pages": reports, "changed": changed, "bad": len(bad)}


def pack_group(group: str, category: str, variant: str, skins: list[Skin],
               extracted: Path, out_path: Path, naming: str,
               force: bool = False, atlas_fix: str = "scale") -> dict:
    """打包一个角色组的一个版本。已存在同名 zip 时做增量合并。"""
    import zipfile

    old_skins: list[dict] = []
    old_entries: list[tuple[zipfile.ZipInfo, bytes]] = []
    if out_path.exists() and not force:
        try:
            with zipfile.ZipFile(out_path) as old:
                for info in old.infolist():
                    if info.filename in ("_skin_manifest.json", "_atlas_check.json"):
                        continue
                    old_entries.append((info, old.read(info.filename)))
                try:
                    old_skins = json.loads(
                        old.read("_skin_manifest.json").decode("utf-8")).get("skins") or []
                except Exception:  # noqa: BLE001
                    old_skins = []
        except Exception:  # noqa: BLE001
            old_entries, old_skins = [], []

    taken: set[str] = set()
    manifest_skins: list[dict] = []
    total_files = total_bytes = 0
    missing: list[str] = []
    new_prefixes: set[str] = set()
    tmp_path = out_path.with_name(out_path.name + ".part")
    with zipfile.ZipFile(tmp_path, "w", allowZip64=True) as zf:
        for skin in skins:
            base = "unknown" if (naming == "unknown" and skin.kind == "main") else skin.painting
            dir_name = sanitize(base)
            if dir_name.lower() in taken:
                dir_name = sanitize(f"{dir_name}({skin.painting})")
                k = 2
                while dir_name.lower() in taken:
                    dir_name = sanitize(f"{base}({skin.painting}-{k})")
                    k += 1
            taken.add(dir_name.lower())

            entry = {
                "name": dir_name,
                "painting": skin.painting,
                "kind": skin.kind,
                "kind_label": KIND_LABEL.get(skin.kind, skin.kind),
                "char_id": skin.char_id,
                "char_prefix": skin.prefix,
                "variants": {},
            }
            v = skin.variants.get(variant)
            if v is not None:
                vname = variant
                src = extracted / skin.painting / vname
                atlas_rep = None
                if src.is_dir() and any(src.glob("*.atlas")):
                    try:
                        atlas_rep = audit_atlas(src, fix=atlas_fix)
                    except Exception as e:  # noqa: BLE001
                        atlas_rep = {"pages": [], "changed": False, "bad": 0,
                                     "error": f"{type(e).__name__}: {e}"}
                    for r in atlas_rep["pages"]:
                        if r["status"] not in ("ok", "fixed_size", "fixed_scale"):
                            print(f"    [atlas] {skin.painting}/{vname} {r['page']}: "
                                  f"声明 {r['declared']} / 实际 {r.get('actual')} "
                                  f"→ {r['status']}")
                entry["atlas_check"] = atlas_rep
                files: list[dict] = []
                new_prefixes.add(f"{dir_name}/")
                if src.is_dir():
                    for f in sorted(src.rglob("*")):
                        if not f.is_file() or f.name == ".done":
                            continue
                        rel = f"{dir_name}/{f.relative_to(src).as_posix()}"
                        compress = (zipfile.ZIP_DEFLATED
                                    if f.suffix.lower() in _DEFLATED_SUFFIX
                                    else zipfile.ZIP_STORED)
                        zf.write(f, rel, compress_type=compress)
                        size = f.stat().st_size
                        files.append({"path": rel, "size": size})
                        total_files += 1
                        total_bytes += size
                else:
                    missing.append(f"{skin.painting}/{vname} 未解包")
                entry["variants"][vname] = {
                    "label": VARIANT_LABEL.get(vname, vname),
                    "base": v.base,
                    "bundles": {k: s for k, s in sorted(v.bundles.items())},
                    "files": files,
                }
            manifest_skins.append(entry)

        # 增量合并：把旧 zip 里本次没有重写的条目/立绘原样带过来
        carried = 0
        for info, data in old_entries:
            if any(info.filename.startswith(p) for p in new_prefixes):
                continue
            zf.writestr(info, data)
            carried += 1
        if carried:
            old_by_name = {str(s.get("name")): s for s in old_skins}
            merged: list[dict] = []
            for new in manifest_skins:
                prev = old_by_name.pop(str(new.get("name")), None)
                if prev:
                    vs = dict(prev.get("variants") or {})
                    vs.update(new.get("variants") or {})
                    if new.get("atlas_check") is None:
                        new.pop("atlas_check", None)
                    new = {**prev, **new, "variants": vs}
                merged.append(new)
            merged.extend(old_by_name.values())
            manifest_skins = merged
            total_files = sum(len(v.get("files") or [])
                              for s in manifest_skins
                              for v in (s.get("variants") or {}).values())
            total_bytes = sum(int(f.get("size") or 0)
                              for s in manifest_skins
                              for v in (s.get("variants") or {}).values()
                              for f in (v.get("files") or []))

        manifest = {
            "ship": group,
            "category": category,
            "variant": variant,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "skin_count": len(manifest_skins),
            "file_count": total_files,
            "total_bytes": total_bytes,
            "variants": [variant],
            "skins": manifest_skins,
        }
        zf.writestr("_skin_manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=1))
        checks = [{"painting": s.get("painting"), "atlas_check": s.get("atlas_check")}
                  for s in manifest_skins if s.get("atlas_check")]
        if checks:
            zf.writestr("_atlas_check.json", json.dumps(
                {"ship": group, "category": category, "variant": variant,
                 "checked_at": datetime.now().isoformat(timespec="seconds"),
                 "atlases": checks}, ensure_ascii=False, indent=1))
    os.replace(tmp_path, out_path)
    return {"ship": group, "skins": len(manifest_skins), "files": total_files,
            "bytes": total_bytes, "zip_bytes": out_path.stat().st_size,
            "missing": missing,
            "atlas_bad": sum(int((s.get("atlas_check") or {}).get("bad") or 0)
                             for s in manifest_skins)}


def write_index(out_dir: Path) -> Path:
    import zipfile

    rows: list[dict] = []
    for p in sorted(out_dir.glob("*.zip")):
        try:
            with zipfile.ZipFile(p) as z:
                m = json.loads(z.read("_skin_manifest.json").decode("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        rows.append({
            "角色名": m.get("ship", ""),
            "类别": m.get("category", ""),
            "版本": VARIANT_LABEL.get(str(m.get("variant")), m.get("variant", "")),
            "zip文件名": p.name,
            "立绘数": m.get("skin_count", 0),
            "文件数": m.get("file_count", 0),
            "原始体积MB": round((m.get("total_bytes") or 0) / 1048576, 1),
            "zip体积MB": round(p.stat().st_size / 1048576, 1),
            "立绘列表": " / ".join(str(s.get("painting")) for s in m.get("skins") or []),
        })
    out = out_dir / "_打包清单.csv"
    if not rows:
        return out
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return out


def _zip_coverage(path: Path) -> set[tuple[str, str]] | None:
    """读取已存在 zip 的 manifest，返回 {(painting, variant)}；失败返回 None。"""
    import zipfile

    try:
        with zipfile.ZipFile(path) as z:
            m = json.loads(z.read("_skin_manifest.json").decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    out: set[tuple[str, str]] = set()
    for s in m.get("skins") or []:
        for v in (s.get("variants") or {}):
            out.add((str(s.get("painting")), str(v)))
    return out


def _zip_flat(path: Path) -> bool:
    """zip 内是否已是平铺布局（<立绘名>/<文件>，无 normal/censored 子目录）。"""
    import zipfile

    try:
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                parts = n.split("/")
                if len(parts) >= 3 and parts[1] in VARIANTS:
                    return False
    except Exception:  # noqa: BLE001
        return False
    return True


def pack_all(skins: list[Skin], extracted: Path, out_dir: Path, names: dict[str, str],
             variants: set[str], naming: str, force: bool,
             atlas_fix: str = "scale") -> dict:
    """按 (类别, 角色, 版本) 分组打独立 zip：spine 与 static 分开，normal 与 censored 分开。"""
    groups: dict[tuple[str, str, str], list[Skin]] = {}
    for skin in skins:
        category = "static" if skin.kind == "static" else "spine"
        for vname in skin.variants:
            if variants and vname not in variants:
                continue
            groups.setdefault((category, group_name(skin, names), vname), []).append(skin)

    out_dir.mkdir(parents=True, exist_ok=True)
    taken: set[str] = set()
    stats = []
    grand_files = grand_bytes = grand_zip = 0
    grand_atlas_bad = 0
    skipped = 0
    order = sorted(groups, key=lambda k: (k[0], k[1].startswith("_"), k[1],
                                          VARIANTS.index(k[2]) if k[2] in VARIANTS else 9))
    for i, key in enumerate(order, 1):
        category, ship, vname = key
        base = sanitize(f"{ship}_{category}_{vname}")
        name, k = base, 2
        while name.lower() in taken:
            name = f"{base}-{k}"
            k += 1
        taken.add(name.lower())
        out_path = out_dir / f"{name}.zip"
        need = {(skin.painting, vname) for skin in groups[key]
                if (extracted / skin.painting / vname / ".done").exists()}
        if out_path.exists() and not force:
            have = _zip_coverage(out_path)
            if have is not None and need and need <= have and _zip_flat(out_path):
                skipped += 1
                continue
        st = pack_group(ship, category, vname, groups[key], extracted, out_path,
                        naming, force=force, atlas_fix=atlas_fix)
        stats.append(st)
        grand_files += st["files"]
        grand_bytes += st["bytes"]
        grand_zip += st["zip_bytes"]
        grand_atlas_bad += st.get("atlas_bad", 0)
        print(f"[pack] [{i}/{len(order)}] {ship} / {category} / {vname} → {out_path.name}  "
              f"{st['skins']} 立绘 / {st['files']} 文件 / {human(st['bytes'])}")
        for m in st["missing"]:
            print(f"    [warn] {m}")
    idx = write_index(out_dir)
    print(f"[pack] {len(stats)} 个 zip，{grand_files} 文件，原始 {human(grand_bytes)}，"
          f"压缩后 {human(grand_zip)}" + (f"（跳过已存在 {skipped} 个）" if skipped else ""))
    if grand_atlas_bad:
        print(f"[pack] atlas 校验异常 {grand_atlas_bad} 处，详见包内 _atlas_check.json")
    print(f"[pack] 清单: {idx}")
    return {"groups": len(order), "skins": sum(s["skins"] for s in stats),
            "files": grand_files, "bytes": grand_bytes, "zip_bytes": grand_zip,
            "skipped": skipped, "index": str(idx),
            "atlas_bad": grand_atlas_bad}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="bd2_pc_illust_pipeline.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="BD2 PC 端立绘流水线：本地 catalog + 本地缓存 → 解包 → "
                    "spine/static、normal/censored 各自独立打包",
        epilog="示例:\n"
               "  python bd2_pc_illust_pipeline.py all --char 0001\n"
               "  python bd2_pc_illust_pipeline.py all --kind dating --variant both\n"
               "  python bd2_pc_illust_pipeline.py list --kind main --limit 20\n"
               "  python bd2_pc_illust_pipeline.py all --allow-download --char 0042\n"
               "  python bd2_pc_illust_pipeline.py --update\n",
    )
    ap.add_argument("stage", nargs="?", default="all",
                    choices=["all", "catalog", "list", "download", "extract", "pack"],
                    help="执行阶段（默认 all）")
    ap.add_argument("--game-dir", default="", help="安装根目录（含 BrownDust II_Data），默认自动探测")
    ap.add_argument("--catalog", default="", help="直接指定 catalog.json 路径")
    ap.add_argument("--cache-dir", default="", help="Unity 缓存根目录，多个用 ; 分隔；默认读注册表")
    ap.add_argument("--file-json", default="", help="Addressables file.json 路径（默认 LocalLow 下）")
    ap.add_argument("--workdir", default="", help="工作目录（默认脚本旁 bd2_pc_illust_data）")
    ap.add_argument("--out", default="", help="zip 输出目录（默认 workdir/exports/skin-packs-<时间>）")
    ap.add_argument("--kind", default="all", help="立绘类型: all / main,cutscene,dating,special,static")
    ap.add_argument("--variant", default="both", choices=["both", "normal", "censored"],
                    help="版本: both（默认）/ normal 普通版 / censored 审查版")
    ap.add_argument("--static-censored", default="all", choices=["all", "simple", "none"],
                    help="静态立绘审查版取材: all（默认，3 种）/ simple 仅简化 / none 不取")
    ap.add_argument("--char", default="", help="角色标识号（4 位）或服装 id（6 位），逗号分隔")
    ap.add_argument("--ship", default="", help="按角色中文名过滤，如 拉德尔,格雷")
    ap.add_argument("--painting", default="", help="精确指定 painting 名，逗号分隔")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 件（试跑）")
    ap.add_argument("--jobs", type=int, default=3, help="并发下载数（默认 3）")
    ap.add_argument("--names", default="", help="角色名表 json（{4位前缀: 角色名}）")
    ap.add_argument("--skin-naming", default="painting", choices=["painting", "unknown"],
                    help="zip 内目录名：painting（默认）/ unknown")
    ap.add_argument("--atlas-fix", default="scale", choices=["scale", "none"],
                    help="atlas 与 png 尺寸不一致时：scale（默认）等比修正 bounds 并改 size；"
                         "none 只检查不修改")
    ap.add_argument("--strict-atlas", action="store_true",
                    help="atlas 校验存在异常时以退出码 1 结束")
    ap.add_argument("--allow-download", action="store_true",
                    help="允许联网补下缺失 bundle（默认纯离线）")
    ap.add_argument("--cdn-host", default=CDN_HOST, help=f"CDN 根，默认 {CDN_HOST}")
    ap.add_argument("--resolution", default=DEFAULT_RESOLUTION, help="画质档，PC 只有 HD")
    ap.add_argument("--version", default="", help="CDN 版本（形如 HD/20261202213817），默认读注册表")
    ap.add_argument("--proxy", default="", help="HTTP 代理，如 http://127.0.0.1:7890")
    ap.add_argument("--force", action="store_true", help="强制重做解包 / 覆盖已存在 zip")
    ap.add_argument("--update", action="store_true",
                    help="更新模式：自动选较新的 catalog（含 CDN 侧 catalog_alpha.json）、"
                         "默认输出到固定目录 exports/skin-packs 以便增量打包，"
                         "并打印客户端版本与本次待解包清单")
    ap.add_argument("--clean-bundles", action="store_true", help="打包后删除 downloads 缓存")
    ap.add_argument("--dry-run", action="store_true", help="只打印将要做什么")
    return ap


def require_unitypy() -> bool:
    try:
        import UnityPy  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError as e:
        print(f"缺少依赖: {e.name}；请执行  pip install UnityPy pillow")
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    workdir = Path(args.workdir) if args.workdir else Path(__file__).resolve().parent / "bd2_pc_illust_data"
    workdir.mkdir(parents=True, exist_ok=True)
    out_dir = Path(args.out) if args.out else None

    # ---- 定位游戏与 catalog ----
    if args.catalog:
        catalog_json = Path(args.catalog)
        game_dir = find_game_dir(args.game_dir)
    else:
        game_dir = find_game_dir(args.game_dir)
        if game_dir is None:
            print("找不到安装目录（需含 BrownDust II_Data/StreamingAssets/aa/catalog.json）。"
                  "请用 --game-dir 指定。")
            return 2
        catalog_json = game_dir / "BrownDust II_Data" / "StreamingAssets" / "aa" / "catalog.json"
    if not catalog_json.is_file():
        print(f"catalog 不存在: {catalog_json}")
        return 2

    # ---- 更新模式：选较新的 catalog + 固定输出目录（增量打包） ----
    if args.update:
        remote = default_file_json().parent / "catalog_alpha.json"
        if remote.is_file() and remote.stat().st_mtime > catalog_json.stat().st_mtime:
            print(f"[update] 采用较新的 CDN catalog: {remote}")
            catalog_json = remote
        print("[update] 版本: 客户端 {} / bundle {} / 数据 {}".format(
            _prefs_value("BuildPlayerVersion") or "?",
            _prefs_value("bundle_catalog_version") or "?",
            _prefs_value("game_data_version") or "?"))
        if out_dir is None:
            out_dir = workdir / "exports" / "skin-packs"

    variants = set() if args.variant == "both" else {args.variant}
    kinds = set() if args.kind in ("", "all") else {k.strip() for k in args.kind.split(",") if k.strip()}
    bad = kinds - set(KINDS)
    if bad:
        print(f"未知 kind: {', '.join(sorted(bad))}（可选: {', '.join(KINDS)}）")
        return 2

    print(f"工作目录: {workdir}")
    print(f"安装目录: {game_dir or catalog_json.parent}")
    print(f"catalog : {catalog_json}")
    t_start = time.time()

    cat = Catalog(workdir, catalog_json)
    cat.ensure()
    assets_n, bundles_n = cat.stats()
    print(f"catalog: {assets_n:,} assets / {bundles_n:,} bundles")
    if args.stage == "catalog":
        print("catalog 已就绪。")
        return 0

    # ---- 枚举 ----
    skins = discover(cat.assets_path, static_censored=args.static_censored)
    names = load_names(args.names)
    chars = parse_list(args.char)
    if args.ship:
        want = {x.strip() for x in args.ship.split(",") if x.strip()}
        hits = {k for k, v in names.items() if v in want}
        miss = want - {names[k] for k in hits}
        if miss:
            print(f"[warn] 名字表里没有: {', '.join(sorted(miss))}")
        chars |= hits

    picked = filter_skins(skins, kinds, variants, chars, parse_list(args.painting))
    if args.limit:
        picked = picked[: args.limit]

    if args.update:
        ext_root = workdir / "extracted"
        selected = [(s.painting, v) for s in picked for v in s.variants
                    if not variants or v in variants]
        todo = [f"{p}/{v}" for p, v in selected
                if not (ext_root / p / v / ".done").exists()]
        print(f"[update] 选中 {len(picked)} 件；已解包 {len(selected) - len(todo)} 个版本，"
              f"待解包 {len(todo)} 个")
        for x in todo[:30]:
            print(f"    + {x}")
        if len(todo) > 30:
            print(f"    ... 另有 {len(todo) - 30} 个")

    cnt_kind: dict[str, int] = {}
    cnt_var: dict[str, int] = {}
    for s in skins.values():
        cnt_kind[s.kind] = cnt_kind.get(s.kind, 0) + 1
        for v in s.variants:
            cnt_var[v] = cnt_var.get(v, 0) + 1
    print("全库: " + " / ".join(f"{KIND_LABEL[k]} {cnt_kind.get(k, 0)}" for k in KINDS)
          + f"  共 {len(skins)} 件")
    print("版本: " + " / ".join(f"{VARIANT_LABEL[v]} {cnt_var.get(v, 0)}" for v in VARIANTS))
    print(f"本次选中 {len(picked)} 件")

    # ---- bundle 定位 ----
    file_json = Path(args.file_json) if args.file_json else default_file_json()
    cache_roots = detect_cache_roots(args.cache_dir)
    loc = Locator(workdir, file_json, cache_roots)
    print(f"bundle 索引: {loc.source}")
    print("缓存目录: " + (", ".join(str(p) for p in loc.cache_roots) if loc.cache_roots else "无"))

    def collect(skins_sel: list[Skin]) -> dict[str, int]:
        items: dict[str, int] = {}
        for s in skins_sel:
            for vname, v in s.variants.items():
                if variants and vname not in variants:
                    continue
                for k, size in list(v.bundles.items()) + list(v.prefabs.items()):
                    items[k] = max(size, items.get(k, 0))
        return items

    bundle_map = collect(picked)
    missing = loc.missing(bundle_map)

    if args.stage == "list":
        for s in picked:
            vs = ", ".join(
                f"{v}({len(v.bundles)}包/{human(v.size)})" for v in s.variants.values()
                if not variants or v.name in variants)
            print(f"  {s.kind:9s} {s.painting:<34s} prefix={s.prefix or '-':<5s} {vs}")
        print(f"合计 {len(picked)} 件 / 去重后 {len(bundle_map)} 个 bundle / "
              f"{human(sum(bundle_map.values()))}；本地缺 {len(missing)} 个")
        return 0

    if not picked:
        print("没有匹配的立绘。用 list 阶段确认可选项。")
        return 1

    print(f"[bundle] 去重 {len(bundle_map)} 个，合计 {human(sum(bundle_map.values()))}，"
          f"本地已有 {len(bundle_map) - len(missing)}，缺失 {len(missing)}")

    # ---- 下载（默认不联网） ----
    if args.stage in ("all", "download"):
        if args.dry_run:
            for k in missing[:30]:
                print(f"  (dry) 缺失 {k}")
            if len(missing) > 30:
                print(f"  ... 另有 {len(missing) - 30} 个")
            print("[dry-run] 仅打印")
            return 0
        if missing:
            if not args.allow_download:
                print(f"[download] 离线模式：跳过 {len(missing)} 个缺失 bundle"
                      "（需要时加 --allow-download）")
            else:
                ver = args.version or detect_cdn_version(args.resolution)
                if not ver:
                    print("[download] 无法确定 CDN 版本（注册表无 bundle_catalog_version），"
                          "请用 --version HD/<版本号>")
                    return 2
                base = f"{args.cdn_host.rstrip('/')}/{PLATFORM_DIR}/{ver}"
                print(f"[download] CDN: {base}")
                dl = Downloader(workdir, base, args.proxy)
                dl.run({k: bundle_map[k] for k in missing}, jobs=args.jobs)
        else:
            print("[download] 无缺失，跳过")
    if args.stage == "download":
        return 0

    # ---- 解包 ----
    extracted = workdir / "extracted"
    if args.stage in ("all", "extract"):
        if not require_unitypy():
            return 2
        print(f"[extract] {len(picked)} 件立绘 → {extracted}")
        ok = skip = empty = 0
        for i, s in enumerate(picked, 1):
            t0 = time.time()
            st = extract_skin(s, loc, extracted, variants, force=args.force)
            for vname, status in st.items():
                if status == "ok":
                    ok += 1
                elif status == "skip":
                    skip += 1
                else:
                    empty += 1
            detail = " ".join(f"{k}:{v}" for k, v in st.items()) or "-"
            print(f"  [{i}/{len(picked)}] {s.painting:<34s} {detail} "
                  f"{time.time() - t0:.1f}s")
        print(f"[extract] 新解包 {ok} / 已存在 {skip} / 无产出 {empty}")
    if args.stage == "extract":
        return 0

    # ---- 打包 ----
    ready = []
    for s in picked:
        if any((extracted / s.painting / vname / ".done").exists()
               for vname in s.variants if not variants or vname in variants):
            ready.append(s)
    ready.sort(key=lambda s: (KINDS.index(s.kind), s.painting))
    if not ready:
        print("[pack] extracted 里没有已解包的立绘，先执行 extract 阶段")
        return 1
    if len(ready) != len(picked):
        print(f"[pack] 命中 {len(picked)} 件，其中已解包 {len(ready)} 件")

    if out_dir is None:
        out_dir = workdir / "exports" / f"skin-packs-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    print(f"[pack] 输出目录 {out_dir}")
    if args.atlas_fix != "none":
        try:
            from PIL import Image  # noqa: F401
        except ImportError:
            print("[warn] 未安装 pillow，跳过 atlas 尺寸校验")
            args.atlas_fix = "none"
    if args.atlas_fix != "none":
        print(f"[pack] atlas 校验：开启（{args.atlas_fix}）")
    res = pack_all(ready, extracted, out_dir, names, variants,
                   naming=args.skin_naming, force=args.force,
                   atlas_fix=args.atlas_fix)

    if args.clean_bundles:
        bdir = workdir / "downloads"
        freed = sum(f.stat().st_size for f in bdir.rglob("*") if f.is_file()) if bdir.is_dir() else 0
        shutil.rmtree(bdir, ignore_errors=True)
        print(f"[clean] 已删除 downloads 缓存，释放 {human(freed)}")

    print(f"\n完成，用时 {time.time() - t_start:.0f}s")
    print(f"  立绘 {res['skins']} 件 / 角色组 {res['groups']} 个 / 文件 {res['files']} 个")
    print(f"  zip 合计 {human(res['zip_bytes'])}")
    if res.get("atlas_bad"):
        print(f"  atlas 校验异常 {res['atlas_bad']} 处（见包内 _atlas_check.json）")
    print(f"  输出目录 {out_dir}")
    if args.strict_atlas and res.get("atlas_bad"):
        print("[pack] 严格模式：存在 atlas 校验异常，退出码 1")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
