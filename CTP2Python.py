#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CTP C++ 接口 -> Python 扩展 一键生成工具  (GUI)

同一套流程支持两个平台：

  Windows (MSVC)
    1) 检查/修复 .i 里遗留的 Python 2 C API（PyString_* 等）
    2) 调用 SWIG 生成 thostxxx_wrap.cxx + xxx.py（Python 3、-threads）
    3) 生成 VS 工程（_xxx.sln / _xxx.vcxproj，含 /bigobj、boost、python libs）
       —— 自动识别本机 VS2019 / VS2022 / VS2026，写入对应 PlatformToolset
    4) 调用该实例的 MSBuild 编译出 DLL
    5) 可选：把 DLL 复制成可导入的 _thostxxx.pyd，并做 import 自检

  macOS (Xcode Command Line Tools / clang)
    1) 扫描 SDK 里的 *.framework（thostmduserapi_se / thosttraderapi_se）
    2) 没有 .i 就按官方风格生成一个（用 macOS 自带 libiconv 做 GBK->UTF-8，
       不依赖 boost）
    3) 调用 SWIG 生成 xxx_wrap.cxx + xxx.py
    4) 用 clang++ 直接编出 _xxx.cpython-312-darwin.so，链接 *.framework、
       写入 @loader_path 的 rpath，同时导出 build.sh 方便脱离本工具复现
    5) 把 .py / .so / *.framework 汇总到 dist 目录并做 import 自检

命令行模式：  python CTP2Python.py --cli --ctp-dir ... --python ...
"""

import argparse
import glob
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
PLATFORM = "windows" if IS_WIN else ("macos" if IS_MAC else sys.platform)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
APP_NAME = "CTP2Python"

if IS_WIN:
    CFG_DIR = os.path.join(os.path.expanduser("~"), "AppData", "Roaming", APP_NAME)
else:
    CFG_DIR = os.path.join(os.path.expanduser("~"), "Library", "Application Support", APP_NAME)
CFG_FILE = os.path.join(CFG_DIR, "config.json")

# macOS 最低部署版本：arm64 起点就是 11.0，x86_64 沿用 CTP 要求的 10.15
MAC_MIN_ARM = "11.0"
MAC_MIN_X86 = "10.15"

# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------


def decode(raw: bytes) -> str:
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gbk", "mbcs", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1", "replace")


def _run_kwargs():
    return {"creationflags": CREATE_NO_WINDOW} if IS_WIN else {}


def run_capture(cmd, cwd=None, env=None, timeout=120):
    """运行并一次性取回输出（用于探测版本等短命令）。"""
    try:
        p = subprocess.run(
            [str(c) for c in cmd],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            **_run_kwargs()
        )
        return p.returncode, decode(p.stdout)
    except FileNotFoundError:
        return -1, "%s: 找不到文件" % cmd[0]
    except subprocess.TimeoutExpired:
        return -2, "超时"
    except OSError as exc:
        return -3, str(exc)


def _ver_tuple(text):
    """'14.50.35225' / '18.0.1234.5' -> 可比较的元组。"""
    return tuple(int(x) for x in re.findall(r"\d+", str(text))[:4])


def _strip_xattr(path):
    """去掉 com.apple.quarantine 等扩展属性。

    macOS 会拒绝加载带隔离属性的动态库（报 "library load disallowed by
    system policy"），CTP 的 framework 是从 zip 里解出来的，基本都带这个标记。
    只对工具自己复制出来的副本动手，源 SDK 目录一律不改。
    """
    if not IS_MAC:
        return
    run_capture(["/usr/bin/xattr", "-cr", str(path)], timeout=120)


def lipo_archs(binary):
    """返回 Mach-O 内含的架构列表，如 ['arm64', 'x86_64']。"""
    if not IS_MAC:
        return []
    rc, out = run_capture(["/usr/bin/lipo", "-archs", str(binary)], timeout=60)
    if rc != 0:
        return []
    return sorted(set(out.split())) if out.strip() else []


# --------------------------------------------------------------------------
# 环境探测 —— Python
# --------------------------------------------------------------------------

PROBE_PY = r"""
import json, os, sys, sysconfig, platform
info = {
    "version": ".".join(str(x) for x in sys.version_info[:3]),
    "major": sys.version_info[0],
    "minor": sys.version_info[1],
    "executable": sys.executable,
    "platform": sysconfig.get_platform(),
    "machine": platform.machine(),
    "is64": sys.maxsize > 2 ** 32,
    "include": sysconfig.get_path("include"),
    "ext_suffix": sysconfig.get_config_var("EXT_SUFFIX") or "",
    "base_prefix": sys.base_prefix,
    "libs": "",
    "libfile": "",
}
info["libs"] = os.path.join(sys.base_prefix, "libs")
cand = os.path.join(info["libs"], "python%d%d.lib" % (sys.version_info[0], sys.version_info[1]))
info["libfile"] = cand if os.path.exists(cand) else ""
print("@@PY@@" + json.dumps(info))
"""


def probe_python(exe):
    """探测一个解释器，返回 dict（含 ok 字段）或 None。

    Windows 需要 pythonXY.lib 才能链接；macOS 走 -undefined dynamic_lookup，
    只要有头文件就能编，所以两边的 ok 判定不一样。
    """
    if not exe:
        return None
    rc, out = run_capture([exe, "-c", PROBE_PY], timeout=90)
    for line in out.splitlines():
        if line.startswith("@@PY@@"):
            try:
                info = json.loads(line[6:])
            except ValueError:
                return None
            info["exe"] = exe
            if IS_WIN:
                info["ok"] = bool(info.get("libfile"))
            else:
                info["ok"] = bool(info.get("include")) and os.path.isdir(info["include"])
            return info
    return None


def _python_candidates_win():
    cands = []
    py = shutil.which("py")
    if py:
        rc, out = run_capture([py, "-0p"], timeout=30)
        for line in out.splitlines():
            m = re.search(r"([A-Za-z]:\\[^\s]*?python\.exe)", line, re.I)
            if m:
                cands.append(m.group(1))

    try:
        import winreg

        for root, sub in (
            (winreg.HKEY_CURRENT_USER, r"Software\Python\PythonCore"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Python\PythonCore"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Python\PythonCore"),
        ):
            try:
                with winreg.OpenKey(root, sub) as k:
                    for i in range(winreg.QueryInfoKey(k)[0]):
                        ver = winreg.EnumKey(k, i)
                        try:
                            with winreg.OpenKey(k, ver + r"\InstallPath") as ip:
                                val = winreg.QueryValueEx(ip, "")[0]
                                cands.append(os.path.join(val, "python.exe"))
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        pass

    for pat in (
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python3*\python.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python3*\python.exe"),
        r"C:\Python3*\python.exe",
        os.path.expandvars(r"%ProgramFiles%\Python3*\python.exe"),
    ):
        cands.extend(glob.glob(pat))
    return cands


def _python_candidates_mac():
    """枚举 macOS 上常见的 Python 3：Homebrew、python.org、pyenv、系统。"""
    cands = []
    w = shutil.which("python3")
    if w:
        cands.append(w)
    for pat in (
        "/opt/homebrew/bin/python3",
        "/opt/homebrew/bin/python3.*",
        "/usr/local/bin/python3",
        "/usr/local/bin/python3.*",
        "/Library/Frameworks/Python.framework/Versions/*/bin/python3.*",
        os.path.expanduser("~/.pyenv/shims/python3"),
        os.path.expanduser("~/.pyenv/versions/*/bin/python3.*"),
        "/usr/local/bin/python3-intel64",
        "/usr/local/bin/python3.*-intel64",
        "/usr/bin/python3",
    ):
        cands.extend(sorted(glob.glob(pat), reverse=True))
    return cands


def discover_pythons():
    """枚举本机 Python 3，按版本倒序。"""
    cands = _python_candidates_win() if IS_WIN else _python_candidates_mac()
    seen, out = set(), []
    for p in cands:
        if not p or not os.path.exists(p):
            continue
        # /usr/local/bin/python3.12 之类都是符号链接，按真实路径去重
        try:
            key = os.path.realpath(p)
        except OSError:
            key = p
        if key in seen:
            continue
        seen.add(key)
        info = probe_python(p)
        if info and info["major"] == 3:
            out.append(info)
    out.sort(key=lambda i: tuple(int(x) for x in i["version"].split(".")), reverse=True)
    return out


# --------------------------------------------------------------------------
# 环境探测 —— SWIG
# --------------------------------------------------------------------------


def swig_probe(exe):
    """返回 (版本号, 需要补的环境变量 dict)。

    pip 装的 swig（swig 官方 wheel）会把共享库放在 data/share/swig/<ver>，
    而二进制里的编译期路径是打轮子时的临时目录，必须用 SWIG_LIB 指回去，
    否则一跑就报 "Unable to find file 'python/pyhead.swg'"。
    """
    if not exe or not os.path.exists(exe):
        return "", {}
    rc, out = run_capture([exe, "-version"], timeout=60)
    m = re.search(r"SWIG Version (\S+)", out)
    ver = m.group(1) if m else ""
    if not ver:
        return "", {}

    env = {}
    rc, lib = run_capture([exe, "-swiglib"], timeout=60)
    lib = (lib.strip().splitlines()[-1].strip() if lib.strip() else "")
    if not (lib and os.path.isdir(lib)):
        base = Path(os.path.realpath(exe)).parent.parent
        for cand in (base / "share" / "swig" / ver,
                     Path(exe).parent / "share" / "swig" / ver,
                     base / "swig" / "data" / "share" / "swig" / ver):
            if cand.is_dir():
                env["SWIG_LIB"] = str(cand)
                break
    return ver, env


def discover_swig():
    """返回 (exe, version)；找不到返回 ("", "")。"""
    cands = []
    w = shutil.which("swig")
    if w:
        cands.append(w)
    home = os.path.expanduser("~")
    if IS_WIN:
        cands += glob.glob(os.path.join(home, "Documents", "swigwin-*", "swig.exe"))
        cands += glob.glob(os.path.join(home, "swigwin-*", "swig.exe"))
        cands += glob.glob(r"C:\swigwin*\swig.exe")
        cands += glob.glob(r"C:\Program Files\swig*\swig.exe")
    else:
        cands += ["/opt/homebrew/bin/swig", "/usr/local/bin/swig", "/usr/bin/swig"]
        cands += sorted(glob.glob(os.path.join(home, "swig-*/bin/swig")), reverse=True)
        # pip/venv 里的 swig wheel
        cands += sorted(glob.glob(os.path.join(home, "Library/Python/*/bin/swig")), reverse=True)
    for exe in cands:
        if not exe or not os.path.exists(exe):
            continue
        ver, _env = swig_probe(exe)
        if ver:
            return exe, ver
    return "", ""


# --------------------------------------------------------------------------
# 环境探测 —— Windows / Visual Studio
# --------------------------------------------------------------------------

# Visual Studio 版本 -> (解决方案/工程文件的版本号, 默认平台工具集)
# VS2019=16.x/v142, VS2022=17.x/v143, VS2026=18.x/v145（注意：没有 v144）
VS_RELEASE = {
    18: ("v145", "VS2026", "2026"),
    17: ("v143", "VS2022", "2022"),
    16: ("v142", "VS2019", "2019"),
    15: ("v141", "VS2017", "2017"),
}


def msvc_to_toolset(msvc_version):
    """MSVC 编译器版本 -> 平台工具集名。14.50 起是 v145（VS2026），14.30~14.4x 都还是 v143。"""
    parts = re.findall(r"\d+", str(msvc_version))
    if len(parts) < 2:
        return ""
    major, minor = int(parts[0]), int(parts[1])
    if major != 14:
        return ""
    if minor >= 50:
        return "v145"
    if minor >= 30:
        return "v143"
    if minor >= 20:
        return "v142"
    if minor >= 10:
        return "v141"
    return "v140"


def _detect_toolset(inst_path):
    """在实例的 VC\\Tools\\MSVC\\* 里取最高版本编译器，映射成平台工具集。

    不能只看 VS 版本号：VS2026 也能并装 v143 工具集，VS2022 也能侧载 v145；
    以实际存在的 MSVC 目录为准，才能保证写进 vcxproj 的工具集一定能找到。
    """
    root = os.path.join(inst_path, "VC", "Tools", "MSVC")
    names = []
    try:
        for name in os.listdir(root):
            if re.match(r"^\d+\.\d+\.\d+", name):
                names.append(name)
    except OSError:
        return "", ""
    names.sort(key=_ver_tuple, reverse=True)
    for name in names:
        toolset = msvc_to_toolset(name)
        if toolset:
            return toolset, name
    return "", ""


def _msbuild_in(inst_path):
    for rel in (r"MSBuild\Current\Bin\MSBuild.exe", "MSBuild/**/Bin/MSBuild.exe"):
        if "**" in rel:
            hit = glob.glob(os.path.join(inst_path, rel.replace("\\", os.sep)), recursive=True)
            hit = [p for p in hit if os.path.exists(p)]
            if hit:
                return hit[0]
        else:
            p = os.path.join(inst_path, rel)
            if os.path.exists(p):
                return p
    return ""


def _vswhere_json(vswhere, extra):
    """跑一次 vswhere，把 JSON 结果解析出来；-utf8 老版本不认，失败就退回默认编码。"""
    for enc in (["-utf8"], []):
        rc, out = run_capture(
            [vswhere, "-all", "-prerelease", "-products", "*",
             "-format", "json"] + extra + enc,
            timeout=90,
        )
        start = out.find("[")
        if rc == 0 and start >= 0:
            try:
                return json.loads(out[start:])
            except ValueError:
                continue
    return []


def discover_vs_instances():
    """列出本机所有带 MSBuild 的 VS 实例（VS2019/2022/2026...），新的在前。

    每项：{path, version, major, label, toolset, msvc, vsver, vcprojver, msbuild}
    """
    insts, seen = [], set()

    def add(path, version):
        path = os.path.normpath(path or "")
        key = os.path.normcase(path)
        if not path or key in seen or not os.path.isdir(path):
            return
        msbuild = _msbuild_in(path)
        if not msbuild:
            return
        nums = re.findall(r"\d+", version or "")
        major = int(nums[0]) if nums else 0
        if not major:
            # 路径形如 ...\Microsoft Visual Studio\18\Professional（VS2026 起用主版本号作目录名）
            m = re.search(r"Visual Studio[\\/](\d{2,4})[\\/]", path)
            if m:
                major = {"18": 18, "2015": 14, "2017": 15, "2019": 16,
                         "2022": 17, "2026": 18}.get(m.group(1), 0)
        toolset, msvc = _detect_toolset(path)
        fallback = VS_RELEASE.get(major, ("", "VS%d" % major))
        toolset = toolset or fallback[0]
        if not toolset:
            return
        seen.add(key)
        insts.append({
            "path": path,
            "version": version or "",
            "major": major,
            "label": fallback[1] if major in VS_RELEASE else "VS%d" % major,
            "year": fallback[2] if len(fallback) > 2 else "",
            "toolset": toolset,
            "msvc": msvc,
            "has_vc": os.path.isdir(os.path.join(path, "VC", "Tools", "MSVC")),
            "vsver": str(major) if major else "",
            "vcprojver": ("%d.0" % major) if major else "17.0",
            "msbuild": msbuild,
        })

    vswhere = os.path.join(
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        r"Microsoft Visual Studio\Installer\vswhere.exe",
    )
    if os.path.exists(vswhere):
        # 先要带 MSBuild 组件的；万一该组件没登记（只装了 IDE 外壳），再不设过滤取全部
        data = (_vswhere_json(vswhere, ["-requires", "Microsoft.Component.MSBuild"])
                or _vswhere_json(vswhere, []))
        for item in data:
            add(item.get("installationPath"), item.get("installationVersion"))

    if not insts:
        # 兜底：不打 vswhere，直接按安装目录猜（VS2026 用主版本号 18 作目录名）
        for pat in (
            r"C:\Program Files\Microsoft Visual Studio\18\*",
            r"C:\Program Files\Microsoft Visual Studio\2026\*",
            r"C:\Program Files\Microsoft Visual Studio\2022\*",
            r"C:\Program Files\Microsoft Visual Studio\2019\*",
            r"C:\Program Files (x86)\Microsoft Visual Studio\2022\*",
            r"C:\Program Files (x86)\Microsoft Visual Studio\2019\*",
        ):
            for d in sorted(glob.glob(pat), reverse=True):
                add(d, "")      # 版本号交给 add() 从路径里的 \18\ / \2022\ 推断

    insts.sort(key=lambda i: (i["major"], _ver_tuple(i["version"])), reverse=True)
    return insts


def pick_vs_instance(pref, instances):
    """按 --vs / 界面选择挑实例：支持 2026 / vs2022 / 18 / v145 / 安装路径；空则用最新。"""
    if not instances:
        return None
    pref = str(pref or "").strip()
    if not pref:
        return instances[0]
    target = os.path.normcase(os.path.normpath(os.path.abspath(pref)))
    for ins in instances:
        if os.path.normcase(os.path.normpath(os.path.abspath(ins["path"]))) == target:
            return ins
    key = re.sub(r"[^0-9a-z.]", "", pref.lower())
    if key.startswith("vs"):
        key = key[2:]
    if key:
        for ins in instances:
            if key in {str(ins["major"]), ins["vsver"], ins["toolset"].lower(),
                       str(ins.get("year") or ""), ins["label"].lower().replace("vs", "")}:
                return ins
    return instances[0]


def vs_label(ins):
    """界面/日志里的一行描述。"""
    return "%s  %s  MSVC %s  (%s)" % (
        ins["label"], ins["toolset"], ins["msvc"] or "?", ins["path"])


# --------------------------------------------------------------------------
# 环境探测 —— macOS / clang
# --------------------------------------------------------------------------


def discover_clang():
    """返回 {exe, version, sdk}；找不到返回 None。"""
    exe = ""
    rc, out = run_capture(["/usr/bin/xcrun", "--find", "clang++"], timeout=60)
    if rc == 0 and out.strip():
        exe = out.strip().splitlines()[-1].strip()
    if not exe or not os.path.exists(exe):
        for cand in ("/usr/bin/clang++", "/usr/local/opt/llvm/bin/clang++",
                     "/opt/homebrew/opt/llvm/bin/clang++"):
            if os.path.exists(cand):
                exe = cand
                break
    if not exe:
        return None
    rc, out = run_capture([exe, "--version"], timeout=60)
    m = re.search(r"(?:Apple )?clang version (\S+)", out)
    ver = m.group(1) if m else out.strip().splitlines()[0] if out.strip() else ""
    sdk = ""
    rc, out2 = run_capture(["/usr/bin/xcrun", "--show-sdk-path"], timeout=60)
    if rc == 0 and out2.strip():
        sdk = out2.strip().splitlines()[-1].strip()
    return {"exe": exe, "version": ver, "sdk": sdk,
            "label": "clang %s" % ver}


@dataclass
class Framework:
    """一个 CTP 的 .framework。"""
    name: str            # thostmduserapi_se
    path: Path           # .../thostmduserapi_se.framework
    binary: Path         # .../Versions/A/thostmduserapi_se
    headers: Path        # .../Versions/A/Headers
    archs: list = field(default_factory=list)

    @property
    def label(self):
        arch = "/".join(self.archs) if self.archs else "?"
        return "%s.framework  (%s)" % (self.name, arch)


def scan_frameworks(sdk_dir):
    """扫描 SDK 根目录下的 *.framework（同时兼容“扁平目录 + .dylib”的旧包）。"""
    sdk = Path(sdk_dir)
    # 用户可能直接选了 xxx.framework 这一层，往回退一级
    if sdk.name.endswith(".framework") and sdk.is_dir():
        sdk = sdk.parent
    out = []
    for fw in sorted(sdk.glob("*.framework")):
        if not fw.is_dir():
            continue
        name = fw.name[: -len(".framework")]
        vers = fw / "Versions"
        if vers.is_dir():
            cur = vers / "Current"
            real = Path(os.path.realpath(str(cur))) if cur.exists() else (vers / "A")
            binary = real / name
            headers = real / "Headers"
        else:
            binary = fw / name
            headers = fw / "Headers"
        if not binary.exists() or not headers.is_dir():
            continue
        out.append(Framework(name=name, path=fw, binary=binary, headers=headers,
                             archs=lipo_archs(binary)))
    return out


def _api_headerkind(fw: Framework):
    """'md' / 'trader' / ''，用来和工程名/模块名做关键词匹配。"""
    low = fw.name.lower()
    if "trade" in low:
        return "trader"
    if "md" in low:
        return "md"
    return ""


def default_names(fw_name):
    """按 framework 名推导默认的（工程目录名, 模块名）。

    thostmduserapi_se.framework  →  ("_mduserapi",   "thostmduserapi_se")
    thosttraderapi_se.framework  →  ("_traderapi",   "thosttraderapi_se")
    """
    name = str(fw_name or "").strip()
    if name.lower().endswith(".framework"):
        name = name[: -len(".framework")]
    if not name:
        return "_ctpapi", ""
    proj = "_" + name.replace("thost", "").replace("_se", "")
    return (proj if proj.strip("_") else "_ctpapi"), name


def pick_framework(pref, frameworks, hints=""):
    """按名称/关键词挑框架：pref 可为完整名、带 .framework 的名字或 index。"""
    if not frameworks:
        return None
    pref = str(pref or "").strip()
    if pref:
        key = pref.lower()
        if key.endswith(".framework"):
            key = key[: -len(".framework")]
        for fw in frameworks:
            if fw.name.lower() == key:
                return fw
        for fw in frameworks:
            if key and key in fw.name.lower():
                return fw
        if pref.isdigit() and 0 <= int(pref) < len(frameworks):
            return frameworks[int(pref)]
        # 关键词：md / trader
        if key in ("md", "trader"):
            for fw in frameworks:
                if _api_headerkind(fw) == key:
                    return fw

    hint = (hints or "").lower()
    if "trade" in hint:
        for fw in frameworks:
            if _api_headerkind(fw) == "trader":
                return fw
    if "md" in hint:
        for fw in frameworks:
            if _api_headerkind(fw) == "md":
                return fw
    return frameworks[0]


# --------------------------------------------------------------------------
# .i 修复：Python 2 -> Python 3
# --------------------------------------------------------------------------

PY3_TYPEMAP_IN = r"""%typemap(in) char *[] {
  /* Python 3: accept a list/tuple of str (encoded as UTF-8) or bytes */
  PyObject *seq = $input;
  Py_ssize_t size = 0;
  Py_ssize_t i = 0;
  if (PyList_Check(seq)) {
    size = PyList_Size(seq);
  } else if (PyTuple_Check(seq)) {
    size = PyTuple_Size(seq);
  } else {
    PyErr_SetString(PyExc_TypeError, "not a list");
    SWIG_fail;
  }
  $1 = (char **) malloc((size + 1) * sizeof(char *));
  if (!$1) {
    PyErr_NoMemory();
    SWIG_fail;
  }
  for (i = 0; i < size; i++) {
    /* borrowed reference: kept alive by the container for the whole call */
    PyObject *o = PyList_Check(seq) ? PyList_GetItem(seq, i) : PyTuple_GetItem(seq, i);
    if (PyUnicode_Check(o)) {
      const char *utf8 = PyUnicode_AsUTF8(o);
      if (!utf8) {
        free($1);
        $1 = 0;
        SWIG_fail;
      }
      $1[i] = const_cast<char *>(utf8);
    } else if (PyBytes_Check(o)) {
      $1[i] = PyBytes_AsString(o);
    } else {
      free($1);
      $1 = 0;
      PyErr_SetString(PyExc_TypeError, "list must contain strings");
      SWIG_fail;
    }
  }
  $1[i] = 0;
}"""

PY3_FREEARG = r"""%typemap(freearg) char ** {
  if ($1) free((char *) $1);
}"""

PY2_API_RE = re.compile(r"\b(PyString_\w+|PyInt_\w+|PyCObject\w*|Py_InitModule\w*|PyUnicode_AsString)\b")


def _brace_block(text, m):
    """从正则匹配处找到第一个 '{'，返回该块 [start, end) 的下标。"""
    start = m.start()
    i = text.index("{", start)
    depth = 0
    for j in range(i, len(text)):
        c = text[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return start, j + 1
    raise ValueError("无法定位 %%typemap 代码块结尾")


def fix_interface(path):
    """返回 (changed: bool, messages: list[str])。"""
    msgs = []
    raw = Path(path).read_bytes()
    text = decode(raw)
    orig = text
    crlf = b"\r\n" in raw

    m = re.search(r"%typemap\s*\(\s*in\s*\)\s*char\s*\*\[\]", text)
    if m and "PyString_" in text[m.start():m.start() + 2000]:
        s, e = _brace_block(text, m)
        text = text[:s] + PY3_TYPEMAP_IN + text[e:]
        msgs.append("已替换 %typemap(in) char *[] 为 Python 3 版本"
                    "（PyUnicode_AsUTF8 / PyBytes_AsString）")

    m = re.search(r"%typemap\s*\(\s*freearg\s*\)\s*char\s*\*\*", text)
    if m:
        s, e = _brace_block(text, m)
        block = text[s:e]
        if "if ($1)" not in block:
            text = text[:s] + PY3_FREEARG + text[e:]
            msgs.append("已把 freearg 改为判空释放（避免失败路径二次 free）")

    leftover = sorted(set(PY2_API_RE.findall(text)))
    if leftover:
        msgs.append("注意：接口文件仍有 Python 2 API，需要人工确认：" + ", ".join(leftover))

    if text != orig:
        bak = "%s.bak-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(path, bak)
        out = text.replace("\r\n", "\n")
        if crlf:
            out = out.replace("\n", "\r\n")
        Path(path).write_bytes(out.encode("utf-8"))
        msgs.append("原文件已备份为 " + os.path.basename(bak))
        return True, msgs
    return False, msgs


# --------------------------------------------------------------------------
# 工程模板（Windows）
# --------------------------------------------------------------------------

VCXPROJ = r"""<?xml version="1.0" encoding="utf-8"?>
<Project DefaultTargets="Build" xmlns="http://schemas.microsoft.com/developer/msbuild/2003">
  <ItemGroup Label="ProjectConfigurations">
    <ProjectConfiguration Include="Release|x64">
      <Configuration>Release</Configuration>
      <Platform>x64</Platform>
    </ProjectConfiguration>
  </ItemGroup>
  <ItemGroup>
