# CTP C++ 接口 → Python 扩展 一键生成工具

一个带界面的小工具：选一个 CTP 的 C++ 接口目录，自动完成

```
扫描接口  →  生成/修复 .i  →  SWIG 生成包装代码  →  编译  →  import 自检  →  整理结果目录
```

**同一份代码同时支持 Windows 与 macOS**，按运行平台自动切换工具链：

| 平台 | 接口来源 | 编译器 | 产物 |
|---|---|---|---|
| Windows | `*.h` / `*.lib` / `*.dll`（官方 win 包） | MSVC（VS2019 / 2022 / 2026） | `<DLL>.dll` + `_<模块>.pyd` |
| macOS | `*.framework`（官方 `macOS_API_x.y.z`） | Apple clang（Xcode Command Line Tools） | `_<模块>.cpython-3xx-darwin.so` |

最终得到一个**可直接拷走使用**的结果目录：`模块.py` + 扩展模块 + CTP 原生库。

---

## macOS 用法

### 1. 环境要求

| 依赖 | 说明 |
|---|---|
| macOS 10.15+（arm64 需 11.0+） | Intel 与 Apple Silicon 都支持 |
| Xcode Command Line Tools | `xcode-select --install`。只装 CLT 就够，不需要完整 Xcode（**但 CTP 官方要求配好 Xcode 环境，否则采集模块可能异常，见 README.txt**） |
| SWIG 4.x | `brew install swig`（或 `pip install swig`；pip 版会自动补 `SWIG_LIB`） |
| Python 3 | 需要**带开发头文件**。python.org 安装包、Homebrew 的 `python@3.x` 都带；系统自带 `/usr/bin/python3` 不带头文件，工具会标红 |
| Boost | **不需要**。macOS 版 `.i` 用系统自带的 libiconv 做 GBK→UTF-8 |

> macOS SDK 解压后长这样，工具要选的是**最外层这层目录**：

```
macOS_API_6.7.13/
├── README.txt
├── PrivacyNotice/
├── thostmduserapi_se.framework/        ← 行情
│   └── Versions/A/{thostmduserapi_se, Headers/*.h}
└── thosttraderapi_se.framework/        ← 交易
    └── Versions/A/{thosttraderapi_se, Headers/*.h}
```

两个 framework 都是 **universal2（x86_64 + arm64）**，install_name 为
`@rpath/<name>.framework/Versions/A/<name>`。

### 2. 图形界面

1. 运行 `python3 CTP2Python.py`
2. **CTP SDK 目录**：选 `macOS_API_6.7.13`（直接选到某个 `.framework` 也能自动往上找一级）
3. **接口框架**：`thostmduserapi_se` / `thosttraderapi_se`，按后缀自动识别架构。
   切换框架时**工程目录名 / 模块名会自动跟着改**
   （`_mduserapi` / `thostmduserapi_se` ↔ `_traderapi` / `thosttraderapi_se`）；
   想自定义就在切换之后手改输入框，或点右边「按框架重置」恢复默认。
   两项留空时点开始生成，也会按当前框架自动补齐。
4. **接口文件 (.i)**：一般留空，工具按官方风格自动生成到 `<SDK>/<工程目录名>/<模块>.i`
5. **Python 环境**：下拉里会标出每个解释器的版本、架构、路径
6. **编译架构**：
   - `auto（与 Python 一致）` —— 默认，Apple Silicon 上就是 arm64，体积最小
   - `universal2` —— 同时含 arm64 + x86_64，要发给 Intel Mac 用；要求所选 Python 也是 universal2
7. **优化**：`-O2` 默认；要快就 `-O1`（16 MB 的 wrap 大约 30 秒）
8. 点 **开始生成**

### 3. 命令行

```bash
python3 CTP2Python.py --cli \
  --ctp-dir ~/Downloads/macOS_API_6.7.13 \
  --python  /usr/local/bin/python3.12 \
  --proj    _mduserapi \
  --api     thostmduserapi_se \
  --arch    arm64
```

可选：`--swig`、`--i-file`、`--module`、`--result-dir`、`--arch auto|arm64|x86_64|universal2`、
`--opt 0~3`、`--api md|trader|<framework 名>`、
`--no-build`、`--no-regen`、`--no-fix`、`--no-test`、`--no-result`。

成功时最后一行：

