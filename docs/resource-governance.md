# 跨工作树资源治理与同机复用

当一台机器同时运行十几棵 Lean 4 工作树，或同时承担交互开发与自托管 Runner 时，磁盘、内存和 I/O 的瓶颈往往并不来自业务代码本身。本页结合 Lean 4.35 与 Lake 5 的实测证据，说明多工作树空间膨胀的真正来源、为什么外部只读 `--packages` 不能替代原生缓存、如何用亚秒级只读观测替代全盘扫描，以及同机混部开发与 CI 时的共享边界和内核限额配置。

基础缓存开关、九种恢复组合与 `qatlib.toml` 继承见[编译缓存、构建环境与资源控制](build.md)；无 `sudo` 自托管 Runner 运维见[自托管 Runner](runner.md)。

## 1. 多工作树磁盘膨胀从哪里来

在多 Agent 并行工作树实测中，14 棵并发工作树在活动期间可迅速占用 65–68 GiB，但逐层拆解后发现：**超过 95% 的占用并非增量编译产物，而是每棵工作树各自铺开的锁定依赖实体副本**。

- 典型单棵活跃工作树总计约 **5.7 GiB**，其中工作树自身的 `.lake/build` 仅约 **164 MiB**，而 `.lake/packages` 占约 **4.4 GiB**；抽检多个依赖 `.olean` 文件的硬链接计数为 `nlink=1`（完全独立的物理副本）。
- 另一条被低估的内存与编译耗时来源是过宽的公开导入：在 Lean 4.35 `module` 体系中，将基础模块中多余的 `public import Mathlib.Tactic` 收窄为私有 `import`，在一次 72 个基础模块的实测批次中，直接让 474 个下游模块不再公开传递依赖 `Mathlib.Tactic`，核心根集合的 Mathlib 公开节点数下降 **35.94%**（从 208,338 降至 133,452）；单个典型上层模块（`UniformCosts`）的 Mathlib 可达模块数从 2,807 降至 778。

因此在多工作树场景下，治理需要三条腿并行：**缩小公开导入面**、**优先启用原生 Lake 5 内容寻址缓存**、**用有界只读观测与内核级 cgroup 上限防止资源踩踏**。

## 2. 为什么不共享只读 `--packages`，而优先原生 Lake 5 缓存

直觉上很容易想到把锁定的 `.lake/packages` 放到公共只读目录，让多棵工作树直接复用。但针对 Lean 4.35.0 / Lake 5.0.0 的源码审查与 `strace` 系统调用实测证明，这条路在冷构建与缓存命中后的首次恢复阶段都会失败：

- 仅当依赖构建树**已经全部本地热就绪**时，外部只读 `--packages` 才能通过热构建；
- 在**冷构建**或**共享缓存命中后的首次恢复**阶段，Lake 仍会尝试在依赖包的 `.lake/build/` 下创建目录并写入 `Dep.trace`、`.ilean` 与 `.ilean.hash`，面对只读依赖目录直接触发 `EACCES` 失败。

因此，遵循 [ADR 0002](adr/0002-lake-cache-and-source-promotion.md)，每棵工作树仍应保留私有可写的 `.lake/packages` 与 `.lake/build`，而把大体积 `.olean` 等内容寻址工件集中托管在共享 `LAKE_CACHE_DIR` 中，并在根包 `lakefile.toml` 中设置：

```toml
enableArtifactCache = true
restoreAllArtifacts = false
```

### 2.1 原生 Lake 5 与可选不可变锁定依赖池（Wave 3）实测对比（Linux XFS，80 样本）

使用仓库自带脚本 `scripts/benchmark_native_cache.py`，在 Linux x86_64 / XFS（reflink 开启）、Lean 4.35.0（Lake 5.0.0）上构建 4 个依赖模块（共 1,024 条定义），分别在 **1、2、8、14 棵**全新独立工作树上对比 4 种模式各跑 5 轮（共 **80 个样本**，80/80 全部通过恢复、导入检查、`lake --no-build --rehash` 与构建；下表摘录 1、8 与 14 棵工作树规模对比）：