@@HEADERS@@
  </ItemGroup>
  <ItemGroup>
    <ClCompile Include="..\@@SRC@@" />
  </ItemGroup>
  <ItemGroup>
    <None Include="..\@@IFILE@@" />
  </ItemGroup>
  <PropertyGroup Label="Globals">
    <VCProjectVersion>@@VCPROJVERSION@@</VCProjectVersion>
    <Keyword>Win32Proj</Keyword>
    <ProjectGuid>@@GUID@@</ProjectGuid>
    <RootNamespace>@@ROOTNS@@</RootNamespace>
    <WindowsTargetPlatformVersion>10.0</WindowsTargetPlatformVersion>
  </PropertyGroup>
  <Import Project="$(VCTargetsPath)\Microsoft.Cpp.Default.props" />
  <PropertyGroup Condition="'$(Configuration)|$(Platform)'=='Release|x64'" Label="Configuration">
    <ConfigurationType>DynamicLibrary</ConfigurationType>
    <UseDebugLibraries>false</UseDebugLibraries>
    <PlatformToolset>@@TOOLSET@@</PlatformToolset>
    <WholeProgramOptimization>true</WholeProgramOptimization>
    <CharacterSet>Unicode</CharacterSet>
  </PropertyGroup>
  <Import Project="$(VCTargetsPath)\Microsoft.Cpp.props" />
  <ImportGroup Label="ExtensionSettings">
  </ImportGroup>
  <ImportGroup Label="Shared">
  </ImportGroup>
  <ImportGroup Label="PropertySheets" Condition="'$(Configuration)|$(Platform)'=='Release|x64'">
    <Import Project="$(UserRootDir)\Microsoft.Cpp.$(Platform).user.props" Condition="exists('$(UserRootDir)\Microsoft.Cpp.$(Platform).user.props')" Label="LocalAppDataPlatform" />
  </ImportGroup>
  <PropertyGroup Label="UserMacros" />
  <PropertyGroup>
    <TargetName>@@DLLNAME@@</TargetName>
@@BOOSTPATH@@
  </PropertyGroup>
  <ItemDefinitionGroup Condition="'$(Configuration)|$(Platform)'=='Release|x64'">
    <ClCompile>
      <WarningLevel>Level3</WarningLevel>
      <FunctionLevelLinking>true</FunctionLevelLinking>
      <IntrinsicFunctions>true</IntrinsicFunctions>
      <SDLCheck>true</SDLCheck>
      <PreprocessorDefinitions>@@DEFS@@%(PreprocessorDefinitions)</PreprocessorDefinitions>
      <ConformanceMode>@@CONFORMANCE@@</ConformanceMode>
@@LANGSTD_LINE@@
      <PrecompiledHeader>NotUsing</PrecompiledHeader>
      <PrecompiledHeaderFile />
      <AdditionalIncludeDirectories>@@INC@@%(AdditionalIncludeDirectories)</AdditionalIncludeDirectories>
      <RuntimeLibrary>@@RUNTIMELIB@@</RuntimeLibrary>
      <AdditionalOptions>/bigobj %(AdditionalOptions)</AdditionalOptions>
    </ClCompile>
    <Link>
      <SubSystem>Windows</SubSystem>
      <GenerateDebugInformation>true</GenerateDebugInformation>
      <EnableCOMDATFolding>true</EnableCOMDATFolding>
      <OptimizeReferences>true</OptimizeReferences>
      <AdditionalDependencies>@@LIBS@@%(AdditionalDependencies)</AdditionalDependencies>
    </Link>
@@POSTBUILD@@
  </ItemDefinitionGroup>
  <Import Project="$(VCTargetsPath)\Microsoft.Cpp.targets" />
  <ImportGroup Label="ExtensionTargets">
  </ImportGroup>
</Project>
"""

SLN = r"""
Microsoft Visual Studio Solution File, Format Version 12.00
# Visual Studio Version @@VSVER@@
VisualStudioVersion = @@VSFULLVER@@
MinimumVisualStudioVersion = 10.0.40219.1
Project("{8BC9CEB8-8B4A-11D0-8D11-00A0C91BC942}") = "@@PROJ@@", "@@PROJ@@.vcxproj", "@@GUID@@"
EndProject
Global
	GlobalSection(SolutionConfigurationPlatforms) = preSolution
		Release|x64 = Release|x64
	EndGlobalSection
	GlobalSection(ProjectConfigurationPlatforms) = postSolution
		@@GUID@@.Release|x64.ActiveCfg = Release|x64
		@@GUID@@.Release|x64.Build.0 = Release|x64
	EndGlobalSection
	GlobalSection(SolutionProperties) = preSolution
		HideSolutionNode = FALSE
	EndGlobalSection
	GlobalSection(ExtensibilityGlobals) = postSolution
		SolutionGuid = @@SLNGUID@@
	EndGlobalSection
