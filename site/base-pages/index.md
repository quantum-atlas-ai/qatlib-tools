---
layout: home
title: "Qatlib Tools · Qatlib 工程手册与可复用 Lean 4 工具"
titleTemplate: false
description: "源自 Qatlib 的 Lean 4 形式化实践，为多层 Lean 4 仓库提供精简单一 qatlib CLI、面向人类的工程手册站与随包 Agent Skill。"

hero:
  name: "qatlib-tools"
  text: "源自 Qatlib 实践的可复用 Lean 4 工程工具"
  tagline: "用同版本的单一 CLI、面向人类的工程手册与随包 Agent Skill，完成项目初始化、工作树准备、Lake 缓存复用与局部验证。"
  actions:
    - theme: brand
      text: 五分钟验证 →
      link: /docs/quickstart
    - theme: alt
      text: 12 组 CLI 速查
      link: /cli
    - theme: alt
      text: Agent Skills
      link: /skills
    - theme: alt
      text: 缓存基线看板
      link: /cache-board

features:
  - title: 一条 qatlib init 启动或接管项目
    details: 空目录按预设生成锁定 Lean 4 脚手架；已有仓库仅安全补齐 qatlib.toml 或输出只读补丁，绝不覆盖现有源码与锁文件。
    link: /cli
    linkText: 查看 init 与全量 CLI
  - title: 人类手册与随包 Agent Skill 分层
    details: 本站面向人类开发者讲清架构与图示；随包 Plan A Skill（1 顶层路由 + 5 按需专题）与 wheel 同版校验，通过 qatlib skills 原子维护。
    link: /skills
    linkText: 浏览随包 Skills
  - title: 沿用 Lake 5 缓存与稳定编译基线
    details: 每棵工作树隔离可变 .lake，跨树只读复用 LAKE_CACHE_DIR；按 ready.json 对齐已发布基线，并以 lake --no-build 证真。
    link: /cache-board
    linkText: 查看缓存就绪看板
  - title: 隔离预发布模拟与局部检索
    details: check --simulation 以 Lake 原生 --packages 覆盖在私有沙箱预演晋升；retrieve index/query 不启动 Lean 即可离线检索锁定源码。
    link: /docs/promotion
    linkText: 了解晋升与预演
  - title: 在第二棵工作树里完成一次修改
    details: 从锁定版本的 Lean 仓库拉起独立工作树，跨树复用共享缓存，单模块增量构建并用 --no-build 快速复核改动。
    link: /docs/worktrees
    linkText: 按步骤走通一次修改
  - title: 无 sudo Runner 运维与跨工作树治理
    details: 核心不绑死特定宿主，通过 qatlib runner 实现无日常 sudo 体检与自维护定时器，结合原生缓存复用与内核 cgroup 预算拆分防止同机踩踏。
    link: /docs/resource-governance
    linkText: 查看资源治理与 Runner
---

<div class="vp-doc qt-home-wrap">

<section class="qt-home-section">

<div class="qt-brand-strip">
  <div class="qt-brand-strip__id">
    <img src="/quantumatlas-emblem-light.svg" alt="QuantumAtlas Emblem" class="qt-brand-strip__emblem qt-brand-strip__emblem--light" />
    <img src="/quantumatlas-emblem-dark.svg" alt="QuantumAtlas Emblem" class="qt-brand-strip__emblem qt-brand-strip__emblem--dark" />
    <div class="qt-brand-strip__copy">
      <strong>QuantumAtlas · Qatlib 配套工程工具</strong>
      <span>视觉与品牌资产同源于 Qatlib 公开门户；默认服务 Qatlib 生态，同时支持任意 Lean 4 仓库按配置覆盖端点与档位。</span>
    </div>
  </div>
  <div class="qt-brand-strip__links">

