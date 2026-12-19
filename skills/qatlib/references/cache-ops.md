# Cache Operations, Baselines, and Snapshot Publishing

Use this reference when diagnosing Lake/R2 cache misses, choosing a verified build baseline, restoring documentation snapshots, or running protected cache publishing in CI.

## 1. Read-only cache inspection and truth verification

Inspect local cache identity, toolchain, and manifest alignment without mutating state:

```bash
qatlib cache inspect -C . --json
```

- Add `--remote` only when probing **public** cache manifests anonymously:

```bash
qatlib cache inspect -C . --remote --json
```

- Private R2 buckets return HTTP 400/401/403 to anonymous probes and require an authorized read-only configuration.
- **Scoped Mathlib restore**: To restore one locked official Mathlib module and its transitive imports under local resource controls, run:

```bash
qatlib cache get-mathlib Mathlib.Init -C . --json
```

- **Verify cache truth with Lake `--no-build`**: After preparation or restoration, prove that a target truly hits precompiled artifacts (rather than silently falling back to recompilation) using the exact same build inputs, toolchain, and `LAKE_CACHE_DIR` with `lake --no-build build <TARGET>`.
- **Multi-worktree native cache reuse**: Keep `enableArtifactCache = true` and `restoreAllArtifacts = false` in the root `lakefile.toml` so Lake reads large `.olean` files directly from shared `LAKE_CACHE_DIR` while each worktree retains a private writable `.lake/packages` (Lean 4.35 writes traces and `.ilean` files under dependency `.lake/build` on cold builds or first cache restores, so read-only external `--packages` trees fail with `EACCES`). Inspect `resource_summary.lake_reuse` via `qatlib doctor --json`, and run `python -m qatlib.env.inventory scan --exact --measure <worktrees...>` when sampling cross-worktree duplicate package bytes.
- **Opt-in immutable locked package pool (cross-UID / CoW reflink)**: For cross-UID read-only reuse or CoW-materialized private `.lake/build` trees, set `QATLIB_LOCKED_PACKAGE_POOL=<local-abs-path>` (disabled when unset). Publisher exports set `QATLIB_LOCKED_PACKAGE_POOL_EXPORT=1` + `QATLIB_LOCKED_PACKAGE_POOL_TRUST_DOMAIN=<label>` (`0555`/`0444` immutable seeds); cross-UID consumers set `QATLIB_LOCKED_PACKAGE_POOL_READ_ONLY=1` + the same `TRUST_DOMAIN` (never opens publisher locks or writes into the pool; requires `root`- or publisher-owned ancestor directories without `0o022` write bits unless sticky, such as `0755` under `/var/lib/...` or `/opt/...`). Without `QATLIB_LOCKED_PACKAGE_POOL_ALLOW_COPY=1`, non-reflink volumes fail closed (`reflink_unavailable`). Check pool status via `qatlib doctor --json` (`data.resource_summary.package_pool`).

## 2. Read/write separation and green baselines (`ready.json`)

Read a published baseline index (or local fixture) to select the latest verified snapshot for your OS and architecture:

```bash
qatlib cache ready --source https://cache.example.org/ready.json --json
qatlib cache ready --file ready.json --json
```

- Agents may read the latest `main` source at any time to avoid design drift, but when pinning a **compilation base**, align to a commit whose verification and cache artifacts are completely published (as reported by `ready.json` or verified CI receipts) rather than chasing half-published commits whose caches are still uploading.
- Local checkpoints under `lake-cache/checkpoints/` are host-local recovery archives only — they are never R2 published artifacts and must never be conflated with public cache readiness.

## 3. Trust-domain separation and atomic publishing

Cache writing is strictly restricted to protected CI runs with injected write credentials and verified build evidence:

```bash
qatlib cache publish -C . --expect-head FULL_40_SHA --json
```

- **Immutable objects first, pointer last**: Always upload and verify content-addressed immutable objects before switching any mutable index, manifest, or `ready.json` pointer.
- Never leak write credentials into read-only local environments, anonymous probes, or `--simulation` runs.
- Keep source promotion (moving reviewed Lean files across repositories) strictly separate from binary cache publishing.

## 4. Preheating and restoring verified documentation snapshots

Precompute `doc-gen4` analysis or HTML snapshots (schema 2) with `--dry-run` preview or local-only build, and publish only from protected CI:

```bash
qatlib cache preheat-docs --config docs-analysis.toml --dry-run --json
qatlib cache preheat-docs --config docs-analysis.toml --local-only --json
```

Restore an HTML or `doc-gen4` analysis snapshot (works with or without Lean installed; supports schema 2 `--config` with optional `--latest` fallback, or schema 1 `--snapshot`):

```bash
qatlib cache restore-docs --config docs-analysis.toml --source https://docs-cache.example.org --to /unused/dest/dir --json
qatlib cache restore-docs --snapshot SNAPSHOT_ID --to /unused/dest/dir --manifest /path/to/manifest.json --json
```

The destination directory must not already exist so installation completes atomically after SHA-256 verification. Misses return exit `69`.
