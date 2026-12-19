# 共享成果如何进入公开库

## 手册与各仓晋升说明的分工

本文介绍一项共享成果从孵化仓迁入预发验收仓、再随正式版本发布进入公开库的通用技术流程。其中，整文件依赖收集、面向普通 Lean 模块的消费者探针、增量书目归并以及跨库冲突检查等机制在不同项目间通用，统一由本手册说明；具体的目录规划、元数据要求、评审角色与准入标准则由各仓库自身的 `promote` skill 维护，并从那里链接到本手册。

## 第一阶段：迁移整文件并在预发仓验证

迁移从拟公开的模块出发，沿着项目内的 `import` 链递归收集依赖，同时区分哪些模块已由接收仓或其外部依赖提供。源码应按完整的 `.lean` 文件迁移，将文件内的实例、文档注释与私有辅助引理一并保留。若遇到缺失依赖，或接收仓的目标路径下已存在不同实现，须先解决接口冲突再继续迁移；对于留在原仓的依赖和未迁移模块，应记录原因供接收方复核。

具备项目适配器时，可调用 Python 接口 `qatlib_search.promotion_closure.candidate_closure` 辅助整理迁移闭包：调用方先验证依赖锁，再传入候选模块、源码库根与适用的导入规则。该接口仅以只读方式解析源码，正常情况下返回依赖在前的整文件清单及各文件的导入关系；一旦查出错误，则仅返回诊断信息与已读到的导入关系，迁移清单保持为空。

