# 自托管 Runner

这一页说明如何把 Ubuntu 或 Debian 主机接入仓库。先明确机器允许执行的代码，再配置服务账号、限额和标签。

页缓存、取消后的残留进程、维护退让和 Windows Job Object 按症状查[Runner 排障](runner-troubleshooting.md)；与交互开发同机混部时的共享边界和内核预算拆分见[跨工作树资源治理与同机复用](resource-governance.md)。部署过程中不要写 `memory.reclaim`。

<a id="qatlib-runner"></a>

## 零日常 `sudo` 运维：`qatlib runner` 与版本化安装

日常运维 Runner 时，不需要每次都切 root、写 `sudoers NOPASSWD` 或在每个 CI 作业里重复 `git clone qatlib-tools`：

1. **固定版本化只读 wheel 前缀**：由管理员一次性把 `qatlib-tools` 安装到不可被 Runner 改写的版本化前缀（例如 `/opt/qatlib/releases/<version>/venv/bin/qatlib`）。升级时安装到新目录，正在运行的作业继续使用旧路径。
2. **用 `qatlib runner` 的 4 个子命令覆盖声明式部署、自维护、无 `sudo` 体检与作业自检**：

| 命令 | 运行身份与核心职责 |
| --- | --- |
| `qatlib runner render --config FILE --output DIR [--installed-config PATH] [--json]` | 校验声明式 TOML 配置，并在全新 `0700` 目录中生成可复核的 systemd 单元（及可选最小权限控制封装），返回 `mode`、文件清单（含 `sha256` / `mode`）与 `warnings`。传入 `--installed-config` 时，维护单元内的 `ExecStart` 直接指向生产机上的目标 TOML 路径。 |
| `qatlib runner maintain --config FILE [--apply] [--json]` | 以 **Runner 自身 UID** 运行：默认仅输出只读清理计划；加 `--apply` 在配置的协调模式下执行有界保留策略（`doc_index`、`checkpoints`、`tmp`、`lake_cache`、`mirror`）并原子写出不含凭据的 `status.json`。遇到在途作业或并发维护时返回退出码 `75` 并保留先前的 `last_success_at`。 |
| `qatlib runner doctor --snapshot FILE [--max-age SEC] [--json]` | **纯只读、零 `sudo`** 消费 `status.json`（默认有效期 `14400` 秒）：返回 `state`（`healthy` / `degraded` / `blocked` / `stale` / `unavailable`）、`age_s`、`snapshot` 与 `reasons`；快照缺失、非法或超期时退出 `69`，`blocked` 时退出 `1`。 |
| `qatlib runner preflight [--lane build\|lint] [--network] [--json]` | 在 CI 作业内部检查磁盘/inode 水位与基础工具，传入 `--network` 时按匿名 HTTPS 探测可达性（绝不使用凭据）。 |

### 双部署模式与最小权限控制面

`qatlib runner render` 同时支持两种不绑死特定宿主形态的模式：

- **`mode = "user"`（个人主机 / 单用户 Runner）**：生成 `systemd --user` 单元与 `0700` / `0600` 私有状态目录，全程无需 root（无人值守时按需启用 `loginctl enable-linger`）。
- **`mode = "system"`（多租户专用服务账号）**：要求非 root 的 `runner_user`/`runner_group` 以及只读观察组 `observer.group`，通过 `status-layout.json` 约定 `0711 root` 父目录、`2750 runner:observer` 状态目录与 `0640` 的 `status.json`，使运维账号无需 `sudo` 即可调用 `qatlib runner doctor`。维护服务 `<prefix>-maint.service` 配有 `SuccessExitStatus=75`，默认每 2 小时由 `<prefix>-maint.timer` 触发。
- **可选最小权限重启入口（默认关闭）**：仅当 `[control] enabled = true` 时，`render` 才会在 `/usr/local/libexec` 或 `/opt` 下生成零参数固定脚本与配套 Polkit 规则，硬编码 `/usr/bin/systemctl --system --no-ask-password --job-mode=fail <verb> <unit>`。禁止通过 `sudoers NOPASSWD`、`chmod 777` 或透传原生 `org.freedesktop.systemd1.manage-units` 放开任意 `--job-mode` 参数。
- **平滑对接现役生产拓扑**：配置支持顶层 `maintenance_unit_prefix`（与现役维护单元并行部署影子维护时避免同名覆盖，Polkit `maintain` 动作自动绑定该实际服务名）、`--installed-config PATH`（解耦暂存审阅路径与目标机安装路径）、经校验的 systemd 字面 `\x2d` 转义 `scope_slice`、可选 `environment_file`（仅写路径引用、绝不读取凭据）、Gitea 实例 `launcher_mode = "wrapper" | "daemon-binary"`（适配已有 `run` 包装脚本），以及有界的调度与停机字段（`restart`、`restart_sec`、`kill_signal`、`timeout_stop_sec`、`kill_mode`、`cpu_weight`、`nice`、`io_scheduling_class`、`io_scheduling_priority`）。

