# `qatlib` CLI 与退出码速查

`qatlib`（等价于 `python -m qatlib`）是本工具包唯一的公共命令行入口，围绕 Lean 4 多工作树、原生 Lake 5 缓存、自托管 Runner 运维、文档快照、预发布模拟与精确提交协作收拢为 **12 组顶层命令**，并与同版本中英工程手册及随包 Agent Skill（`skills/qatlib/SKILL.md`）一体交付。

<OrcaWorkflowDiagram />

## 12 组顶层命令总览

<div class="qt-cli-grid">

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib init [DIR]</code><span class="qt-badge qt-badge--tier-native">新建 / 接管</span></div>

自动判断目录状态：空目录按 `--preset qatlib|minimal` 生成锁定 Lean 4 脚手架（`mode=create`）；已有 Lake 项目仅安全补齐 `qatlib.toml` 或输出只读 unified diff（`mode=adopt`，绝不覆盖现有源码或锁文件）。支持 `--dry-run`、`--non-interactive`、`--json` 与显式 `--prepare`。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib runner doctor | maintain | render | preflight</code><span class="qt-badge qt-badge--tier-core">无 sudo Runner 运维</span></div>

覆盖自托管 Runner 的全周期薄封装：`doctor --snapshot FILE [--max-age SEC]` 零 `sudo` 只读核查非涉密状态快照；`maintain --config FILE [--apply]` 以 Runner UID 持锁执行有界保洁并发布快照（默认规划）；`render --config FILE --output DIR` 生成 `user` / `system` 双模式 systemd 单元与可选固定 Polkit 控制封装；`preflight` 在作业内检查水位、工具与匿名网络可达性（详见[自托管 Runner](/docs/runner#qatlib-runner)）。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib prepare</code><span class="qt-badge qt-badge--tier-native">幂等 · 支持钩子</span></div>

校验锁定工具链，按 `lake-manifest.json` 物化依赖并恢复共享缓存。`--offline` 仅从校验过的本地 Git 源（`--from DIR` / `QATLIB_SOURCE_ROOT` / `QATLIB_PKG_MIRROR`）物化；`--install-toolchain` 显式授权安装缺失工具链；`--hook` 按 `[prepare.hook]` 有界准备并写 `.lake/qatlib/prepare-receipt.json`。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib build [TARGET...]</code><span class="qt-badge qt-badge--tier-core">受管构建</span></div>

在共享算力池租约与冷编预算约束下构建指定或 profile 默认 Lake 目标；传入 `--no-prepare` 要求依赖已就绪，`--wait-admission SEC` 排队等待租约，`--allow-local-heavy` 显式放行重任务。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib check ...</code><span class="qt-badge qt-badge--core qt-badge--tier-core">验证 / 预发布模拟</span></div>

严格单选模式：`FILE.lean [-- LEAN_ARGS]`（受管 `lake --no-build lean`）、`--module MOD`（定向构建 + 范围 EnvLint）、`--lint`、`--test`、`--full`、`--against PKG` 跨库冲突扫描，以及 `--simulation PLAN.json [--dry-run]`（在私有沙箱以 Lake 原生 `--packages` 覆盖演练上游晋升）。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib run ... -- PROGRAM [ARG...]</code><span class="qt-badge qt-badge--tier-core">受控自定义命令</span></div>

在与 `build`/`check` 同一本机共享池与逐任务内核硬限额内运行自定义验证、IR 或探针脚本（如 `lake env bash ...`）。要求显式 `--`，支持 `-C DIR`、`--profile`、`--cpu`（默认 `1`）、`--memory-mib`（默认 `4096`，最小 `2048`）、`--timeout`（默认 `300` 秒）与 `--wait-admission`；项目含 `lean-toolchain` 时自动注入锁定运行时且不做隐式准备/拉网，不支持 `--json`，原样透传标准流与退出码（详见[受控执行自定义命令](/docs/build#qatlib-run)）。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib doctor [--verify-cache] [--json]</code><span class="qt-badge qt-badge--accepted">纯本地只读</span></div>

零联网、零下载、不申请租约地核查锁定工具链（缺失即退 `78`）、依赖与本地镜像、`qatlib.toml` 多层继承来源、共享池占用、宿主隔离能力等级、准备回执与有界 `resource_summary`（卷水位、池预算、`lake_reuse` 与可选重复度采样）。默认走亚秒级有界元数据快路径（`verification_mode: "fast"`）；显式传 `--verify-cache` 时才执行全量产物 JSON 深度校验与冷编估算。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib retrieve index | query | literature</code><span class="qt-badge qt-badge--accepted">离线检索 &amp; MCP</span></div>

不启动 Lean 的本地离线检索：`index [-C PATH] [--changed]` 与 `query [TEXT...]` 检索本地 `lakefile.toml` 源码索引；`literature lookup|search|audit|export|serve-mcp` 消费摘要锁定的版本化文献快照，并内置零额外依赖的标准库只读 stdio MCP 适配器。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib cache ...</code><span class="qt-badge qt-badge--tier-core">6 个缓存与快照动作</span></div>

- `inspect [-C PATH] [--remote]`：核对输入指纹与公开端点匿名清单；
- `ready [--source URL | --file PATH]`：只读消费 `ready.json` 基线索引（见[缓存基线看板](/cache-board)）；
- `get-mathlib Mathlib.MOD [--gh-proxy URL | --no-gh-proxy]`：受管恢复单个锁定 Mathlib 模块；
- `preheat-docs --config TOML` / `restore-docs`：预热与校验恢复 `doc-gen4` 分析/HTML 快照（支持 schema 1/2）；
- `publish --expect-head FULL_SHA`：仅限受保护 CI 持独立写凭据原子发布。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib pr checks | merge</code><span class="qt-badge qt-badge--tier-core">精确提交守卫</span></div>

跨 GitHub 与 Gitea 拉取指定提交检查状态（区分跳过、排队与缺失作业）；`merge --expect-head FULL_SHA [--method squash|merge|rebase] [--delete-branch]` 将精确 40 位 SHA 前置条件交给服务端校验。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib docs [TOPIC]</code><span class="qt-badge qt-badge--accepted">离线手册查阅</span></div>

用 `--lang zh|en` 离线阅读随包手册；`--list` 列出全部主题，`--path` 输出主题文件路径，`--skill-path [NAME]` 定位随包 Skill。

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib skills ...</code><span class="qt-badge qt-badge--tier-native">7 个 Skill 维护动作</span></div>

管理随包 Plan A Agent Skill：`list`、`get NAME [--references | --reference TOPIC]`、`path NAME`、`installed`、`install`、`update`、`uninstall`（支持 `-C PROJECT` / `--dir DIR`、`--dry-run --json` 事务预览与系统回收站安全卸载，详见[随包 Agent Skills](/skills)）。

</div>

</div>

::: tip 原生工具边界
日常冷态源码全文搜索交给 `rg` / `git grep`，类型与证明态检索交给本地 Loogle / `lean-lsp-mcp`，常规 PR 创建、评论与分支管理继续使用 `gh` / Gitea CLI 与外部工作区工具（详见 [ADR 0001](/docs/adr/0001-pragmatic-tooling-handbook-and-skills)）。
:::

## 退出码与结构化输出契约

本节为全站退出码与结构化回执的唯一规范说明：

- **常规 `--json` 输出**：在 `stdout` 输出 schema `1` 信封（`schema, command, status, exit_code, retryable, data, diagnostics`）；
- **预发布模拟回执**：`qatlib check --simulation PLAN.json --json` 输出专用 `qatlib.promotion-simulation/v1` 结构；
- **过程与错误流**：准备阶段在 `stderr` 输出 `QATLIB_PHASE {...}` 阶段计时；受管执行与准入异常路径向 `stderr` 输出单行 `QATLIB_RESULT {...}`（直接返回状态码的命令如参数错误 `2`、快照 miss `69` 或模拟自有回执不保证附带 `QATLIB_RESULT` 行）。
- **`qatlib run` 透传契约**：`qatlib run` 不提供 `--json`，`stdin`/`stdout`/`stderr` 与子进程退出码原样透传（POSIX 信号归一为 `128 + signal`）；控制面自身的 `2` / `75` / `78` / `124` 退出通过 `stderr` 诊断与业务脚本退出码区分。

| 退出码 | 典型类别 (`category`) | 可重试 (`retryable`) | 含义与推荐动作 |
| --- | --- | --- | --- |
| <span class="qt-badge qt-badge--accepted">0</span> | — | — | 执行成功或只读观察完成。注意：`prepare --hook` 返回 `deferred`、`init --dry-run` 返回 `patch_required` 或 `cache ready` 无匹配基线（`recommended: null`）时均退出 `0`，需读取 JSON `status` 与关键字段确认真实状态。 |
| <span class="qt-badge qt-badge--danger">1</span> | `resource_admission` / `command_failed` / `remote_inspection` | `false` | 编译或检查失败、静态策略拒绝、未授权重任务、格式/摘要校验失败或远端异常。 |
| <span class="qt-badge qt-badge--proposed">2</span> | `usage` | `false` | 命令行参数、互斥开关或查询输入不合法；修正调用而非重试。 |
| <span class="qt-badge qt-badge--proposed">69</span> | `cache_admission` / `snapshot_unavailable` | 视传输瞬断而定 | 依赖/缓存/文档快照/检索索引缺失、离线源不完整、`runner doctor` 状态快照缺失/非法/超期，或 Lake `--no-build`（子退出 3）证实需要重编。 |
| <span class="qt-badge qt-badge--tier-core">75</span> | `resource_admission` | `true` | 本机共享算力池已满、宿主可用内存暂时紧张、`runner maintain` 协调锁忙（保留先前 `last_success_at`）或 Skills 维护锁忙；带 `--wait-admission SEC` 排队或错峰重试。 |
| <span class="qt-badge qt-badge--danger">78</span> | `toolchain_missing` | `false` | 缺少或未对齐 `lean-toolchain` 锁定版本（严禁隐式后台下载）；经确认后显式执行 `qatlib prepare --install-toolchain`。 |
| <span class="qt-badge qt-badge--proposed">124</span> | `timeout` | `false` | 子进程、模拟阶段、Runner 维护或 SQLite 检索超时；缩小检查范围或先看 `QATLIB_PHASE` 与 `doctor --json`。 |
| <span class="qt-badge qt-badge--muted">130 / 143</span> | — | `false` | 操作系统/用户信号终止（`SIGINT` / `Ctrl-C` 为 `130`，`SIGTERM` 为 `143`；不在 CLI 自定退出码表内）；`init` 与 `skills` 写事务安全中止不留半成品。 |

## 常用配置片段

::: code-group

```yaml [通用外部工具钩子（如 orca.yaml）]
setupAgentStartupPolicy: wait-for-setup
scripts:
  setup: |
    set -eu
    exec qatlib prepare --hook --json
```

```toml [项目级 qatlib.toml]
schema = 1
extends = ["builtin:qatlib", "repo:UpstreamPkg#qatlib-export.toml"]

[defaults]
profile = "local"

[prepare.hook]
profile = "local"
offline = true

[profiles.local]
jobs = 1
lean_threads = 2
cache_mode = "local"
```

:::