EndGlobal
"""

POSTBUILD_BLOCK = r"""    <PostBuildEvent>
      <Command>copy /Y "$(TargetPath)" "$(OutDir)@@PYD@@"</Command>
      <Message>复制 $(TargetFileName) 为可导入的 @@PYD@@</Message>
    </PostBuildEvent>"""

# 没有 .i 时，按官方接口风格生成的模板（Windows 版：输出方向用 boost/locale 转 GBK）
GENERATED_IF = r"""%module(directors="1") @@MODULE@@

%{
#include <iostream>
#include <string>
#include <boost/locale.hpp>
#include "@@HEADER@@"
%}

%feature("doxygen:ignore:system", range="line");
%feature("doxygen:ignore:company", range="line");
%feature("doxygen:ignore:history", range="line");
%feature("doxygen:ignore:file", range="line");
%feature("python:annotations", "c");
%feature("director") @@SPI@@;

%typemap(out) char[ANY], char[] {
    if ($1){
        if (!strlen($1)) {
            $result = SWIG_FromCharPtr("");
        } else {
            const std::string utf8_str = std::move(boost::locale::conv::to_utf<char>($1, "GBK"));
            $result = SWIG_FromCharPtrAndSize(utf8_str.c_str(),utf8_str.size());
        }
    }
}

%typemap(out) char {
    if ($1 == '\0'){
        $result = SWIG_FromCharPtr("");
    } else {
        char tmp[2]={0};
        sprintf(tmp, "%c", $1);
        $result = SWIG_FromCharPtr(tmp);
    }
}

@@TYPEMAP_IN@@

@@FREEARG@@

%feature("director:except") {
  if ($error != NULL) {
    if (PyErr_ExceptionMatches(PyExc_SystemExit)) {
      throw Swig::DirectorMethodException("Exception: SystemExit");
    } else if (PyErr_ExceptionMatches(PyExc_SystemError)) {
      throw Swig::DirectorMethodException("Exception: SystemError");
    } else {
      PyErr_Print();
    }
  }
}

@@IGNORES@@

@@INCLUDES@@
"""

# macOS 版：macOS 自带 libiconv，不需要 boost（省掉整个 boost 依赖链）
MAC_TYPEMAPS = r"""%{
#include <cstdio>
#include <cstring>
#include <string>
#include <iconv.h>

@@CINCLUDES@@
/* CTP 的 char[] / char* 字段是 GBK 编码（GB18030 是它的超集），
   返回给 Python 前统一转成 UTF-8。macOS 自带 libiconv，链接时加 -liconv。 */
static std::string ctp_to_utf8(const char *src)
{
    if (!src)
        return std::string();
    size_t inlen = strlen(src);
    if (inlen == 0)
        return std::string();

    iconv_t cd = iconv_open("UTF-8", "GB18030");
    if (cd == (iconv_t)-1)
        return std::string(src);          /* 系统不支持 GB18030 就退回原始字节 */

    std::string out(inlen * 4 + 8, '\0');
    char *ip = const_cast<char *>(src);
    char *op = &out[0];
    size_t il = inlen;
    size_t ol = out.size();
    size_t rv = iconv(cd, &ip, &il, &op, &ol);
    iconv_close(cd);

    if (rv == (size_t)-1 && il != 0)
        return std::string(src);
    out.resize(out.size() - ol);
    return out;
}
%}

%feature("doxygen:ignore:system", range="line");
%feature("doxygen:ignore:company", range="line");
%feature("doxygen:ignore:history", range="line");
%feature("doxygen:ignore:file", range="line");
%feature("python:annotations", "c");
%feature("director") @@SPI@@;

%typemap(out) char[ANY], char[] {
    if ($1) {
        if (!strlen($1)) {
            $result = SWIG_FromCharPtr("");
        } else {
            const std::string utf8_str = ctp_to_utf8($1);
            $result = SWIG_FromCharPtrAndSize(utf8_str.c_str(), utf8_str.size());
        }
    }
}

%typemap(out) char {
    if ($1 == '\0') {
        $result = SWIG_FromCharPtr("");
    } else {
        char tmp[2] = {0};
        sprintf(tmp, "%c", $1);
        $result = SWIG_FromCharPtr(tmp);
    }
}

@@TYPEMAP_IN@@

@@FREEARG@@

%feature("director:except") {
  if ($error != NULL) {
    if (PyErr_ExceptionMatches(PyExc_SystemExit)) {
      throw Swig::DirectorMethodException("Exception: SystemExit");
    } else if (PyErr_ExceptionMatches(PyExc_SystemError)) {
      throw Swig::DirectorMethodException("Exception: SystemError");
    } else {
      PyErr_Print();
    }
  }
}

