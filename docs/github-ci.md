# 本仓库的 GitHub 工作流

本文面向维护本仓库及为下游仓库接入 CI 的读者。若你是贡献者，想查看当前提交的检查状态，请查阅[拉取请求](pull-requests.md)；若你是审阅者，需要判断已有检查结论是否仍然有效以及当前能否合并，请查阅[审阅并行提交](forge.md)；若需注册自托管 Runner，相关命令见[自托管 Runner](runner.md)。

## 事件、作业、权限、验证

| | `CI`（`.github/workflows/ci.yml`） | `Documentation`（`.github/workflows/docs.yml`） |
| --- | --- | --- |
| 何时运行 | 目标为 `main` 的 PR 打开、更新提交或重开时，以及推送 `main`、版本 tag 或手动运行时 | 推送到 `main` 且变更落在 `*.md`、`docs/**`、`site/**` 或本工作流文件自身时；也支持手动通过 `workflow_dispatch` 触发 |
| 路径过滤 | 无。即使拉取请求只修改文档也会运行 | 有。未命中上述路径的 `main` 推送不会构建文档站 |
| 运行器 | 私有 Tools Staging 的同仓 Linux 检查使用自托管角色标签。公开仓与来自 fork 的 PR 使用 GitHub 托管环境 | 仅私有 Tools Staging 的构建使用同一角色。公开站点的构建与部署使用 GitHub 托管环境 |
| 权限 | 顶层 `contents: read` | 顶层 `contents: read`、`pages: write`、`id-token: write` |
| 作业 | `test`（核对锁文件、构建 wheel、跑 pytest 与干净环境冒烟）、`wheel-smoke`（Linux Python 3.11 / Windows / macOS 同包跨平台冒烟）、`Native Windows unit tests`（原生 Windows 全量单测） | `build` 负责构建 VitePress 站点；`deploy` 仅在仓库公开且 `github.ref` 为 `refs/heads/main` 时运行，并使用名为 `github-pages` 的环境 |
| 绿色说明什么 | 日常检查通过 Linux 单测与 wheel 冒烟。版本 tag 或手动 CI 同时提供原生 Windows/macOS 结果 | `build` 成功说明文档站可以正常构建；`deploy` 成功才说明公开仓库的 `main` 已将站点交付给 Pages |

独立的 `Documentation checks`（`.github/workflows/docs-check.yml`）在目标为 `main` 的 PR 和手动运行中，分别开启和关闭简洁 URL 构建 VitePress。这个工作流使用 `contents: read`，不执行 Pages 部署。

日常 CI 用 Python 3.12 构建和测试，再在 Linux Python 3.11 安装同一个 wheel。版本 tag 与手动 CI 同时运行 Windows 原生单测和 Windows/macOS wheel 安装；检出使用 `persist-credentials: false`。

CI 在每个测试的准备阶段前输出序号、总数、测试文件名与行号。单项运行十秒以上时另报耗时。进度信息不含参数化测试的值、环境内容或命令行。若需要在本地查看相同的进度，在运行 pytest 前设置 `QATLIB_TEST_PROGRESS=1`。

缓存、Mathlib 和编译器的集成测试使用已安装的 Lean 4.35.0。它们先写临时版本锁，再解析本地安装。若仅有 Elan 代理而没有对应安装，报告跳过原因。版本不符、安装残缺或超时按失败处理。检查跳过项后再判断是否有真实集成证据。版本探针限 15 秒，线程对照的单次构建限 90 秒，缓存测试的单条命令限 120 秒，同一夹具的受控子进程共享 180 秒上限。

## Python 分发包发布

两条工作流仅接受公开仓库 `main` 上的手动调度。`testpypi.yml` 接收已通过 `main` 推送 CI 的完整提交 SHA，并要求 PEP 440 预发行版本。`release.yml` 接收已有的正式版本 annotated tag，核对 tag 对象、实际提交、`main` 祖先关系和该提交的 CI。两条工作流均检查版本、锁文件和 CHANGELOG。

