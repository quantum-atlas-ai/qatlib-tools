# 编译缓存、构建环境与资源控制

<a id="编译环境、缓存与资源控制"></a>

构建后的公理白名单、零 `sorry` 门禁、下游接口检查与内核重放见 [Lean 证明复核与公理审计](verification.md)。

本页作为按主题查阅的参考手册。若想在第二棵工作树或 Orca 工作区中完整实操一次依赖准备、模块构建与单文件检查，请从[在 Lean 仓库里打开第二棵工作树](worktrees.md)开始。首次下载 Lean 工具链或编译依赖的耗时说明见[五分钟验证](quickstart.md)末尾。

<!-- diagram:worktree-cache -->

跨仓共享编译工件或文档快照时，见 [Cloudflare R2 跨仓缓存](r2-cache.md)。排查下载、恢复与重编的耗时，见 [Actions 阶段计时与缓存回退](actions-timing.md)。多工作树原生缓存实测数据与同机混部边界见[跨工作树资源治理与同机复用](resource-governance.md)。

<a id="lakefile"></a>

## `lakefile.toml` 怎么读

在 Lake 构建体系中，`lakefile.toml` 的顶层字段用于声明整个软件包的全局元数据与默认行为；配置内部则通过 `[[lean_lib]]` 定义具体的库构建目标，并通过 `[[require]]` 声明外部依赖项。需要注意的是，Lake 允许包名（Package Name）、库目标名（Lib Target Name）以及 Lean 模块命名空间各自独立，彼此无需保持一致。

以如下典型配置为例，我们将所有 Lean 源码集中存放在 `src/` 目录下，此时源文件路径 `src/MyLib/Facts.lean` 将精确对应于 Lean 语言内部的模块路径 `MyLib.Facts`：

```toml
name = "ExampleProject"
version = "0.1.0"
defaultTargets = ["MyLib"]
srcDir = "src"
enableArtifactCache = true
restoreAllArtifacts = false

[[lean_lib]]
name = "MyLib"
roots = ["MyLib"]
globs = ["MyLib.*"]
```

| 字段 | 默认值与核心用途 |
| --- | --- |
| 包级 `name`、`version` | TOML 配置中必须显式声明包名；版本号 `version` 省略时默认记为 `0.0.0`。需要注意，Lean 编译器工具链的具体版本由项目根目录下的 `lean-toolchain` 文件独立指定，不受该字段影响。 |
| 包级 `defaultTargets` | 当直接执行不带具体构建目标的 `lake build` 时，Lake 所选取的默认目标列表；在 TOML 中省略时默认为 `[]`。列表中的目标名必须准确指向已声明的实际库或其他可构建目标。 |
| 包级与库级 `srcDir` | 两者的缺省值均为 `"."`。其中包级源目录相对于软件包根目录，库级源目录则相对于包级源目录进行解析。Lake 会综合二者定位最终的模块源码路径。 |
| 包级与库级 `moreLeanArgs` | 默认值均为 `[]`。构建时会先取包级参数、再叠加库级参数传给 Lean 编译器。由于此类编译参数会被完整计入构建追踪哈希，一旦参数发生变更，可能会使已有的构建工件全部失效。 |
| 包级与库级 `weakLeanArgs` | 默认值均为 `[]`。同样遵循先包级后库级的叠加顺序，但在调用编译器时排在普通 Lean 参数之前。与普通参数不同，弱参数不会计入构建追踪哈希，因此仅适合传递那些绝不会改变产物语义或验收结果的辅助选项。 |
| 库级 `name`、`roots` | `name` 代表该库目标的唯一标识符；未显式指定根模块时，默认沿用该名称作为根模块。`roots` 明确声明该库所管辖的根模块列表，声明的根模块及其全部子模块均归入该库管理。 |
| 库级 `globs` | 指定构建该库时需要主动枚举的模块规则。缺省未配置时，Lake 仅会逐一加载 `roots` 本身，再递归构建其实际导入的下游模块。若显式配置为 `"MyLib.*"`，则会直接遍历枚举根模块与所有子模块；若写为 `"MyLib.+"` 则仅枚举子模块。在根模块没有组织全局聚合导入的情况下，默认不会全盘扫描目录。 |
| `[[require]]` 与 `lake-manifest.json` | 用于声明外部依赖项的名称及其获取来源（支持 Git 仓库、本地文件路径或包注册表）；对 Git 依赖可通过 `rev` 指定特定的分支、标签或提交哈希。Lake 完成依赖解析后，会在清单文件 `lake-manifest.json` 中完整锁定记录各依赖（包含传递依赖）的确定来源与具体检出 revision。将清单文件提交进版本控制是保证团队构建一致性的关键；若需定向升级某个依赖，执行 `lake update <包名>` 后应仔细审查清单文件的 diff 差异。 |

