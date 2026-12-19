# 私有验证队列

通过已部署网关提交文件或查询任务时，请参阅[Lean 验证服务 API](verifier-api.md)。

Linux 服务账户可用同一份 Tools 安装启动本地收件端。将 SQLite 数据库和 Unix socket 放在仅服务账户可访问的持久目录中。

```sh
python -m qatlib.verifier --database "$state/jobs.db" --socket "$state/verify.sock" --revision "$public_sha"
```

受信任的网关在验证调用者后设置 `X-QAtlas-Subject`。提交者以 `POST /jobs` 发送 `key`、固定的 `revision` 和 `files`。后者将一个或多个相对 Lean 文件名映射到源码。服务在事务提交后返回 HTTP 202 及任务 ID。相同用户以同一键重复提交相同输入可取回原 ID；更改版本或文件内容须使用新键。HTTP 429 表示用户配额已满，503 表示暂时无法接单。`GET /jobs/<id>` 只返回该用户的状态和结果。

下面是一份发给已安装版本的请求。

```json
{
  "key": "paper-main-1",
  "revision": "93adf0b6c772cbd59b1197a7b3b9135548edb82f",
  "files": {"Paper/Main.lean": "module\npublic theorem accepted : True := True.intro\n"}
}
```

可重复传入 `--revision` 以接收多个已准备快照的任务。等待中的任务保留各自选定的版本。只装有一个快照的 worker 用 `Queue.claim(lease_seconds=..., revision=installed_sha)` 领取本版任务。切换时先停止接收旧版新任务，保留旧版 worker 直到已接任务完成。worker 通过 `Queue.claim` 读取整组文件并领取限时租约，任务必须在租约内完成。worker 只在固定快照上完成定向编译、正式公理检查及相应消费者验证后写入 `passed`。过期租约可重新领取，旧执行的回写会被拒绝。排队容量和正在执行的作业共用上限。

收件服务自行提供持久化、配额和结果查询。它依赖独立执行 worker 提供编译审计结果，用户 PAT、租户授权和外部流量入口由网关负责。Unix socket 的访问者属于受信任服务账户；该接口不能直接暴露给外部调用者。

在已准备好依赖、已隔离的 Lake 工作区内，worker 和批次 CI 可以用同一条命令检查整组模块。例如，以下任务包含一个独立附录，collector 另行提供写有原定理类型的消费文件。

```sh
python -m qatlib.verifier.check Paper.Main Paper.Appendix --consumer Assigned.lean
```

调用者列出本次提交的全部模块。命令只请求这些模块的 olean，逐模块检查声明的传递公理，再验证消费文件。三项均成功时退出码为零。调用方负责提供只读版本、可信的消费文件以及每次任务独立的可写构建目录；处理上传文件时还需要离线执行隔离与资源限额。

## 启动 worker

为一个公开提交准备受信 Linux 镜像，内含 Tools、Python 3.11 或以上版本、GNU timeout、可由 PATH 找到的匹配 Lean 工具链，以及位于 `/snapshot` 的 Lake 包、锁文件和编译好的导入闭包。在 `/snapshot/revision` 与镜像 OCI 标签 `org.opencontainers.image.revision` 写入同一个完整 Public SHA。提交使用 `Paper.Main` 等新模块名，collector 在合入时确定最终目录。 容器以 UID 65532 执行，应能读取编译产物并进入其父目录。

```sh
python -m qatlib.verifier.worker --database "$state/jobs.db" \
  --revision "$public_sha" --image "$image_digest" --memory-mib 3072 --timeout 300
```

一个进程提供一个槽，本地试点可先启两个。每组文件在独立断网容器内执行，使用已安装镜像的不可变摘要，限制为一个 CPU、指定内存、临时存储和执行时长。队列数据库、网关凭据和 Docker socket 只保存在宿主。切换版本时先为新版本启动 worker，再排空旧版本。`--once` 最多领取一份任务。

集成验收可加 `--consumers /path/to/reviewed-consumers`，由 collector 为已收件内容准备 `<源码摘要>.lean`。worker 只读挂载这一份原题消费者，缺失时返回环境错误。结果会记录是否检查了消费者。吞吐按每分钟完成验收的文件组统计，排队时间与执行时间分别记录。