| 工作树数 | 模式设置 | 私有 `packages` 逻辑量 (MiB) | 总逻辑量 (MiB) | FIEMAP 唯一物理 Extent (MiB) | 共享 Reflink Extent (MiB) | 相对私有解包物理节省 | 恢复 P50 / P95 (秒) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `private_unpack`（关闭缓存） | 1.51 | 1.52 | 1.46 | 0.00 | 基线 | 0.58 / 0.84 |
| 1 | `shared_restore`（原生缓存 · 恢复开） | 1.50 | 2.95 | 1.48 | 0.00 | — | 1.08 / 1.26 |
| 1 | `shared_direct`（原生缓存 · 恢复关） | 0.22 | 1.67 | 1.48 | 0.00 | — | 1.26 / 1.95 |
| 1 | `locked_pool`（不可变依赖池 · XFS CoW） | 1.50 | 1.51 | 1.47 | 2.92 | — | 2.41 / 3.75 |
| 8 | `private_unpack`（关闭缓存） | 12.09 | 12.15 | 11.72 | 0.00 | 基线 | 0.67 / 1.17 |
| 8 | `shared_restore`（原生缓存 · 恢复开） | 11.99 | 13.47 | 1.48 | 0.00 | **−87.4%** | 3.46 / 4.54 |
| 8 | `shared_direct`（原生缓存 · 恢复关） | **1.73** | 3.18 | 1.48 | 0.00 | **−87.4%** | 5.90 / 6.56 |
| 8 | `locked_pool`（不可变依赖池 · XFS CoW） | 11.99 | 12.04 | **1.50** | 13.15 | **−87.2%** | 20.90 / 32.81 |
| **14** | `private_unpack`（关闭缓存） | 21.16 | 21.26 | **20.51** | 0.00 | 基线 | 1.32 / 1.70 |
| **14** | `shared_restore`（原生缓存 · 恢复开） | 20.99 | 22.49 | **1.48** | 0.00 | **−92.8%** | 6.73 / 7.11 |
| **14** | `shared_direct`（原生缓存 · 恢复关） | **3.02** | 4.48 | **1.48** | 0.00 | **−92.8%** | 10.80 / 16.00 |
| **14** | `locked_pool`（不可变依赖池 · XFS CoW） | 20.98 | 21.07 | **1.52** | **21.91** | **−92.6%** | 30.23 / 48.03 |

- **14 棵并发工作树（对应典型多 Agent 宿主机规模）**：
  - 同 UID、同信任域下优先使用原生缓存 `shared_direct`（`LAKE_ARTIFACT_CACHE=true` + `LAKE_RESTORE_ARTIFACTS=false`）：唯一物理 extent 降低 **92.8%**（20.51 → 1.48 MiB），且私有 `.lake/packages` 逻辑量降低 **85.7%**（21.16 → 3.02 MiB），依赖 `.olean` 留在共享缓存直接解析，恢复耗时也更短。
  - 需要**跨 UID 只读消费**或要求各树直接持有 CoW 物化私有 `.lake/build` 时，可选启用 `locked_pool`：在 XFS 上通过 `FICLONE` 将唯一物理 extent 同样压到 **1.52 MiB（−92.6%，共享 21.91 MiB reflink extent）**，同时每棵工作树保有完全独立的私有可写 `.lake/build`（`nlink=1`、零软链、零跨 UID 硬链）；恢复时间更长是因为消费者首次物化后会额外执行 `lake --no-build --no-cache --rehash` 独立核验。
- **统计口径说明**：容量列取 5 次样本中位数；物理空间通过 XFS `FIEMAP` 按唯一物理 extent 精确统计，避免对硬链接或 CoW reflink 重复计费；不可将 `du` 逻辑值或各目录简单相加等同于卷物理占用。

可在本机用同版本 Lake 复现上述基准（`FRESH_WORK_DIR` 指向尚不存在的目录，`READONLY_PROJECT` 指向本地只读目标工程）：

```bash
uv run --locked python scripts/benchmark_native_cache.py \
  --lake "$LEAN_435_BIN/lake" \
  --work "$FRESH_WORK_DIR" \
  --output "$RESULT_JSON" \
  --oq "$READONLY_PROJECT" \
  --qatlib .venv/bin/qatlib \
  --sizes 1 2 8 14 \
  --repeats 5
```