[Lake v4.35 手册](https://lean-lang.org/doc/reference/4.35.0/Build-Tools-and-Distribution/Lake/) · [TOML 解码器](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Load/Toml.lean) · [库和参数配置](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Config/LeanLib.lean)

<a id="modules"></a>

## 模块的公开接口

在 Lean v4.35 的模块系统中，声明了 `module` 的源文件只能导入同样采用了模块约定的文件；因此在重构或迁移项目时，应当遵循“自底向上”的演化路径，优先完成底层基础依赖的模块化改造，再逐步推进上层消费模块。

在模块内部，所有符号与定理声明默认均为私有（private）。若需使名称对下游模块可见，可在具体声明前修饰 `public`，或者将一组声明整体置于 `public section` 代码块内。如果下游模块需要级联继承被导入模块的公开接口，可使用 `public import` 进行再导出传递。当下游存在展开（unfold）特定常数或定理定义的需求时，还必须核对原模块是否正确标注了 `@[expose]`，并通过依赖展开的实际样例进行充分验证。需要特别警惕的是，普通的非 `module` 文件拥有直接读取模块私有信息的权限；若误用非模块文件编写单元测试，极易掩盖真实下游模块因访问权限受限而可能触发的编译失败。

[Lean v4.35 模块手册](https://lean-lang.org/doc/reference/4.35.0/Source-Files-and-Modules/)

<a id="incremental-build"></a>

## 增量编译与单文件检查

执行 `qatlib build <Module>`（底层调用受管 `lake build <Module>`）时，Lake 会严格基于源码的导入拓扑与输入跟踪哈希，自底向上构建目标模块及其整条依赖链。凡是本地或共享缓存中已经存在且与当前输入严格匹配的编译产物，都会被直接复用。但在工程实践中，如果文件随意导入顶层聚合模块，单文件检查往往会牵扯并构建几乎整个库。建议日常仅保留必要的叶子模块导入，动手编译前先运行 `qatlib doctor --json` 核对锁定工具链、依赖锁、共享池容量与估算范围。

当仅需要快速校验单个正在编辑的文件时，推荐使用 `qatlib check <File.lean> --no-prepare`（底层运行受管 `lake --no-build lean <File.lean>`，语义 Lean 参数可置于 `--` 之后）。若依赖链上存在尚未构建的产物，命令立即返回退出码 `69` 而不是隐式触发级联冷编；此时先用 `qatlib build <Module>` 定向补齐前置依赖，再回到 `qatlib check <File.lean> --no-prepare` 快速复核。若需对一组模块一并运行构建与范围 EnvLint，执行 `qatlib check --module <Mod...>`。开启共享缓存后，切忌直接运行裸 `lean` 二进制或仅凭遍历本地 `.lake/build` 判断产物是否就绪。

[Lake v4.35 命令实现](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/CLI/Main.lean)

<a id="qatlib-run"></a>

### 受控执行自定义命令（`qatlib run`）

标准模块构建、单文件校验与项目内建 lint/test 应继续使用 `qatlib build` 与 `qatlib check`。当仓库在标准检查之外还需要运行自定义审计、IR/C 导出或数值探针脚本（例如 `lake env bash ...` 或 `lake env python3 ...`），并且希望与所有 `build`/`check` 共享同一本机算力池、断租止损、进程树收割与逐任务硬限额时，使用 `qatlib run`：

```bash
qatlib run -C . --cpu 1 --memory-mib 4096 --timeout 1500 --wait-admission 600 -- \
  lake env bash scripts/verify-ir.sh
```

- **显式参数与默认值**：必须在命令前写明 `--`（分隔符后所有参数直接按 `argv` 启动，不隐式套 shell）；支持 `-C DIR`（默认当前目录）、`--profile`、`--cpu`（默认 `1`）、`--memory-mib`（默认 `4096`，下限 `2048`）、`--timeout`（默认 `300` 秒）与 `--wait-admission`；外层若已设 `QATLIB_STAGE_DEADLINE`，仍会共同收紧等待与运行期限。
- **零隐式准备与运行环境注入**：当 `-C` 目录含 `lean-toolchain` 时，自动注入已安装锁定工具链、缓存环境变量与适用的 POSIX 编译器限额 overlay，但**绝不**隐式执行 `prepare`、拉取网络或发布远端缓存（前置依赖须先由 `qatlib prepare` 就绪）。显式放行 `lake env ...`，同时拒绝顶层裸 `lake build`（无目标）与 `lake lint`/`lake test`（返回 `2` 并提示改用 `build`/`check`）。
- **严格逐任务硬限额（不做假保护）**：`--cpu` 与 `--memory-mib` 只设定本次任务上限，不扩大本机池。Linux 须成功创建经校验的逐任务 `systemd` 用户 scope（受管 Runner 上请确认该 scope 保留预期租户切片限制）；原生 Windows 复用 Job Object 硬限额与启动门（非空 `heavy_patterns` 按平台约定拒绝）；macOS 或无逐任务硬控制器的 Linux 环境在启动前诚实拒绝。切勿在 `qatlib run` 的子脚本里再嵌套调用 `qatlib build`/`check`/`run`，以免二次申请同一本机池租约导致互等。
- **透传与退出码**：不支持 `--json`，`stdin`/`stdout`/`stderr` 与可观察子进程退出码原样透传（POSIX 信号归一为 `128 + signal`）；控制面自身退出（用法错误 `2`、池忙/等超时 `75`、工具链缺失 `78`、监督器超时 `124`）通过 `stderr` 诊断与业务脚本退出区分。

### CI 资源等待与结构化失败结果

在实际构建或门禁命令上设置排队等待时间，准入时直接向共享池申请租约：

```bash
qatlib prepare --profile ci --wait-admission 1200 --json
qatlib build --profile ci --no-prepare --allow-local-heavy --wait-admission 1200
qatlib check --full --profile ci --no-prepare --allow-local-heavy --wait-admission 1200
```

`--wait-admission SECONDS` 是同一次调用内等待宿主可用内存及池租约的累计上限（`0` 表示仅尝试一次；省略时宿主内存不足立即返回，池租约沿用 `QATLIB_POOL_WAIT_TIMEOUT` 默认 300 秒）。等待期间仍严格校验任务与池的硬上限及 CPU 配额。

`qatlib prepare` 在恢复锁定缓存后，仅沿**根项目的传递导入闭包**核算冷模块（不把依赖包里未导入的测试文件算作冷模块）；锁定且工作区干净的依赖包在缓存命中后可跳过文件时间戳误判，最终是否免重编仍由 Lake 以 `depHash` 与 `--no-build` 校验。

脚本与智能体可解析 `stderr` 中以 `QATLIB_RESULT ` 开头的单行 JSON（传 `--json` 时 `stdout` 同步输出结构化对象），按 `exit_code`、`category` 与 `retryable` 决策：

| 退出码 | 类别 (`category`) | 含义 |
| --- | --- | --- |
| `75` | `resource_admission` | 本机构建池满或宿主可用内存暂时不足（`retryable: true`，适合配合 `--wait-admission` 重试） |
| `69` | `cache_admission` | 缓存/锁/文档快照不可用或 `--no-build` 确认需要重编；若为明确远端传输超时则标记 `retryable: true` |
| `78` | `toolchain_missing` | 缺少或未对齐 `lean-toolchain` 锁定版本（禁止经 Elan shim 后台隐式下载；须显式运行 `qatlib prepare --install-toolchain`） |
| `1` | `resource_admission` | 重任务未经授权（需显式批准后传 `--allow-local-heavy`）、静态预算不足、所需硬限额不可用或失去租约 |
| `1` | `command_failed` | Lean/Lake 编译、Lint、测试或公理审计失败，查看原始诊断 |
| `124` | `timeout` | 单模块或阶段执行超时；取消保留信号对应退出码 |

Linux 优先启用具备 CPU 与内存控制器的 systemd 用户 scope，也可使用满足预算的外层 cgroup v2 硬限额。需要强制硬限额时设置 `QATLIB_USE_SYSTEMD_SCOPE=1` 并在具备控制器的 Linux Runner 上执行。

项目锁定了官方 Mathlib 时，运行 `qatlib cache get-mathlib Mathlib.Init` 可恢复这一个模块及其传递导入。命令会按现有锁文件物化缺失依赖。首次运行可能编译 Mathlib 的缓存客户端，仍使用本机资源池、进程超时和平台资源控制。公开 Git 依赖可通过 `--gh-proxy URL` 获取，使用 `--no-gh-proxy` 则停用 Qatlib 的 GitHub 前缀。

### 已准备好依赖的大型本机构建

本机重任务须先取得授权。如果已明确批准运行整个任务，且依赖已经准备好，可以按全部请求的资源准入，省去遍历导入图和打开大量构建记录的开销。在仓库根目录运行时，将 `MyLib` 换成实际的 Lake 目标。

依赖已经就绪时，同一工作树内可以直接使用以下命令。第二个示例适用于需要显式预留并行资源的工作区入口。

```bash
qatlib build --no-prepare --allow-local-heavy --no-checkpoint-save MyLib
```

```bash
python -m qatlib.env.workspace run --no-prepare --allow-local-heavy --reserve-full-budget \
  --no-checkpoint-save --jobs 2 --lean-threads 2 --memory-budget 16GiB \
  --json -- lake build MyLib
```

- `--reserve-full-budget` 检查 Git 工作树和依赖锁，按请求的全部并行进程及最多可能同时运行的重任务计算资源。依赖不匹配、策略仅允许云端或资源不足时会停止。共享池租约、CPU 和内存上限、超时以及 Lake 构建记录核验仍然生效。未估算的缓存数量记为 `null`。需要冷模块与反向依赖统计时使用默认路径。
- POSIX 下受控 Lake 调度线程数取自 `--jobs`，单个 Lean 进程的线程数取自 `--lean-threads`，内存预算按进程数分配。若单个证明需要更多内存，先减少并行进程数重试。提高重任务并行上限不会增加单进程内存。
- 已知少数 Lean 文件用量特别高时，可在 POSIX 编译器包装器显式选择按槽分配。给上述命令使用 `--jobs 6 --lean-threads 2 --memory-budget 36GiB --heavy-patterns '*LargeTable.lean' --heavy-jobs 1 --heavy-job-slots 3`。普通编译占一个槽并收到 6144 MiB 的 Lean 限额。匹配的编译先等待三个空槽，再收到 18432 MiB，最多同时运行一个，剩余三槽仍可分给其他任务。线程数不变。每个进程退出即归还槽，整个任务仍受 cgroup 或作业级控制器约束。默认每个重任务占一槽。启用多槽时必须提供匹配模式，每槽预算至少 2 GiB，槽权重不能大于总槽数。直接运行 Lean 和其他子命令只受其各自既有的控制方式约束。
- 如果多个重任务排在普通模块之前，可在按槽分配的 POSIX 构建上加 `--lake-lookahead 3`。在上例中，Lake 可调度 9 个任务，实际编译仍共用 6 个槽位。6 个重任务同时提交时，首个重任务占 3 个槽，其余重任务等待，仍可调度 3 个普通任务。默认额外调度数为 0，上限为 `--jobs` 的值。仅在 `--heavy-job-slots` 大于 1 时启用。额外的包装进程也占用整组内存，超过调度窗口的连续重任务仍可能阻塞普通任务。
- 同一工作树内反复修复证明时，使用 `--no-checkpoint-save`。成功、失败和中断后均跳过本次自动断点扫描与 ZIP 写入。保留该工作树的 `.lake/build` 和 Lake 缓存。修复后在原处重跑命令，由 Lake 根据输入和构建记录决定重编范围。切换工作树或删除产物时，本次运行不提供额外的 ZIP 恢复副本。该选项与 `--checkpoint-on-failure` 互斥。已有断点的恢复仍由准备阶段负责，依赖已就绪时可像上例一样加 `--no-prepare`。
- `--checkpoint-on-failure` 让成功构建的产物保留在本工作树，省去额外归档。失败或中断时仍会尝试归档新完成的模块。需要在全新工作树恢复成功产物时请沿用默认策略。没有新的构建记录时，自动断点步骤返回 `unchanged`，不读取旧归档。恢复时仍会先核验归档内容再写入。
- 磁盘繁忙时请依次执行依赖准备与编译。分别记录依赖检出、解压、准入、实际编译、断点处理时间。完整验收仍需构建、静态检查及内核审计。

### 成对比较编译成本

在同一运行器上准备两棵独立的临时工作树，分别执行同一份版本 1 增量基准清单并保存报告。按用例名配对，重复试次使用不同名称和同一分组。交替运行两棵工作树，保持缓存状态和资源限额相同。单次热缓存检查可使用以下清单。

```json
{
  "schema_version": 1,
  "measure_rss": true,
  "measure_storage": false,
  "cases": [
    {
      "name": "trial-1", "group": "register", "cwd": ".",
      "cache": "warm", "change": "new_leaf",
      "fingerprint_files": ["Check.lean"],
      "commands": {"lean_check": ["lake", "--no-build", "lean", "Check.lean"]}
    }
  ]
}
```

清单放在 Lake 配置旁。复制用例并将名称改为 trial-2 和 trial-3，即可满足默认最少三对样本的要求。只在常规资源控制下运行可信清单。以下示例给耗时比中位数和最大峰值内存比设定预算。

```bash
python -m qatlib.env.incremental_bench spec.json > candidate.json
python -m qatlib.env.build_regression baseline.json candidate.json \
  --phase lean_check --max-time-ratio 1.10 --max-rss-ratio 1.05
```

比值均为候选值除以基线值，示例阈值可以调整。检查 `lake_build` 时可设置 `--max-extra-modules 0`，拒绝日志中不同的 Built 模块数增加。工具记录命令与所选环境参数的摘要，硬件一致性和声明的缓存状态需要另行核实。Linux 下 GNU time 给出的峰值为单进程最大常驻内存，单位 KiB，不包括其他进程的并发用量。短试次可关闭磁盘清点，避免每次遍历完整构建目录。通过、超出预算、不可比的退出码分别为 0、1、2。缺失、失败或条件不一致的试次不会被静默舍弃。

阶段只保留最后 128 KiB 诊断信息。模块统计同步读取完整字节流，按名称摘要去重，不写出模块名。即使 `output_truncated` 为真，仍可在 `stream_complete`、`built_stream.complete` 均为真且字节数相符时核对模块数。单行超过 128 KiB 或不同名称超过 131,072 个时停止计数，不能通过模块预算。旧格式的截断结果仍不可用。失败任务可保留已观察到的进度，但不能通过回归检查。静默模式可能隐藏构建事件，零条报告不能证明没有重编。

<a id="cache-flags"></a>

## 编译缓存的读写与恢复开关

<a id="缓存读写与恢复开关"></a>

两个控制缓存行为的核心开关——`enableArtifactCache`（对应环境变量 `LAKE_ARTIFACT_CACHE`）与 `restoreAllArtifacts`（对应环境变量 `LAKE_RESTORE_ARTIFACTS`）均定义在包级别，具体的 `[[lean_lib]]` 目标中不重复提供这两个字段。在构建过程中，对于参与构建的**每一个包**，Lake 都会独立计算这两个开关的生效值：先读取该包自身的显式配置，若未设置则回退至工作区默认值；而工作区默认值则优先读取环境变量，最后回退至根包的相关字段。两条计算链相互独立且按序求值。

| 正在构建的包 | 配置查找顺序（首个命中有效值的规则生效） |
| --- | --- |
| 根包（Root Package） | 根包显式配置 → 对应环境变量 → Lake 缺省行为 |
| 依赖包（Dependency Package） | 依赖包自身显式配置 → 对应环境变量 → 根包字段配置 → Lake 缺省行为 |

在环境变量的解析上，布尔值支持 `true`、`false`、`1` 或 `0`，空值或无法识别的字符串一律视同未设置。需要特别注意的是：当根包中显式声明了 `restoreAllArtifacts = false` 时，即使外部环境中导出了 `LAKE_RESTORE_ARTIFACTS=1`，也不会强行改变根包自身的设置；但该环境变量却会作为工作区默认值，意外渗透并影响到那些未显式配置该开关的下游依赖。同样，任何依赖包自身若显式指定了该开关，其优先级始终高于外部环境与根包的配置。

在完成上述双重层级解析后，两个开关根据最终求值结果将衍生出九种行为组合。下表详细列出了在模块目标默认支持缓存的前提下，当本地工作树中不存在可直接复用的产物且共享缓存顺利命中时的具体运作逻辑：

| `enableArtifactCache` 最终解析值 | `restoreAllArtifacts` 最终未设置 | `restoreAllArtifacts` 最终为 `false` | `restoreAllArtifacts` 最终为 `true` |
| --- | --- | --- | --- |
| **最终未填**（缓存可读、不可写） | 从共享缓存读取，全量恢复全套本地产物 | 行为同左（只读路径下仍全量恢复产物） | 行为同左，全量恢复全套本地产物 |
| **最终为 `true`**（缓存读写均开放） | 直接从共享缓存取用 `.olean` 等大文件，仅向本地恢复必须落盘的 `.ilean` 等轻量工件 | 行为同左（推荐模式，极大节约磁盘空间） | 无论文件大小，全量恢复全套本地产物到工作树 |
| **最终为 `false`**（缓存不可读写） | 完全回退至工作树本地编译与哈希追踪 | 行为同左（本地构建与追踪） | 行为同左（此时恢复开关不会反向激活已被禁用的共享缓存） |

在可写模式下，如果遇到冷编译（即缓存未命中），Lake 依然会先在本地编译生成相应产物，随后将构建生成的工件自动回写并登记到基于内容寻址的共享缓存池中。关闭全量恢复（即 `restoreAllArtifacts = false`）主要作用于后续命中缓存时的常规复用策略，它并不意味着所有构建产物都可以脱离本地磁盘——对于编辑器交互等必须依赖本地文件的目标（如 `.ilean`），Lake 仍会按需将其拉回本地。另外，如果远程仅命中了打包压缩的 `.ltar` 归档而缺少已解压的可直接解析工件，Lake 会先在当前工作树完成解压再继续后续处理；而在执行需要重新打包或对外发布工件的特定命令时，Lake 也可能会显式触发文件的本地落地恢复。

在缓存存储路径方面，裸 Lake 与 `qatlib` 均遵循 `LAKE_CACHE_DIR` 的三态语义：**设为非空路径**时使用显式共享缓存目录；**未设置**时沿用 Elan 工具链缓存或系统默认缓存；**显式设为空字符串 `""`**时禁用共享缓存并回退至当前工作树的 `.lake/cache`。`qatlib prepare` 与 `qatlib build` 默认将 `LAKE_ARTIFACT_CACHE=true` 注入工作区默认值，同时保持 `LAKE_RESTORE_ARTIFACTS` 未预设，以确保包级显式配置拥有最高解释权。多工作树并行开发的仓库推荐在根包声明 `enableArtifactCache = true` 与 `restoreAllArtifacts = false`。

[包配置](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Config/PackageConfig.lean) · [解析顺序](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Config/Monad.lean) · [工作区与缓存位置](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Config/Workspace.lean) · [模块工件读写](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Build/Module.lean)

<a id="qatlib-module-cache"></a>

### 在论文仓只恢复需要的 Qatlib 模块

先安装项目指定的 Lean 工具链。在空目录中创建示例后，按模块恢复预编译产物，再检查生成的 Lean 文件。

```bash
qatlib init FirstCircuit
qatlib cache get-qatlib -C FirstCircuit --with-mathlib Qatlib.Concepts.Circuit.Reversible.QuantumCircuit.ReversibleCopy.Bennett
qatlib check -C FirstCircuit --no-prepare FirstCircuit.lean
```

已有论文仓可跳过第一步，在仓库根目录省略 `-C FirstCircuit`，将参数替换为该仓导入的一至多个完整模块名。命令要求 `lake-manifest.json` 已锁定官方 Qatlib Git 提交，允许按锁取回缺失的依赖源码。已有上游构件时可以省略 `--with-mathlib`。指定该选项会允许按需构建官方 Mathlib 缓存客户端，并向它请求 Qatlib 模块直接导入的 Mathlib 入口。Physlib、Archive 等其他边界需先准备。仅导入 Qatlib 根模块、指定 facet 或传入源文件名不属于此命令的范围。

已有选定构件时，先通过 Lake 禁止下载和编译的本地检查。需要取件时，只接受指定版本或相同输入树的清单。工具登记完整的哈希映射，由 Lake 沿选定目标拉取构件。缺件时停止，保留错误并允许重复同一条命令。局部成功不会登记整包完成。常规 `qatlib prepare` 和 `qatlib init --prepare` 仍执行通用准备。

#### 按整个项目的导入选择已签名构件

当项目直接锁定官方 Qatlib 的完整 Git SHA，且本地已具备相同的上游 Git 依赖和编译环境时，可以一次性选择项目中全部静态消费者需要的模块。先从可信发行渠道取得验证回执、独立签名、未裁剪的 Lake 映射。另从独立的可信来源取得 Ed25519 公钥，核对指纹，将其放在项目之外。命令使用 OpenSSL 3 验签。缺少任一输入时不要生成替代证据。

```bash
# 在项目根运行，文件名对应本地保存的原始发行文件。
qatlib cache get-qatlib --project-inputs --receipt "$RECEIPT" \
  --signature "$SIGNATURE" --trusted-key "$PUBLIC_KEY" \
  --plan-from "$FULL_MAPPING" --json
```

`--plan-from` 离线核对指定映射，列出直接导入、传递依赖、消费者文件、嵌入位置和摘要。去掉 `--plan-from "$FULL_MAPPING"` 后，工具核对远端完整映射，仅为闭包中缺失的 Qatlib 归档取件。原生内容哈希和签名回执中的 SHA-256 均须匹配。Lake 以禁止编译的模式核验目标，随后比对每个模块的已签名编译输出。已有本地构件仍须通过 Lake 和签名校验。普通整库准备和单独指定模块的命令保持原行为。

范围包括 Git 工作区中全部已追踪及未忽略的 Lean 源文件，包括根、测试、示例与脚本。工具静态读取 Python 顶层的 Lean 字符串以及 `PROBE_SOURCE`、`LEAN_SOURCE` 和同名后缀变量。请把动态生成的消费者和其他语言中的代码先写成可见的 `.lean` 文件。无法解析的探针、忽略的 Lean 文件、聚合导入和依赖漂移会中止准备。项目模式要求 `lakefile.toml` 直接指定 Qatlib，依赖集合与 Qatlib 的上游锁一致。其他包的缓存仍需单独准备。结果中 `complete_revision` 始终为 `false`，全库验收仍应单独执行。

<a id="cache-layout"></a>

## 三类缓存和工作树

| 缓存来源 | 核心数据流与存储拓扑 |
| --- | --- |
| Lake 本地工件缓存 | Lake 先利用构建输入哈希索引工件映射表，再根据内容哈希在全局共享目录中精准定位 `.olean`、IR 等体积庞大的二进制产物。在前文所述的“开放读写且关闭全量恢复”模式下命中缓存时，Lake 无需为每个工作树单独复制这些大文件。这种基于内容寻址的设计具备极佳的通用性，完全不依赖底层的 reflink 特性或跨卷硬链接能力。 |
| `qatlib prepare` 的 R2 云端工件 | 各工作树严格按照清单文件分别检出各自的依赖源码，多棵工作树并发刷新 `QATLIB_PKG_MIRROR` 时按包单飞加锁。对于配置了 R2 远端缓存存储的包，系统按“精确提交哈希 → 兼容的同输入哈希映射 → 拓扑祖先候选”顺序检索，仅将 HTTP 404 判为缺失。校验现有与新下载对象完整性后安装至 `LAKE_CACHE_DIR/artifacts`，并调用 `lake cache add` 登记至 Lake 缓存索引。本地匹配的本机 checkpoint 作为独立的快速恢复来源。 |
| Mathlib 专用生态缓存 | 通过 `lake exe mathlib/cache get` 命令下载并解包 Mathlib 官方维护的专用编译归档。在标准的 Lake 依赖目录布局下，解包后的构建产物位于当前工作树的 `.lake/packages/mathlib/.lake/build/`。压缩归档与解包产物各自占用独立磁盘空间。 |

每棵工作树独占 `.lake/packages`、`.lake/build` 和准备状态。将共享镜像和缓存放在同一信任域内的持久宿主目录。移动旧检出前，参阅[安全回收工作树](worktrees.md#worktree-reclamation)。

<a id="offline-prepare"></a>

### Lake 5 离线准备

将 `QATLIB_PKG_MIRROR` 设为持久宿主目录。在获授权的联网准备窗口，用带同一份依赖锁的新检出运行 `qatlib prepare --profile local --json`，填充镜像下的 `.lake/packages/<name>` 仓库。在本地档位设置 `cache_mode = "local"` 可跳过此窗口中的远端工件恢复。确认镜像持有精确提交及其完整对象历史。

`qatlib prepare --profile local --offline --json` 只使用已安装的工具链、本地 Git 对象源和本地工件。启动 Lake 前会核验每个缺失 Git 依赖的规范仓库身份和精确提交，确认锁定快照的对象可读且提交祖先链完整。Git 在后续完整传输中校验所需的历史对象。锁中的上游 URL 用于标识仓库，传输使用已验证的本地 `file://` URL，支持跨卷。浅仓库、promisor 仓库、重定向及借用对象库的源会被拒绝。显式 `LAKE_PKG_URL_MAP` 只能为锁中的 Git 依赖指定通过验证的本地源。源缺失、缺少锁定提交或所需对象损坏时返回退出码 `69`。

Lake 在工作树锁内物化每树私有的依赖。`qatlib` 逐一核对物化后的 HEAD，并逐字节核对清单。已有精确检出和本地 path 依赖可继续使用。已有内容的不完整检出或错锁检出留待检查后再试。仅加载可信的 Lake 项目配置。若配置可启动任意外部进程，请用宿主层的网络隔离约束这些进程。

将 `LAKE_CACHE_DIR` 设为绝对缓存路径，并在根 `lakefile.toml` 中设置 `enableArtifactCache = true` 和 `restoreAllArtifacts = false`。检查依赖各自的设置及 `LAKE_RESTORE_ARTIFACTS` 有无覆盖。离线模式仍可使用本地 checkpoint 和已有工件。读取 [Orca 回执](worktrees.md)后，对实际目标执行 `--no-build` 验证。

<a id="github-acceleration"></a>

## GitHub 受限网络加速

优先配置受控网络代理；仅需匿名加速公开 Lean 依赖时，按[受控网络代理与可选公开 Lean Git 镜像](install.md#network-proxy)启用限定范围的镜像前缀。

<a id="windows"></a>

## Windows 跨卷和长路径

在典型的 Windows 部署场景中，开发者常将缓存目录设在系统盘（如 `C:\lake-cache`），而将实际的工作树置于数据盘（如 `D:\work\project`）。由于 Windows NTFS 文件系统的限制，硬链接（Hard Link）只能在同一个磁盘分区卷内创建；一旦尝试跨卷建立硬链接，底层便会触发类似于 POSIX 语义下的 `EXDEV` 错误（其具体的 Windows 错误码与错误信息因调用层而异）。不过，缓存与工作树跨盘部署本身完全属于合法且受支持的使用方式，关键在于理解不同构建阶段的处理机制：

| 具体操作阶段 | 跨卷分盘时的底层行为与应对机制 |
| --- | --- |
| Lake 直接读取共享工件 | Lake 会直接从缓存卷读取目标工件文件，整个过程根本不涉及跨卷硬链接的创建，因此跨卷分盘对此无任何负面影响。 |
| Lake 落地工件或回写缓存 | 在恢复缺失的 `.ilean` 文件或执行全量恢复时，Lake 会优先尝试创建硬链接；若因跨卷导致硬链接失败，系统会自动平滑降级为将文件完整复制至工作树中。当把新编译完成的输出登记至共享缓存时，即使无法建立硬链接，也可以直接将工件字节流写入缓存；需要注意的是，如果开启了全量恢复模式，该降级复制操作将实质性消耗工作树所在卷的磁盘配额。 |
| `prepare` 安装 R2 云端工件 | 虽然工件哈希映射下载的临时状态可以存放在工作树中，但二进制工件的下载与安装暂存目录始终位于 `LAKE_CACHE_DIR` 内部。校验通过后的暂存文件在 POSIX 上以无覆盖 `os.link` 原子发布至 `artifacts/`，在 **Windows 上以同卷原子 `rename` 发布**（与 Lake 恢复 `.ilean` 时的跨卷硬链→复制回退不同）。**该发布步骤同样没有跨卷复制回退**，因此切勿将 `artifacts/` 软链接或重定向到其他磁盘卷，必须保证整个 `LAKE_CACHE_DIR` 位于同一个本地可写 NTFS 卷中。 |

针对 Windows 平台下深层目录嵌套导致的超长路径问题，首要建议是尽量将工作区与缓存目录置于较短的磁盘根路径下。需要明确区分两套长路径机制的边界：Git for Windows 提供的 `core.longpaths=true` 配置仅能解除 Git 自身操作的路径长度限制；而若要让操作系统的 Win32 API 彻底放开传统 260 字符的 `MAX_PATH` 上限，除了必须在系统注册表中启用 `LongPathsEnabled` 之外，可执行程序自身还必须在其清单（manifest）中显式声明 `longPathAware`。因此对于 Lake、Python、外部归档解压工具以及系统回收站，均需分别确认其长路径兼容性。另外请注意，启用长路径支持并不能打破“NTFS 无法跨卷建立硬链接”的物理限制。

[Lake 保存与恢复实现](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Build/Common.lean) · [Windows 硬链接](https://learn.microsoft.com/en-us/windows/win32/fileio/hard-links-and-junctions) · [Win32 路径上限](https://learn.microsoft.com/en-us/windows/win32/fileio/maximum-file-path-limitation) · [Git for Windows](https://gitforwindows.org/git-cannot-create-a-file-or-directory-with-a-long-path.html)

首次克隆包含深层路径的仓库时，可使用 `git clone --config core.longpaths=true <URL>`，使长路径配置从初始检出起生效并由同仓关联工作树（linked worktree）自动继承。Python 依赖安装同样存在跨盘行为：若 `uv` 缓存位于 `C:` 盘而目标虚拟环境位于 `D:` 盘，`uv` 会在无法创建跨盘硬链接时自动改用文件复制——安装成功后仍可能打印硬链接降级提示，复制产生的文件占用虚拟环境所在盘的空间。

围绕行尾符、缓存复用与多工作树协作，Windows 环境下还需注意以下机制：

- **Lake 与 Mathlib 的 `CRLF → LF` 行尾归一化**：排查缓存未命中时，可先用 `git ls-files --eol` 对照暂存区索引、工作树行尾与 `.gitattributes` 规则。即使 `core.autocrlf=true` 将索引中的 LF 检出为工作树中的 CRLF，Lean 4.35 的 Lake 也会在 `Module.recFetchInput → Hash.ofText` 路径上调用 `crlfToLf`，以归一化后的源码文本哈希参与 `depHash` 计算；Mathlib 的 `Cache/Hashing.lean` 在计算下载缓存键前同样先执行 `crlfToLf`。因此，只要 Git 版本与对象、目标平台、依赖锁及编译参数一致，LF 与 CRLF 检出即可共享同一套 R2 清单与 Lake 模块缓存键——缓存查找应直接沿用 Git 对象哈希与 Lake 原生键，无需针对检出文件的原始字节额外加锁。此外，根仓库的 `.gitattributes` 仅约束根仓库自身文件，各 Lake Git 依赖均按其自有属性独立检出；在 Windows 上通过 Lake 物化锁定的 Git 依赖时，工具会为该子进程注入 `core.autocrlf=input`，使新检出的依赖保留上游存储行尾（显式声明的上游属性依然生效），同时既有 CRLF 检出仍按归一化内容判定是否存在本地改动。
- **原生缓存复用与跨盘复制回退**。在 Windows 原生 Lean `4.35.0` 的单模块实测中，同一模块的 LF 与 CRLF 源码生成相同的 `depHash`，CRLF 工作树命中缓存并报告 `Reused`。从 `C:` 盘共享缓存向 `D:` 盘工作树恢复 `.ilean` 文件时，Lake 记录了硬链接失败码 `4037`，随后复制文件并正常退出。磁盘与内存实测数据见[资源占用与跨盘布局](install.md#resource-footprint)。
- **并发 `prepare` 文件锁与缓存复用**。在 Windows 上，多棵工作树使用同一共享缓存时，通过缓存目录内的 `.fetch.lock` 串行执行准备阶段。各工作树内的增量编译仍可并发执行。在每棵工作树中运行 `prepare`，为该工作树恢复构件。估算会接受干净且与锁定版本一致的依赖检出中的旧时间戳构件，并检查根项目构件的时间戳是否早于源码或配置。Lake 在使用构件时按 `depHash` 校验输入和构件。

[Lake 4.35 模块输入](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Build/Module.lean) · [Lake 4.35 文本哈希](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Build/Trace.lean) · [Mathlib 4.35 缓存哈希](https://github.com/leanprover-community/mathlib4/blob/56a005855ea17e0b0958f73ec801ae140b0a1679/Cache/Hashing.lean)

在 Windows 环境下，受管构建以及伴随编译任务的缓存准备流程均依托原生 Lake 运行，并借助 Windows Job Object 统一对整组进程施加 CPU 与内存的刚性约束。若共享项目配置声明了 POSIX 专用重型模块规则，在 Windows 宿主上请在个人配置中显式设置 `heavy_patterns = []`，并通过 `qatlib doctor --json` 验证生效。关于 Job Object 的进程树初始化与生命周期清理机制，请详见 [Runner 进程隔离](runner.md#windows-job-object)。

<a id="note-concurrency"></a>

## 多工作树与并行预算

在并发执行构建时，`qatlib` 会综合换算并以 `jobs × lean_threads` 得到的总核心数与声明的内存预算，向**当前解析到的构建池账本**申请调度租约。举例来说，若同时有两个构建任务各自申请配置为 4 进程与 4 线程，则账本中记录的总申请量将达到 32 个 CPU 配额。需要注意的是，账本按真实路径隔离（而非自动跨越所有 UID 或不同的 `XDG_CACHE_HOME`）：只有解析到同一 `ledger.lock` 的受管任务才共享该软件账本；而在操作系统底层，实际的 CPU 配额、内存硬上限及超时强杀则交由各平台原生后端分别执行。同机混部开发与 Runner 时的账本拆分陷阱与内核预算设计详见[跨工作树资源治理与同机复用](resource-governance.md)。

调整任务的资源配额前，可先通过 `qatlib doctor --json` 核对宿主隔离能力层级、当前共享池占用与估算范围。在操作系统差异层面：Linux 依托 cgroup v2 与编译器包装层支持重型模块专用槽位与硬限额；Windows 依托 Job Object 执行聚合限额；macOS 在操作系统层面缺乏等价的进程组聚合内存硬上限，有严格硬隔离要求的重构建应转交受管 Linux 算力节点执行。

[Runner 与进程排障](runner.md)

<a id="configuration"></a>

## 配置优先级与 `qatlib.toml` 多层继承

在没有任何显式配置的前提下，`qatlib` 会自动计算基础资源池：
- **内存池（Memory Pool）**：取“扣除宿主系统预留后的可用内存”与“最严格的可见 cgroup 限制配额”两者的较小值，按 MiB 向下取整（宿主预留量取 2 GiB 与物理总内存 10% 两者中的较大值）。
- **CPU 池（CPU Pool）**：综合物理逻辑核心数、CPU 亲和性、`cpuset` 与 cgroup CPU 配额，取四者交集。

默认调度策略下，单次构建上限为 8 核（资源充裕时保留至少 2 核给前台）、16 GiB 内存、单 Lean 进程最多 2 线程（单核环境回退为 1）。随时可运行 `qatlib doctor --json` 查看未覆盖默认值、当前生效值、`inheritance` 继承链路与各字段来源。

### 显式 N 层 TOML 配置继承（`qatlib.toml`）

面向多层级 Lean 4 依赖拓扑，项目可在根目录提交 `qatlib.toml`，通过 `extends` 显式声明内置只读预设与锁定依赖导出的配置边（按有向无环图展开，**绝不自动向上爬目录寻找隐式文件**）：

```toml
schema = 1
extends = ["builtin:qatlib", "repo:UpstreamPkg#qatlib-export.toml"]

# 使用 lakefile.lean 的仓库可在此显式声明元数据（doctor 不执行 lakefile.lean）
[project]
package = "MyProject"
source_roots = ["MyLib"]
targets = ["MyLib"]

[packages.PublicLib]
repository = "https://github.com/example/public-lib"
cache_scope = "example/public-lib"
provider = "lake"

[profiles.edit]
jobs = 1
lean_threads = 2
cache_mode = "restore"

[profiles.ci]
lake_options = ["-KCI"]
build_targets = ["MyLib", "MyLibTests"]
```

- `builtin:qatlib` 是随工具版本化的**只读、无写凭据**公开预设，其他任意仓库均可通过 `[packages.*]` 覆盖或省略它。
- `repo:<pkg>#<path>` 仅从 `lake-manifest.json` 锁定的精确 Git 修订（经本地对象库 `git show <rev>:<path>`）读取普通配置文件；上游层只能导出缓存元数据、镜像提示与可复用构建档位模板，**绝不能向下注入凭据、执行钩子或宿主算力上限**；循环引用、错锁或未消歧的冲突都会显式报错。

下列配置层级严格按优先级**从低到高**合并，可在 `qatlib doctor --json` 的 `config` 块中核对每一项的来源路径：

| 优先级（由低至高） | 配置来源层级 | 核心职责与解析机制 |
| :---: | --- | --- |
| 1（最低） | 默认值与项目推导 | 基于宿主硬件与 cgroup 环境探测的保守默认值；从 `lakefile.toml`（或 `qatlib.toml` 的 `[project]` 块）解析主库根、测试根与 `srcDir`，遵循[架构决策记录](adr/README.md)。 |
| 2 | Runner 兼容配置 | 由环境变量 `QATLIB_RUNNER_CONFIG` 显式指向的外部 Runner 实例配置。 |
| 3 | 个人本机设置 | 先读取 `~/.qatlib/env.toml`；设置 `QATLIB_HOME` 后，再读取 `$QATLIB_HOME/env.toml` 覆盖同名键。 |
| 4 | 项目共享策略与显式继承 | 展开根仓 `qatlib.toml`（兼容回退 `qatlib-env.toml` 与 `pyproject.toml` `[tool.qatlib-env]`）及其 `extends` 声明的只读父层。 |
| 5 | 工作树本地覆盖 | 单个工作树根目录下的 `.qatlib-env.local.toml`（次级工作树未自建时只读继承主检出同名文件）。 |
| 6 | 环境变量覆盖 | 如 `QATLIB_POOL_BUDGET_MIB`、`QATLIB_POOL_CPU`、`QATLIB_JOBS`、`QATLIB_PROFILE` 等；线程优先级为 `QATLIB_LEAN_THREADS` 高于 `LEAN_NUM_THREADS`。 |
| 7（最高） | 单次命令行参数 | 运行时即时传入的 CLI 参数（如 `--profile ci`、`--wait-admission 600`、`--allow-local-heavy`）。 |

若项目希望统一限制本地冷编译与反向波及上限，可在 `qatlib.toml` 提交如下硬件无关约束：

```toml
[budget]
max_cold_modules = 15
max_reverse_modules = 15
require_explicit_local_heavy = true
```

- 将上限设为 `0` 表示禁止本地触发对应类别冷编；调试时可用 `QATLIB_MAX_COLD_MODULES` 与 `QATLIB_MAX_REVERSE_MODULES` 临时覆盖。未知键或类型错误会在启动阶段立即报错。
- `--allow-local-heavy` 仅对当前调用生效，且依然无条件服从共享池物理容量、cgroup / Job Object 硬限额与租约超时。

<a id="local-paths"></a>

## 本机数据目录

`qatlib doctor --json` 的 `config.paths` 展示本机生效的绝对路径，属纯只读检查。下表以 `${QATLIB_HOME:-~/.qatlib}` 表示工具根目录：

| 数据分类 | 默认落盘位置 | 路径覆盖与多环境兼容规则 |
| --- | --- | --- |
| 个人配置文件 | `~/.qatlib/env.toml` | `$QATLIB_HOME/env.toml` 可逐字段覆盖默认文件。 |
| R2 凭据文件 | `${QATLIB_HOME:-~/.qatlib}/secrets` | 环境变量 `QATLIB_R2_KEY_FILE` 优先级最高；未迁移时兼容读取旧位置。 |
| 构建池状态与租约账本 | `${QATLIB_HOME:-~/.qatlib}/state/pool/ledger.json` 与 `ledger.lock` | 显式设置 `XDG_STATE_HOME` / `XDG_CACHE_HOME` 或存在旧 `~/.cache/qatlib-env/pool` 时会切换到对应目录；即使同 UID，若不同调用方设置了不同的 `XDG_CACHE_HOME`，也会各自解析到独立账本，详见[跨工作树资源治理与同机复用](resource-governance.md)。 |
| 跨工作树重复度采样回执 | `${QATLIB_HOME:-~/.qatlib}/state/package-measurement.json` | 由 `python -m qatlib.env.inventory scan --exact --measure` 原子写出（上限 64 KiB、TTL 24 小时），供 `qatlib doctor --json` 在 `resource_summary.package_measurement` 中亚秒级只读消费。 |
| 工作树准备回执 | `<worktree>/.lake/qatlib/prepare-receipt.json` | 不含任何凭据，按工具链、manifest 与配置指纹原子更新，供后续 `build` / `check` / `doctor` 复验。 |
| Lake 工件与本地检查点 | `LAKE_CACHE_DIR` 及其 `checkpoints/` 子目录 | 遵循 `LAKE_CACHE_DIR` 三态语义（非空指定 / 未设默认 / 空串禁用共享缓存）。 |

同一信任域与同一调度域内并发触发的受管构建，应通过一致的环境路径共用同一套账本与锁文件（不同 UID 或不同 cgroup 域则先在内核层拆清硬件预算）；归档或迁移账本目录前请先排空在途任务。