```toml
schema_version = 1
mode = "system"
tenant_id = "pub"
unit_prefix = "qatlas-pub"
qatlib_executable = "/opt/qatlib/releases/0.3.0/venv/bin/qatlib"
status_dir = "/var/lib/qatlib-runner-status/pub"
runner_user = "qatlas-ci-pub"
runner_group = "qatlas-ci-pub"
scope_slice = "qatlas-ci.slice"

[observer]
group = "qatlib-ops"

[maintenance]
interval_hours = 2
coordination = "managed" # observe（只观测）| managed（持锁保洁）| drained
lane_root = "/var/lib/qatlas-ci/pub"
activity_lock = "/var/lib/qatlas-ci/pub/.activity.lock"
tmp = "/var/lib/qatlas-ci/pub/tmp"
lake_cache = "/var/lib/qatlas-ci/pub/lake-cache"

[control]
enabled = false # 需要无 sudo 启停/触发维护时再显式设为 true 并配置 group/exec_dir/instances/verbs
```

在作业侧，`render` 生成的模板单元会自动注入 `QATLIB_RUNNER_ACTIVITY_LOCK`（及配置了 `tmp` 时的 `QATLIB_RUNNER_TMP`）；所有受管 `qatlib prepare/build/check/cache`（除 `cache ready`）及 `ci_phase` 均自动对该锁持共享 `flock`，防止维护定时任务与在途作业互相打架。

---

下文保留 `setup_runner.sh` 初始化与注册单台 Ubuntu/Debian 实例的完整步骤。下面用 lane `pub` 和实例名 `builder-a` 作例子。lane 只能是 `pub`、`dev`、`secondary`。实例名要匹配 `[A-Za-z0-9][A-Za-z0-9._-]*`。默认根目录是 `/data/qatlas-ci`，可用 `QATLIB_CI_ROOT` 改；systemd 单元目录默认 `/etc/systemd/system`，可用 `QATLIB_SYSTEMD_DIR` 改。把 `OWNER/REPO` 换成目标仓库。

## 1. 核实控制器和信任范围

在 Linux 或 WSL2 上：

```bash
stat -fc %T /sys/fs/cgroup
```

成功时输出是 `cgroup2fs`，并且服务由 systemd 管理。把容器、WSL 虚拟机和物理宿主机三层的内存上限分别记下来。只把你愿意在这台机器上编译的仓库登记到对应 lane。不要把未审计的外部代码接到高权限的私有 Runner。

## 2. 先读锁定源码的 `--help`

在你准备执行的那一版 `qatlib-tools` 检出根目录：

```bash
bash src/qatlib/env/setup_runner.sh --help
```

wheel 安装则定位随包脚本后再看帮助：

```bash
bash "$(python -c 'from pathlib import Path; from qatlib import env; print(Path(env.__file__).with_name("setup_runner.sh"))')" --help
```

帮助文本列出 `init`、`known-hosts` 和 `register`。`init` 与 `register` 都要以 root 运行。对照你锁定的脚本，核对将要写入的路径和配额，再执行。

## 3. `init`：按 lane 准备账号和共享 slice

```bash
sudo bash src/qatlib/env/setup_runner.sh init
```

`QATLIB_LANES` 决定准备哪些 lane，默认是 `pub dev secondary`。每个 lane 得到：

- 服务账号和用户组 `qatlas-ci-<lane>`，家目录为 `$QATLIB_CI_ROOT/<lane>`
- 该 lane 自己的 `elan`、`venv`、`lake-cache`、`pkg-mirror` 和 `runners/`
- 一份模板单元 `qatlas-<lane>-runner@.service`，其中 `User=` 和 `Group=` 都是 `qatlas-ci-<lane>`