[Qatlib 门户 ↗](https://quantum-atlas-ai.github.io/qatlib/)
[手册总览](/guide)
[四篇 ADR](/docs/adr/)

  </div>
</div>

<p class="qt-eyebrow">UNIFIED CLI · FIVE-MINUTE START</p>

## 单一 `qatlib` 入口，五分钟初始化并核验环境

<div class="qt-split">
<div class="qt-split__copy">

`qatlib`（等价于 `python -m qatlib`）把项目初始化、自托管 Runner 运维、依赖准备、受管编译检查与自定义脚本执行、本地检索、缓存与文档快照、精确提交 PR 守卫、离线手册与 Agent Skill 维护统一收敛为 **12 组顶层命令**。

**名称与网络边界**：Python 工具包与 Lean 数学库 [Qatlib](https://github.com/quantum-atlas-ai/qatlib) 相互独立——数学库由 Lake 管理，工具链由 Elan 管理。在受限网络下，**配置受控网络代理（`HTTP_PROXY` / `HTTPS_PROXY`）是更优方案**，公开镜像前缀仅用于匿名公开 Lean 依赖，详见[安装、代理与资源占用](/docs/install#network-proxy)。

<div class="qt-note">

本地试跑无需改动全局配置：运行 `qatlib init MyDemo --dry-run --json` 可零写入预览新项目脚手架；运行 `qatlib skills path qatlib` 可直接定位同版本 Agent Skill。

</div>

</div>
<div class="qt-split__code">

::: code-group

```bash [Linux / macOS]
# 从本工具仓检出安装（不下载 Lean 工具链）
uv tool install .
qatlib --version
qatlib init MyDemo --preset minimal --dry-run --json
qatlib skills list --json
qatlib doctor --json
```

```powershell [Windows PowerShell]
$env:PYTHONUTF8 = '1'
uv tool install .
qatlib --version
qatlib init MyDemo --preset minimal --dry-run --json
qatlib skills list --json
qatlib doctor --json
```

:::

</div>
</div>

</section>

<section class="qt-home-section">

<p class="qt-eyebrow">ARCHITECTURE · ADR 0002 &amp; 0003</p>

## 每棵工作树隔离可变状态，跨树安全共享原生 Lake 5 缓存

<WorktreeCacheDiagram />

</section>

<section class="qt-home-section">

<p class="qt-eyebrow">CAPABILITY-TIERED EXECUTION · ADR 0003</p>

## 不同平台如何约束编译任务

准备与验证接口可在三种平台上调用。进程树回收和资源硬上限取决于操作系统和当前运行环境能提供的能力。

<div class="qt-matrix-scroll">

| 能力层 | Linux | macOS | 原生 Windows |
| --- | --- | --- | --- |
| 统一 CLI、离线手册与随包 Skills（`qatlib` / `docs` / `skills`） | <span class="qt-badge qt-badge--tier-core">一致基础层</span> | <span class="qt-badge qt-badge--tier-core">一致基础层</span> | <span class="qt-badge qt-badge--tier-core">一致基础层</span> |
| 锁定工具链、依赖准备与共享缓存恢复 | <span class="qt-badge qt-badge--tier-core">一致基础层</span> | <span class="qt-badge qt-badge--tier-core">一致基础层</span> | <span class="qt-badge qt-badge--tier-core">一致基础层</span> |
| 受管构建、单文件检查、检索与诊断（`doctor` / `retrieve`） | <span class="qt-badge qt-badge--tier-core">一致基础层</span> | <span class="qt-badge qt-badge--tier-core">一致基础层</span> | <span class="qt-badge qt-badge--tier-core">一致基础层</span> |
| 进程树回收 | <span class="qt-badge qt-badge--tier-native">POSIX 进程监督</span> | <span class="qt-badge qt-badge--tier-native">POSIX 进程监督</span> | <span class="qt-badge qt-badge--tier-native">Windows Job Object</span> |
| 任务级 CPU 与内存硬上限 | <span class="qt-badge qt-badge--tier-native">cgroup v2（需可用的控制器）</span> | <span class="qt-badge qt-badge--tier-guided">需支持硬上限的运行环境</span> | <span class="qt-badge qt-badge--tier-native">Windows Job Object</span> |

</div>

<div class="qt-note">

要求资源硬上限的任务会在启动前核实当前环境是否能落实限制。接入约定见 [ADR 0003](/docs/adr/0003-workspace-preparation-and-verification)，平台配置与实测占用见[安装、代理与资源占用](/docs/install)。

</div>

</section>

<section class="qt-home-section">

<p class="qt-eyebrow">GOVERNANCE · SINGLE SOURCE OF TRUTH</p>

## 四篇架构决策与领域词表

每一条长期原则只在唯一显眼处维护，避免多处复制产生漂移；凡不违背已接受 ADR 的命令瘦身、实现重构、手册润色与 Skill 演进，均可按常规工程评审推进。

<div class="qt-adr-grid">

<div class="qt-adr-card">
<div class="qt-adr-card__head"><span class="qt-adr-card__num">ADR 0001</span><span class="qt-badge qt-badge--accepted">accepted</span></div>

[**qatlib CLI、工程手册与 Skill 一起发布**](/docs/adr/0001-pragmatic-tooling-handbook-and-skills)

下游仓库按锁定版本使用工具，并自行决定源码结构、评审方式和合入规则。

</div>

<div class="qt-adr-card">
<div class="qt-adr-card__head"><span class="qt-adr-card__num">ADR 0002</span><span class="qt-badge qt-badge--accepted">accepted</span></div>

[**沿用 Lake 构建机制，分别交付源码和缓存**](/docs/adr/0002-lake-cache-and-source-promotion)

各工作树独立维护可写状态，通过共享编译缓存只读复用产物。晋升的源码须在目标仓库重新验收。

</div>

<div class="qt-adr-card">
<div class="qt-adr-card__head"><span class="qt-adr-card__num">ADR 0003</span><span class="qt-badge qt-badge--accepted">accepted</span></div>

[**不绑死外部工具和运行环境，qatlib 提供通用接入接口**](/docs/adr/0003-workspace-preparation-and-verification)

从终端、编码智能体、编排工具或 CI 调用同一套接口，按实际运行环境准备项目并约束编译任务。

</div>

<div class="qt-adr-card">
<div class="qt-adr-card__head"><span class="qt-adr-card__num">ADR 0004</span><span class="qt-badge qt-badge--accepted">accepted</span></div>

[**兼顾单机与分布式协作：日常做局部验证，新任务从稳定编译基线开始**](/docs/adr/0004-scoped-verification-and-build-baselines)

局部验证用于快速反馈，合入与发布以干净环境中的正式验收为准。稳定编译基线还要求所需产物可取回并经 Lake 核对。

</div>

</div>

[**领域词表**](/glossary) · [**架构决策索引**](/docs/adr/) · [**随包 Agent Skills**](/skills) · [**缓存基线看板**](/cache-board)

</section>

</div>