### 2.2 可选不可变锁定依赖池（`QATLIB_LOCKED_PACKAGE_POOL`）

当同一台机器需要**跨 UID 只读复用**已编译的锁定依赖（例如管理员或构建账号发布只读种子，多个 Runner 或开发账号各自消费），`LAKE_CACHE_DIR` 无法跨 UID 直连；此时可显式开启 `QATLIB_LOCKED_PACKAGE_POOL`（默认关闭，不改变普通原生工作流）。

| 环境变量 | 作用与约束 |
| --- | --- |
| `QATLIB_LOCKED_PACKAGE_POOL` | 依赖种子池根目录的**本地绝对路径**（禁止 `..`、UNC 路径、软链/重解析点或网络文件系统）；未设置时功能关闭。 |
| `QATLIB_LOCKED_PACKAGE_POOL_TRUST_DOMAIN` | 显式信任域标签（`[A-Za-z0-9][A-Za-z0-9_.-]{0,127}`）；开启 `EXPORT=1` 或 `READ_ONLY=1` 时**必填**，发布端与消费端须一致。 |
| `QATLIB_LOCKED_PACKAGE_POOL_EXPORT=1` | 发布端只读导出模式：写入内容寻址不可变种子并锁定为 `0555` 目录 / `0444` 文件，供其他 UID 只读消费（不可与 `READ_ONLY=1` 同时设置）。 |
| `QATLIB_LOCKED_PACKAGE_POOL_READ_ONLY=1` | 消费端只读模式：绝不创建或打开池内锁文件，也绝不向池目录写入任何内容；通过同卷 CoW reflink 将种子原子物化到当前工作树的私有可写 `.lake/build`。 |
| `QATLIB_LOCKED_PACKAGE_POOL_ALLOW_COPY=1` | 当文件系统不支持 CoW reflink（Linux `FICLONE` / macOS `clonefile`）时，显式允许退回私有复制；未设置时默认 fail-closed 返回 `reflink_unavailable`。 |

两条关键运维与安全边界：

1. **祖先目录权限要求（`READ_ONLY=1`）**：在 POSIX 系统上，消费端只读打开池目录时会校验池根及**全部祖先目录**——每个祖先必须归 `root` 或发布者 UID 所有，且**不得**设置组/其他用户写权限（`0o022`），除非带有 sticky 位（`S_ISVTX`）。因此跨 UID 导出池应放在 `0755` 祖先路径下（如 `/var/lib/qatlib-seeds/<domain>` 或 `/opt/qatlib/seeds/<domain>`），不要放在 `0775` 的用户私有组目录下。
2. **封闭准入、独立核验与跨 UID 写隔离**：仅接受声明式 `lakefile.toml` 且 Git 源干净、锁定闭包完整的依赖包（拒绝 `lakefile.lean`、`path` 依赖、脏树/未跟踪文件与跟踪软链）；消费端物化后会在私有空缓存中调用 `lake --no-build --no-cache --rehash query` 独立验真；`qatlib check --simulation` 与依赖池彻底隔离。同一 XFS 卷上以发布者 UID `1001` 与消费者 UID `62123` 实测 `EXPORT=1` / `READ_ONLY=1`：消费者成功完成 reflink 物化且无权写发布者锁或清单，改写消费者私有副本后种子 SHA-256 保持不变。

## 3. 亚秒级资源观测与跨工作树重复度采样

历史上遍历完整缓存目录和 `.olean` 映射会导致诊断耗时超过 30–150 秒，反而加重多工作树磁盘 I/O。现在 `qatlib doctor --json` 默认采用**有界元数据快路径**，在不递归遍历工作树的前提下输出 `data.resource_summary`：