同一次 `init` 还写入共享的 `qatlas-ci.slice`。slice 的默认内存水位是 `MemoryHigh=90%`、`MemoryMax=95%`，可用 `QATLIB_HOST_MEMORY_HIGH`、`QATLIB_HOST_MEMORY_MAX` 和 `QATLIB_HOST_CPU_QUOTA` 覆盖。

成功时，`id qatlas-ci-pub` 能解析，并且 `systemctl cat qatlas-ci.slice` 能看到上述水位。

## 4. 账号按 lane 分，目录和限额按实例分

`setup_runner.sh` 写出模板单元时，`User=` 使用的是 lane 账号。`src/qatlib/env/runner_config.py` 把实例目录放在 `base / lane / "runners" / instance`。因此：

| | 同一 lane 的实例共用 | 每个实例各有一份 |
| --- | --- | --- |
| 身份 | 服务账号 `qatlas-ci-<lane>` | 注册名 `qatlas-<lane>-<instance>`，以及登记时用的那枚注册令牌 |
| 目录 | lane 根下的工具链、虚拟环境和包镜像 | `$QATLIB_CI_ROOT/<lane>/runners/<instance>/`，包括该实例的 `.env`、`resources.toml` 和工作目录 |
| systemd | 模板 `qatlas-<lane>-runner@.service` 和父 slice | 实例 `qatlas-<lane>-runner@<instance>.service`，以及 `qatlas-<lane>-runner@<instance>.service.d/resources.conf` |

`pub` 的两个实例都是 `User=qatlas-ci-pub`。它们的工作目录和资源 drop-in 不同。

## 5. `register`：登记一个实例

GitHub 上，已登录且能创建注册令牌的 `gh` 可以省略 `--token`，脚本会自己取一枚短期令牌。否则传入令牌，不要把它写进仓库：

```bash
sudo bash src/qatlib/env/setup_runner.sh register pub builder-a \
  --url https://github.com/OWNER/REPO \
  --labels self-hosted,linux,x64 \
  --cpu-quota 200% \
  --memory-high 16G \
  --memory-max 20G
```

省略 `--labels` 时，GitHub 实例使用 `self-hosted,linux,x64`。Gitea 必须传入 `--token`；省略标签时默认 `ubuntu-latest:host,self-hosted:host`，其他不含冒号的标签会被补上 `:host`。URL 里出现 `github.com` 时默认按 GitHub 登记，否则按 Gitea。可以用 `--forge github` 或 `--forge gitea` 写明。

`register` 总会写一份实例 drop-in。若不传 `--cpu-quota`、`--memory-high` 和 `--memory-max`，这份 drop-in 把三者写成 `infinity`，从而盖过模板单元里的同名项。要把某个实例限制在 slice 之内的更小额度，就在这条命令里传入这三个参数。

成功时，`systemctl is-active qatlas-pub-runner@builder-a.service` 为 `active`。仓库的 Runner 设置里能看到名称 `qatlas-pub-builder-a` 和你传入的标签。

## 6. 标签要和将要运行的工作流一致

<a id="ci-route"></a>

私有 `quantum-atlas-ai/qatlib-tools-staging` 的同仓 PR、主线、版本 tag 及手动作业需要同时满足 `self-hosted`、`Linux`、`X64`、`qatlas-tools-staging` 四个标签。此规则仅适用于 CI 和文档工作流的 Linux 作业。公开仓库和来自 fork 的 PR 使用原有托管环境。[GitHub CI](github-ci.md) 列出了各平台的执行范围。

工作流固定使用角色标签。`QATLIB_TOOLS_TEST_RUNNERS` 只用于识别旧工作流可能遇到的问题。旧分支仍可能读取该变量。缺值、指向单机、托管机或错误 JSON 都无法改变新版工作流的选机。若队列里还有早期任务，应查看任务本身的标签。

### 在仓外检查排队情况

在开发机的工具仓检出中使用 Python 3.11 以上版本和现有的 `gh` 登录，确认 `gh api` 支持 `--slurp`。检查脚本仅发出 GET 请求，不在生产 CI 中运行，不注册机器、改变量或重新调度。可保存快照，随后离线重放。快照包含运行器 ID、标签、工作流和作业信息，请按仓库可见范围保管。