```json
OK: {"platform": "macos", "module": "thostmduserapi_se", "compiler": "clang 17.0.0",
     "toolset": "clang", "artifact": ".../build/_thostmduserapi_se.cpython-312-darwin.so",
     "project": ".../build.sh", "result_dir": ".../dist",
     "files": [".../thostmduserapi_se.py", ".../_thostmduserapi_se.cpython-312-darwin.so",
               ".../thostmduserapi_se.framework", ".../README.txt"],
     "elapsed": 35.8}
```

### 4. 结果目录

```
_sdk/<工程目录名>/
├── <模块>.i                    自动生成的接口定义
├── <模块>.py                   SWIG 生成的 Python 包
├── <模块>_wrap.cxx             SWIG 生成的包装源码
├── build.sh                    可直接重跑的编译脚本
├── build/..._wrap.o, _<模块>...so
└── dist/                       ← 交付物
    ├── <模块>.py
    ├── _<模块>.cpython-312-darwin.so
    ├── <framework>.framework/   CTP 原生库（靠 rpath @loader_path 找到）
    └── README.txt
```

拷走 `dist` 就能用：

```python
import sys; sys.path.insert(0, "/path/to/dist")
import thostmduserapi_se as ctp
print(ctp.CThostFtdcMdApi.GetApiVersion())   # v6.7.13_MacOS_20260529 15:38:00
```

### 5. macOS 上踩过的坑（工具已处理）

1. **`library load disallowed by system policy`**
   从 zip 解出来的 framework 带 `com.apple.quarantine` 扩展属性，dyld 直接拒绝加载。
   工具在**复制到 dist 时**统一 `xattr -cr`（源 SDK 目录不动）。手工处理：`xattr -cr xxx.framework`。

2. **`'stdlib.h' file not found`**
   `xcrun --find clang++` 拿到的是 CLT 里的真实二进制（不走 `/usr/bin` 的 shim），
   必须显式给 `-isysroot <MacOSX.sdk>`，否则连 C 头文件都找不到。

3. **链接不到 CTP 库 / 运行时找不到 framework**
   编译时 `-F <SDK 目录> -framework thostmduserapi_se`，同时写入两条 rpath：
   `@loader_path`（dist 里 framework 与 .so 同目录）和 SDK 的绝对路径（就地运行）。
   所以 **framework 必须和 .so 放在一起**，不要只拷 .so。

4. **`pythonXY.lib` 不存在**
   macOS 扩展走 `-bundle -undefined dynamic_lookup`，Python 符号在加载时由解释器提供，
   不需要链接 libpython，也不需要 Windows 那套 `.lib`。

5. **GBK 中文乱码**
   CTP 的 `char[]` / `char*` 字段是 GBK。macOS 版 `.i` 内置 `ctp_to_utf8()`
   （`iconv_open("UTF-8", "GB18030")`），返回 Python 时已转 UTF-8，链接时加 `-liconv`。
   代价是**不需要 boost**，省掉整个 boost 编译链。

6. **director（Python 继承 Spi）**
   `%module(directors="1")` + `%feature("director")` + `-threads`，SWIG 会生成
   `SwigDirector_*` 并导出符号；已实测 `OnFrontDisconnected` 回调正常进入 Python。
   SWIG 会提示 `Warning 514: Director base class has no virtual destructor`，属正常现象。

7. **universal2**
   每个 `-arch` 都要同时出现在编译和链接命令里，`-mmacosx-version-min` 取 11.0
   （arm64 的下限），否则 x86_64 slice 会被拒。

---

## Windows 用法

### 环境要求

| 依赖 | 说明 |
|---|---|
| Windows x64 | CTP 只有 64 位库 |
| Visual Studio 2019 / 2022 / 2026 | 需安装“使用 C++ 的桌面开发”。工具用 `vswhere` 枚举实例，**默认挑最新一个** |
| SWIG 4.x | 如 `swigwin-4.5.1`，自动在 PATH、`%USERPROFILE%\Documents\swigwin-*` 查找 |
| Python 3 x64 | 需自带 `libs\pythonXY.lib`（python.org 安装包自带） |
| Boost | `.i` 里 `#include <boost/locale.hpp>` 时必填。默认 `/MT` 需 `-mt-s-` 库，`/MD` 需 `-mt-` 库 |

### VS 版本 ↔ 平台工具集

| Visual Studio | 内部版本 | PlatformToolset | MSVC 编译器 |
|---|---|---|---|
| VS2019 | 16.x | `v142` | 14.2x |
| VS2022 | 17.x | `v143` | 14.3x ~ 14.4x |
| VS2026 | 18.x | `v145` | 14.50 起 |