@@INCLUDES@@
"""


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


class Cancelled(Exception):
    pass


class StepError(Exception):
    pass


@dataclass
class Options:
    # 通用
    ctp_dir: str = ""            # Windows: 接口目录；macOS: 含 *.framework 的 SDK 根目录
    i_file: str = ""
    python_exe: str = ""
    swig_exe: str = ""
    proj_name: str = ""
    result_dir: str = ""
    build: bool = True
    fix_py2: bool = True
    regen: bool = True
    self_test: bool = True
    copy_pyd: bool = True
    copy_result: bool = True
    # Windows 专有
    dll_name: str = ""
    pyd_name: str = ""
    module: str = ""
    boost_root: str = ""
    runtime: str = "MT"          # MT=静态 CRT，MD=动态 CRT
    toolchain: str = ""          # 空=自动用最新 VS；也可填 2026 / 2022 / 18 / v145 / 安装路径
    boost_toolset: str = ""      # 强制 boost 库标签，如 vc143（默认按实际库名自动挑）
    conformance: bool = True     # /permissive-；VS2026（14.50）更严格，头文件过不去时可关
    # macOS 专有
    api: str = ""                # 选中的 framework 名（不带 .framework）
    arch: str = "auto"           # auto / arm64 / x86_64 / universal2
    opt: str = "2"               # clang -O 级别


def guess_module(stem: str) -> str:
    """FtdcRiskUserApi / ThostFtdcMdApi / ThostFtdcTraderApi -> 模块名。"""
    s = stem.lower()
    for prefix in ("thost", "ftdc"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    if s.endswith("api") and not s.endswith("userapi"):
        s = s[:-3] + "userapi"
    return s or "ctpapi"


class PipelineBase:
    """两个平台共用的骨架：环境检查 -> 扫接口 -> SWIG -> 生成工程 -> 编译 -> 自检 -> 整包。"""

    PLATFORM = "base"
    self_test_after_export = False

    def __init__(self, opts: Options, log, cancel_event=None):
        self.o = opts
        self.log = log
        self._cancel = cancel_event or threading.Event()
        self._proc = None
        self.python = None
        self.chosen = {}
        self.i_path = ""
        self.files = {}
        self.result = {}
        self.swig_env = {}

    # -- 基础设施 --------------------------------------------------------
    def cancel(self):
        self._cancel.set()
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.kill()
            except OSError:
                pass

    def _check_cancel(self):
        if self._cancel.is_set():
            raise Cancelled()

    def _run(self, cmd, cwd=None, env=None):
        self._check_cancel()
        self.log("$ " + " ".join('"%s"' % c if " " in str(c) else str(c) for c in cmd), "cmd")
        proc = subprocess.Popen(
            [str(c) for c in cmd],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **_run_kwargs()
        )
        self._proc = proc
        lines = []
        try:
            for raw in proc.stdout:
                self._check_cancel()
                line = decode(raw).rstrip()
                lines.append(line)
                if line.strip():
                    self.log(line, "out")
            proc.wait()
        finally:
            self._proc = None
        return proc.returncode, lines

    # -- 1/6 环境 --------------------------------------------------------
    def check_env(self):
        o = self.o
        if not o.swig_exe or not os.path.exists(o.swig_exe):
            raise StepError("未指定可用的 SWIG 可执行文件")

        ver, env = swig_probe(o.swig_exe)
        if not ver:
            raise StepError(
                "SWIG 无法运行：%s\n"
                "Windows：装 swigwin 后指定 swig.exe\n"
                "macOS：brew install swig（或 pip install swig）" % o.swig_exe)
        self.swig_env = dict(os.environ)
        self.swig_env.update(env)
        self.log("SWIG %s  %s" % (ver, o.swig_exe), "ok")
        if env.get("SWIG_LIB"):
            self.log("  SWIG_LIB=%s（pip 版 wheel 需要）" % env["SWIG_LIB"], "info")

        self.python = probe_python(o.python_exe)
        if not self.python:
            raise StepError("Python 探测失败：" + o.python_exe)
        if not self.python["is64"]:
            raise StepError("只支持 64 位 Python")
        if not self.python["ok"]:
            raise StepError(self.python_hint())
        self.log("Python %s (%s)  %s" % (self.python["version"],
                                         self.python.get("machine", "x64"),
                                         self.python["include"]), "ok")

        self.check_toolchain()

    def python_hint(self):
        return "找不到 %s 的 python3xx.lib，无法链接" % self.python["version"]

    def check_toolchain(self):
        pass

    # -- 2/6 扫描与接口文件 ----------------------------------------------
    def scan(self):
        raise NotImplementedError

    def pick_interface(self):
        raise NotImplementedError

    def module_name(self, i_path):
        text = Path(i_path).read_text(encoding="utf-8", errors="replace")
        m = re.search(r"%module\s*(?:\([^)]*\))?\s*(\w+)", text)
        if not m:
            if self.o.module:
                return self.o.module
            raise StepError("无法从 %s 解析 %%module 名" % Path(i_path).name)
        name = m.group(1)
        if self.o.module and self.o.module != name:
            self.log("注意：界面填的模块名 %s 与 .i 里的 %%module %s 不一致，以 .i 为准"
                     % (self.o.module, name), "warn")
        return name

    def fix_if_needed(self, i_path):
        if not self.o.fix_py2:
            return
        changed, msgs = fix_interface(str(i_path))
        for msg in msgs:
            self.log(msg, "ok" if changed else "warn")
        if not changed and not msgs:
            self.log("接口文件已是 Python 3 兼容写法，无需修改", "ok")

    def warn_multi_api(self, i_path):
        """一个 .i 里 %include 了两套 API 时提醒：会把两套接口糊进同一个模块。"""
        try:
            text = Path(i_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        incs = [m.group(1) for m in re.finditer(r'^\s*%include\s+"([^"]+)"', text, re.M)]
        apis = [n for n in incs if Path(n).stem.lower().endswith("api")]
        if len(apis) > 1:
            self.log("注意：%s 同时 %%include 了 %s —— 两套 API 会编进同一个模块（wrap 十几 MB，"
                     "且容易出未声明错误）。只要一套的话，删掉这个 .i 让工具重新生成即可。"
                     % (Path(i_path).name, "、".join(apis)), "warn")

    def ensure_cpp_includes(self, i_path):
        """凡 %include 的头文件，必须也出现在 %{ %} 的 #include 里。

        SWIG 只把 %{ %} 里的内容原样抄进 _wrap.cxx；%include 只是让 SWIG 解析语法。
        所以 %include 了 ThostFtdcTraderApi.h 却没在 %{ %} 里 include，生成的包装函数
        （如 RegisterSpi(CThostFtdcTraderSpi*)）就会 C2065「未声明的标识符」。
        """
        if not self.o.fix_py2:
            return []
        path = Path(i_path)
        try:
            raw = path.read_bytes()
        except OSError:
            return []
        crlf = b"\r\n" in raw
        text = decode(raw)
        wanted = []
        for m in re.finditer(r'^\s*%include\s+"([^"]+)"', text, re.M):
            base = m.group(1).replace("\\", "/").split("/")[-1]
            if base.lower() not in [w.lower() for w in wanted]:
                wanted.append(base)
        if not wanted:
            return []

        block = re.search(r"%\{(?P<body>.*?)%\}", text, re.S)
        body = block.group("body") if block else ""
        have = {x.lower() for x in re.findall(r'#\s*include\s+"([^"]+)"', body)}
        missing = [n for n in wanted if n.lower() not in have]
        if not missing:
            return []

        add = "".join('#include "%s"\n' % n for n in missing)
        if block:
            new_body = body if body.endswith("\n") or not body else body + "\n"
            text = text[:block.start("body")] + new_body + add + text[block.end("body"):]
        else:
            head = re.search(r"^.*%module.*$", text, re.M)
            ins = "\n%{\n" + add + "%}\n"
            pos = head.end() if head else 0
            text = text[:pos] + ins + text[pos:]

        bak = "%s.bak-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(path, bak)
        out = text.replace("\r\n", "\n")
        if crlf:
            out = out.replace("\n", "\r\n")
        path.write_bytes(out.encode("utf-8"))
        self.log("已在 %%{ %%} 里补上缺失的 #include：%s（否则 C++ 侧看不到这些类型）"
                 % "、".join(missing), "warn")
        self.log("原文件已备份为 " + os.path.basename(bak), "info")
        return missing

    # -- 3/6 SWIG --------------------------------------------------------
    def swig_args(self, i_path):
        """子类补充 -I 等参数。"""
        return []

    def run_swig(self, i_path, cwd):
        self._check_cancel()
        cxx = Path(cwd) / (Path(i_path).stem + "_wrap.cxx")
        if not self.o.regen:
            if not cxx.exists():
                raise StepError("跳过 SWIG 重新生成，但包装文件不存在：" + cxx.name)
            self.log("跳过 SWIG 重新生成（沿用现有 " + cxx.name + "）", "warn")
            return cxx

        cmd = [self.o.swig_exe, "-c++", "-python", "-threads"]
        cmd += self.swig_args(i_path)
        cmd += ["-I.", Path(i_path).name]
        rc, _ = self._run(cmd, cwd=str(cwd), env=self.swig_env)
        if rc != 0:
            raise StepError("SWIG 生成失败（exit=%d）" % rc)
        py = Path(cwd) / (Path(i_path).stem + ".py")
        for f in (cxx, py):
            if not f.exists():
                raise StepError("SWIG 未生成预期文件：" + f.name)
        self.log("SWIG 生成完成：%s（%.1f MB）、%s"
                 % (cxx.name, cxx.stat().st_size / 1048576.0, py.name), "ok")
        return cxx

    # -- 4/6 工程 --------------------------------------------------------
    def prepare_build(self, cxx, module):
        raise NotImplementedError

    # -- 5/6 编译 --------------------------------------------------------
    def build(self, cxx, module):
        raise NotImplementedError

    # -- 6/6 自检 / 打包 -------------------------------------------------
    def self_test(self, module, artifact):
        raise NotImplementedError

    def export_result(self, module, artifact):
        raise NotImplementedError

    # -- 总控 ------------------------------------------------------------
    def run(self):
        t0 = time.time()
        o = self.o

        self.log("=== 1/6 检查环境 ===", "step")
        self.check_env()

        self.log("=== 2/6 检查 CTP 接口文件 ===", "step")
        self.scan()
        i_path = self.pick_interface()
        self.i_path = str(i_path)
        module = self.module_name(i_path)
        self.log("模块名 = %s" % module, "ok")
        self.warn_multi_api(i_path)
        self.fix_if_needed(i_path)
        self.ensure_cpp_includes(i_path)

        self.log("=== 3/6 SWIG 生成包装代码 ===", "step")
        cxx = self.run_swig(i_path, Path(i_path).parent)

        self.log("=== 4/6 %s ===" % self.build_step_title(), "step")
        proj = self.prepare_build(cxx, module)

        self.log("=== 5/6 编译 ===", "step")
        artifact = None
        if o.build:
            artifact = self.build(cxx, module)
        else:
            self.log("已跳过编译", "warn")

        if o.self_test and artifact and not self.self_test_after_export:
            self.self_test(module, artifact)

        self.log("=== 6/6 整理最终产物 ===", "step")
        result_dir, exported = "", []
        if o.copy_result and artifact:
            result_dir, exported = self.export_result(module, artifact)
        else:
            self.log("已跳过（未编译或未勾选“整理产物”）", "warn")

        if o.self_test and artifact and self.self_test_after_export:
            self.self_test(module, artifact, result_dir)

        self.result = {
            "platform": self.PLATFORM,
            "module": module,
            "compiler": self.chosen.get("label", ""),
            "toolset": self.chosen.get("toolset", ""),
            "artifact": str(artifact) if artifact else "",
            "project": str(proj),
            "result_dir": result_dir,
            "files": exported,
            "elapsed": round(time.time() - t0, 1),
        }
        return self.result

    def build_step_title(self):
        return "生成工程"


# --------------------------------------------------------------------------
# Windows 流程
# --------------------------------------------------------------------------


class WinPipeline(PipelineBase):
    PLATFORM = "windows"
    self_test_after_export = False

    def python_hint(self):
        return "找不到 %s 的 python3xx.lib，无法链接（python.org 安装包自带 libs\\pythonXY.lib）" \
               % self.python["version"]

    def build_step_title(self):
        return "生成 %s 工程" % self.chosen.get("label", "VS")

    def check_toolchain(self):
        o = self.o
        self.log("运行库：/%s（%s）" % (o.runtime.upper(),
                                       "静态 CRT，每个模块一份" if o.runtime.upper() == "MT"
                                       else "动态 CRT"), "ok")
        self.chosen = self._choose_toolchain()
        self._check_boost_crt()

    # -- 扫描 ------------------------------------------------------------
    def scan(self):
        d = Path(self.o.ctp_dir)
        if not d.is_dir():
            raise StepError("接口目录不存在：" + str(d))

        i_files = sorted(d.glob("*.i"))
        # 排除 SWIG 自己生成的 *_wrap.h，避免把它当成 CTP 头文件去 %include
        headers = sorted([p for p in d.glob("*.h") if not p.stem.lower().endswith("_wrap")])
        libs = sorted(d.glob("*.lib"))
        dlls = sorted(d.glob("*.dll"))
        self.files = {"i": i_files, "headers": headers, "libs": libs, "dlls": dlls}
        if not headers:
            raise StepError("目录里没有找到 CTP 头文件 (*.h)")
        self.log("识别到 %d 个 .i，%d 个头文件，%d 个 .lib，%d 个 .dll"
                 % (len(i_files), len(headers), len(libs), len(dlls)), "ok")
        for p in i_files:
            self.log("  接口文件: " + p.name)
        for p in headers:
            self.log("  头文件  : " + p.name)
        for p in libs:
            self.log("  导入库  : " + p.name)
        return self.files

    def pick_interface(self):
        d = Path(self.o.ctp_dir)
        if self.o.i_file:
            p = Path(self.o.i_file)
            if not p.is_absolute():
                p = d / p
            if not p.exists():
                raise StepError("指定的接口文件不存在：" + str(p))
            return p

        if self.files["i"]:
            for p in self.files["i"]:
                if p.stem.lower().startswith("thost"):
                    return p
            return self.files["i"][0]

        api_headers = [h for h in self.files["headers"] if h.stem.lower().endswith("api")]
        if not api_headers:
            raise StepError("找不到 *Api.h，无法自动生成 .i，请手工指定接口文件")
        header = self._pick_api_header(api_headers)
        module = self.o.module or guess_module(header.stem)
        api_text = header.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"class\s+(?:[A-Z_][A-Z0-9_]*\s+)?(\w*Spi)\b", api_text)
        if not m:
            raise StepError("在 %s 中找不到 *Spi 类，请手工指定接口文件" % header.name)
        spi = m.group(1)
        includes = self._include_order(header)
        ignores = self._multi_char_ignores()
        self.log("自动推断：模块名=%s，SPI 基类=%s，%%include=%s"
                 % (module, spi, "/".join(h.name for h in includes)), "ok")
        if ignores:
            self.log("发现 %d 个多字符常量（如 %s），已生成 %%ignore 规避 C2015"
                     % (len(ignores), ignores[0]), "ok")
        text = (GENERATED_IF
                .replace("@@MODULE@@", module)
                .replace("@@HEADER@@", header.name)
                .replace("@@SPI@@", spi)
                .replace("@@IGNORES@@", "\n".join("%ignore %s;" % n for n in ignores))
                .replace("@@INCLUDES@@", "\n".join('%%include "%s"' % h.name for h in includes))
                .replace("@@TYPEMAP_IN@@", PY3_TYPEMAP_IN)
                .replace("@@FREEARG@@", PY3_FREEARG))
        out = d / (module + ".i")
        out.write_text(text, encoding="utf-8")
        self.log("目录中没有 .i，已按 CTP 官方风格生成：" + out.name, "warn")
        self.files["i"] = [out]
        return out

    def _pick_api_header(self, api_headers):
        """目录里同时有 md 和 trader 两套 API 时，按模块名/工程名/产物名里的关键词挑一套。"""
        if len(api_headers) == 1:
            return api_headers[0]
        hint = " ".join([self.o.module or "", self.o.proj_name or "",
                         self.o.dll_name or "", self.o.pyd_name or ""]).lower()
        for h in api_headers:
            key = re.sub(r"(?i)(thost|ftdc|shfe)", "", h.stem)
            key = re.sub(r"(?i)api$", "", key).strip().lower()
            if not key:
                continue
            hit = key in hint or (len(key) > 4 and key[:5] in hint)
            if hit:
                self.log("目录里有 %d 套 API，按名称选中 %s" % (len(api_headers), h.name), "ok")
                return h
        self.log("目录里有 %d 套 API（%s），默认用 %s；要换一套就让模块名/工程名带上 md 或 trader，"
                 "或直接用 --i-file 指定 .i"
                 % (len(api_headers), "、".join(h.name for h in api_headers), api_headers[0].name),
                 "warn")
        return api_headers[0]

    def _multi_char_ignores(self):
        """找出 #define X '102001' 这类多字符常量：SWIG 会生成 'xxxx' 字面量，MSVC 报 C2015。"""
        pat = re.compile(r"#\s*define\s+(\w+)\s+'([^']{2,})'")
        names = []
        for h in self.files["headers"]:
            try:
                text = h.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in pat.finditer(text):
                if m.group(1) not in names:
                    names.append(m.group(1))
        return names

    def _include_order(self, api_header):
        """%include 顺序：DataType -> Struct -> 其它 -> Api（同官方写法）。

        但**别的 API 头文件必须排除**：一个安装包里常同时带 md 和 trader 两套接口，
        全塞进来会让 SWIG 把两套 API 都包进同一个模块（wrap 十几 MB），
        而 %{ %} 里只 include 了一个 API 头文件，另一个 API 的 xxxSpi 类型在 C++ 侧
        根本没声明，编译立刻 C2065（>=100 个错误后 C1003 中止）。
        """
        hs = list(self.files["headers"])
        foreign = [h for h in hs if h != api_header and h.stem.lower().endswith("api")]
        if foreign:
            self.log("跳过同目录的其它 API 头文件：%s（避免两套 API 混进一个模块）"
                     % "、".join(h.name for h in foreign), "warn")
        keep = [h for h in hs if h not in foreign]

        def pick(suffix):
            return [h for h in keep if h.stem.lower().endswith(suffix)]

        ordered = []
        for h in pick("datatype") + pick("struct"):
            if h not in ordered:
                ordered.append(h)
        for h in keep:
            if h not in ordered and h != api_header:
                ordered.append(h)
        ordered.append(api_header)
        return ordered

    # -- SWIG ------------------------------------------------------------
    def swig_args(self, i_path):
        return ["-I."]

    # -- 工程 ------------------------------------------------------------
    def write_project(self, i_path, cxx, module, pyd_name):
        o = self.o
        proj_dir = Path(o.ctp_dir) / o.proj_name
        proj_dir.mkdir(parents=True, exist_ok=True)

        headers = list(self.files["headers"])
        wrap_h = cxx.with_name(cxx.stem.replace("_wrap", "") + "_wrap.h")
        if wrap_h.exists() and wrap_h not in headers:
            headers.append(wrap_h)

        hdr_xml = "\n".join('    <ClInclude Include="..\\%s" />' % h.name for h in headers)

        inc = [self.python["include"].rstrip("\\") + "\\"]
        if o.boost_root:
            inc.append(o.boost_root.rstrip("\\") + "\\")
        inc_xml = "".join(p + ";" for p in inc)

        boost_defs, boost_libs, _ = self._boost_link()
        libs = [self.python["libfile"]]
        libs.extend(boost_libs)
        ctp_lib = None
        for lib in self.files["libs"]:
            if lib.name.lower().endswith("_se.lib"):
                ctp_lib = lib
                break
        if ctp_lib is None and self.files["libs"]:
            ctp_lib = self.files["libs"][0]
        if ctp_lib:
            libs.append(str(ctp_lib))
        else:
            self.log("目录内没有 .lib，链接阶段可能失败", "warn")
        libs_xml = "".join(l + ";" for l in libs)

        boost_xml = ""
        if o.boost_root:
            b = o.boost_root.rstrip("\\")
            boost_xml = ("    <IncludePath>%s;$(IncludePath)</IncludePath>\n"
                         "    <LibraryPath>%s\\stage\\lib;$(LibraryPath)</LibraryPath>" % (b, b))

        post_xml = POSTBUILD_BLOCK.replace("@@PYD@@", pyd_name + ".pyd") if o.copy_pyd else ""

        toolset = self.chosen.get("toolset") or "v143"
        # 固定 C++14：v143 默认就是 C++14，v145 的新建工程默认已改成 C++20，写死才能两代一致
        langstd_line = ("      <LanguageStandard>stdcpp14</LanguageStandard>\n"
                        if toolset != "v140" else "")
        defs_xml = "".join(d + ";" for d in (["WIN32", "NDEBUG", "_WINDOWS", "_USRDLL"] + boost_defs))

        guid = "{" + str(uuid.uuid4()).upper() + "}"
        text = (VCXPROJ
                .replace("@@HEADERS@@", hdr_xml)
                .replace("@@SRC@@", cxx.name)
                .replace("@@IFILE@@", Path(i_path).name)
                .replace("@@GUID@@", guid)
                .replace("@@ROOTNS@@", re.sub(r"\W", "", o.proj_name).lstrip("_") or "ctpapi")
                .replace("@@DLLNAME@@", o.dll_name)
                .replace("@@BOOSTPATH@@", boost_xml)
                .replace("@@INC@@", inc_xml)
                .replace("@@LIBS@@", libs_xml)
                .replace("@@DEFS@@", defs_xml)
                .replace("@@CONFORMANCE@@", "true" if o.conformance else "false")
                .replace("@@LANGSTD_LINE@@", langstd_line)
                .replace("@@TOOLSET@@", toolset)
                .replace("@@VCPROJVERSION@@", self.chosen.get("vcprojver") or "17.0")
                .replace("@@RUNTIMELIB@@",
                         "MultiThreaded" if o.runtime.upper() == "MT" else "MultiThreadedDLL")
                .replace("@@POSTBUILD@@", post_xml))
        proj = proj_dir / (o.proj_name + ".vcxproj")
        proj.write_text(text, encoding="utf-8")

        sln_text = (SLN
                    .replace("@@PROJ@@", o.proj_name)
                    .replace("@@GUID@@", guid)
                    .replace("@@VSVER@@", self.chosen.get("vsver") or "17")
                    .replace("@@VSFULLVER@@",
                             self.chosen.get("version") or (self.chosen.get("vsver") or "17") + ".0.0.0")
                    .replace("@@SLNGUID@@", "{" + str(uuid.uuid4()).upper() + "}"))
        (proj_dir / (o.proj_name + ".sln")).write_text(sln_text, encoding="utf-8")

        self.log("已生成工程：%s（%s / %s）"
                 % (proj, self.chosen.get("label", "VS"), toolset), "ok")
        return proj

    def prepare_build(self, cxx, module):
        o = self.o
        if not o.dll_name:
            o.dll_name = ("_" + module.replace("thost", "")).strip()
        if o.dll_name.lower().endswith(".dll"):
            o.dll_name = o.dll_name[:-4]
        if not o.pyd_name:
            o.pyd_name = "_" + module
        if o.pyd_name.lower().endswith(".pyd"):
            o.pyd_name = o.pyd_name[:-4]
        self.log("产物 = %s.dll，导入名 = %s.pyd" % (o.dll_name, o.pyd_name), "ok")
        return self.write_project(self.i_path, cxx, module, o.pyd_name)

    def _uses_boost(self):
        try:
            return "boost" in Path(self.i_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True

    def _boost_link(self):
        """按 stage\\lib 里实际存在的库名显式链接 boost，绕开 autolink 按 _MSC_VER 猜出的名字。"""
        o = self.o
        if not o.boost_root or not self._uses_boost():
            return [], [], ""
        libdir = Path(o.boost_root) / "stage" / "lib"
        if not libdir.is_dir():
            return [], [], ""
        pat = ("libboost_locale-*-mt-s-x64-*.lib" if o.runtime.upper() == "MT"
               else "libboost_locale-*-mt-x64-*.lib")
        cands = sorted(libdir.glob(pat), key=lambda p: p.name, reverse=True)
        if not cands:
            self.log("stage\\lib 里没有 %s，交回 boost autolink：VS2026 会找 -vc145- 版，"
                     "报 LNK1104 时请用 msvc-14.5 重编 boost，或改用 /MD" % pat, "warn")
            return [], [], ""
        pick = cands[0]
        tag = o.boost_toolset or self.chosen.get("toolset") or ""
        if tag:
            for p in cands:
                if "-%s-" % tag in p.name:
                    pick = p
                    break
        self.log("boost 库：%s（显式链接，已关闭 locale autolink）" % pick.name, "ok")
        return ["BOOST_LOCALE_NO_LIB"], [str(pick)], pick.name

    def _choose_toolchain(self):
        insts = discover_vs_instances()
        if not insts:
            raise StepError(
                "找不到 Visual Studio 的 MSBuild。请安装 VS2019 / VS2022 / VS2026，"
                "并勾选“使用 C++ 的桌面开发”（MSBuild + MSVC 生成工具）")
        ins = pick_vs_instance(self.o.toolchain, insts)
        if self.o.toolchain:
            self.log("按“%s”选定编译器：%s" % (self.o.toolchain, ins["label"]), "info")
        if len(insts) > 1:
            self.log("本机可选编译器：" + "、".join("%s(%s)" % (i["label"], i["toolset"])
                                                    for i in insts), "info")
        self.log("编译器：%s %s → PlatformToolset=%s，MSVC %s"
                 % (ins["label"], ins["version"] or "?", ins["toolset"], ins["msvc"] or "?"), "ok")
        if not ins.get("has_vc"):
            self.log("警告：%s 里找不到 VC\\Tools\\MSVC，说明没装 C++ 生成工具。"
                     "请到 Visual Studio Installer 勾选“使用 C++ 的桌面开发”，否则编译阶段会报 MSB4019。"
                     % ins["label"], "warn")
        return ins

    def _check_boost_crt(self):
        """选了 /MT 却没有 -mt-s- 版 boost 时，提前告警（否则要到链接阶段才报 LNK1104）。"""
        libdir = Path(self.o.boost_root) / "stage" / "lib"
        if not self.o.boost_root or not libdir.is_dir():
            return
        if self.o.runtime.upper() == "MT":
            if not list(libdir.glob("*-mt-s-*")):
                self.log("警告：%s 下没有 -mt-s- 版 boost 库，/MT 链接会失败。"
                         "请用 b2 ... link=static runtime-link=static 重新编译 boost" % libdir, "warn")
        else:
            if not list(libdir.glob("*-mt-x64*")):
                self.log("警告：%s 下没有 -mt- 版 boost 库，/MD 链接会失败。"
                         "请用 b2 ... link=static runtime-link=shared 重新编译 boost" % libdir, "warn")

    # -- 编译 ------------------------------------------------------------
    def build(self, cxx, module):
        proj = Path(self.o.ctp_dir) / self.o.proj_name / (self.o.proj_name + ".vcxproj")
        msbuild = self.chosen.get("msbuild") or ""
        if not msbuild or not os.path.exists(msbuild):
            raise StepError("找不到 MSBuild，请安装 VS 的 C++ 生成工具")
        self.log("MSBuild: " + msbuild, "info")
        rc, lines = self._run(
            [msbuild, str(proj), "/p:Configuration=Release", "/p:Platform=x64",
             "/m", "/nologo", "/v:minimal"]
        )
        if rc != 0:
            errors = [l for l in lines if "error" in l.lower()]
            tail = "\n".join(errors[-8:])
            hint = ""
            if any(code in tail for code in ("MSB8020", "MSB8036", "MSB8021")):
                hint = ("\n提示：%s 实例里没有找到 %s 平台工具集。"
                        "请在 VS Installer 里补装对应“MSVC v1xx 生成工具”，"
                        "或用 --vs 指定另一个已装好的 VS 版本。"
                        % (self.chosen.get("label", "VS"), self.chosen.get("toolset", "")))
            elif "MSB4019" in tail:
                hint = ("\n提示：%s 里没装 C++ 生成工具（缺 Microsoft.Cpp 目标文件）。"
                        "请到 Visual Studio Installer 勾选“使用 C++ 的桌面开发”后重试。"
                        % self.chosen.get("label", "VS"))
            raise StepError("编译失败（exit=%d）\n%s%s" % (rc, tail, hint))

        dll = Path(self.o.ctp_dir) / self.o.proj_name / "x64" / "Release" / (self.o.dll_name + ".dll")
        if not dll.exists():
            found = sorted((Path(self.o.ctp_dir) / self.o.proj_name / "x64" / "Release").glob("*.dll"))
            if found:
                dll = found[0]
            else:
                raise StepError("编译完成但找不到产物：" + str(dll))
        if self.o.copy_pyd:
            pyd = dll.with_name(self.o.pyd_name + ".pyd")
            try:
                shutil.copy2(str(dll), str(pyd))
                self.log("已复制为可导入的 " + pyd.name, "ok")
            except OSError as exc:
                self.log("复制 .pyd 失败：%s" % exc, "warn")
        self.log("产物：%s（%.1f MB）" % (dll, dll.stat().st_size / 1048576.0), "ok")
        return dll

    # -- 自检 / 打包 -----------------------------------------------------
    def self_test(self, module, artifact, result_dir=""):
        dll = Path(artifact)
        tmp = Path(self.o.ctp_dir) / ("_selftest_" + uuid.uuid4().hex[:8])
        try:
            tmp.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(dll), str(tmp / (self.o.pyd_name + ".pyd")))
            pyf = Path(self.o.ctp_dir) / (module + ".py")
            if pyf.exists():
                shutil.copy2(str(pyf), str(tmp))
            for d in self.files.get("dlls", []):
                shutil.copy2(str(d), str(tmp))
            code = ('import sys;sys.path.insert(0,r"%s");'
                    'import %s as m;'
                    'print("IMPORT_OK", m.__name__)' % (tmp, module))
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONPATH=str(tmp))
            rc, out = run_capture([self.python["exe"], "-c", code], cwd=str(tmp), env=env, timeout=180)
        except OSError as exc:
            raise StepError("自检准备失败：%s" % exc)
        finally:
            shutil.rmtree(str(tmp), ignore_errors=True)

        if rc != 0:
            raise StepError("import 自检失败：\n" + out.strip()[-800:])
        self.log("import 自检通过：" + out.strip(), "ok")

    def export_result(self, module, artifact):
        o = self.o
        out_dir = (Path(o.result_dir) if o.result_dir
                   else Path(o.ctp_dir) / o.proj_name / "dist")
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StepError("无法创建结果目录 %s：%s" % (out_dir, exc))

        items = []
        pyf = Path(o.ctp_dir) / (module + ".py")
        if pyf.exists():
            items.append((pyf, out_dir / pyf.name))
        dll = Path(artifact)
        if dll.exists():
            items.append((dll, out_dir / (o.pyd_name + ".pyd")))
            items.append((dll, out_dir / (o.dll_name + ".dll")))
        for d in self.files.get("dlls", []):
            items.append((d, out_dir / d.name))

        copied = []
        for src, dst in items:
            try:
                if src.resolve() == dst.resolve():
                    continue
                shutil.copy2(str(src), str(dst))
            except OSError as exc:
                raise StepError("复制失败 %s → %s：%s" % (src.name, dst, exc))
            copied.append(str(dst))
            self.log("  + %-28s %6.2f MB" % (dst.name, dst.stat().st_size / 1048576.0), "ok")

        self.log("结果目录：%s（%d 个文件）" % (out_dir, len(copied)), "ok")
        return str(out_dir), copied