首次发布前，分别为 `qatlib` 在 TestPyPI 和 PyPI 登记 pending Trusted Publisher。两处使用公开仓 `quantum-atlas-ai/qatlib-tools`，工作流和环境分别为 `testpypi.yml` / `testpypi` 与 `release.yml` / `pypi`。将两个 GitHub 环境限制在 `main`，配置人工审批人（按协作模式可选是否禁止自审），并保护正式版本 tag。登记 pending publisher 不会预留包名。

正式发布先发布 GitHub Release，再由 `pypi` 环境批准上传。两个作业从同一个 Actions artifact 下载 wheel 和 sdist 并校验 SHA-256。若部分资产已上传，保留原运行及其中的构件。比较已有文件与 `SHA256SUMS.txt`，确认摘要一致后再处理缺少的文件；摘要冲突时暂停发布。发布完成后，从两个站点分别下载并核对摘要。

## 一张拉取请求会跑哪一份

`CI` 和 `Documentation checks` 对目标为 `main` 的 PR 都使用 [GitHub 默认活动类型](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request)。新建、推送新提交或重新打开时会触发检查。只改变草稿状态不会单独触发这两条工作流。每个 PR 的旧运行在同一工作流有新运行时取消，核对结果时请确认提交和重跑次数。

Linux 的运行器标签直接写在工作流中。私有预发仓的同仓作业不会在排队时自行转去 GitHub 托管环境。原有手动 CI 和版本 tag 的 Windows、macOS 任务仍使用托管运行器，执行前留意额度。[只读路由检查](runner.md#ci-route)可在开发机运行。

`docs.yml` 在 `main` 收到触及上述路径的推送时构建文档站，也支持手动触发。部署作业只在公开仓库的 `refs/heads/main` 上运行。

## 谁配置、哪一个入口使用、什么时候需要

| 凭据 | 谁配置 | 哪一个入口使用 | 什么时候需要 |
| --- | --- | --- | --- |
| 个人 `gh` 登录 | 执行命令的人 | `gh pr create`、`gh pr ready`、`gh pr checks` | 创建草稿、转为就绪或查看当前提交的检查状态时 |
| `GITHUB_TOKEN` | Actions 按工作流的 `permissions` 签发 | 本仓 GitHub 工作流 | `CI` 读取仓库内容，Pages 部署作业持有 Pages 权限，正式发布的 GitHub Release 作业持有内容写权限 |
| Runner 注册令牌 | 有权为该仓库创建注册令牌的人，或通过已登录的 `gh` 代为获取 | `setup_runner.sh register` | 仅在注册自托管 Runner 时使用 |
| `GITEA_MIRROR_SSH_KEY` | 下游仓库的密钥管理员 | 可选的 `python -m qatlib_env.ci mirror` 辅助模块，或下游工作流中的镜像步骤 | 触发条件见下文“可选的 Gitea 镜像”一节；它不是 GitHub 的 `GITHUB_TOKEN` |
| R2 写密钥 | 允许发布共享缓存的人 | `qatlib cache publish --expect-head <SHA>`（及兼容的 CI 构建发布路径） | 下游仓库触发 `main` 推送或 `workflow_dispatch` 且该包配置了写密钥时使用。切勿将其分发给所有协作者 |
| `QATLIB_PKG_MIRROR` | 主机或 lane 的环境 | 依赖源码镜像 | 让锁定的 Git 依赖从本地镜像拉取。它既不会改写 GitHub 网页 URL，也不会把 `main` 推送到 Gitea |

此外，宿主机上还支持通过 `git config url.<镜像>.insteadOf` 配置可选的 GitHub 拉取 URL 改写。`setup_runner.sh init` 仅在设置了 `QATLIB_GITHUB_MIRROR` 时，才会为该 lane 对应的账号写入 `https://github.com/` 的替换规则。这仅用于拉取依赖时的 URL 替换，与下文的 Gitea 推送是两回事。

## 下游仓库接入 `qatlib` CI 流程

下游 Lean 仓库可按 [Cloudflare R2 跨仓缓存](r2-cache.md) 选择原生 Lake 或受管 `qatlib` 工作流。核对作业耗时和重编证据时，见 [Actions 阶段计时与缓存回退](actions-timing.md)。

本仓库的 `ci.yml` 不调用下游 Lean 构建步骤。下游 Lean 仓库在其工作流中先安装锁定的 `qatlib` 版本，再直接组合单一 CLI 命令：

| 命令 | 作用 |
| --- | --- |
| `qatlib prepare --json` | 按 `lake-manifest.json` 与 `qatlib.toml` 准备锁定依赖并恢复共享 R2 缓存（含只读匿名恢复） |
| `qatlib check --lint --json` / `qatlib check --test --json` | 在宿主机资源准入和进程隔离约束下执行静态检查或测试驱动 |
| `qatlib build --no-prepare --json` | 编译目标模块，并按 `QATLIB_PHASE` 输出结构化阶段计时 |
| `qatlib cache restore-docs --base-url <URL> --snapshot <KEY> --output <DIR>` | 无需初始化 Lean 工具链，直接按清单与 SHA-256 校验恢复预生成的 HTML/API 文档快照 |
| `qatlib cache publish --expect-head <40 位 SHA>` | 在校验精确提交 SHA 与发布权限后，将新生成的工件与清单回写至配置的 R2 后端 |

下游仓库的必需检查名称与草稿跳过策略由其自身工作流决定，不由本仓库的 `CI / test` 决定。如旧版下游工作流仍在过渡期调用内部辅助模块 `python -m qatlib_env.ci`（`lint` / `build` / `build-gate` / `mirror`），建议逐步收口到上述标准 `qatlib` 子命令与原生工作流条件表达式。

`prepare`、`build` 与 `check` 会执行本地资源准入检查，因此需要运行在已配置好资源限额的运行器上。Runner 注册步骤见[自托管 Runner](runner.md)，依赖镜像和工件缓存的目录规则见[三类缓存和工作树](build.md#cache-layout)。

## 可选的 Gitea 镜像

若下游仓库需要在 `main` 推送后同步镜像到自建 Gitea，可通过工作流步骤或内部模块 `python -m qatlib_env.ci mirror` 执行。该逻辑只要以下任一条件不成立就会直接返回，不执行推送：

- 环境中存在 `GITEA_MIRROR_SSH_KEY`
- 事件名为 `push`
- ref 为 `refs/heads/main`

目标 URL 优先取自 `GITEA_MIRROR_URL`，未设置时取配置中的 `gitea_mirror_url`。主机密钥取自 `GITEA_KNOWN_HOST` 或 `SSH_KNOWN_HOSTS`；两者均为空时，命令会打印跳过原因并直接返回。

以上条件全部满足时，命令会使用这把密钥执行 `git push --force`，将当前 `HEAD` 推送至镜像的 `refs/heads/main`，并将 `refs/tags/*` 推送至镜像的同名标签。`--force` 会按本次推送更新镜像上的 `main` 和标签。若推送失败，函数会打印 `::warning::` 并返回，不会因此导致 `lint` 以非零状态码退出。

这把密钥的授权范围仅限于对应的 Gitea 镜像，既不能代替 GitHub 上的合并权限，也不能当作 Runner 注册令牌或 R2 写密钥使用。

## 哪些改动需要维护者审阅

`.github/CODEOWNERS` 为[领域词表](../GLOSSARY.md)、[架构决策记录](adr/README.md)的中英文版本以及 `.github/` 声明审阅责任。仓库规则启用 Code Owners 时，GitHub 会在合并前要求这些维护者审阅。

Tools 日常 PR 和普通 main 推送在 Linux 跑测试及 wheel 安装。私有 Staging 的同仓 PR 也用指定的自托管 runner 验证两套 VitePress 配置；fork PR 使用 GitHub 托管环境。手动 CI 或版本 tag 会同时执行原生 Windows 测试、Windows 与 macOS 的 wheel 安装。TestPyPI 与 PyPI 发布前按准确源码提交核对这三项原生作业均已成功。