- **实测耗时**：在真实多包大型 Lean 仓库主检出上预热后复测 30 次，`qatlib doctor --json` 的 P50 / P95 为 **389.70 / 426.70 ms**；其中包含 `package_pool` 摘要在内的 `resource_summary` 采样本身 310 次复测的 P50 / P95 仅 **0.134 / 0.333 ms**。
- **`data.resource_summary` 包含六类只读摘要**：
  1. `volumes` 与 `alerts`：检查工作树所在卷与 `LAKE_CACHE_DIR` 所在卷的剩余字节、inode 和告警状态（默认软水位 `85%`、硬水位 `90%`，可用 `QATLIB_DISK_SOFT_PERCENT`、`QATLIB_DISK_HARD_PERCENT` 调整）。
  2. `host`：读回当前可见 cgroup 最紧的 `memory_limit_bytes` 与有效 `effective_cpus`。
  3. `compile_pool`：活跃租约数（`active_leases`）、重型槽位（`heavy_slots`）以及生效内存/CPU 预算。
  4. `lake_reuse`：报告 `LAKE_ARTIFACT_CACHE`、`LAKE_RESTORE_ARTIFACTS`、`cache_directory` 以及工作树与缓存是否位于同一设备（`same_device`）。
  5. `package_measurement`：只读消费 `${QATLIB_HOME:-~/.qatlib}/state/package-measurement.json`（上限 64 KiB、TTL 24 小时），不触碰磁盘遍历；未采样或过期时返回明确原因（`sample_missing` / `sample_expired`）。
  6. `package_pool`：无锁、不扫盘地回报可选不可变依赖种子池状态（`enabled`、`mode`：`none` / `reflink` / `copy`、`read_only_consumer`、`entries`、`usable`），并从工作树私有的 `.lake/qatlib/pool-materialization.json` 读取最近一次物化方式。

当需要主动量化多棵工作树之间 `.lake/packages` 的重复构建产物比例时，显式运行离线盘点命令（仅写入上述有界采样回执，不改写任何工作树）：

```bash
python -m qatlib.env.inventory scan --exact --measure /path/to/wt-a /path/to/wt-b --json
```

> 仅在明确需要全量校验缓存 JSON 与估算冷编范围时，才显式传入 `qatlib doctor --verify-cache --json`。

## 4. 同机混部开发与自托管 Runner：能共享什么、不能共享什么

同一台 Linux 宿主机既做交互开发又跑自托管 CI Runner 时，复用边界取决于**是否同一 UID** 以及**是否同一信任域**（带发布写凭据的 CI 轮次与不可信 PR 始终必须隔离 UID、可写缓存与控制面）：

| 资源层 | 模式 A：同 UID（同信任域） | 模式 B：跨 UID（独立服务账号） |
| --- | --- | --- |
| **Elan / Lean 工具链** | 同锁版本可复用同一 Elan 目录；安装/卸载串行由管理员执行，CI 只读运行。信任边界不同时，CI 不得使用个人可写目录。 | 由管理员维护各 UID 只读可执行的版本化 sysroot，通过受信任绝对路径 `QATLIB_REAL_SYSROOT`（或 `LEAN_SYSROOT`）接入；各自独立 `HOME`/`ELAN_HOME` 与 `LAKE_CACHE_DIR`。 |
| **Git 对象镜像** | 同信任域可共用 `QATLIB_PKG_MIRROR` 与按包单飞锁（该路径是可维护的可写镜像）。 | 仅共享只读 Git 服务或不可变导出，消费者通过 `--from DIR` 或受控只读传输读取，不将消费者的 `QATLIB_PKG_MIRROR` 指向只读导出；必要时仅对精确路径配置受保护 `safe.directory`，不交叉借用 `alternates`。 |
| **原生 `LAKE_CACHE_DIR`** | 同 UID、同信任域、同卷且版本兼容时可直接共用可写缓存；所有写者与维护任务须指向同一路径与同一锁 inode。 | **不可直接指向同一个只读 `LAKE_CACHE_DIR`**。各 UID 保留各自可写的 `LAKE_CACHE_DIR`；跨域复用请使用第 2.2 节的 `QATLIB_LOCKED_PACKAGE_POOL`（`EXPORT=1` / `READ_ONLY=1` 配合 `TRUST_DOMAIN` 与 `0755` 祖先路径），由消费者 CoW/复制并经 Lake 核验，禁止组可写共享原生缓存或共享 `checkpoints`。 |
| **版本化 `qatlib` wheel / venv** | 固定安装到受保护的只读前缀（如 `/opt/qatlib/releases/<ver>/venv`），升级建新目录，在途作业继续使用旧路径。 | 同左：管理员单次安装到固定只读前缀，解释器、venv 及所有父目录对消费者不可写；切勿从个人开发目录导入或跨机搬移含绝对 shebang 的 venv。 |
| **资源准入与池账本** | 仅当解析到**完全相同的 `ledger.lock`** 时，受管构建才共享同一软件账本；未接入的裸进程仍须靠内核 cgroup 约束。 | 默认各 UID 账本相互独立。先在内核侧拆分兄弟 cgroup 硬预算，再让各 UID 账本专责各自域内的准入排队。 |