```bash
python3 scripts/check_ci_route.py
snapshot=$(mktemp)
python3 scripts/check_ci_route.py --snapshot > "$snapshot"
python3 scripts/check_ci_route.py --input "$snapshot" --queue-minutes 10
```

排队与执行分开计时。执行中的作业只记录步骤编号、起始时间与固定类别，避免输出任意步骤内容。检出持续两分钟时默认报告 `long-checkout`，另一台机器空闲也会告警。可以用 `--checkout-minutes` 调整告警时间。早期快照没有步骤数据，仍只支持路由和排队诊断。告警只反映耗时，不能判断是网络、磁盘还是工作区清理。

四个使用 Linux 角色的作业仅在 checkout 步骤设置 Git HTTP 的低速限制。连续 45 秒低于每秒 1 字节时，Git 可提前结束这次传输，让检出操作自行重试。整个检出步骤另限五分钟。这些设置不改主机代理、Git 全局配置、缓存、测试命令和运行器池。

| 退出码 | 含义 | 建议 |
| --- | --- | --- |
| 0 | `healthy`，未观察到异常 | 私有角色至少两台运行器在线，至少一台空闲。另核对是否分布在不同主机。 |
| 1 | `degraded`，单机、全忙、旧配置偏差或等待过久 | 查看 `risks` 和每个作业的实际标签。已饱和时先核对正在运行的作业。 |
| 2 | `blocked`，没有匹配的运行器、全部离线或作业越过托管边界 | 核对角色、运行器组授权与服务状态。 |
| 3 | `unknown`，输入或必要的 API 证据不完整 | 查看 `incomplete`，也可让已有访问权限的维护者提供快照。 |

`--snapshot` 只导出输入。导出成功的退出码为 0，路由结论由诊断命令给出。脚本检查排队中和执行中运行的最新尝试，按当前作业的创建时间估算已排队时间，默认十分钟告警。它不把等待审批或尚未创建的后继作业当作运行器拥堵。权限不足或翻页不完整时不会给出健康结论。变量不可见时只标注历史配置未知。