# --------------------------------------------------------------------------
# macOS 流程
# --------------------------------------------------------------------------


class MacPipeline(PipelineBase):
    PLATFORM = "macos"
    self_test_after_export = True      # .so 要配合 dist 里的 framework 才能 import

    def __init__(self, opts, log, cancel_event=None):
        super().__init__(opts, log, cancel_event)
        self.frameworks = []
        self.fw = None
        self.clang = None
        self.archs = []
        self.py_archs = []

    # -- 环境 ------------------------------------------------------------
    def python_hint(self):
        return ("Python %s 缺少头文件（%s）。python.org 安装包自带；"
                "Homebrew 需 brew install python@%d。"
                % (self.python["version"], self.python["include"], self.python["minor"]))

    def check_toolchain(self):
        self.clang = discover_clang()
        if not self.clang:
            raise StepError("找不到 clang。请先装 Xcode Command Line Tools：\n"
                            "  xcode-select --install")
        self.chosen = {"label": self.clang["label"], "version": self.clang["version"],
                       "toolset": "clang", "exe": self.clang["exe"],
                       "sdk": self.clang.get("sdk", "")}
        self.log("编译器：%s  (%s)" % (self.clang["label"], self.clang["exe"]), "ok")
        if self.clang.get("sdk"):
            self.log("  SDK=%s" % self.clang["sdk"], "info")
        self.archs = self._resolve_arch()
        self.log("编译架构：%s（Python 可用 %s）"
                 % ("+".join(self.archs), "/".join(self.py_archs or ["?"])), "ok")

    def _resolve_arch(self):
        py = self.python
        self.py_archs = lipo_archs(Path(py["executable"]).resolve()) or [py.get("machine", "arm64")]
        want = (self.o.arch or "auto").strip().lower()
        if want in ("", "auto", "native"):
            archs = [py.get("machine") or self.py_archs[0]]
            if archs[0] not in self.py_archs:
                archs = [self.py_archs[0]]
        elif want in ("universal2", "universal", "fat"):
            archs = ["arm64", "x86_64"]
        elif want in ("arm64", "x86_64"):
            archs = [want]
        else:
            raise StepError("不认识的架构：%s（可选 auto / arm64 / x86_64 / universal2）" % want)

        missing = [a for a in archs if a not in self.py_archs]
        if missing:
            raise StepError(
                "当前 Python 不含 %s 架构（实际：%s）。\n"
                "换成对应架构的解释器，或把编译架构改成 %s。"
                % ("/".join(missing), "/".join(self.py_archs), "/".join(self.py_archs)))
        return archs

    def _min_version(self):
        return MAC_MIN_ARM if "arm64" in self.archs else MAC_MIN_X86

    # -- 扫描 ------------------------------------------------------------
    def scan(self):
        d = Path(self.o.ctp_dir)
        if not d.is_dir():
            raise StepError("SDK 目录不存在：" + str(d))
        self.frameworks = scan_frameworks(d)
        if not self.frameworks:
            raise StepError(
                "目录里没有找到可用的 *.framework：%s\n"
                "macOS 版 CTP SDK 解压后形如：\n"
                "  macOS_API_6.7.13/\n"
                "    thostmduserapi_se.framework/\n"
                "    thosttraderapi_se.framework/" % d)

        self.files = {
            "frameworks": self.frameworks,
            "i": sorted(d.glob("*.i")) + sorted([p for fw in self.frameworks for p in fw.headers.glob("*.i")]),
        }
        self.log("识别到 %d 个 framework" % len(self.frameworks), "ok")
        for fw in self.frameworks:
            self.log("  %-26s %-12s %s" % (fw.name + ".framework",
                                           "/".join(fw.archs) or "?", fw.headers.name), "info")
            hdrs = sorted(p.name for p in fw.headers.glob("*.h"))
            self.log("    头文件：%s" % "、".join(hdrs), "info")
            if not fw.archs:
                self.log("    无法读取 %s 的架构（可能未解包/损坏）" % fw.binary.name, "warn")
        return self.files

    def pick_framework(self):
        o = self.o
        hints = " ".join([o.module or "", o.proj_name or "", o.api or ""])
        fw = pick_framework(o.api, self.frameworks, hints)
        if not fw:
            raise StepError("无法选定 framework")
        missing = [a for a in self.archs if fw.archs and a not in fw.archs]
        if missing:
            raise StepError(
                "%s.framework 不含 %s 架构（实际：%s）。\n"
                "把编译架构改成 %s，或换一个 SDK。"
                % (fw.name, "/".join(missing), "/".join(fw.archs), "/".join(fw.archs)))
        self.fw = fw
        self.log("接口框架：%s.framework（%s）" % (fw.name, "/".join(fw.archs) or "?"), "ok")
        return fw

    def pick_interface(self):
        o = self.o
        d = Path(o.ctp_dir)
        fw = self.pick_framework()
        proj_dir = d / o.proj_name
        proj_dir.mkdir(parents=True, exist_ok=True)

        if o.i_file:
            p = Path(o.i_file)
            if not p.is_absolute():
                p = d / p
            if not p.exists():
                raise StepError("指定的接口文件不存在：" + str(p))
            return p

        # 已有的 .i：优先内容里 %include 了当前 api 头文件的那个
        api_name = ""
        for h in sorted(fw.headers.glob("*.h")):
            if h.stem.lower().endswith("api"):
                api_name = h.name
                break
        cands = sorted(d.glob("*.i")) + sorted(proj_dir.glob("*.i"))
        for p in cands:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "%module" not in text:
                continue
            if not api_name or api_name in text:
                self.log("使用已有接口文件：" + p.name, "ok")
                return p

        return self._generate_iface(fw, proj_dir)

    def _generate_iface(self, fw, proj_dir):
        """按 CTP 官方风格生成 macOS 版 .i（GBK->UTF-8 用 libiconv，无 boost 依赖）。"""
        o = self.o
        module = (o.module or fw.name).strip()
        api_headers = [h for h in sorted(fw.headers.glob("*.h"))
                       if h.stem.lower().endswith("api") and not h.stem.lower().endswith("_wrap")]
        if not api_headers:
            raise StepError("%s 里找不到 *Api.h" % fw.headers)
        header = api_headers[0]
        if len(api_headers) > 1:
            for h in api_headers:
                if module.lower() in h.stem.lower():
                    header = h
                    break

        api_text = header.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"class\s+(?:[A-Z_][A-Z0-9_]*\s+)?(\w*Spi)\b", api_text)
        if not m:
            raise StepError("在 %s 中找不到 *Spi 类" % header.name)
        spi = m.group(1)

        includes = list(self._include_order(fw, header))
        self.log("自动推断：模块名=%s，SPI 基类=%s，framework=%s"
                 % (module, spi, fw.name), "ok")
        text = (MAC_TYPEMAPS
                .replace("@@CINCLUDES@@",
                         "\n".join('#include "%s"' % h.name for h in includes) + "\n")
                .replace("@@SPI@@", spi)
                .replace("@@INCLUDES@@", "\n".join('%%include "%s"' % h.name for h in includes))
                .replace("@@TYPEMAP_IN@@", PY3_TYPEMAP_IN)
                .replace("@@FREEARG@@", PY3_FREEARG))
        text = '%%module(directors="1") %s\n\n' % module + text.lstrip()
        out = proj_dir / (module + ".i")
        out.write_text(text, encoding="utf-8")
        self.log("已生成接口文件：%s" % out, "warn")
        return out

    def _include_order(self, fw, api_header):
        hs = [h for h in sorted(fw.headers.glob("*.h")) if not h.stem.lower().endswith("_wrap")]
        other_api = [h for h in hs if h != api_header and h.stem.lower().endswith("api")]
        if other_api:
            self.log("跳过其它 API 头文件：%s" % "、".join(h.name for h in other_api), "warn")
        keep = [h for h in hs if h not in other_api]

        def pick(suffix):
            return [h for h in keep if h.stem.lower().endswith(suffix)]

        ordered = []
        for h in pick("datatype") + pick("struct"):
            if h not in ordered:
                ordered.append(h)
        for h in keep:
            if h not in ordered and h != api_header:
                ordered.append(h)
        ordered.append(api_header)
        return ordered

    # -- SWIG ------------------------------------------------------------
    def swig_args(self, i_path):
        # 头文件都在 framework 的 Headers 里，SWIG 靠 -I 找 %include
        return ["-I" + str(self.fw.headers),
                "-I" + str(Path(i_path).parent)]

    # -- 4/6 生成 build.sh -----------------------------------------------
    def prepare_build(self, cxx, module):
        o = self.o
        self.module = module
        self.proj_dir = Path(o.ctp_dir) / o.proj_name
        self.build_dir = self.proj_dir / "build"
        self.build_dir.mkdir(parents=True, exist_ok=True)
        self.so_name = "_%s%s" % (module, self.python["ext_suffix"] or ".so")

        comp, link = self._build_cmds(cxx)
        script = ["#!/bin/sh",
                  "# 由 CTP2Python 生成，可直接脱离工具重新编译",
                  "set -e",
                  "cd \"$(dirname \"$0\")\"",
                  " ".join(_shq(c) for c in comp),
                  " ".join(_shq(c) for c in link),
                  ""]
        sh = self.proj_dir / "build.sh"
        sh.write_text("\n".join(script), encoding="utf-8")
        try:
            os.chmod(str(sh), 0o755)
        except OSError:
            pass
        self.log("已生成编译脚本：%s" % sh, "ok")
        return sh

    def _build_cmds(self, cxx):
        o = self.o
        obj = self.build_dir / (Path(cxx).stem + ".o")
        out = self.build_dir / self.so_name
        arch_flags = []
        for a in self.archs:
            arch_flags += ["-arch", a]
        minv = "-mmacosx-version-min=" + self._min_version()

        inc = ["-I" + self.python["include"], "-I" + str(self.fw.headers)]
        if o.boost_root:
            inc.append("-I" + str(Path(o.boost_root) / "include"))

        # xcrun --find 拿到的是 CommandLineTools 里的真实 clang，不经过 /usr/bin 的
        # shim，所以要显式给 -isysroot，否则连 <stdlib.h> 都找不到。
        sysroot = []
        if self.clang.get("sdk") and os.path.isdir(self.clang["sdk"]):
            sysroot = ["-isysroot", self.clang["sdk"]]

        compile_cmd = ([self.clang["exe"], "-std=c++14", "-fPIC",
                        "-O%s" % (o.opt or "2"), "-w", "-Wno-multichar", minv]
                       + sysroot + arch_flags + inc + ["-c", str(cxx), "-o", str(obj)])

        link_cmd = ([self.clang["exe"], "-bundle", "-undefined", "dynamic_lookup", minv]
                    + sysroot
                    + arch_flags
                    + ["-o", str(out), str(obj),
                       "-F", str(Path(o.ctp_dir)), "-framework", self.fw.name,
                       "-liconv",
                       "-Wl,-rpath,@loader_path",
                       "-Wl,-rpath," + str(Path(o.ctp_dir).resolve()),
                       "-Wl,-headerpad_max_install_names"])
        self.obj_path = obj
        self.so_path = out
        return compile_cmd, link_cmd

    # -- 5/6 编译 --------------------------------------------------------
    def build(self, cxx, module):
        comp, link = self._build_cmds(cxx)
        o = self.o

        if o.boost_root:
            self.log("注意：macOS 下 .i 使用 libiconv 做编码转换，不需要 boost；"
                     "只有你自己提供的 .i 里 #include <boost/...> 时才需要", "warn")

        rc, lines = self._run(comp)
        if rc != 0:
            raise StepError("编译失败（exit=%d）\n%s" % (rc, _tail_errors(lines)))

        rc, lines = self._run(link)
        if rc != 0:
            raise StepError("链接失败（exit=%d）\n%s" % (rc, _tail_errors(lines)))

        so = self.so_path
        if not so.exists():
            raise StepError("链接完成但找不到产物：" + str(so))

        archs = lipo_archs(so)
        self.log("产物：%s（%.1f MB，%s）"
                 % (so, so.stat().st_size / 1048576.0, "+".join(archs) or "?"), "ok")
        bad = [a for a in self.archs if archs and a not in archs]
        if bad:
            raise StepError("产物缺少 %s 架构（实际 %s）" % ("/".join(bad), "/".join(archs)))
        self._check_deps(so)
        return so

    def _check_deps(self, so):
        rc, out = run_capture(["/usr/bin/otool", "-L", str(so)], timeout=60)
        if rc != 0:
            return
        deps = []
        for l in out.splitlines()[1:]:
            d = l.strip().split(" (")[0]
            if d and d not in deps:
                deps.append(d)
        self.log("运行时依赖：", "info")
        for d in deps:
            self.log("    " + d, "info")
        want = "@rpath/%s.framework/" % self.fw.name
        if not any(d.startswith(want) for d in deps):
            self.log("警告：产物没有引用 %s.framework，检查链接参数" % self.fw.name, "warn")

    # -- 自检 ------------------------------------------------------------
    def self_test(self, module, artifact, result_dir=""):
        """在 dist（或临时目录）里跑一次 import，验证 framework 能被 rpath 找到。"""
        if result_dir and Path(result_dir).is_dir():
            work = Path(result_dir)
            cleanup = None
        else:
            work = Path(self.o.ctp_dir) / ("_selftest_" + uuid.uuid4().hex[:8])
            work.mkdir(parents=True, exist_ok=True)
            cleanup = work
            pyf = self.proj_dir / (module + ".py")
            if pyf.exists():
                shutil.copy2(str(pyf), str(work))
            shutil.copy2(str(artifact), str(work / self.so_name))
            self._copy_framework(work)

        code = (
            'import sys; sys.path.insert(0, r"%s")\n'
            'import %s as m\n'
            'print("IMPORT_OK", m.__name__, "symbols=", len(dir(m)))\n'
            'cls = getattr(m, "%s", None)\n'
            'if cls is not None and hasattr(cls, "GetApiVersion"):\n'
            '    print("API_VERSION", repr(cls.GetApiVersion()))\n'
            % (work, module, "CThostFtdcTraderApi" if "trade" in module.lower()
               else "CThostFtdcMdApi")
        )
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.pop("DYLD_LIBRARY_PATH", None)
        try:
            rc, out = run_capture([self.python["exe"], "-c", code], cwd=str(work),
                                  env=env, timeout=180)
        finally:
            if cleanup:
                shutil.rmtree(str(cleanup), ignore_errors=True)

        if rc != 0:
            raise StepError("import 自检失败：\n" + out.strip()[-1200:])
        for line in out.strip().splitlines():
            self.log("自检：" + line, "ok")

    def _copy_framework(self, dest_dir):
        """把 framework 复制到产物目录，并去掉隔离属性（否则 macOS 拒绝加载）。"""
        dest = Path(dest_dir) / (self.fw.name + ".framework")
        if dest.exists():
            shutil.rmtree(str(dest), ignore_errors=True)
        shutil.copytree(str(self.fw.path), str(dest), symlinks=True)
        _strip_xattr(dest)
        return dest

    # -- 6/6 打包 --------------------------------------------------------
    def export_result(self, module, artifact):
        o = self.o
        out_dir = Path(o.result_dir) if o.result_dir else (self.proj_dir / "dist")
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StepError("无法创建结果目录 %s：%s" % (out_dir, exc))

        copied = []

        def add(src, dst, label=None):
            shutil.copy2(str(src), str(dst))
            copied.append(str(dst))
            self.log("  + %-34s %6.2f MB" % (dst.name if label is None else label,
                                             dst.stat().st_size / 1048576.0), "ok")

        pyf = self.proj_dir / (module + ".py")
        if pyf.exists():
            add(pyf, out_dir / pyf.name)
        add(artifact, out_dir / self.so_name)

        fw_dst = self._copy_framework(out_dir)
        self.log("  + %-34s %6.1f MB（去除 quarantine）"
                 % (fw_dst.name + "/", _dir_size(fw_dst) / 1048576.0), "ok")
        copied.append(str(fw_dst))

        readme = out_dir / "README.txt"
        readme.write_text(
            "CTP Python 扩展（macOS，%s）\n\n"
            "import 方法：\n"
            "    import sys; sys.path.insert(0, %r)\n"
            "    import %s\n\n"
            "文件说明：\n"
            "    %s.py                       SWIG 生成的 Python 包\n"
            "    %s                          编译产物（扩展模块）\n"
            "    %s.framework/               CTP 原生库，靠 rpath @loader_path 找到，\n"
            "                                必须和 .so 放在同一目录\n\n"
            "Python %s   架构 %s   编译于 %s\n"
            % (PLATFORM, str(out_dir), module, module, self.so_name, self.fw.name,
               self.python["version"], "+".join(self.archs), time.strftime("%Y-%m-%d %H:%M:%S")),
            encoding="utf-8")
        copied.append(str(readme))

        self.log("结果目录：%s（%d 项）" % (out_dir, len(copied)), "ok")
        return str(out_dir), copied