### 两条容易踩坑的硬边界

1. **为什么跨 UID 不能直接共指一个只读 `LAKE_CACHE_DIR`？**
   - `qatlib prepare` 校验缓存时会测试 `artifacts/` 与 `outputs/` 的可写与临时文件创建，且受管运行默认注入 `LAKE_ARTIFACT_CACHE=true`；
   - 现有 `.fetch.lock` 与单飞锁以 `a+b` 打开，而原生裸 Lake 进程也没有义务遵守 `qatlib` 维护锁；
   - Linux 内核默认启用 `fs.protected_hardlinks=1`，跨 UID 仅凭读权限通常无法对其他 UID 的文件建硬链接，且同 inode 的可写别名会污染所有消费者。
2. **最容易漏掉的双重调度陷阱（同 UID 也可能拆出两份账本）**
   - `qatlib` 按真实路径解析构建池账本：优先 `${QATLIB_HOME:-~/.qatlib}/state/pool`，但若设置了 `XDG_STATE_HOME`、`XDG_CACHE_HOME` 或存在旧 `~/.cache/qatlib-env/pool` 则切换到对应目录。**哪怕开发和 Runner 使用同一个 UID，只要 Runner 单独设置了 `XDG_CACHE_HOME`，两侧就会落到两份互相看不见的账本上**，同时把同一批宿主空闲内存当成自己的配额放行。
   - 内核 cgroup 也按实际控制组生效：system slice 下的 Runner 作业如果错误接通了交互用户的 `systemd --user` manager，编译子进程会被重新放进 `user-<uid>.slice`，从而绕过 CI slice 限额。部署后务必核对实际编译 PID 的 `/proc/<pid>/cgroup`；生产系统服务不应接通交互用户 manager。

## 5. 内核优先的预算拆分与运维红线

1. **先切内核预算，再配软件准入**：用标准 systemd drop-in 为交互开发域（如 `user-<uid>.slice` 或受控开发 slice）与 CI 域（如 `qatlas-ci.slice`）分别设定有限的 `MemoryHigh`、`MemoryMax`、`MemorySwapMax` 与 `CPUQuota`，满足：

   ```text
   CI 域上限 + 开发域上限 + 宿主预留 <= 宿主物理内存
   ```

   例如 64 GiB 宿主机可先试行 **宿主预留 8 GiB + 交互开发 24 GiB + CI 域 32 GiB**，再结合实测 `memory.events` 与 PSI 调整。
2. **磁盘与回收站纪律**：Linux cgroup I/O 限速不限制磁盘容量，容量靠分卷、项目配额、软/硬水位以及定期维护控制。**将旧目录移入同卷系统回收站不会立即释放卷可用空间**——规划紧急空间腾挪时，应以移动前后的卷 `available_bytes` 实测为准，而非依赖逻辑大小累加。
3. **禁止的捷径**：
   - 禁止在共享宿主机写全局 `/proc/sys/vm/drop_caches`；
   - 禁止把自动写 `memory.reclaim` 塞进单次作业热路径；
   - 禁止通过 `memory.current - inactive_file` 放宽硬准入（详见 [cgroup 内存计费](runner-troubleshooting.md#note-memory)）；
   - 禁止跨 UID 共写同一个构建池账本或共享可变 `.lake`。