> 没有 `v144`。工具读实例下 `VC\Tools\MSVC\*` 里**实际装着的最高版本**再映射，
> 所以 VS2026 里只侧装了 v143、或 VS2022 里侧装了 v145，都能正确选到。

### 命令行

```bat
python CTP2Python.py --cli ^
  --ctp-dir "D:\...\20261015_riskuserapi_windows_64" ^
  --python  "C:\...\Python312\python.exe" ^
  --boost   "D:\...\boost_1_92_0" ^
  --proj    _riskuserapi ^
  --runtime MT ^
  --vs      2026 ^
  --result-dir "D:\ctp_py\risk"
```

可选：`--swig`、`--dll`、`--pyd`、`--module`、`--i-file`、`--runtime MT|MD`、`--result-dir`、
`--vs 2026|2022|2019|18|17|v145|安装路径`、`--boost-toolset vc143`、`--loose`。

### 运行库：默认 `/MT`（静态 CRT）

| 选项 | 工程里写入 | 需要的 boost 库 |
|---|---|---|
| `MT (静态 CRT)` | `/MT` → `MultiThreaded` | `libboost_locale-vc143-**mt-s**-x64-*.lib` |
| `MD (动态 CRT)` | `/MD` → `MultiThreadedDLL` | `libboost_locale-vc143-**mt**-x64-*.lib` |

```bat
:: VS2022 的 x64 Native Tools Command Prompt（VS2026 把 toolset 换成 msvc-14.5）
cd /d D:\...\boost_1_92_0
b2 --with-locale toolset=msvc-14.3 address-model=64 variant=release ^
   link=static runtime-link=shared,static -j8
```

> ⚠️ `/MT` 的代价：CRT 的堆、`errno`、locale、异常运行时在每个模块各一份。CPython 自身是 `/MD`，
> 跨 Python 边界的内存所有权转移和 C++ 异常传播属于未定义行为，问题可能延迟很久才以堆损坏形式出现。

### VS2026（v145）适配

1. `.vcxproj` 写 `<VCProjectVersion>18.0</VCProjectVersion>`、`<PlatformToolset>v145</PlatformToolset>`；
   `.sln` 头写 `# Visual Studio Version 18`
2. **boost autolink 会去找不存在的 `-vc145-` 库**：`boost/config/auto_link.hpp` 在 `_MSC_VER >= 1950`
   时把标签算成 `vc145`。工具改为扫描 `stage\lib` 里**实际存在**的 `libboost_locale-*-mt-s-x64-*.lib`
   并显式写进 `AdditionalDependencies`，同时定义 `BOOST_LOCALE_NO_LIB`
3. **C++ 标准固定 `stdcpp14`**（VS2026 新建工程默认已改成 C++20）
4. **`/permissive-` 可关**：MSVC 14.50 更严格，头文件过不去时取消勾选或加 `--loose`

---

## 两个平台的差异对照

| 项目 | Windows | macOS |
|---|---|---|
| 接口扫描 | `*.h` / `*.lib` / `*.dll` / `*.i` | `*.framework` → `Versions/A/{Headers, binary}` |
| 头文件位置 | 与 `.lib` 同目录 | `framework/Versions/A/Headers` |
| 编码转换 | `boost::locale::conv::to_utf`（GBK→UTF-8） | `iconv`（GB18030→UTF-8） |
| 包装对象文件限制 | `/bigobj`（C1128） | 无此限制（Mach-O 支持超多节） |
| 编译 | 生成 `.sln/.vcxproj` + MSBuild | 直接 `clang++`，另存 `build.sh` 便于复现 |
| 链接 CTP | `.lib` 显式加入 `AdditionalDependencies` | `-F <SDK> -framework <name>` |
| 产物后缀 | `.dll` → 复制为 `.pyd` | `-bundle` → `_<模块>.cpython-3xx-darwin.so` |
| Python 符号 | 链接 `python3xx.lib` | `-undefined dynamic_lookup` |
| 原生库交付 | 把 CTP 的 `.dll` 一起拷入 `dist` | 把 `<name>.framework` 整包拷入 `dist` 并去 quarantine |
| 多字符常量 `'102001'` | `%ignore`（否则 C2015） | `-Wno-multichar` |

---

## 工具内置的坑位修复

