# 五分钟验证

本页只做一件事：在**本工具仓的检出**中确认统一的 `qatlib` CLI 已安装到位，并能离线读取工程手册、定位随包分发的 Agent Skill 与输出本机只读诊断。本页步骤既不下载 Lean 工具链，也不编译 Lean。

开始前，请确认当前目录位于 `qatlib-tools` 的检出根目录（可见 `pyproject.toml`、`docs/` 与 `skills/qatlib/SKILL.md`），且本机已安装 `uv` 与 Python 3.11 或更高版本（本仓 GitHub CI 使用 Python 3.12）。

## 1. 安装这个检出

在检出根目录运行：

```bash
uv tool install .
```

`uv` 会为唯一的公开入口 `qatlib`（等价于 `python -m qatlib`）准备独立工具环境，不改动当前检出目录里的源码。

安装完成后，新开一个终端运行：

```bash
qatlib --version
qatlib --help
```

核对显示的版本是否符合本次检出。顶层命令包括 `init`、`runner`、`prepare`、`build`、`check`、`run`、`doctor`、`retrieve`、`pr`、`cache`、`docs`、`skills`。运行 `qatlib init MyDemo --dry-run --json` 可预览项目脚手架。若找不到命令，请按[安装方式](install.md)将 `uv tool dir --bin` 输出的目录加入 `PATH`。

新项目默认锁定 [Qatlib v2026.12.9](https://github.com/quantum-atlas-ai/qatlib/releases/tag/v2026.12.9)。生成的 Lean 示例只导入 `Qatlib.Concepts.Circuit.Reversible.QuantumCircuit.ReversibleCopy.Bennett`，调用 `bennett_gate_count` 核对计算、复制和反计算的门数。准备依赖和下载缓存仍可能涉及整个包。`--preset minimal` 保留仅导入 `Init` 的示例。已有项目可用 `qatlib init . --preset qatlib --dry-run --json` 检查版本差异，工具不会自动改写依赖锁。 按需恢复示例见[单独恢复模块](build.md#qatlib-module-cache)。

如需固定某次 Git 提交、安装已校验 SHA-256 的 wheel、在 Windows PowerShell 上配置 UTF-8 与短路径，或在下游 Lean 仓库中安装锁定版本，请参阅[安装方式](install.md)。

## 2. 离线读取手册与 Agent Skill

运行下面的命令，确认离线文档与同版本 Skill 均已随包就位：

```bash
qatlib docs --list
qatlib docs --skill-path
```

- `qatlib docs --list` 按行列出 `docs/` 下的全部中文专题名（不含 `.md` 后缀），例如 `quickstart`、`worktrees`、`pull-requests`、`github-ci`。阅读单篇专题只需传入专题名，如 `qatlib docs worktrees`；不带参数运行 `qatlib docs` 打印根目录 `README.md`。英文页面维护在本站的 `/en/` 路径下。
- `qatlib docs --skill-path`（或 `qatlib skills path qatlib`）打印随 wheel 分发的 `skills/qatlib/SKILL.md` 绝对路径，便于 AI 智能体与外部编排器直接接入同版本 Plan A Skill（运行 `qatlib skills list` 或 `qatlib skills get qatlib` 即可离线查看）。

## 3. 在 Lean 项目中运行只读诊断

切换到任意 Lean 4 项目的检出根目录后，运行只读诊断：

```bash
qatlib doctor --project /path/to/lean-project --json
```

`doctor` 全程纯本地只读，**不会联网下载工具链、不会拉取依赖、也不会申请构建池租约**。返回 JSON 中包含以下关键块：

| 字段 | 用来确认什么 |
| --- | --- |
| `toolchain` | `lean-toolchain` 锁定的版本及本机是否已安装完整（缺失时以退出码 `78` 显式提示，绝不触发 Elan 隐式后台下载） |
| `host_capability` | 当前宿主的进程隔离能力层级（如 `linux-cgroup-v2`、`windows-job-object` 等） |
| `config` | `qatlib.toml` 多层继承结果、生效资源参数、各字段来源及 `paths` 路径 |
| `pool` | 本机共享验证算力池的当前占用与上限 |
| `prepare_receipt` | 本工作树 `.lake/qatlib/prepare-receipt.json` 的存在性与新鲜度 |
| `packages` / `cache` | 锁定依赖检出与本地 `LAKE_CACHE_DIR` 工件状态 |

进入 Lean 项目并准备首次构建时，先确认是否需要显式安装锁定工具链，再按锁准备依赖：

```bash
# 若 doctor 报告 toolchain_missing (exit 78)，经确认后显式安装锁定版本并准备缓存
qatlib prepare --install-toolchain --json
# 工具链已就绪时直接执行幂等准备
qatlib prepare --json
```

## 退出码与结构化回执

完整退出码（`0`/`1`/`2`/`69`/`75`/`78`/`124`/`130`/`143`）与 `--json` / `QATLIB_RESULT` 契约见 `qatlib --help`、在线文档站「CLI 与退出码速查」页及[编译、缓存与预算](build.md)；首次验证最常遇到的是 `78`（缺少锁定工具链，需显式运行 `qatlib prepare --install-toolchain`）与 `75`（本地算力池忙，可带 `--wait-admission` 排队）。

## 第一次编译会花多久

完成前三步后，工具本身的验证即告结束。之后在 Lean 仓库首次运行 `qatlib prepare` 或 `qatlib build` 时，才可能下载锁定工具链、拉取依赖源码并恢复或编译工件；若共享缓存已有对应映射，复用会快得多。详细操作见[第二棵工作树](worktrees.md)。

## 接下来去哪

- 要在 Lean 仓库或 Orca 工作树中修改并验证代码：阅读[第二棵工作树](worktrees.md)。
- 要为 `qatlib-tools` 本身提交改动：阅读[拉取请求](pull-requests.md)，本地自测命令见[贡献指南](../CONTRIBUTING.md#self-test)。
