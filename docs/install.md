# 安装 Qatlib Tools

Qatlib Tools 以单一公共 CLI `qatlib`（等价于 `python -m qatlib`）交付环境准备、受管构建/检查、本地诊断、缓存与文档快照管理、精确提交 PR 守卫、离线手册与同版本 Agent Skill（`skills/qatlib/SKILL.md`）。Lean 数学库 [Qatlib](https://github.com/quantum-atlas-ai/qatlib) 由 Lake 作为项目依赖安装，Elan 按 `lean-toolchain` 管理 Lean 工具链。

开始前请准备 Git、Python 3.11+ 和项目所需磁盘空间。在工具仓检出根目录运行 `uv tool install .` 可将其安装至 [uv](https://docs.astral.sh/uv/getting-started/installation/) 管理的独立环境；下游 Lean 项目可按下文从锁定的 Git 提交安装，或安装 [Tools Releases](https://github.com/quantum-atlas-ai/qatlib-tools/releases) 中已核验 SHA-256 的 wheel。PyPI 分发包规划名称为 `qatlib`，首发前请沿用上述来源。

## 选择匹配的工具包

使用下列命令前，先确认固定提交的 `pyproject.toml` 将发行包命名为 `qatlib`，并声明了同名命令。对应的 wheel 文件名以 `qatlib-` 开头。早期名为 `qatlib-tools` 的发行包提供 `qatlib-env`、`qatlib-retrieve` 等独立命令。若项目仍锁定旧发行包，请沿用该版本手册。

在新的虚拟环境中安装统一命令。两种发行包共用部分 Python 导入路径。混装时文件会相互覆盖，卸载其中一个也可能破坏另一个，即使 `pip check` 返回成功。若已混装，请按项目选定的锁重新创建环境。

## Linux

在 Lean 项目根目录执行，先把 `TOOLS_SHA` 设为该项目锁定的完整提交 SHA：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install "git+https://github.com/quantum-atlas-ai/qatlib-tools.git@${TOOLS_SHA}"
.venv/bin/python -m pip check
.venv/bin/qatlib --version
.venv/bin/qatlib doctor --json
.venv/bin/qatlib prepare --install-toolchain --json
```

`prepare --install-toolchain` 需要 [官方 Elan](https://github.com/leanprover/elan/releases)。工具会先检查 `lean-toolchain` 指定的精确版本是否已就位；未传 `--install-toolchain` 且缺少锁定工具链时，命令以退出码 `78`（`toolchain_missing`）显式停止，绝不经 Elan shim 隐式后台下载。准备完成后，用 `.venv/bin/qatlib check File.lean --no-prepare` 校验已有工件的代表性模块。

## Windows PowerShell

使用 [Git for Windows](https://gitforwindows.org/)、Python 3.11+ 和官方 Elan。在项目根目录执行，并先设置 `$ToolsSha`：

```powershell
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install "git+https://github.com/quantum-atlas-ai/qatlib-tools.git@$ToolsSha"
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\qatlib.exe --version
.\.venv\Scripts\qatlib.exe doctor --json
.\.venv\Scripts\qatlib.exe prepare --install-toolchain --json
.\.venv\Scripts\qatlib.exe check File.lean --no-prepare
```

可直接调用虚拟环境中的 `qatlib.exe`。受管构建使用 Windows Job Object，`heavy_patterns` 默认为空。若共享项目配置声明了 POSIX 专用模式，可在个人配置中设置 `heavy_patterns = []`，并通过 `qatlib doctor --json` 核对最终生效配置与来源。

优先用短路径（如 `D:\lean\project`）。系统 `LongPathsEnabled=0` 时，Git for Windows 仍可用 `git -c core.longpaths=true clone <URL> D:\lean\project` 检出长路径。这个 `-c` 只对本次 Git 调用及其 Git 子进程生效；后续的 `status`、`checkout` 或 `worktree add` 也要带上它，或在仓库中运行 `git config --local core.longpaths true` 持久设置。其他程序的长路径支持取决于系统开关与应用自身的 `longPathAware`。每棵工作树单独运行 `qatlib prepare`，跨盘恢复时 Lake 会复制无法硬链接的工件。

脚本和手册均使用 UTF-8。Windows PowerShell 5.1 生成文本时，可用 `[IO.File]::WriteAllText(path, text, [Text.UTF8Encoding]::new($false))` 显式写入无 BOM 的 UTF-8。用 `git ls-files --eol` 检查 LF/CRLF 和 `.gitattributes`。Lean 4.35 与 Mathlib 的源码缓存输入会将 CRLF 归一为 LF；Windows 上物化锁定 Git 依赖时，工具会对 Git 子进程设置 `core.autocrlf=input`，各依赖的显式属性仍生效。详见 [Windows 构建和缓存说明](build.md#windows)。

<a id="network-proxy"></a>

## 受控网络代理（优先）与可选公开 Lean Git 镜像

在受限网络访问 GitHub、Elan、R2 或私有仓库时，**配置受控网络代理（`HTTP_PROXY` / `HTTPS_PROXY` 或 Runner 侧按需启用的受控代理）始终是更优方案**：代理可同时覆盖受认证私有仓、Elan 工具链下载、CI 检出与常规 Git/curl 请求，且无需改写任何仓库地址。

**公开 Git 镜像前缀仅作为匿名公开 Lean 依赖的备选方案**，不能解决私有仓、受认证 CI、Elan 或 R2 访问问题。`qatlib prepare` 默认直连原地址；仅在无法配置受控代理且只需拉取公开 Lean 依赖时，再按需启用可信 HTTPS 镜像前缀：

```bash
# 仅针对公开 Lean Git 依赖启用镜像前缀
QATLIB_GITHUB_PREFIX="https://ghfast.top/" qatlib prepare --json
# 显式清空变量即可关闭镜像回退直连（或回退到受控代理）
QATLIB_GITHUB_PREFIX="" qatlib prepare --json
```

PowerShell 中通过 `$env:QATLIB_GITHUB_PREFIX` 设置相同前缀（优先级为 `QATLIB_GITHUB_PREFIX`、兼容变量 `QATLAS_GITHUB_PREFIX`、原地址；空的规范变量关闭兼容变量）。定向恢复 Mathlib 单模块时，也可显式传入 `qatlib cache get-mathlib Mathlib.Init --gh-proxy URL` 或 `--no-gh-proxy`。URL 须以 `/` 结尾且无认证信息、查询参数或片段；镜像仅接收白名单内的完整公开 Lean 仓 URL 与精确 40 位锁定提交，绝不改写 `lake-manifest.json`，绝不接触私有仓凭据。若镜像报 403、404 或超时，请清空前缀改用受控代理或直连原地址。

本地多工作树复用同一套已下载源码时，另通过 `QATLIB_PKG_MIRROR` 配置本机可信镜像目录（按包加锁单飞复用），详见[Lake 5 离线准备](build.md#lake-5-离线准备)。

## Wheel、同版本 Skill 与官方工具链归档

从官方 Release 或可信清单取得 wheel 的 SHA-256，与 `sha256sum` 或 `Get-FileHash -Algorithm SHA256` 比对一致后，再用虚拟环境 Python 执行 `-m pip install <wheel>`。源码构建执行 `uv build`。安装完成后：

- 运行 `qatlib docs install` 可离线阅读随 wheel 分发的本篇手册；
- 运行 `qatlib docs --skill-path` 可获取同版本 `skills/qatlib/SKILL.md` 路径，便于直接配置到 Codex、Claude、Antigravity 或 Orca Bot 中。

若网络无法直接通过 `elan` 下载 Lean 发行版，可从 [Lean Releases](https://github.com/leanprover/lean4/releases) 取得对应平台的官方归档（Windows 为 `.zip`，Linux 为 `.tar.zst` 且需 `zstd`）与官方 SHA-256，先独立核验摘要再导入 Elan 工具链目录；Tools 的 Git 镜像设置不参与 Elan、Lean 或 Python 安装。

<a id="resource-footprint"></a>

## 资源占用与跨盘布局

在 Windows 上，可以将用户主目录与共享缓存留在 `C:` 盘，将主检出目录和后续新增的工作树放在 `D:` 盘；在 Linux 与 macOS 上，同样可以将共享缓存保留在 `$HOME` 默认路径下，再把工作树放到容量充裕的数据盘。每棵工作树各自维护独立的 `.lake` 目录，同时共同复用全局工具链与共享缓存。跨盘恢复编译工件时会回退为文件复制并占用目标盘空间，详见[Windows 跨卷和长路径](build.md#windows)。

下表列出了基于 Lean `v4.35.0` 在 Windows 上完成依赖准备、少量模块编译及双工作树抽检时的实测资源量级（实际开销会随依赖规模、缓存命中率与构建并行度变化）：

| 资源范围与位置 | 统计项 | 实测占用 |
| --- | --- | ---: |
| 共享层（默认位于 C: / 用户主目录） | `~/.elan` 下的 Lean 工具链 | 约 3.26 GiB |
| 共享层 | `~/.cache/lake` 下的 R2/Lake 工件缓存 | 约 0.90 GiB |
| 共享层 | `~/.cache/mathlib` 下的 `.ltar` 压缩归档 | 约 0.43 GiB |
| 共享层 | `uv` 与 Python 运行时环境 | 约 0.52 GiB |
| **共享层合计** | 首次完成环境准备后的卷空间净增量 | **约 5.1–5.6 GiB** |
| 主检出目录（可置于 D: 等数据盘） | 单棵主检出，含 `.git`（0.52 GiB）、`.venv` 及解包后的 `.lake/packages`（7.10 GiB） | 约 7.6 GiB |
| 每棵新增工作树（可置于数据盘） | 源码与浅层依赖检出；若完整解包全部依赖工件则更高 | 约 3.6 GiB（完整解包约 10.0 GiB） |
| 内存峰值（单进程） | 依赖准备、少量模块编译与双工作树抽检期间的单进程工作集峰值 | 约 0.45–0.54 GiB |
| 内存峰值（编译进程组） | 同一轮操作中全部编译相关进程的工作集合计峰值 | 约 1.00–1.29 GiB |

注：表中各分项目录按文件逻辑大小统计，“共享层合计”取自磁盘卷实际已用空间的净增量；编译进程组的工作集合计由采样值相加得到，可能重复计入进程间共享的内存页。新增工作树时，请按该树实际需要展开的依赖规模预留磁盘空间；Linux 多工作树原生缓存复用实测（8 棵树可减少 80–83% 物理块占用）与同机 Runner 预算拆分见[跨工作树资源治理与同机复用](resource-governance.md)，并行编译的配额换算与准入控制见[多工作树与并行预算](build.md#note-concurrency)。