1. **C3861 `PyString_Check` / `PyString_AsString` 找不到标识符**
   `.i` 里 `%typemap(in) char *[]` 用了 Python 2 C API。就地替换为 Python 3 版本
   （`PyUnicode_AsUTF8` / `PyBytes_AsString`，支持 list/tuple、str/bytes），
   `freearg` 改判空释放，原文备份为 `*.i.bak-<时间戳>`。
2. **C1128 节数超过对象文件格式限制** → 工程固定带 `/bigobj`（仅 Windows）。
3. **C2015 常量中的字符太多**（风控包特有）→ 扫描 `#define X '102001'` 自动 `%ignore`。
4. **LNK1104 找不到 boost 库** → 按所选运行库检查 `stage\lib` 是否有 `-mt-s-` / `-mt-` 版本并提前告警。
5. **VS2026 下 boost 库名对不上** → 关掉 locale autolink，显式链接实际存在的那份。
6. **C2065 `CThostFtdcTraderSpi` 未声明** → 两套 API 混包惹的祸。
   `%include` 只让 SWIG 解析语法，`%{ %}` 里才是真正抄进 `_wrap.cxx` 的 `#include`；
   工具在生成时就把所有 `%include` 的头文件写进 `%{ %}`，已有 `.i` 缺了会自动补上。
7. **macOS `library load disallowed by system policy`** → 复制 framework 时去 quarantine。
8. **macOS `'stdlib.h' file not found`** → 补 `-isysroot`。

另外固定带 `-threads`（释放 GIL，避免 `Join()` 回调死锁）、Windows 侧 `PrecompiledHeader=NotUsing`。

---

## 已验证的接口包

**macOS（本次实测，macOS 15.8 / Apple clang 17 / Python 3.12.10 universal2）**

| 接口 | 结果 |
|---|---|
| `macOS_API_6.7.13/thostmduserapi_se`（行情） | 1891 个符号；arm64 与 universal2 均编译通过；import、`GetApiVersion()`、director 回调（`OnFrontDisconnected 0x1001`）、结构体读写、GBK→UTF-8 中文转换全部通过 |
| `macOS_API_6.7.13/thosttraderapi_se`（交易） | 1891 个符号；arm64 编译通过（12.6 MB）；import、`GetApiVersion()` 通过 |

产物依赖（`otool -L`）：

```
@rpath/thostmduserapi_se.framework/Versions/A/thostmduserapi_se
/usr/lib/libiconv.2.dylib
/usr/lib/libc++.1.dylib
/usr/lib/libSystem.B.dylib
```

**Windows**

| 接口包 | 结果 |
|---|---|
| `20260225_mduserapi64_se_windows`（行情） | 13862 函数；VS2022 /MT 下 import、建对象、`char*[]` 转换通过 |
| `20260225_traderapi64_se_windows`（交易） | 14485 函数；VS2022 /MT 下 import、建对象、director 注册通过 |
| `20261015_riskuserapi_windows_64`（风控） | 13332 函数；VS2022 /MT 下 import、建对象、director 注册、结构体读写通过 |

---

## 已知限制

- 只生成 Release 配置；Windows 的 `Debug` 需要 `pythonXY_d.lib`，python.org 安装包不提供。
- 自动生成的 `.i` 是“官方风格”通用模板；若某版本有特殊字段处理（如结算单 `Content` 要返回 `bytes`），
  建议改用官方 `.i` 再生成。
- 结果目录不会自动清理旧文件（同名覆盖，异名保留），切换版本/架构时建议手工清空。
- **字符串编码只做了输出方向（GBK→UTF-8）；输入方向未转换**。写纯 ASCII（合约代码、地址、账号）没问题，
  往 `char[]` 字段里写中文会变成 UTF-8 字节、读回来再当 GBK 转一次，出现乱码。
  Windows 与 macOS 这一行为一致。
- macOS 上 `.framework` 必须与 `.so` 同目录（靠 `@loader_path` 定位），只拷 `.so` 会加载失败。
- macOS 的 CTP 采集模块要求 Xcode 环境与相应系统权限（网络等），否则部分采集项为空；
  交易接口 framework 额外依赖 `IOKit` / `Foundation` / `libobjc`，由系统自动解析。
- 生成的 `.sln` / `.vcxproj` 是按本次选中的 VS 实例写的：用 VS2026 生成后用 VS2022 打开会提示重定向工具集，
  换 VS 版本重新生成一次即可。
- 首次使用经 zip 分发的 macOS SDK，建议先 `xattr -cr *.framework`；工具复制到 `dist` 时会自动处理。
