# Private verification queue

To submit files or query jobs through a deployed gateway, see the [Lean verifier API](verifier-api.md).

On Linux, run the intake endpoint from the Tools installation. Place the SQLite database and Unix socket in a persistent directory owned by the service account.

```sh
python -m qatlib.verifier --database "$state/jobs.db" --socket "$state/verify.sock" --revision "$public_sha"
```

The trusted gateway authenticates the caller and sets `X-QAtlas-Subject`. Submit a JSON object to `POST /jobs` containing an idempotency `key`, an exact `revision`, and a `files` mapping from relative Lean file names to source text. A committed job returns HTTP 202 and an ID. A retry with the same subject, key, source and revision returns that ID. A changed input needs a new key. HTTP 429 signals an owner quota and 503 signals unavailable queue capacity or storage. Read the caller's result at `GET /jobs/<id>`.

A request for an installed release can be sent in this form.

```json
{
  "key": "paper-main-1",
  "revision": "93adf0b6c772cbd59b1197a7b3b9135548edb82f",
  "files": {"Paper/Main.lean": "module\npublic theorem accepted : True := True.intro\n"}
}
```

Repeat `--revision` to accept work for multiple installed snapshots. Queued work keeps its selected revision across a switch. A worker with one installed snapshot uses `Queue.claim(lease_seconds=..., revision=installed_sha)` to take only matching jobs. Stop admission for the old revision before draining its remaining jobs on the old worker. Workers obtain a time-limited lease and the full source bundle through `Queue.claim`. A worker records success only after scoped compilation, the independent axiom audit and the applicable consumers have passed against the selected snapshot. Expired attempts can be reclaimed and their late writes are rejected. Capacity limits cover both queued and running work.

The intake process persists jobs and serves results. Compilation and audit run in a separate worker. The gateway owns user PAT authentication and tenant permissions. Access to this Unix socket identifies a trusted service account; keep it off public networks.

Inside an isolated Lake workspace with its dependencies already prepared, workers and batch CI can use the same command for the entire submission. For example, a group may include an independent appendix and a consumer supplied by the collector to check the assigned theorem types.

```sh
python -m qatlib.verifier.check Paper.Main Paper.Appendix --consumer Assigned.lean
```

List every submitted module. The command requests their olean targets, checks the transitive axiom set of their declarations, then verifies the consumer. All three steps must succeed for exit code zero. The caller supplies the pinned read-only dependency, trusted consumers and a private writable build directory. Uploaded code also requires offline execution isolation and resource limits.

## Running a worker

Build or load a trusted Linux image for a Public commit. It must contain Tools, Python 3.11 or newer, GNU timeout, the matching Lean toolchain on PATH and a prepared Lake package at `/snapshot`. Put the full Public SHA in `/snapshot/revision` and in the image's OCI label `org.opencontainers.image.revision`. Include its lockfiles and compiled import closure. Source jobs use fresh module names such as `Paper.Main`; the collector places them in the release layout later. The unprivileged container user (UID 65532) needs read access to the compiled files and directory traversal permission.

```sh
python -m qatlib.verifier.worker --database "$state/jobs.db" \
  --revision "$public_sha" --image "$image_digest" --memory-mib 3072 --timeout 300
```

Each process serves one slot. Start two for the two-slot pilot. The worker uses the installed image by immutable digest and runs each group offline in its own container with one CPU, a memory limit, bounded temporary storage and an execution deadline. The queue database, gateway credentials and Docker socket stay on the host. Start workers for a new revision before draining the old ones. `--once` takes at most one job.

For a collector check, supply `--consumers /path/to/reviewed-consumers`. For each accepted source digest that directory holds one trusted `<digest>.lean` file. The worker mounts just that file read-only and returns an environment error if it is missing. The result records whether the consumer was included. Measure throughput as terminal verified groups per minute and report queue delay separately from execution time.
