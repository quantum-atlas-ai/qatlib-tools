# Lean 验证服务 API

验证服务接收一个或多个 Lean 文件，返回可轮询的任务 ID。已部署的网关通过 VPN 访问，连接地址由部署方提供。以下路径属于网关的 HTTP API。部署或维护 Unix socket 后端时，请参阅[私有验证队列](verifier.md)。

提交与查询都需要请求头 `Authorization: Bearer <QAtlas 用户 PAT>`。PAT 必须已在 verifier 网关登记。网关向 QAtlas 校验凭据，并依据已认证的账户归属返回该账户的任务。

## 接口

| 方法和路径 | 请求 | 成功响应 |
| --- | --- | --- |
| `GET /healthz` | 无需认证 | `200`，包含 `status: "ready"` 和当前公开 Qatlib 的完整提交 `revision`。此检查只表示网关的队列 socket 就绪。 |
| `POST /api/verifier/jobs` | PAT 和 UTF-8 JSON 请求体 | `202`，返回已受理任务的 ID `{"id":"…"}`。 |
| `GET /api/verifier/jobs/{id}` | PAT；ID 为 32 个小写十六进制字符 | `200`，返回任务及其状态，包括验证失败的任务。 |

提交请求的三个字段如下。

| 字段 | 格式 |
| --- | --- |
| `key` | 1 至 128 个字符的幂等键，按账户隔离。 |
| `revision` | 完整的 40 位小写 Git SHA。新任务使用 `/healthz` 返回的版本。 |
| `files` | 非空对象，将相对 `.lean` 路径映射到源码字符串，例如 `Paper/Main.lean`。各路径段以 ASCII 字母开头，其后可用字母、数字和下划线。多文件任务保留相对路径，并可在同一组内互相导入。 |

网关要求定长请求体。源码映射规范化后的大小上限为 1 MiB，HTTP 请求体上限为 1 MiB 加 64 KiB。网络断开或响应丢失时，使用相同的 `key`、`revision` 和文件内容重试，服务会返回原 ID，文件排列顺序可以变化。版本或任意源码内容有变化时，使用新键。若要重新执行已经返回终态的任务，也需用新键。

## 提交并查询

把 `VERIFIER_URL` 设为部署方提供的 VPN 地址，把 `QATLAS_HOST` 设为 PAT 所属的 QAtlas 实例。以下示例需要 Bash、`curl`、`jq` 和已登录的 `qatlas` CLI。

```bash
: "${VERIFIER_URL:?Set the verifier base URL}"
: "${QATLAS_HOST:?Set the QAtlas host used for login}"
base=${VERIFIER_URL%/}
revision=$(curl --noproxy '*' -fsS "$base/healthz" |
  jq -er 'select(.status == "ready").revision')
pat=$(qatlas auth token --server-url "$QATLAS_HOST")

payload=$(jq -n --arg revision "$revision" '{
  key: ("lean-api-example-" + $revision),
  revision: $revision,
  files: {
    "Paper/Main.lean": "module\npublic theorem accepted : True := True.intro\n",
    "Paper/Check.lean": "module\npublic import Paper.Main\npublic theorem checked : True := accepted\n"
  }
}')
job_id=$(printf 'Authorization: Bearer %s\n' "$pat" |
  curl --noproxy '*' -fsS -H @- -H 'Content-Type: application/json' \
    --data-binary "$payload" "$base/api/verifier/jobs" | jq -er '.id')

printf 'Authorization: Bearer %s\n' "$pat" |
  curl --noproxy '*' -fsS -H @- "$base/api/verifier/jobs/$job_id" | jq .
unset pat
```

查询返回 `id`、`revision`、`digest`、`state`、`attempt` 和 `result`。其中 `digest` 是规范化源码映射的 SHA-256，`attempt` 初始为 0，执行槽每次领取任务时递增。若执行租约到期，任务可重新入队。

| `state` | 含义 |
| --- | --- |
| `queued` / `running` | 等待或正在执行，`result` 为 `null`。每隔几秒查询一次，直到出现终态。 |
| `passed` | 编译和公理审计通过，且本次要求的消费者检查通过。 |
| `failed` | 源码未通过检查，例如编译失败或依赖了 `sorryAx`。 |
| `error` | 执行环境出错或超时。 |

终态的 `result` 可能包含 `exit_code`、`diagnostic`、镜像摘要 `image`，以及表示任务是否附带原题消费者的 `assigned_consumer`。原题消费者由部署方配置。环境异常也可能返回 `result.error`。用 `state` 判断结果，`diagnostic` 用于排查。

## 错误响应

错误响应通常为 `{"error":"…"}`。

| HTTP 状态 | 含义 |
| --- | --- |
| `400` | JSON、字段或文件路径无效。 |
| `401` | 缺少有效的用户 PAT，或已登记的 PAT 已过期、撤销。 |
| `403` | PAT 未在此网关登记，或身份与登记账户不符。 |
| `404` | 路径或任务 ID 无效、任务不存在，或任务属于另一个账户。 |
| `409` | 同一账户已用此键提交不同内容或版本。 |
| `413` | 请求过大或没有有效的 `Content-Length`。 |
| `422` | 该版本当前不接收新任务。重试已受理的提交时，仍使用原内容和键。 |
| `429` / `503` | 账户配额已满，队列已满，或网关、鉴权、队列暂不可用。若响应有 `Retry-After`，按该秒数等待；重试同一次提交时保留原请求。 |
