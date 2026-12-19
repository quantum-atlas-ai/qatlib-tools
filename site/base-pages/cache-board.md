---
title: 缓存基线就绪看板（ready.json）
description: 面向大规模并行开发与分布式协作的只读稳定编译基线协议 qatlib.cache-ready/v1 与消费端验收流程。
---

# 缓存基线就绪看板（`ready.json`）

按 [ADR 0004](/docs/adr/0004-scoped-verification-and-build-baselines)，并行新任务可以随时阅读最新主线源码以免设计漂移，但在选定**编译起点**时，应优先对齐“正式门禁通过且预编译缓存已完整发布”的稳定基线，避免一头撞上缓存尚在上传的半成品提交而触发全库冷编译。

`qatlib cache ready` 负责只读消费这份已发布的基线索引（`qatlib.cache-ready/v1`），按当前操作系统与 CPU 架构推荐最新的匹配快照。

<CacheReadinessBoard />

## 数据契约与验证边界

- **只收录已就绪快照（`status: "ready"`）**：索引采用严格双层校验——外层 `qatlib.cache-ready/v1` 持有仓库、分支与 `baselines[]` 列表，每条指针用规范 JSON 的 `snapshot_sha256` 锚定内层 `qatlib.cache-snapshot/v1`，绑定 `commit`、`tree`、`lean`、`lake`、`platform`、`architecture`、`lock_sha256`、`input_sha256`、`gate_policy_sha256`、`artifact_manifest_sha256` 以及 `publish_run` / `gate_runs` 匿名 HTTPS 证据链接。
- **不把索引等同于真实命中**：`qatlib cache ready` 只完成只读发现与摘要校验（体积上限 1 MiB、匿名 HTTPS、15 秒超时），不能代替本机真实缓存校验；选定基线后仍须在目标工作树运行 `qatlib prepare` 与 `lake --no-build build <TARGET>` 证实零重编。
- **缺失基线的正常语义**：若当前平台/架构尚无匹配快照，`qatlib cache ready --json` 仍返回退出码 `0` 且 `recommended: null`；网络或本地文件不可读返回 `69`，格式或摘要篡改返回 `1`。
- **与本地 checkpoint 严格区分**：工作机 `lake-cache/checkpoints/` 下的压缩包仅属于单机灾难恢复缓存，绝不写入公开 `ready.json`，也不得冒充已发布的远端编译基线。

## 常用读取方式

::: code-group

```bash [读取远端已发布索引]
# 显式传入公开 HTTPS 索引地址（也可用环境变量 QATLIB_CACHE_READY_URL）
qatlib cache ready --source https://cache.example.org/ready.json --json
```

```bash [读取本地索引文件或仓库内置示例]
# 本地验证 tests/fixtures/cache-ready/ready.json
qatlib cache ready --file tests/fixtures/cache-ready/ready.json --json
```

:::

更多关于 R2 读写隔离、三层内容键与文档快照预热的工程细节，请参阅 [Cloudflare R2 跨仓缓存](/docs/r2-cache)。
