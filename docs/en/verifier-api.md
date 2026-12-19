# Lean verifier API

The verifier accepts a group of one or more Lean files and returns a job ID that clients can poll. Use the VPN endpoint provided by the deployment operator. These routes belong to the HTTP gateway. See the [private verification queue](verifier.md) to run or maintain the Unix-socket backend.

Send `Authorization: Bearer <QAtlas user PAT>` with every submission and lookup. The PAT must be enrolled with the verifier gateway. The gateway validates it with QAtlas and uses the authenticated account to determine which jobs the caller can read.

## Endpoints

| Method and path | Request | Successful response |
| --- | --- | --- |
| `GET /healthz` | No authentication required | `200` with `status: "ready"` and the full current public Qatlib commit in `revision`. This probes the gateway's queue socket. |
| `POST /api/verifier/jobs` | PAT and a UTF-8 JSON body | `202` with `{"id":"…"}`. The job has been accepted and can be queried by ID. |
| `GET /api/verifier/jobs/{id}` | PAT and a 32-character lowercase hexadecimal job ID | `200` with the job and its state, including jobs that failed verification. |

Submit a JSON body with these fields.

| Field | Format |
| --- | --- |
| `key` | An account-scoped idempotency key of 1 to 128 characters. |
| `revision` | The full 40-character lowercase Git SHA. Use the revision returned by `/healthz` for a new job. |
| `files` | A nonempty object mapping relative `.lean` paths to source text, such as `Paper/Main.lean`. Each path segment starts with an ASCII letter and may continue with letters, digits, or underscores. Files in a group retain their relative paths and may import one another. |

The gateway requires a fixed-length request body. The normalized source mapping is limited to 1 MiB, and the HTTP body to 1 MiB plus 64 KiB. After a disconnect or lost response, retry with the same `key`, `revision`, and source contents to get the original ID. The order of file entries may change. Use a new key if the revision or any source content changes, or to run another attempt after a job has reached a terminal state.

## Submit and poll

Set `VERIFIER_URL` to the VPN endpoint and `QATLAS_HOST` to the QAtlas instance that issued the PAT. This example uses Bash, `curl`, `jq`, and a logged-in `qatlas` CLI.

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

A lookup returns `id`, `revision`, `digest`, `state`, `attempt`, and `result`. The digest is the SHA-256 of the normalized source mapping. The attempt counter starts at zero and increments each time a worker claims the job. A job can be queued again after its execution lease expires.

| `state` | Meaning |
| --- | --- |
| `queued` / `running` | The job is waiting or executing. `result` is `null`. Poll every few seconds until a terminal state appears. |
| `passed` | Compilation, the axiom audit, and any required consumer checks passed. |
| `failed` | A source check failed, for example because a file did not compile or a declaration depended on `sorryAx`. |
| `error` | The execution environment failed or timed out. |

A terminal `result` can include `exit_code`, `diagnostic`, the `image` digest, and `assigned_consumer` to indicate whether a theorem-type consumer was attached to the job. The deployment operator supplies that consumer. An environment failure can also include `result.error`. Use `state` for the verdict and `diagnostic` for details.

## Errors

Error responses generally have the form `{"error":"…"}`.

| HTTP status | Meaning |
| --- | --- |
| `400` | Invalid JSON, fields, or file paths. |
| `401` | A valid user PAT is missing, or an enrolled PAT has expired or been revoked. |
| `403` | The PAT is unenrolled or the identity does not match the enrolled account. |
| `404` | The path or job ID is invalid, the job is missing, or another account owns it. |
| `409` | The account already used this key for a different revision or source bundle. |
| `413` | The request is oversized or has no valid `Content-Length`. |
| `422` | This revision is closed to new submissions. Retry previously accepted submissions with their original key and payload. |
| `429` / `503` | The account quota or queue is full, or the gateway, authentication service, or queue is temporarily unavailable. Honor `Retry-After` in seconds when present and reuse the original submission when retrying. |
