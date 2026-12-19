<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./.github/assets/qatlib-tools-wordmark-dark.svg" />
  <img src="./.github/assets/qatlib-tools-wordmark.svg" alt="Qatlib Tools" width="480" />
</picture>

**面向 Lean 4 项目的 Python 命令行工具与工程手册**

[![CI](https://github.com/quantum-atlas-ai/qatlib-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/quantum-atlas-ai/qatlib-tools/actions/workflows/ci.yml)
[![Docs](https://github.com/quantum-atlas-ai/qatlib-tools/actions/workflows/docs.yml/badge.svg)](https://github.com/quantum-atlas-ai/qatlib-tools/actions/workflows/docs.yml)
[![Handbook](https://img.shields.io/badge/docs-在线手册-263f5f)](https://quantum-atlas-ai.github.io/qatlib-tools/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](./LICENSE)

简体中文 ｜ [English](./README.en.md)

</div>

---

## <a id="overview"></a>从这里选一条路

Qatlib Tools 提供 `qatlib` 命令，可用于 [Qatlib](https://github.com/quantum-atlas-ai/qatlib) 及其他 [Lean 4](https://lean-lang.org/) 项目。Lean 数学库 Qatlib 由 Lake 作为项目依赖安装，Lean 工具链由 Elan 管理。Python 工具目前可从源码检出、固定 Git 提交或已验证的 wheel 安装。PyPI 分发包将使用 `qatlib` 这一名称。安装步骤见[安装方式](docs/install.md)。

在线手册位于 <https://quantum-atlas-ai.github.io/qatlib-tools/>。安装完成后，也可以在终端离线查阅。`qatlib docs` 打印本文件，`qatlib docs --list` 列出中文专题，`qatlib docs <专题>` 打印对应正文。`qatlib docs --skill-path` 显示随包分发的 Skill 路径。

| 你现在要完成的事 | 对应文档 |
| --- | --- |
| 确认工具在本机已经能正常运行 | [五分钟验证](docs/quickstart.md) |
| 在已锁定工具版本的 Lean 仓库中修改模块 | [第二棵工作树](docs/worktrees.md) |
| 提交第一份草稿拉取请求，或修改本工具仓 | [拉取请求](docs/pull-requests.md) · [贡献指南](CONTRIBUTING.md) |
| 了解本仓工作流、审阅并行提交，或接入 Runner | [GitHub 工作流](docs/github-ci.md) · [审阅并行提交](docs/forge.md) · [自托管 Runner](docs/runner.md) |
| 优化多工作树磁盘/内存占用与同机开发/CI 混部 | [跨工作树资源治理与同机复用](docs/resource-governance.md) · `qatlib docs resource-governance` |
| 配置跨仓缓存或定位 CI 回退 | [Cloudflare R2 跨仓缓存](docs/r2-cache.md) · [Actions 阶段计时与缓存回退](docs/actions-timing.md) |
| 复核 Lean 证明、导出接口和公理依赖 | [证明复核与公理审计](docs/verification.md) · `qatlib docs verification` |

<a id="quickstart"></a>

## 五分钟验证

按下面两步即可确认本机工具可用：

1. 在本工具仓的检出根目录执行 `uv tool install .` 完成安装。
2. 依次运行 `qatlib docs --list` 和 `qatlib --version`。

在 Lean 项目中运行 `qatlib doctor --json` 可查看工具链与当前配置。固定提交、wheel 安装及 Windows 环境请参见[安装方式](docs/install.md)。

## `qatlib` 命令

仓库定位、工具/手册/Skill 分工与底层边界见[架构决策记录](docs/adr/README.md)与[领域词表](GLOSSARY.md)。

| 命令 | 主要职责 |
| --- | --- |
| `qatlib init` | 新建锁定 Lean 4 项目或安全接管已有 Lake 仓库 |
| `qatlib runner` | 无 `sudo` 状态体检、Runner-UID 定时保洁、systemd 单元生成与作业自检 |
| `qatlib prepare` | 物化锁定依赖并恢复缓存，可作为外部工作区 setup hook |
| `qatlib build` / `qatlib check` | 受管构建或检查文件、模块、项目门禁与隔离预发布模拟 |
| `qatlib run` | 共享同一本机算力池与逐任务硬限额受控运行自定义命令（如 `lake env ...`），零隐式准备 |
| `qatlib doctor` | 亚秒级只读核查工具链、锁、配置来源、资源池与卷/缓存摘要 |
| `qatlib retrieve` | 不启动 Lean 的本地源码索引查询与版本化文献快照/MCP |
| `qatlib cache` | 检查缓存、读取 `ready.json`、恢复文档快照或在受信 CI 发布 |
| `qatlib pr` | 获取指定提交的检查证据或执行带提交守卫的合并 |
| `qatlib docs` / `qatlib skills` | 打开离线手册或安装、升级、校验随包 Agent Skill |

运行 `qatlib --help` 查看命令及退出码。

<a id="configuration"></a>
<a id="artifact-cache"></a>

## 编译、缓存和本机预算

在 Orca 或 Git 创建的工作树中，先运行 `qatlib prepare`，再运行 `qatlib build TARGET` 或 `qatlib check FILE.lean`。关于缓存开关、Windows 跨卷和本机数据目录，请参见[编译环境、缓存与资源控制](docs/build.md)。

运行 `qatlib doctor --json` 可离线查看生效配置、继承来源和资源池状态。

<a id="retrieval"></a>

## 检索

从与项目锁匹配的 [Metadata 对象索引](https://github.com/quantum-atlas-ai/qatlib-metadata/tree/main/object-index) 离线查定义。省略 `--owner` 可跨单元搜定义名。指定单元后也可查类型、文档和定理。结果会给出实际导入和编译引用，适用性需要在当前目标上验证。

```sh
qatlib retrieve objects phaseS --objects ../qatlib-metadata/object-index --owner unit/GateVocabulary --limit 1 --json
```

用 `rg` 查找当前工作树的声明，或用 `git grep` 搜索本机已有的锁定依赖提交。找到声明后，在正常的 Lean 消费者中核对类型和导入。相关文档见 [Lean 文档、书目与源码检索](docs/lean-docs.md)。

<a id="forge"></a>
<a id="cli-reference"></a>

## 拉取请求

- **发起与自检**：创建第一份草稿拉取请求、撰写可复现的验证记录，以及按当前提交查看 Checks，请参见[拉取请求](docs/pull-requests.md)。
- **审阅与合入**：审阅时需依次确认三件事——已有检查针对的是哪个 head、该结果能否用于当前拉取请求、当前是否可以合并。完整路径见[GitHub 和 Gitea 上的拉取请求](docs/forge.md)。

用 `qatlib pr checks PR_REF --expect-head FULL_SHA` 获取检查证据。获得合并授权后，将同一提交传给 `qatlib pr merge`。

<a id="promotion"></a>

## 共享成果进入公开库

将共享成果推进至公开库时，涉及整文件迁移、普通 `module` 消费者探针、在干净工作树中验锁，以及正式版本发布后的升锁，详细步骤见[共享成果如何进入公开库](docs/promotion.md)。

<a id="field-notes"></a>
<a id="runner"></a>

## Runner

日常运维优先使用 [`qatlib runner`](docs/runner.md#qatlib-runner)（`render` 生成双模式 systemd 单元、`maintain` 以 Runner UID 定时自维护、`doctor --snapshot` 零 `sudo` 体检、`preflight` 作业自检）并固定版本化只读 wheel；首次在 Ubuntu/Debian 主机初始化账号与注册实例时按[自托管 Runner](docs/runner.md)中的顺序逐步完成：

1. 确认控制器，并阅读锁定源码的 `--help`。
2. 依次执行 `init` 与 `register`（或用 `qatlib runner render` 生成声明式单元）。
3. 核对标签并读回限额，与交互开发同机混部时按[跨工作树资源治理与同机复用](docs/resource-governance.md)拆清内核预算。
4. 用 `qatlib runner doctor --snapshot` 及服务账号下的 `qatlib doctor -C <project>` 完成验收。

如果遇到页缓存占满账面内存、取消后残留进程、维护退让（`75`）或快照超期（`69`），以及 Windows Job Object 相关问题，可按症状查阅[Runner 排障](docs/runner-troubleshooting.md)。

<a id="self-test"></a>

## 修改本工具仓

修改共用工具时，请查阅[架构决策记录](docs/adr/README.md)和[领域词表](GLOSSARY.md)。

[贡献指南](CONTRIBUTING.md#self-test)列出了与 CI 一致的本地验证命令，包括在干净环境中安装 wheel 后的冒烟测试。`CI / test` 也会检查草稿和仅修改文档的拉取请求。Pages 的部署条件见 [GitHub 工作流](docs/github-ci.md)。

本项目采用 [Apache License, Version 2.0](./LICENSE)。
