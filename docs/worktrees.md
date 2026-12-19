# 第二棵工作树：在 Lean 仓库里完成一次修改

<a id="在-lean-仓库里打开第二棵工作树"></a>

本页以一个已锁定 `qatlib-tools` 版本的 **Lean 项目**仓库为前提，且当前终端或执行宿主已安装单一 `qatlib` CLI（工具本身的快速验证见[五分钟验证](quickstart.md)）。下文围绕同一个示例走完一次完整修改：当 `lakefile.toml` 将 `srcDir` 设为 `"src"` 时，源文件 `src/MyLib/Facts.lean` 对应的模块名为 `MyLib.Facts`。由于包名、库目标名与模块命名空间在 Lake 中彼此独立，实际操作时请替换为你的真实路径与模块名（字段规则见[`lakefile.toml` 怎么读](build.md#lakefile)）。

<!-- diagram:orca-workflow -->

无论是在独立终端用 `git worktree add` 新开工作树，还是在 **Orca** 等编排宿主中由宿主创建工作区，**每棵工作树都独占私有的 `.lake/packages`、`.lake/build` 与调用临时目录**，同时跨树安全共享全局 Lean 工具链、`QATLIB_PKG_MIRROR` 包镜像与 `LAKE_CACHE_DIR` 内容寻址缓存。切勿通过目录复制或 `sharedDirectories` 跨树共享可变 `.lake`（空间规划见[资源占用与跨盘布局](install.md#resource-footprint)，Windows 跨卷回退见[Windows 跨卷和长路径](build.md#windows)）。

## 1. 创建工作树（独立终端或 Orca 自动钩子）

### 方式 A：独立终端使用原生 `git worktree`

在主检出根目录执行：

```bash
git worktree add -b fix/facts-note ../mylib-facts-check
cd ../mylib-facts-check
```

若 Windows 上系统 `LongPathsEnabled=0` 且路径较深，先按[安装指南](install.md#windows-powershell)设置仓库级 `git config --local core.longpaths true`。

### 大仓排队与稀疏检出

只读任务优先复用合适的已有工作树。按宿主存储卷给重检出排队，每卷一次执行一个。单独记录检出排队时间，Git 写完工作树后再开始计入 setup 超时。存储卷负载已满时，把冷依赖物化和缓存预热也放进同一条 I/O 队列。

任务只需要少数目录时，在**首次 checkout 之前**启用 Git cone 稀疏检出。从主检出选定任务所需的 Lean 源码、本地 path 依赖和脚本目录。

```bash
git worktree add --no-checkout -b fix/sparse-facts ../mylib-sparse
git -C ../mylib-sparse sparse-checkout init --cone
git -C ../mylib-sparse sparse-checkout set src tests
git -C ../mylib-sparse checkout fix/sparse-facts
```

Cone 模式纳入所选目录的整棵子树、其各级祖先目录的直属文件，以及仓库根目录的直属文件。源码和大数据混放在所选目录时，两者都会纳入。全量检出后再启用稀疏，首次全量写盘的成本已经发生。若宿主无法在填充新树前启用稀疏，可采用宿主支持的入口，或先用 Git 建稀疏树再接入宿主。

### 方式 B：在 Orca 中经 `orca.yaml` 自动准备

在获授权的准备窗口安装锁定工具链，并将依赖的精确提交预热到持久的 `QATLIB_PKG_MIRROR`。给 setup shell 提供镜像路径和绝对的 `LAKE_CACHE_DIR` 路径。在项目根的 `qatlib.toml` 中设置钩子策略。

```toml
schema = 1

[prepare.hook]
profile = "edit"
offline = true

[profiles.edit]
cache_mode = "local"
```

```yaml
setupAgentStartupPolicy: wait-for-setup
scripts:
  setup: |
    set -eu
    exec qatlib prepare --hook -C "${ORCA_WORKTREE_PATH:-$PWD}" --json
```

- 宿主已将当前目录设为项目根时，直接运行 `qatlib prepare --hook`。示例由 setup 脚本把宿主路径传给 `-C`（同 `--project`）。
- 标准 Git linked worktree 可以从验证过的主检出读取依赖对象。裸仓承载、独立 Git 管理目录或容器挂载可用 `--from DIR` 指定本地来源，它优先于 `QATLIB_SOURCE_ROOT`。相对来源按目标项目解析。
- 档位按 `--profile`、`QATLIB_PROFILE`、当前钩子档位和根配置 `[defaults].profile` 的次序选取。`[prepare.hook]` 与 `[defaults]` 由根项目设置。离线准备与 `--install-toolchain` 冲突时返回 `2`。
- 从 JSON 结果的 `receipt` 路径读取无凭据回执。通常路径是 `.lake/qatlib/prepare-receipt.json`。等待工作树锁超时时，本次调用另写回执，让持锁调用继续独立完成。
- 退出码 `0` 也可能伴随 `status: "deferred"`。检查 `ready_for.locked_dependencies` 和 `ready_for.warm_cache`。锁定依赖就绪后，沿用同一档位的构建输入和缓存路径，对具体目标运行 `lake --no-build build MyLib.Facts` 等验证。超出钩子预算的准备工作可进入独立队列。预算由 `QATLIB_HOOK_TIMEOUT` 设置，默认 90 秒。

## 2. 进入新树，先做只读诊断

```bash
qatlib doctor --json
```

`doctor` 全程纯本地只读，**不访问网络、不启动 Lake 编译，也不会触发 Elan 隐式下载**：
- 若 `lean-toolchain` 锁定版本缺失或不完整，直接以退出码 **`78`**（`toolchain_missing`）快退并提示显式安装命令；
- 否则返回工具链状态、依赖检出与本地镜像匹配、`qatlib.toml` 多层继承来源、共享池状态、宿主隔离能力等级、`prepare_receipt` 新鲜度、`resource_summary`（卷水位、池预算、`lake_reuse` 开关与可选重复度采样），以及本地 `LAKE_CACHE_DIR` 与卷关系（`hardlink_eligible` 表示同卷可硬链接，`copy_fallback` 表示跨卷复制；详见[跨工作树资源治理与同机复用](resource-governance.md)）。

如果 Lake 报 **“No server olean generated. Ensure the module system is enabled.”**，请检查报告中的 `missing_server_olean_descriptor`、`missing_local_server_olean` 或 `missing_cache_server_olean`：启用 `module` 系统的源码需要配套 `.olean.server`，旧式非 `module` 源码可只有基础 `.olean`。

## 3. 按锁准备依赖与共享缓存

在工作树根目录执行（若尚未安装锁定工具链，且已获授权，可显式追加 `--install-toolchain`）：

```bash
qatlib prepare --json
```

- `prepare` 向 `stderr` 输出 `QATLIB_PHASE` JSON 进度，按 `lake-manifest.json` 物化依赖（多棵并发工作树对 `QATLIB_PKG_MIRROR` 按包加单飞锁，不互相踩踏）、恢复已配置的共享缓存，并校验根项目传递导入闭包内的冷模块数（不把依赖包里未导入的测试文件计入冷模块）。
- `--hook` 会写准备回执。`--offline` 从验证过的本地源物化缺失的 Git 依赖，并复用本地工件。缺少锁定提交或对象库断链时返回退出码 `69`。参阅 [Lake 5 离线准备](build.md#offline-prepare)。

## 4. 受管构建这一个模块

```bash
qatlib build MyLib.Facts --wait-admission 300
```

`qatlib build` 会先读取 `.lake/qatlib/prepare-receipt.json` 并立即拒绝被重定向的不安全回执（`status == "unsafe"`）；随后按参数运行 `prepare`（或传入 `--no-prepare` 时直接核验锁定依赖已物化），再检查资源预算并向本机共享算力池申请租约（若池满返回退出码 `75`、`retryable: true`，传入 `--wait-admission SECONDS` 可在截止时间内排队等待），最后在宿主原语约束下（Linux cgroup v2 / Windows Job Object）调用 Lake 构建 `MyLib.Facts` 及其前置依赖。命中共享缓存且启用 `enableArtifactCache = true` 与 `restoreAllArtifacts = false` 时，大体积 `.olean` 留在 `LAKE_CACHE_DIR` 直接读取，无需逐树复制（开关组合见[缓存读写与恢复开关](build.md#cache-flags)）。

## 5. 改一处，再用现成产物快速检查单文件或模块

打开 `src/MyLib/Facts.lean`，修改一行文档注释（不增删 `import`），然后直接以无编译模式检查该文件：

```bash
qatlib check src/MyLib/Facts.lean --no-prepare
```

- `qatlib check FILE.lean --no-prepare` 在受管池内执行 `lake --no-build lean FILE.lean`，可在 `--` 后透传语义 Lean 选项（如 `-- -DwarningAsError=true`）。若依赖未就绪，立即返回退出码 `69` 而不是静默触发全库重编。
- 若希望一并运行目标模块构建与范围静态检查（EnvLint），可执行：

```bash
qatlib check --module MyLib.Facts
```

切勿直接调用裸 `lean` 二进制，也不要仅凭扫描 `.lake/build` 是否有 `.olean` 判断缓存是否就绪——Lake 5 内容寻址缓存将大部分工件托管在 `LAKE_CACHE_DIR` 中，是否免重编始终以 `lake --no-build` 为准（见[增量编译与单文件检查](build.md#incremental-build)）。

<a id="worktree-reclamation"></a>

## 6. 安全回收工作树

保留 `fix/facts-note` 供下一篇发起 PR。其他工作树须同时满足以下六项条件才可批准回收。证据缺失或冲突时保留候选。

1. **身份与意图。** 将获准路径与规范绝对路径、文件系统身份、Git common-dir 和登记项、HEAD、分支以及适用的宿主工作树 ID 绑定。只从 `git worktree list --porcelain -z` 或明确范围收集候选。保护主检出、固定或预留的工作树、开放 PR、活跃任务、挂载点和登记或重定向不明的路径。
2. **无人占用。** 核对宿主会话、终端和排队任务，并检查工作树及其 Git 管理目录是否被进程占用。Linux 从 `/proc` 检查工作目录、根目录、打开的文件描述符和内存映射，其他平台使用等效证据。须能检查全部相关进程，在维护窗口停止派工与写入，并在移动前复扫。
3. **无 `qatlib` 租约。** 使用 `qatlib doctor --json` 并核对相关工作者实际使用的池账本，包括 `QATLIB_HOME/state/pool` 及适用的 XDG 或旧版路径。把 owner、进程身份和后代进程关联到候选。调用者可能从其他目录传入 `--project`。同步核对运行中的准备任务及相关锁。
4. **Git 与工作区干净。** 在禁用 optional locks、fsmonitor 和 lazy fetch 的环境中读取 NUL 分隔的 `git status --porcelain=v1 -z --untracked-files=all --ignore-submodules=none`。检查共用 stash、未完成的 Git 操作、索引标记、受忽略的用户文件、子模块和嵌套仓库。对 skip-worktree 或 assume-unchanged 项转人工复核，除非能证明内容安全。双向检查 Git 对象借用关系，在相关外部仓库和工作者环境中核对 `objects/info/alternates` 与 `GIT_ALTERNATE_OBJECT_DIRECTORIES`，以对象目录为基准解析相对路径。仍有活跃借用者的对象库及其工作树必须保留。
5. **提交可取回。** 核验实际远端引用和关联 PR 状态。用已核实的远端基准 SHA 证明祖先关系。对于 squash 或 rebase 合并，核对原 PR 的精确头提交、实际合入内容及所需提交可取回的引用。查清游离 HEAD、本地引用和工作树 reflog 中是否含仅存于本地的历史，继续前保全必要引用。
6. **冻结 dry-run 清单并留存执行证据。** 记录获准的精确路径、Git 登记项、提交证据、预计占用量和要执行的命令。持维护锁重新核对冻结清单。独立工作树只按获准路径移入系统回收站，例如使用 `trash-put`，并验证每条回收记录及其对应实体。将 `git worktree prune --dry-run --verbose --expire=now` 的完整计划与已成功移动目录的获准 Git 登记项逐项比对。集合完全一致才可在同一维护窗口执行 prune，随后复核剩余登记项与引用。移入同卷回收站后，卷可用空间可能暂时不变。

常规 `git worktree remove` 和宿主删除命令可能绕过回收站。Orca 托管工作树须先与宿主完成交接并确认受支持的回收站路径。无法确认时保留登记和检出目录。把共享镜像与 `LAKE_CACHE_DIR` 留在单棵工作树的清理范围之外。

## 做完时你手里有什么

至此，你已在分支 `fix/facts-note` 的独立工作树中完成了诊断、准备、单模块构建与 `--no-build` 单文件验证。下一步请阅读[第一张草稿](pull-requests.md)将分支推送并提交 PR；关于多层 `qatlib.toml` 配置继承、九种 Lake 缓存开关组合与 Windows 跨卷细节，请参阅[编译缓存、构建环境与资源控制](build.md)。