def _shq(s):
    s = str(s)
    return s if re.match(r"^[\w@%+=:,./-]+$", s) else "'" + s.replace("'", "'\\''") + "'"


def _tail_errors(lines, n=12):
    errs = [l for l in lines if "error:" in l.lower()]
    return "\n".join((errs or lines)[-n:])


def _dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(str(path)):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def make_pipeline(opts, log, cancel_event=None):
    return MacPipeline(opts, log, cancel_event) if IS_MAC else WinPipeline(opts, log, cancel_event)


# --------------------------------------------------------------------------
# 界面
# --------------------------------------------------------------------------


class App:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox

        self.root = tk.Tk()
        self.root.title("CTP C++ 接口 → Python 扩展 生成工具  [%s]"
                        % ("macOS" if IS_MAC else "Windows"))
        self.root.geometry("1020x800")
        self.root.minsize(920, 700)
        for theme in ("aqua" if IS_MAC else "vista", "clam"):
            try:
                ttk.Style().theme_use(theme)
                break
            except Exception:
                continue

        self.q = queue.Queue()
        self.worker = None
        self.pipeline = None
        self.pythons = []
        self.files = {}
        self.vs_instances = []
        self.frameworks = []
        self.last_pyinfo = {}

        self.v_ctp = tk.StringVar()
        self.v_ifile = tk.StringVar()
        self.v_fw = tk.StringVar()
        self.v_py = tk.StringVar()
        self.v_swig = tk.StringVar()
        self.v_boost = tk.StringVar()
        self.v_vs = tk.StringVar()
        self.v_proj = tk.StringVar()
        self.v_module = tk.StringVar()
        self.v_dll = tk.StringVar()
        self.v_pyd = tk.StringVar()
        self.v_result = tk.StringVar()
        self.v_arch = tk.StringVar(value="auto（与 Python 一致）")
        self.v_opt = tk.StringVar(value="-O2")
        self.v_runtime = tk.StringVar(value="MT (静态 CRT)")
        self.v_status = tk.StringVar(value="就绪")

        self.b_fix = tk.BooleanVar(value=True)
        self.b_regen = tk.BooleanVar(value=True)
        self.b_build = tk.BooleanVar(value=True)
        self.b_test = tk.BooleanVar(value=True)
        self.b_pyd = tk.BooleanVar(value=True)
        self.b_result = tk.BooleanVar(value=True)
        self.b_conform = tk.BooleanVar(value=True)

        self._build_ui()
        self._load_cfg()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(80, self._poll)
        threading.Thread(target=self._detect_env, daemon=True).start()

    # -- 界面搭建 --------------------------------------------------------
    def _build_ui(self):
        if IS_MAC:
            self._ui_mac()
        else:
            self._ui_win()
        self._ui_bottom()

    def _ui_win(self):
        tk, ttk = self.tk, self.ttk
        pad = dict(padx=6, pady=4)

        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill="x")

        ttk.Label(top, text="CTP 接口目录").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.v_ctp, width=72).grid(row=0, column=1, columnspan=2, sticky="we", **pad)
        ttk.Button(top, text="浏览…", command=self._pick_dir, width=8).grid(row=0, column=3, **pad)
        ttk.Button(top, text="扫描", command=self._scan_dir, width=8).grid(row=0, column=4, **pad)

        ttk.Label(top, text="接口文件 (.i)").grid(row=1, column=0, sticky="w", **pad)
        self.cb_ifile = ttk.Combobox(top, textvariable=self.v_ifile, width=52, state="readonly")
        self.cb_ifile.grid(row=1, column=1, columnspan=2, sticky="we", **pad)
        self.cb_ifile.bind("<<ComboboxSelected>>", lambda e: self._on_ifile_change())
        ttk.Label(top, text="（缺 .i 时自动生成）", foreground="#666").grid(row=1, column=3, columnspan=2, sticky="w", **pad)

        ttk.Label(top, text="Python 环境").grid(row=2, column=0, sticky="w", **pad)
        self.cb_py = ttk.Combobox(top, textvariable=self.v_py, width=52)
        self.cb_py.grid(row=2, column=1, columnspan=2, sticky="we", **pad)
        ttk.Button(top, text="浏览…", command=self._pick_python, width=8).grid(row=2, column=3, **pad)
        self.lb_py = ttk.Label(top, text="检测中…", foreground="#666")
        self.lb_py.grid(row=2, column=4, sticky="w", **pad)

        ttk.Label(top, text="SWIG 可执行文件").grid(row=3, column=0, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.v_swig, width=72).grid(row=3, column=1, columnspan=2, sticky="we", **pad)
        ttk.Button(top, text="浏览…", command=self._pick_swig, width=8).grid(row=3, column=3, **pad)
        self.lb_swig = ttk.Label(top, text="", foreground="#666")
        self.lb_swig.grid(row=3, column=4, sticky="w", **pad)

        ttk.Label(top, text="Boost 根目录").grid(row=4, column=0, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.v_boost, width=72).grid(row=4, column=1, columnspan=2, sticky="we", **pad)
        ttk.Button(top, text="浏览…", command=self._pick_boost, width=8).grid(row=4, column=3, **pad)
        ttk.Label(top, text=".i 引用 boost/locale 时必填", foreground="#666").grid(row=4, column=4, sticky="w", **pad)

        box = ttk.LabelFrame(self.root, text="生成设置", padding=(8, 6))
        box.pack(fill="x", padx=10, pady=(2, 4))
        ttk.Label(box, text="工程目录名").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(box, textvariable=self.v_proj, width=18).grid(row=0, column=1, sticky="w", **pad)
        ttk.Label(box, text="模块名").grid(row=0, column=2, sticky="w", **pad)
        ttk.Entry(box, textvariable=self.v_module, width=20).grid(row=0, column=3, sticky="w", **pad)
        ttk.Label(box, text="产物 DLL 名").grid(row=0, column=4, sticky="w", **pad)
        ttk.Entry(box, textvariable=self.v_dll, width=20).grid(row=0, column=5, sticky="w", **pad)
        ttk.Label(box, text="导入名 (.pyd)").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(box, textvariable=self.v_pyd, width=18).grid(row=1, column=1, sticky="w", **pad)

        opts = ttk.Frame(box)
        opts.grid(row=1, column=2, columnspan=4, sticky="w")
        ttk.Checkbutton(opts, text="修复 Python2 API", variable=self.b_fix).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(opts, text="重新生成包装", variable=self.b_regen).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(opts, text="编译", variable=self.b_build).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(opts, text="import 自检", variable=self.b_test).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(opts, text="复制为 .pyd", variable=self.b_pyd).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(opts, text="整理产物", variable=self.b_result).pack(side="left", padx=(0, 10))
        ttk.Label(opts, text="运行库").pack(side="left")
        ttk.Combobox(opts, textvariable=self.v_runtime, width=14, state="readonly",
                     values=["MT (静态 CRT)", "MD (动态 CRT)"]).pack(side="left", padx=(4, 0))

        ttk.Label(box, text="编译器").grid(row=2, column=0, sticky="w", **pad)
        self.cb_vs = ttk.Combobox(box, textvariable=self.v_vs, width=56, state="readonly")
        self.cb_vs.grid(row=2, column=1, columnspan=2, sticky="we", **pad)
        ttk.Checkbutton(box, text="严格符合 (/permissive-)", variable=self.b_conform).grid(
            row=2, column=3, sticky="w", **pad)
        ttk.Label(box, text="自动识别 VS2019 / 2022 / 2026", foreground="#666").grid(
            row=2, column=4, sticky="w", **pad)

        ttk.Label(box, text="结果目录").grid(row=3, column=0, sticky="w", **pad)
        ttk.Entry(box, textvariable=self.v_result, width=64).grid(row=3, column=1, columnspan=3, sticky="we", **pad)
        ttk.Button(box, text="浏览…", command=self._pick_result, width=8).grid(row=3, column=4, sticky="w", **pad)
        ttk.Label(box, text="留空 = <接口目录>\\<工程目录名>\\dist，.py / .pyd / .dll 都会汇总到这里",
                  foreground="#666").grid(row=4, column=1, columnspan=4, sticky="w", padx=6)

    def _ui_mac(self):
        tk, ttk = self.tk, self.ttk
        pad = dict(padx=6, pady=4)

        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill="x")
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="CTP SDK 目录").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.v_ctp, width=72).grid(row=0, column=1, sticky="we", **pad)
        ttk.Button(top, text="浏览…", command=self._pick_dir, width=8).grid(row=0, column=2, **pad)
        ttk.Button(top, text="扫描", command=self._scan_dir, width=8).grid(row=0, column=3, **pad)
        ttk.Label(top, text="（含 *.framework 的 macOS_API_x.y.z 目录）",
                  foreground="#666").grid(row=1, column=1, sticky="w", padx=6)

        ttk.Label(top, text="接口框架").grid(row=2, column=0, sticky="w", **pad)
        self.cb_fw = ttk.Combobox(top, textvariable=self.v_fw, width=52, state="readonly")
        self.cb_fw.grid(row=2, column=1, sticky="we", **pad)
        self.cb_fw.bind("<<ComboboxSelected>>", lambda e: self._on_fw_change())
        self.lb_fw = ttk.Label(top, text="", foreground="#666")
        self.lb_fw.grid(row=2, column=2, columnspan=2, sticky="w", **pad)

        ttk.Label(top, text="接口文件 (.i)").grid(row=3, column=0, sticky="w", **pad)
        self.cb_ifile = ttk.Combobox(top, textvariable=self.v_ifile, width=52, state="readonly")
        self.cb_ifile.grid(row=3, column=1, sticky="we", **pad)
        self.cb_ifile.bind("<<ComboboxSelected>>", lambda e: self._on_ifile_change())
        ttk.Label(top, text="留空则自动生成（libiconv 转码，不需要 boost）",
                  foreground="#666").grid(row=3, column=2, columnspan=2, sticky="w", **pad)

        ttk.Label(top, text="Python 环境").grid(row=4, column=0, sticky="w", **pad)
        self.cb_py = ttk.Combobox(top, textvariable=self.v_py, width=52)
        self.cb_py.grid(row=4, column=1, sticky="we", **pad)
        ttk.Button(top, text="浏览…", command=self._pick_python, width=8).grid(row=4, column=2, **pad)
        self.lb_py = ttk.Label(top, text="检测中…", foreground="#666")
        self.lb_py.grid(row=4, column=3, sticky="w", **pad)

        ttk.Label(top, text="SWIG 可执行文件").grid(row=5, column=0, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.v_swig, width=72).grid(row=5, column=1, sticky="we", **pad)
        ttk.Button(top, text="浏览…", command=self._pick_swig, width=8).grid(row=5, column=2, **pad)
        self.lb_swig = ttk.Label(top, text="", foreground="#666")
        self.lb_swig.grid(row=5, column=3, sticky="w", **pad)

        box = ttk.LabelFrame(self.root, text="生成设置", padding=(8, 6))
        box.pack(fill="x", padx=10, pady=(2, 4))
        box.columnconfigure(1, weight=1)

        ttk.Label(box, text="工程目录名").grid(row=0, column=0, sticky="w", **pad)
        e = ttk.Entry(box, textvariable=self.v_proj, width=22)
        e.grid(row=0, column=1, sticky="w", **pad)
        e.bind("<FocusOut>", lambda ev: self._suggest_module())
        ttk.Label(box, text="模块名").grid(row=0, column=2, sticky="w", **pad)
        ttk.Entry(box, textvariable=self.v_module, width=26).grid(row=0, column=3, sticky="w", **pad)
        self.lb_so = ttk.Label(box, text="", foreground="#666")
        self.lb_so.grid(row=0, column=4, sticky="w", **pad)
        ttk.Button(box, text="按框架重置", width=10,
                   command=self._on_fw_change).grid(row=0, column=5, sticky="w", **pad)

        ttk.Label(box, text="编译架构").grid(row=1, column=0, sticky="w", **pad)
        cb_arch = ttk.Combobox(box, textvariable=self.v_arch, width=22, state="readonly",
                               values=["auto（与 Python 一致）", "arm64", "x86_64", "universal2"])
        cb_arch.grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(box, text="优化").grid(row=1, column=2, sticky="w", **pad)
        ttk.Combobox(box, textvariable=self.v_opt, width=8, state="readonly",
                     values=["-O0", "-O1", "-O2", "-O3"]).grid(row=1, column=3, sticky="w", **pad)

        opts = ttk.Frame(box)
        opts.grid(row=2, column=0, columnspan=5, sticky="w")
        ttk.Checkbutton(opts, text="重新生成包装", variable=self.b_regen).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(opts, text="编译", variable=self.b_build).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(opts, text="import 自检", variable=self.b_test).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(opts, text="整理产物（含 framework）", variable=self.b_result).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(opts, text="修复 Python2 API", variable=self.b_fix).pack(side="left", padx=(0, 12))

        ttk.Label(box, text="结果目录").grid(row=3, column=0, sticky="w", **pad)
        ttk.Entry(box, textvariable=self.v_result, width=64).grid(row=3, column=1, columnspan=3, sticky="we", **pad)
        ttk.Button(box, text="浏览…", command=self._pick_result, width=8).grid(row=3, column=4, sticky="w", **pad)
        ttk.Label(box, text="留空 = <SDK 目录>/<工程目录名>/dist，.py / .so / *.framework 都会汇总到这里",
                  foreground="#666").grid(row=4, column=1, columnspan=4, sticky="w", padx=6)

    def _ui_bottom(self):
        ttk = self.ttk
        bar = ttk.Frame(self.root, padding=(10, 2))
        bar.pack(fill="x")
        self.btn_run = ttk.Button(bar, text="开始生成", command=self._start, width=14)
        self.btn_run.pack(side="left", padx=(0, 6))
        self.btn_cancel = ttk.Button(bar, text="取消", command=self._cancel, width=8, state="disabled")
        self.btn_cancel.pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="打开输出目录", command=self._open_out, width=14).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="复制日志", command=self._copy_log, width=10).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="使用说明", command=self._help, width=10).pack(side="left")
        ttk.Label(bar, textvariable=self.v_status, foreground="#1a6").pack(side="right")

        from tkinter import scrolledtext

        mono = ("Menlo", 9) if IS_MAC else ("Consolas", 9)
        self.txt = scrolledtext.ScrolledText(self.root, height=22, wrap="none", font=mono)
        self.txt.pack(fill="both", expand=True, padx=10, pady=(4, 8))
        self.txt.tag_config("err", foreground="#c0392b")
        self.txt.tag_config("warn", foreground="#b9770e")
        self.txt.tag_config("ok", foreground="#1e8449")
        self.txt.tag_config("cmd", foreground="#1f618d")
        self.txt.tag_config("info", foreground="#5d6d7e")
        self.txt.tag_config("step", foreground="#000", background="#eaeaea", font=mono + ("bold",))
        self.txt.tag_config("out", foreground="#333")
        self.txt.configure(state="disabled")

        self.pb = ttk.Progressbar(self.root, mode="indeterminate")

    # -- 配置持久化 ------------------------------------------------------
    def _load_cfg(self):
        cfg = {}
        try:
            if os.path.exists(CFG_FILE):
                with open(CFG_FILE, encoding="utf-8") as fh:
                    cfg = json.load(fh)
        except Exception:
            cfg = {}
        cfg = cfg.get(PLATFORM, cfg) if isinstance(cfg.get(PLATFORM), dict) else cfg
        self.v_ctp.set(cfg.get("ctp_dir", ""))
        self.v_boost.set(cfg.get("boost_root", ""))
        self.v_swig.set(cfg.get("swig_exe", ""))
        self.v_result.set(cfg.get("result_dir", ""))
        if cfg.get("proj_name"):
            self.v_proj.set(cfg["proj_name"])
        if cfg.get("module"):
            self.v_module.set(cfg["module"])
        if cfg.get("api"):
            self.v_fw.set(cfg["api"])
        if cfg.get("arch"):
            self.v_arch.set(cfg["arch"])
        if cfg.get("opt"):
            self.v_opt.set(cfg["opt"])
        if cfg.get("runtime"):
            self.v_runtime.set(cfg["runtime"])
        if "conformance" in cfg:
            self.b_conform.set(bool(cfg["conformance"]))

    def _save_cfg(self):
        try:
            os.makedirs(CFG_DIR, exist_ok=True)
            try:
                with open(CFG_FILE, encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                data = {}
            if not isinstance(data, dict):
                data = {}
            data[PLATFORM] = {
                "ctp_dir": self.v_ctp.get(),
                "boost_root": self.v_boost.get(),
                "swig_exe": self.v_swig.get(),
                "result_dir": self.v_result.get(),
                "proj_name": self.v_proj.get(),
                "module": self.v_module.get(),
                "api": self.v_fw.get(),
                "arch": self.v_arch.get(),
                "opt": self.v_opt.get(),
                "runtime": self.v_runtime.get(),
                "conformance": self.b_conform.get(),
            }
            with open(CFG_FILE, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # -- 环境探测（后台） ------------------------------------------------
    def _detect_env(self):
        try:
            swig, ver = discover_swig()
            self.q.put(("swig", swig, ver))
            self.q.put(("pythons", discover_pythons()))
            if IS_MAC:
                self.q.put(("clang", discover_clang()))
            else:
                self.q.put(("vs", discover_vs_instances()))
        except Exception:
            self.q.put(("log", traceback.format_exc(), "err"))

    # -- 文件选择 --------------------------------------------------------
    def _pick_dir(self):
        d = self.filedialog.askdirectory(title="选择 CTP SDK 目录" if IS_MAC else "选择 CTP C++ 接口目录")
        if not d:
            return
        self.v_ctp.set(os.path.normpath(d))
        self._save_cfg()
        self._scan_dir()

    def _scan_dir(self):
        d = self.v_ctp.get().strip()
        if not d or not os.path.isdir(d):
            self.messagebox.showwarning("提示", "请先选择有效的目录")
            return
        if IS_MAC:
            self._scan_dir_mac(Path(d))
        else:
            self._scan_dir_win(Path(d))
        self.v_status.set("已扫描目录")

    def _scan_dir_win(self, p):
        self.files = {
            "i": sorted([x.name for x in p.glob("*.i")]),
            "headers": sorted([x.name for x in p.glob("*.h")]),
            "libs": sorted([x.name for x in p.glob("*.lib")]),
        }
        self.cb_ifile["values"] = self.files["i"]
        if self.files["i"]:
            self.v_ifile.set(self.files["i"][0])
            self._on_ifile_change()
        else:
            self.v_ifile.set("")
            self._log("目录内没有 .i，将按 CTP 官方风格自动生成", "warn")
        self._log("扫描：%d 个 .i / %d 个头文件 / %d 个 .lib"
                  % (len(self.files["i"]), len(self.files["headers"]), len(self.files["libs"])), "ok")

    def _scan_dir_mac(self, p):
        self.frameworks = scan_frameworks(p)
        if not self.frameworks:
            self.messagebox.showwarning(
                "提示", "该目录下没有找到 *.framework：\n%s\n\n"
                        "请选 macOS_API_x.y.z 这一层目录（里面有 "
                        "thostmduserapi_se.framework / thosttraderapi_se.framework）。" % p)
            return
        names = [fw.name for fw in self.frameworks]
        self.cb_fw["values"] = names
        if not (self.v_fw.get() in names):
            self.v_fw.set(names[0])
        self._log("扫描：%d 个 framework" % len(names), "ok")
        for fw in self.frameworks:
            self._log("  %-28s %s" % (fw.name + ".framework", "/".join(fw.archs) or "?"), "info")

        i_files = sorted([x.name for x in p.glob("*.i")])
        self.cb_ifile["values"] = [""] + i_files
        self.v_ifile.set("")
        self._on_fw_change()

    def _current_fw(self):
        name = self.v_fw.get().strip()
        for fw in self.frameworks:
            if fw.name == name:
                return fw
        return self.frameworks[0] if self.frameworks else None

    def _sync_names(self, fw):
        """框架变化后，把工程目录名 / 模块名换成新框架对应的默认值。

        这里不保留旧值：切到 md 却还用 trader 的模块名，生成的 .i / .so 会跟着错，
        所以切换即重算（想自定义就在切换后再改，输入框仍可编辑）。
        """
        proj, module = default_names(fw.name)
        changed = []
        if self.v_proj.get().strip() != proj:
            changed.append("工程目录名 %s → %s" % (self.v_proj.get().strip() or "(空)", proj))
            self.v_proj.set(proj)
        if self.v_module.get().strip() != module:
            changed.append("模块名 %s → %s" % (self.v_module.get().strip() or "(空)", module))
            self.v_module.set(module)
        return changed

    def _on_fw_change(self):
        fw = self._current_fw()
        if not fw:
            return
        self.lb_fw.configure(text="%s  头文件 %d 个"
                                  % ("/".join(fw.archs) or "?", len(list(fw.headers.glob("*.h")))))
        changed = self._sync_names(fw)
        if changed:
            self._log("按框架 %s 更新：%s" % (fw.name, "；".join(changed)), "info")
        self._suggest_module()

    def _suggest_module(self):
        if not IS_MAC:
            return
        m = self.v_module.get().strip() or "module"
        suffix = (self.last_pyinfo or {}).get("ext_suffix") or \
                 ".cpython-%d%d-darwin.so" % (sys.version_info[0], sys.version_info[1])
        self.lb_so.configure(text="→ _%s%s" % (m, suffix))

    def _on_ifile_change(self):
        name = self.v_ifile.get()
        if not name:
            return
        path = Path(self.v_ctp.get().strip()) / name
        if not path.exists():
            fw = self._current_fw()
            if fw and (fw.headers / name).exists():
                path = fw.headers / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        m = re.search(r"%module\s*(?:\([^)]*\))?\s*(\w+)", text)
        if m:
            module = m.group(1)
            self.v_module.set(module)
            if not IS_MAC:
                if not self.v_dll.get():
                    self.v_dll.set("_" + module.replace("thost", ""))
                if not self.v_pyd.get():
                    self.v_pyd.set("_" + module)
        if not self.v_proj.get():
            self.v_proj.set((self.v_dll.get() or "_ctpapi") if not IS_MAC else "_" + self.v_module.get())
        self._suggest_module()

    def _pick_python(self):
        if IS_MAC:
            f = self.filedialog.askopenfilename(
                title="选择 python3",
                initialdir="/usr/local/bin",
                filetypes=[("python", "python3*"), ("*", "*.*")])
        else:
            f = self.filedialog.askopenfilename(
                title="选择 python.exe", filetypes=[("python.exe", "python.exe"), ("*", "*.*")])
        if f:
            self.v_py.set(f)
            self._probe_py_async(f)

    def _probe_py_async(self, exe):
        self.lb_py.configure(text="检测中…")

        def work():
            self.q.put(("pyinfo", probe_python(exe)))

        threading.Thread(target=work, daemon=True).start()

    def _pick_swig(self):
        if IS_MAC:
            f = self.filedialog.askopenfilename(title="选择 swig",
                                                filetypes=[("swig", "swig"), ("*", "*.*")])
        else:
            f = self.filedialog.askopenfilename(title="选择 swig.exe",
                                                filetypes=[("swig.exe", "swig.exe"), ("*", "*.*")])
        if f:
            self.v_swig.set(f)
            self._probe_swig(f)

    def _probe_swig(self, exe):
        ver, _env = swig_probe(exe)
        self.lb_swig.configure(text=("v" + ver) if ver else "无法识别版本")

    def _pick_boost(self):
        d = self.filedialog.askdirectory(title="选择 boost 根目录（含 boost/locale.hpp）")
        if d:
            self.v_boost.set(os.path.normpath(d))
            self._save_cfg()

    def _pick_result(self):
        d = self.filedialog.askdirectory(title="选择结果输出目录")
        if d:
            self.v_result.set(os.path.normpath(d))
            self._save_cfg()

    # -- 日志/状态 -------------------------------------------------------
    def _log(self, text, tag="out"):
        self.txt.configure(state="normal")
        self.txt.insert("end", text.rstrip() + "\n", tag)
        self.txt.see("end")
        self.txt.configure(state="disabled")

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._log(msg[1], msg[2])
                elif kind == "status":
                    self.v_status.set(msg[1])
                elif kind == "done":
                    self._finish(msg[1], msg[2])
                elif kind == "swig":
                    _, exe, ver = msg
                    if exe:
                        self.lb_swig.configure(text="v" + ver)
                        if not self.v_swig.get():
                            self.v_swig.set(exe)
                        self._log("找到 SWIG %s：%s" % (ver, exe), "ok")
                    else:
                        self.lb_swig.configure(text="未找到")
                        self._log("未找到 SWIG，请先安装：%s"
                                  % ("brew install swig" if IS_MAC else "下载 swigwin 并指定 swig.exe"),
                                  "err")
                elif kind == "pythons":
                    self.pythons = msg[1]
                    if IS_MAC:
                        names = ["%s  %s  (%s)" % (p["version"], p.get("machine", "?"), p["exe"])
                                 for p in self.pythons]
                    else:
                        names = ["%s  %s  (%s)" % (p["version"], "x64" if p["is64"] else "x86", p["exe"])
                                 for p in self.pythons]
                    self.cb_py["values"] = names
                    if names:
                        self.cb_py.current(0)
                        self.last_pyinfo = self.pythons[0]
                        self._log("检测到 %d 个 Python 3" % len(names), "ok")
                        self._suggest_module()
                    else:
                        self._log("未检测到 Python 3", "err")
                elif kind == "clang":
                    info = msg[1]
                    if info:
                        self._log("%s → %s" % (info["label"], info["exe"]), "ok")
                        if info.get("sdk"):
                            self._log("Xcode SDK: " + info["sdk"], "info")
                    else:
                        self._log("未找到 clang：请执行 xcode-select --install", "err")
                elif kind == "pyinfo":
                    info = msg[1]
                    if not info:
                        self.lb_py.configure(text="无效")
                        self._log("Python 探测失败", "err")
                    else:
                        self.last_pyinfo = info
                        ok = info["ok"]
                        self.lb_py.configure(
                            text="%s %s%s" % (info["version"], info.get("machine", "?"),
                                              "" if ok else "  缺少头文件"),
                            foreground="#1e8449" if ok else "#c0392b")
                        if IS_MAC:
                            self.v_arch.set("auto（与 Python 一致）")
                            self._suggest_module()
                elif kind == "vs":
                    insts = msg[1]
                    self.vs_instances = insts
                    names = [vs_label(i) for i in insts]
                    self.cb_vs["values"] = names
                    if names:
                        self.cb_vs.current(0)
                        for line in names:
                            self._log("编译器：" + line, "ok")
                    else:
                        self._log("未找到 Visual Studio 的 C++ 生成工具（需要 VS2019/2022/2026）", "err")
        except queue.Empty:
            pass
        self.root.after(80, self._poll)

    # -- 运行 ------------------------------------------------------------
    def _collect(self):
        ctp = self.v_ctp.get().strip()
        if not ctp or not os.path.isdir(ctp):
            raise StepError("请选择有效的 CTP SDK 目录")

        if IS_MAC:
            # 两项留空时按当前 framework 自动补齐，避免手填
            fw = self._current_fw()
            if fw:
                self._sync_names(fw)

        py_text = self.v_py.get().strip()
        if py_text and os.path.exists(py_text):
            py_exe = py_text
        else:
            idx = self.cb_py.current()
            if idx < 0 or idx >= len(self.pythons):
                raise StepError("请选择一个 Python 环境")
            py_exe = self.pythons[idx]["exe"]

        opts = Options(
            ctp_dir=ctp,
            i_file=self.v_ifile.get().strip(),
            python_exe=py_exe,
            swig_exe=self.v_swig.get().strip(),
            proj_name=self.v_proj.get().strip(),
            result_dir=self.v_result.get().strip(),
            module=self.v_module.get().strip(),
            build=self.b_build.get(),
            fix_py2=self.b_fix.get(),
            regen=self.b_regen.get(),
            self_test=self.b_test.get(),
            copy_pyd=self.b_pyd.get(),
            copy_result=self.b_result.get(),
        )

        if IS_MAC:
            fw = self._current_fw()
            opts.api = fw.name if fw else ""
            opts.arch = self.v_arch.get().split("（")[0].strip() or "auto"
            opts.opt = self.v_opt.get().lstrip("-O") or "2"
        else:
            opts.boost_root = self.v_boost.get().strip()
            opts.dll_name = self.v_dll.get().strip()
            opts.pyd_name = self.v_pyd.get().strip()
            opts.runtime = self.v_runtime.get()[:2]
            opts.conformance = self.b_conform.get()
            idx = self.cb_vs.current()
            opts.toolchain = self.vs_instances[idx]["path"] if 0 <= idx < len(self.vs_instances) else ""

        if not opts.proj_name:
            raise StepError("请填写工程目录名")
        return opts

    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        try:
            opts = self._collect()
        except StepError as exc:
            self.messagebox.showwarning("提示", str(exc))
            return

        if not IS_MAC and not opts.boost_root and self._iface_uses_boost():
            if not self.messagebox.askyesno(
                "确认", "接口文件引用了 boost/locale.hpp，但未设置 Boost 根目录。\n继续将导致编译失败，是否仍然继续？"
            ):
                return

        self._save_cfg()
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.configure(state="disabled")
        self.btn_run.configure(state="disabled")
        self.btn_cancel.configure(state="normal")
        self.pb.pack(fill="x", padx=10, pady=(0, 6))
        self.pb.start(12)
        self.v_status.set("运行中…")
        self._log("开始：%s" % time.strftime("%Y-%m-%d %H:%M:%S"), "step")

        cancel = threading.Event()
        self.pipeline = make_pipeline(opts, self._qlog, cancel)

        def work():
            try:
                res = self.pipeline.run()
                self.q.put(("done", True, res))
            except Cancelled:
                self.q.put(("done", False, "已取消"))
            except StepError as exc:
                self.q.put(("done", False, str(exc)))
            except Exception:
                self.q.put(("done", False, traceback.format_exc()))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _qlog(self, text, tag="out"):
        self.q.put(("log", text, tag))

    def _iface_uses_boost(self):
        name = self.v_ifile.get().strip()
        if not name:
            return True
        try:
            return "boost" in (Path(self.v_ctp.get()) / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False

    def _cancel(self):
        if self.pipeline:
            self._log("正在取消…", "warn")
            self.pipeline.cancel()

    def _finish(self, ok, payload):
        self.pb.stop()
        self.pb.pack_forget()
        self.btn_run.configure(state="normal")
        self.btn_cancel.configure(state="disabled")
        if ok:
            self.v_status.set("完成，用时 %.1fs" % payload.get("elapsed", 0))
            self._log("")
            self._log("全部完成 ✔  用时 %.1fs" % payload.get("elapsed", 0), "ok")
            self._log("  编译器: %s" % payload.get("compiler", ""), "ok")
            self._log("  工程  : %s" % payload.get("project", ""), "ok")
            self._log("  产物  : %s" % payload.get("artifact", ""), "ok")
            if payload.get("result_dir"):
                self._log("  结果目录: %s" % payload.get("result_dir"), "ok")
                for f in payload.get("files", []):
                    self._log("    - " + os.path.basename(f), "ok")
        else:
            self.v_status.set("失败")
            self._log("")
            self._log("失败：" + str(payload), "err")

    # -- 其它按钮 --------------------------------------------------------
    def _open_out(self):
        res = self.v_result.get().strip()
        target = res if res and os.path.isdir(res) else ""
        if not target:
            proj = self.v_proj.get().strip()
            for cand in (os.path.join(self.v_ctp.get().strip(), proj, "dist"),
                         os.path.join(self.v_ctp.get().strip(), proj, "x64", "Release"),
                         os.path.join(self.v_ctp.get().strip(), proj)):
                if os.path.isdir(cand):
                    target = cand
                    break
        if not target:
            self.messagebox.showinfo("提示", "输出目录还不存在，先执行一次生成")
            return
        try:
            if IS_MAC:
                subprocess.Popen(["/usr/bin/open", target])
            elif IS_WIN:
                os.startfile(target)          # noqa: S606
            else:
                subprocess.Popen(["xdg-open", target])
        except Exception as exc:
            self.messagebox.showwarning("提示", "无法打开目录：%s" % exc)

    def _copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.txt.get("1.0", "end"))

    def _help(self):
        if IS_MAC:
            self.messagebox.showinfo(
                "使用说明（macOS）",
                "1. 选 macOS SDK 目录（macOS_API_x.y.z，里面是 *.framework）\n"
                "2. 选要绑定的 framework：thostmduserapi_se（行情）/ thosttraderapi_se（交易）\n"
                "   切换框架时工程目录名 / 模块名会自动跟着改，想自定义就在切换后手改，\n"
                "   或点“按框架重置”恢复默认；两项留空时生成前也会自动补齐\n"
                "3. 接口文件留空即可，会按官方风格自动生成（GBK->UTF-8 用系统 libiconv）\n"
                "4. 选 Python（要有头文件；python.org 安装包/Homebrew 都带）\n"
                "5. SWIG：brew install swig，装好后自动填\n"
                "6. 编译架构默认跟随当前 Python（Apple Silicon 是 arm64）；\n"
                "   要同时兼容 Intel Mac 选 universal2（要求 Python 也是 universal2）\n"
                "7. 点“开始生成”\n\n"
                "产物：<SDK 目录>/<工程目录名>/dist/\n"
                "  <模块>.py + _<模块>.cpython-3xx-darwin.so + <framework>/\n"
                "framework 靠 rpath @loader_path 定位，必须与 .so 同目录；\n"
                "复制时会自动去掉 com.apple.quarantine（否则 macOS 拒绝加载）。\n\n"
                "编译过程同时写成 build.sh，可脱离本工具重新执行。\n"
                "注意：经 zip 分发的 framework 首次使用前建议 xattr -cr 去掉隔离属性。")
            return
        self.messagebox.showinfo(
            "使用说明",
            "1. 选择 CTP 的 64 位接口目录（含 *.h / *.lib / *.dll / *.i）\n"
            "2. 确认接口文件（.i）；目录里没有 .i 会自动按官方风格生成\n"
            "3. 选择要绑定的 Python（x64，需自带 python3xx.lib）\n"
            "4. SWIG 会自动查找（swigwin-*），也可手工指定\n"
            "5. 填 Boost 根目录（.i 里 #include <boost/locale.hpp> 时必须）\n"
            "6. 选运行库：MT=静态 CRT（默认，需 boost 的 -mt-s- 库）/ MD=动态 CRT（需 -mt- 库）\n"
            "7. 选编译器：自动列出本机 VS2019/2022/2026，工具集分别为 v142/v143/v145；\n"
            "   默认用最新那个。VS2026 的 14.50 更严格，若 CTP 头文件过不了，\n"
            "   可取消“严格符合 (/permissive-)”\n"
            "8. 点“开始生成”\n\n"
            "产物：<接口目录>\\<工程目录名>\\x64\\Release\\<DLL名>.dll\n"
            "若勾选“复制为 .pyd”，还会生成可 import 的 _<模块名>.pyd\n"
            "若勾选“整理产物”，会把 <模块>.py、_<模块>.pyd、<DLL>.dll 和 CTP 的 dll\n"
            "统一复制到结果目录（留空则用 <接口目录>\\<工程目录名>\\dist）\n\n"
            "注意：boost 库会按 stage\\lib 里实际存在的文件名显式链接（关掉 locale autolink），\n"
            "所以 VS2026 不会再去找不存在的 -vc145- 版库；用 -vc143- 库链接即可（两代二进制兼容）。\n"
            "重新 SWIG 时必须带 -threads，本工具已内置。")

    def _on_close(self):
        self._save_cfg()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------


def main():
    if not (IS_WIN or IS_MAC):
        print("本工具只支持 Windows（MSVC）与 macOS（clang + .framework），当前平台：%s" % sys.platform)
        return 2

    ap = argparse.ArgumentParser(description="CTP C++ 接口转 Python 扩展工具（Windows / macOS）")
    ap.add_argument("--cli", action="store_true", help="命令行模式（不显示界面）")
    ap.add_argument("--ctp-dir", help="Windows: 接口目录；macOS: 含 *.framework 的 SDK 根目录")
    ap.add_argument("--i-file", default="")
    ap.add_argument("--python")
    ap.add_argument("--swig", default="")
    ap.add_argument("--proj")
    ap.add_argument("--module", default="")
    ap.add_argument("--result-dir", default="", help="最终产物汇总目录（默认 <ctp-dir>/<proj>/dist）")
    # Windows
    ap.add_argument("--boost", default="")
    ap.add_argument("--dll", default="")
    ap.add_argument("--pyd", default="")
    ap.add_argument("--runtime", default="MT", choices=["MT", "MD", "mt", "md"],
                    help="C 运行库：MT=静态 CRT（默认），MD=动态 CRT（仅 Windows）")
    ap.add_argument("--vs", default="",
                    help="指定编译器实例：2026 / 2022 / 2019 / 18 / v145 / 安装路径（默认取最新）")
    ap.add_argument("--boost-toolset", default="",
                    help="强制 boost 库的工具集标签，如 vc143（默认按实际库名自动挑）")
    ap.add_argument("--loose", action="store_true",
                    help="关闭 /permissive-（VS2026 的 14.50 更严格，头文件过不去时用）")
    # macOS
    ap.add_argument("--api", default="",
                    help="macOS: 选哪个 framework，如 thostmduserapi_se / thosttraderapi_se / md / trader")
    ap.add_argument("--arch", default="auto",
                    help="macOS: 编译架构 auto / arm64 / x86_64 / universal2")
    ap.add_argument("--opt", default="2", help="macOS: clang 优化级别 0~3（默认 2）")
    # 开关
    ap.add_argument("--no-result", action="store_true", help="不整理最终产物")
    ap.add_argument("--no-build", action="store_true")
    ap.add_argument("--no-fix", action="store_true")
    ap.add_argument("--no-regen", action="store_true")
    ap.add_argument("--no-test", action="store_true")
    ap.add_argument("--no-pyd", action="store_true")
    args = ap.parse_args()

    if not args.cli:
        App().run()
        return 0

    if not args.ctp_dir or not args.proj:
        ap.error("--cli 模式需要 --ctp-dir 和 --proj")

    swig = args.swig or discover_swig()[0]
    if not swig:
        print("未找到 SWIG：%s" % ("brew install swig" if IS_MAC else "请安装 swigwin 并用 --swig 指定"))
        return 2

    py = args.python
    if not py:
        pys = discover_pythons()
        if not pys:
            print("未找到 Python 3")
            return 2
        py = pys[0]["exe"]

    def log(text, tag="out"):
        print(text, flush=True)

    opts = Options(
        ctp_dir=os.path.abspath(args.ctp_dir),
        i_file=args.i_file,
        python_exe=py,
        swig_exe=swig,
        proj_name=args.proj,
        module=args.module,
        result_dir=args.result_dir,
        build=not args.no_build,
        fix_py2=not args.no_fix,
        regen=not args.no_regen,
        self_test=not args.no_test,
        copy_pyd=not args.no_pyd,
        copy_result=not args.no_result,
    )
    if IS_MAC:
        opts.api = args.api
        opts.arch = args.arch
        opts.opt = str(args.opt).lstrip("-O") or "2"
    else:
        opts.boost_root = args.boost
        opts.dll_name = args.dll
        opts.pyd_name = args.pyd
        opts.runtime = args.runtime.upper()
        opts.toolchain = args.vs
        opts.boost_toolset = args.boost_toolset
        opts.conformance = not args.loose

    try:
        res = make_pipeline(opts, log).run()
    except (StepError, Cancelled) as exc:
        print("FAILED:", exc)
        return 1
    print("OK:", json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
