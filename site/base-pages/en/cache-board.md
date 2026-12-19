---
title: Cache Readiness Board (ready.json)
description: Read-only stable build baseline protocol (qatlib.cache-ready/v1) and consumer verification loop for parallel and distributed Lean 4 workflows.
---

# Cache Readiness Board (`ready.json`)

Under [ADR 0004](/en/docs/adr/0004-scoped-verification-and-build-baselines), new parallel tasks can read the latest `main` source at any time to prevent design drift, but should pin their **compilation baseline** to a revision whose formal gates passed and whose precompiled cache finished publishing—avoiding accidental full cold rebuilds against half-published commits.

`qatlib cache ready` reads a published baseline index (`qatlib.cache-ready/v1`) and selects the newest compatible snapshot for the current OS and CPU architecture.

<CacheReadinessBoard />

## Schema Guarantees & Verification Boundary

- **Ready snapshots only (`status: "ready"`)**: The index uses strict two-layer verification—the outer `qatlib.cache-ready/v1` envelope lists `baselines[]`, and each pointer anchors its inner `qatlib.cache-snapshot/v1` with a canonical `snapshot_sha256` binding `commit`, `tree`, `lean`, `lake`, `platform`, `architecture`, `lock_sha256`, `input_sha256`, `gate_policy_sha256`, `artifact_manifest_sha256`, and anonymous HTTPS `publish_run` / `gate_runs` links.
- **Discovery is not proof of reuse**: `qatlib cache ready` performs read-only discovery and digest validation (≤ 1 MiB, anonymous HTTPS, 15 s timeout). Consumers still prove zero-rebuild reuse locally with `qatlib prepare` followed by `lake --no-build build <TARGET>`.
- **Clean empty-baseline semantics**: When no snapshot matches the local platform/architecture, `qatlib cache ready --json` exits `0` with `recommended: null`. Missing/unreadable sources exit `69`; malformed JSON or digest mismatches exit `1`.
- **Distinct from local checkpoints**: Host-local archives under `lake-cache/checkpoints/` are strictly local recovery caches—they never appear in a public `ready.json` index.

## Usage Examples

::: code-group

```bash [Read a published remote index]
# Pass an explicit public HTTPS URL (or set QATLIB_CACHE_READY_URL)
qatlib cache ready --source https://cache.example.org/ready.json --json
```

```bash [Read a local index or repository fixture]
# Verify the bundled fixture locally
qatlib cache ready --file tests/fixtures/cache-ready/ready.json --json
```

:::

For bucket separation, three-tier content keys, and `doc-gen4` snapshot preheating, see [Cross-repository R2 caching](/en/docs/r2-cache).