同步文献引用时，可调用 Python 辅助模块 `qatlib_env.promotion`（或在项目自有晋升脚本中集成），以只读预检对比目标 `docs/references.bib` 与增量书目：归并时原样保留已有条目字节，仅追加尚未收录的条目原文；遇到同键异文冲突时阻止写入。与此同时，增量仓继续结合锁定的公开书目与自身增量文件共同验证引用，具体机制见[增量书目](lean-docs.md#bibliography)。

预发验收不仅要运行项目的静态检查与构建，还需站在外部普通 `module` 的视角核验实际对外暴露的接口。例如，可在 `verification/Consumer.lean` 中导入并使用拟发布的模块：

```lean
module
import MyLib.Facts

#check MyLib.Facts.some_fact
```

```bash
qatlib prepare --json
qatlib check verification/Consumer.lean --no-prepare --json
```

消费者探针应以尽可能精简的导入覆盖真实的调用方式：用 `example` 复述关键定理的签名，用普通 `def` 调用承诺可计算的函数，并用 `rfl` 或受限 `simp` 验证承诺可展开的定义。采用普通 `import` 能让探针严格遵循下游实际面对的可见性边界（参见[模块可见性](build.md#modules)）。运行时，`qatlib check` 复用已有依赖工件在受管隔离环境下核验目标文件，记录诊断并直接以退出码反映结果。若涉及有意的接口改名，可在晋升记录中维护迁移映射表（`old`、`new`、`reason`）。

<a id="check-export"></a>

### 检查仅供开发期使用的旧接口

重构改名时，原仓可按项目约定将旧别名或测试转发文件保留一个发布周期，为尚在进行的工作留出切换时间。这类过渡项需用独立行注释 `-- promotion: dev-only` 显式标记，并在本批迁移清单中记录旧名、新名与路径。导出到接收仓时，应去掉所有带标记的临时别名与转发文件，并让消费者改用新接口；公开库依据自身兼容政策维护的 `@[deprecated]` 声明则可照常保留。

```bash
rg -n '^[[:space:]]*--[[:space:]]*promotion:[[:space:]]*dev-only\b' MyLib/Facts.lean verification/Consumer.lean
```

执行检查时，须覆盖本批导出的全部目标 Lean 文件，包括尚未纳入 Git 的新文件；需要严格跳过块注释与字符串字面量时，可调用内置只读检查函数 `qatlib_env.promotion.check_export`。扫描通过后，对照迁移清单反查旧名与路径，确认没有漏标的过渡项，最后再运行面向普通模块的消费者探针。

## 提前演练下游切换（`qatlib check --simulation`）

公开库将改动合入预发分支或准备候选补丁闭包后，不必先动真实仓库或公开发版，可直接使用 `qatlib check --simulation PLAN.json` 在隔离私有工作区预演下游切换：

```bash
# 零写入预览模拟计划、哈希摘要与预计写入清单
qatlib check --simulation plan.json --dry-run --json

# 在私有沙箱内通过 Lake 4.35 原生 --packages 覆盖执行完整演练
qatlib check --simulation plan.json --json
```

- **Scenario A（`mode: "candidate"`）**：指向已提交的上游候选分支或校验快照；
- **Scenario B（`mode: "overlay"`）**：在锁定上游基线上叠加经审阅的文件闭包与可选补丁，生成私有候选。

两种模式都会在独立沙箱中应用下游补丁、隔离拟清退文件、构建并核验下游实际加载的 `.olean` 提供方，以及执行公理与冲突检查（输出 `qatlib.promotion-simulation/v1` 回执）。**源码晋升与预编译缓存发布仍相互独立**：等上游正式版本落地且对应提交经 `qatlib cache publish --expect-head <40 位 SHA>` 产出预编译工件后，下游再合并接口切换与源码清理。

## 第二阶段：按正式版本更新依赖锁并清退旧副本

正式切换前，先确认上游正式版本、完整提交 SHA 及对应的预编译工件均已可正常获取。下面两段都发生在**依赖这个公开库的下游检出**里。预发仓的验收仍留在上一阶段的那一棵树。

### 定向升级已经检出的依赖

当前目录是下游项目里、这份直接 Git 依赖已经检出的工作树。先用原生 Lake 更新目标依赖，再核对锁文件与实际检出提交：

```bash
lake update MyLib
git diff lake-manifest.json
git -C .lake/packages/MyLib rev-parse HEAD
```

确认 `lake-manifest.json` 的改动仅落在预期的包上，且 `.lake/packages/MyLib` 的 `HEAD` 与清单中记录的 40 位完整 Git SHA 完全一致。

### 在另一棵干净工作树里验锁与查冲突

当前目录是一份尚未准备依赖的干净检出。先按锁准备依赖与共享缓存，再用 `qatlib doctor` 确认锁文件一致性，并用 `qatlib check --against` 扫描跨库冲突：

```bash
qatlib prepare --json
qatlib doctor --json
```

`qatlib prepare` 按 `lake-manifest.json` 准备依赖源码及 `qatlib.toml` 配置的缓存；`qatlib doctor` 核验工具链、依赖锁状态与准备回执。验锁通过后，锁定的提交 SHA、缓存准备与后续构建才对应同一个版本。

在同一张下游 PR 中，一并将 `import`、`open`、完整限定名、测试及项目元数据切换到上游公开接口，同时清退本地旧源码、临时别名与只剩空壳的模块；确认拟删除的本地书目键均已由上游完整收录后，再检查未改动文件中的反向引用。最后，针对更新后的依赖锁运行冲突检查与项目全套门禁：

```bash
qatlib check --against MyLib --json
qatlib check --full --no-prepare --json
```

| 检查 | 核验内容 |
| --- | --- |
| `qatlib prepare` | 按 `lake-manifest.json` 与多层 `qatlib.toml` 继承准备依赖源码与预编译缓存 |
| `qatlib doctor --json` | 核验锁定工具链、宿主机隔离能力、资源池状态与当前工作树准备回执 |
| `qatlib check --against MyLib` | 扫描本地源码与已锁定依赖 `MyLib` 之间的同路径残留模块、重复显式公开声明与全局语法冲突 |
| `qatlib check --full` / 消费者探针 | 按项目标准执行静态检查、测试驱动、构建与普通 `module` 接口探针 |

只有将依赖锁、接口调用、旧副本清退与书目变更放在同一张验证通过的 PR 中同步切换，下游主线才能持续提供完整可用的接口。以上命令均为各自独立的准备与检查步骤，遇到失败应修复后再行合入。