GitHub 的[运行器清单](https://docs.github.com/en/rest/actions/self-hosted-runners#list-self-hosted-runners-for-a-repository)要求仓库管理读取权限。[变量](https://docs.github.com/en/rest/actions/variables#get-a-repository-variable)和[作业](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run)分别需要 Variables 和 Actions 读取权限。无需给 CI 的 `GITHUB_TOKEN` 增加权限。

[GitHub 调度](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#routing-precedence-for-self-hosted-runners)可让未匹配的作业排队最多 24 小时。分配前无法运行作业内的检查，作业超时设置也不能缩短这段等待。请在另一台获准的独立主机注册同一角色，并核验标签和资源限额。没有空闲匹配者时，本方案只报告风险。恢复服务后复查原作业和当前 PR 提交。

## 7. 读回已经生效的限额

```bash
systemctl show qatlas-pub-runner@builder-a.service \
  -p User -p Group -p WorkingDirectory -p Slice \
  -p ControlGroup -p CPUQuota \
  -p EffectiveMemoryHigh -p EffectiveMemoryMax -p KillMode
```

核对：

- `User` 和 `Group` 是 `qatlas-ci-pub`
- `WorkingDirectory` 是该实例目录
- `Slice` 是 `qatlas-ci.slice`
- `EffectiveMemoryHigh` 和 `EffectiveMemoryMax` 等于你在 `register` 传入的值
- `KillMode` 是 `control-group`。它在整个服务停机时清扫这个单元，不在网页取消单次作业时触发

再看 drop-in 文件 `qatlas-pub-runner@builder-a.service.d/resources.conf`，以及该实例 cgroup 目录里的实时 `memory.current`。

## 8. 验收状态快照与服务账号环境

若已部署上述自维护定时器与只读 `status.json`，先以普通观察组账号**无需 `sudo`**核验 Runner 整体状态：

```bash
qatlib runner doctor --snapshot /var/lib/qatlib-runner-status/pub/status.json --json
```

需要核验某个具体 Lean 项目的工具链、配置限额与构建池租约时，用该 lane 服务账号加载实例 `.env`，并通过 `-C` 显式指向项目根目录（不要在 root shell 里替代，也不要在非 Lean 项目目录省略 `-C`）：

```bash
runuser -u qatlas-ci-pub -- bash -c 'set -a && . /data/qatlas-ci/pub/runners/builder-a/.env && set +a && qatlib doctor -C /path/to/lean-project --json'
```

若你改过 `QATLIB_CI_ROOT`，把路径换成 `systemctl show -p EnvironmentFiles` 打印的那一份。命令以只读方式打印 JSON（不准备依赖、不申请租约），重点核对 `data.host_capability`、`data.config.resources.limits`、`data.config.paths`、`data.pool` 与 `data.resource_summary`（卷水位、缓存复用开关与池预算）。

Linux 上的重型构建优先跑在带内存和 CPU 硬限额的 systemd 用户态瞬态 scope 里。若只能沿用外层 cgroup，后端要求有限的 `memory.max`、明确的 CPU 配额，以及每一层可见祖先的真实余量。只写 `memory.high`，或只绑 CPU 亲和性，不够。

## 9. 四种演练

接正式作业之前，用一个会派生多层子进程的任务分别做完：正常退出、在网页上取消、单模块超时、整阶段超时。每次之后查看：

- 进程表里是否还有属于该次作业 cgroup 的 `lake` 或 `lean`
- 该 cgroup 的 `memory.events`
- 用第 8 步的账号执行的 `qatlib doctor --json` 中，`pool.leases` 是否已经清空归零
- 作业记录上的结论是不是你刚刚演练的那一种

四次都收干净，这台实例才算验收通过。内存降不下去，或取消后进程还在，按现象打开[Runner 排障](runner-troubleshooting.md)，不要在部署命令里夹带回收。

<a id="note-memory"></a>

## 账面内存偏高

宿主机看起来还有内存、却没有高 RSS 进程、新任务仍在等准入时，读[cgroup 内存计费](runner-troubleshooting.md#note-memory)。硬准入使用各可见祖先层的 `high` 或 `max` 减去 `current`，不把 `inactive_file` 当成可立即释放的配额。

<a id="note-cancellation"></a>

## 作业取消后进程还在

网页已经显示取消，服务却仍在线，并且能看到 `PPID=1` 的编译进程时，读[取消任务与回收子进程](runner-troubleshooting.md#note-cancellation)。`PPID=1` 只说明父进程已经不在。单次取消不会停止常驻服务，因此也不会靠服务单元的 `KillMode=control-group` 做这次清扫。

<a id="windows-job-object"></a>

## Windows Job Object

首次安装、长路径和 UTF-8 设置见 [Windows PowerShell 安装](install.md#windows-powershell)。

在 Windows 受管模式下，监督器先启动一个等待放行的引导子进程，把它挂进设有 CPU 限额、内存上限和 `KILL_ON_JOB_CLOSE` 的 [Windows Job Object](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)。挂载和限额都成功之后才放行真实命令。任一步失败，监督器拒绝启动，不退回无保护执行。任务正常结束、被取消或超时后，监督器关闭 Job 句柄，由内核收回组内进程。单模块超时仍由用户态观察跟踪。启用条件和文件系统要求见[编译环境的 Windows 小节](build.md#windows)。取消之后如何核对进程身份，见[排障页的同一节](runner-troubleshooting.md#windows-job-object)。

<a id="runner"></a>

## 部署顺序

1. `stat -fc %T /sys/fs/cgroup` 得到 `cgroup2fs`，并写明这台机器可以跑哪些仓库。
2. 在锁定的源码上阅读 `setup_runner.sh --help`。
3. root 执行 `init`，确认 lane 账号 `qatlas-ci-<lane>` 和 `qatlas-ci.slice`。
4. root 执行 `register <lane> <instance>`，传入标签和该实例的 CPU、内存限额。
5. 用 `systemctl show` 读回 `User`、`WorkingDirectory`、`Slice` 和 `EffectiveMemoryMax`。
6. 用 `qatlib runner doctor --snapshot <status.json> --json` 核对无 `sudo` 状态快照，并以 lane 服务账号在目标 Lean 项目下执行 `qatlib doctor -C <project> --json` 核对 `config.resources.limits`、`pool` 与 `resource_summary`。
7. 做完正常退出、取消、单模块超时、整阶段超时。异常转到[排障](runner-troubleshooting.md)。
