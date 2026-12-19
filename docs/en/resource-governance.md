# Cross-Worktree Resource Governance and Co-Located Reuse

When a single host runs a dozen concurrent Lean 4 worktrees—or shares hardware between interactive development and self-hosted CI Runners—disk, memory, and I/O bottlenecks rarely come from the project's own source files. Grounded in Lean 4.35 / Lake 5 measurements, this page explains where multi-worktree disk growth actually comes from, why read-only external `--packages` trees fail in practice, how bounded sub-second observation replaces expensive scans, and what can (and cannot) be shared safely between co-located dev and CI workloads.

For cache switches, the nine restore combinations, and `qatlib.toml` inheritance, see [Build environment, caching, and resource control](build.md). For zero-`sudo` Runner operations, see [Self-hosted runners](runner.md).

## 1. Where multi-worktree disk and memory pressure really comes from

In production multi-agent worktree audits, 14 active worktrees consumed roughly 65–68 GiB on disk—yet **over 95% of that footprint was not incremental build output, but duplicated physical copies of locked dependencies in every worktree**:

- A typical active worktree used **~5.7 GiB** in total, of which its own `.lake/build` was only **~164 MiB**, while `.lake/packages` took **~4.4 GiB** with sampled dependency `.olean` files showing `nlink=1` (separate physical copies per worktree).
- Wide public imports compound compile-time memory usage as well. Under Lean 4.35's `module` system, tightening unnecessary `public import Mathlib.Tactic` statements to private `import` across 72 foundational modules removed public reachability to `Mathlib.Tactic` from 474 downstream modules and reduced public Mathlib graph nodes by **35.94%** (208,338 → 133,452); on a representative upper module (`UniformCosts`), transitive Mathlib reachability dropped from 2,807 to 778 modules.

Effective resource governance therefore rests on three levers together: **narrow public imports**, **native Lake 5 content-addressed cache reuse**, and **bounded read-only observation backed by kernel cgroup limits**.

## 2. Why read-only `--packages` fails, and how native Lake 5 caching wins

Sharing a single read-only `.lake/packages` tree across worktrees is a common first instinct, but Lean 4.35.0 / Lake 5.0.0 source inspection and `strace` probes show why it breaks outside already-warm trees:

- A read-only external `--packages` tree passes **only** when every dependency build output is already warm on disk.
- During a **cold build** or a **first cache-hit restore**, Lake still creates directories and writes `Dep.trace`, `.ilean`, and `.ilean.hash` under each dependency's `.lake/build/`, failing with `EACCES` on a read-only dependency tree.

Following [ADR 0002](adr/0002-lake-cache-and-source-promotion.md), each worktree keeps its own private writable `.lake/packages` and `.lake/build`, while bulky content-addressed `.olean` artifacts live once in shared `LAKE_CACHE_DIR`. Configure the root `lakefile.toml` with:

```toml
enableArtifactCache = true
restoreAllArtifacts = false
```

### 2.1 Measured native Lake 5 cache vs. opt-in locked package pool (Linux XFS, 80 samples)

Using `scripts/benchmark_native_cache.py` on Linux x86_64 / XFS (reflink enabled) with Lean 4.35.0 (Lake 5.0.0) across 4 dependency modules (1,024 definitions), comparing four modes across **1, 2, 8, and 14** fresh independent worktrees over 5 runs each (**80 samples total**; 80/80 passed restore, import check, `lake --no-build --rehash`, and build; table excerpts 1, 8, and 14 worktrees):

| Worktrees | Mode | Private `packages` logical (MiB) | Total logical (MiB) | FIEMAP unique physical extent (MiB) | Shared reflink extent (MiB) | Physical savings vs. unpack | Restore P50 / P95 (s) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `private_unpack` (cache off) | 1.51 | 1.52 | 1.46 | 0.00 | Baseline | 0.58 / 0.84 |
| 1 | `shared_restore` (native · restore on) | 1.50 | 2.95 | 1.48 | 0.00 | — | 1.08 / 1.26 |
| 1 | `shared_direct` (native · restore off) | 0.22 | 1.67 | 1.48 | 0.00 | — | 1.26 / 1.95 |
| 1 | `locked_pool` (immutable pool · XFS CoW) | 1.50 | 1.51 | 1.47 | 2.92 | — | 2.41 / 3.75 |
| 8 | `private_unpack` (cache off) | 12.09 | 12.15 | 11.72 | 0.00 | Baseline | 0.67 / 1.17 |
| 8 | `shared_restore` (native · restore on) | 11.99 | 13.47 | 1.48 | 0.00 | **−87.4%** | 3.46 / 4.54 |
| 8 | `shared_direct` (native · restore off) | **1.73** | 3.18 | 1.48 | 0.00 | **−87.4%** | 5.90 / 6.56 |
| 8 | `locked_pool` (immutable pool · XFS CoW) | 11.99 | 12.04 | **1.50** | 13.15 | **−87.2%** | 20.90 / 32.81 |
| **14** | `private_unpack` (cache off) | 21.16 | 21.26 | **20.51** | 0.00 | Baseline | 1.32 / 1.70 |
| **14** | `shared_restore` (native · restore on) | 20.99 | 22.49 | **1.48** | 0.00 | **−92.8%** | 6.73 / 7.11 |
| **14** | `shared_direct` (native · restore off) | **3.02** | 4.48 | **1.48** | 0.00 | **−92.8%** | 10.80 / 16.00 |
| **14** | `locked_pool` (immutable pool · XFS CoW) | 20.98 | 21.07 | **1.52** | **21.91** | **−92.6%** | 30.23 / 48.03 |

- **At 14 concurrent worktrees (matching real multi-agent host density)**:
  - Within one UID and trust domain, start with native `shared_direct` (`LAKE_ARTIFACT_CACHE=true` + `LAKE_RESTORE_ARTIFACTS=false`): unique physical extents drop **92.8%** (20.51 → 1.48 MiB), private `.lake/packages` logical size drops **85.7%** (21.16 → 3.02 MiB), dependency `.olean` files resolve straight from shared cache, and restore latency stays lower.
  - When you need **cross-UID read-only consumption** or want CoW-materialized private `.lake/build` directories, opt into `locked_pool`: XFS `FICLONE` cuts unique physical extents to **1.52 MiB (−92.6%, with 21.91 MiB shared reflink extents)** while each worktree retains an isolated private writable `.lake/build` (`nlink=1`, zero symlinks, zero cross-UID hardlinks). Higher restore time reflects the consumer's independent `lake --no-build --no-cache --rehash` verification pass.
- **Measurement basis**: Size columns report the median of 5 runs; physical footprint is measured via XFS `FIEMAP` unique physical extents so neither hardlinks nor CoW reflinks are double-counted. Never treat logical `du` totals or sums across worktrees as true volume consumption.

Reproduce the benchmark locally with the same Lake binary (`FRESH_WORK_DIR` must not already exist, and `READONLY_PROJECT` points to an existing local project for read-only `doctor` timing):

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

### 2.2 Opt-in immutable locked package pool (`QATLIB_LOCKED_PACKAGE_POOL`)

When one host needs **cross-UID read-only reuse** of prebuilt locked dependencies—for instance, a dedicated publisher exports immutable seeds consumed by separate CI or developer UIDs—a single `LAKE_CACHE_DIR` cannot be shared directly. Enable `QATLIB_LOCKED_PACKAGE_POOL` explicitly (disabled by default so normal native workflows stay untouched):

| Environment variable | Purpose and constraints |
| --- | --- |
| `QATLIB_LOCKED_PACKAGE_POOL` | **Local absolute path** to the immutable seed pool root (rejects `..`, UNC paths, symlinks/reparse points, and network filesystems); unset disables the pool. |
| `QATLIB_LOCKED_PACKAGE_POOL_TRUST_DOMAIN` | Explicit trust-domain label (`[A-Za-z0-9][A-Za-z0-9_.-]{0,127}`); **required** whenever `EXPORT=1` or `READ_ONLY=1` is set and must match between publisher and consumer. |
| `QATLIB_LOCKED_PACKAGE_POOL_EXPORT=1` | Publisher export mode: writes content-addressed immutable seeds locked to `0555` directories / `0444` files for cross-UID read-only consumption (mutually exclusive with `READ_ONLY=1`). |
| `QATLIB_LOCKED_PACKAGE_POOL_READ_ONLY=1` | Read-only consumer mode: never creates or opens pool locks and never writes inside the pool; materializes seeds atomically into the worktree's private writable `.lake/build` via same-volume CoW reflink. |
| `QATLIB_LOCKED_PACKAGE_POOL_ALLOW_COPY=1` | Explicitly permits private file copy when CoW reflink (Linux `FICLONE` / macOS `clonefile`) is unavailable; unset fails closed with `reflink_unavailable`. |

Two operational and security boundaries to keep in mind:

1. **Ancestor directory permissions (`READ_ONLY=1`)**: On POSIX hosts, a read-only consumer checks the pool root and **every ancestor directory**—each ancestor must be owned by `root` or the publisher UID and must **not** be group- or world-writable (`0o022`) unless the sticky bit (`S_ISVTX`) is set. Place exported pools under `0755` parents (such as `/var/lib/qatlib-seeds/<domain>` or `/opt/qatlib/seeds/<domain>`), not `0775` user-private-group directories.
2. **Fail-closed eligibility, independent verification, and cross-UID isolation**: Only declarative `lakefile.toml` packages with clean Git checkouts and closed locked dependency graphs are eligible (`lakefile.lean`, `path` dependencies, dirty/untracked files, and tracked symlinks are rejected). After materialization, the consumer verifies artifacts with `lake --no-build --no-cache --rehash query` against a private empty cache; `qatlib check --simulation` stays completely isolated from the pool. Tested on Linux XFS between publisher UID `1001` and consumer UID `62123` (`EXPORT=1` / `READ_ONLY=1`): the consumer materialized via reflink with private `nlink=1` files, could not write publisher locks or metadata, and editing consumer copies left seed SHA-256 digests unchanged.

## 3. Sub-second bounded observation and explicit duplicate sampling

Walking entire cache directories and verifying every `.olean` mapping used to take 30–150+ seconds and added heavy I/O load on busy hosts. `qatlib doctor --json` now uses a **bounded fast metadata path** by default and includes `data.resource_summary` without walking any worktree:

- **Measured latency**: Across 30 warmed invocations on a real multi-package Lean checkout, `qatlib doctor --json` ran in **389.70 ms P50 / 426.70 ms P95**; the `resource_summary` collector (including `package_pool`) took **0.134 ms P50 / 0.333 ms P95** across 310 samples.
- **Six read-only sections inside `data.resource_summary`**:
  1. `volumes` & `alerts`: free bytes, free inodes, and watermark alerts for both the worktree volume and the `LAKE_CACHE_DIR` volume (defaults: `85%` soft, `90%` hard; override via `QATLIB_DISK_SOFT_PERCENT` and `QATLIB_DISK_HARD_PERCENT`).
  2. `host`: tightest visible cgroup `memory_limit_bytes` and `effective_cpus`.
  3. `compile_pool`: `active_leases`, `heavy_slots`, `memory_budget_bytes`, and `cpu_budget`.
  4. `lake_reuse`: `LAKE_ARTIFACT_CACHE`, `LAKE_RESTORE_ARTIFACTS`, `cache_directory`, and `same_device`.
  5. `package_measurement`: reads the bounded (`<= 64 KiB`, 24-hour TTL) receipt `${QATLIB_HOME:-~/.qatlib}/state/package-measurement.json` without scanning directories, surfacing explicit reasons (`sample_missing`, `sample_expired`) when absent or stale.
  6. `package_pool`: lock-free, scan-free status of the opt-in immutable dependency seed pool (`enabled`, `mode`: `none` / `reflink` / `copy`, `read_only_consumer`, `entries`, `usable`), reading the last materialization mode from the worktree's private `.lake/qatlib/pool-materialization.json`.

To measure cross-worktree duplicate `.lake/packages` artifact bytes explicitly and refresh that receipt without modifying any worktree:

```bash
python -m qatlib.env.inventory scan --exact --measure /path/to/wt-a /path/to/wt-b --json
```

> Pass `qatlib doctor --verify-cache --json` only when you specifically want full artifact-JSON verification and cold-build estimation.

## 4. Co-located development and self-hosted Runners: what can be shared

When interactive development and self-hosted CI share one Linux machine, sharing rules depend on **UID identity** and **trust domain** (credentialed publishing runs and untrusted PRs must always stay on separate UIDs, writable caches, and control planes):

| Resource layer | Mode A: Same UID (same trust domain) | Mode B: Cross-UID (dedicated service account) |
| --- | --- | --- |
| **Elan / Lean toolchain** | One Elan installation can serve the same pinned release; serialize installs/updates under one operator workflow and keep CI read-only. Never point CI at a personal writable Elan dir across trust boundaries. | Share an admin-maintained, read-only versioned sysroot via trusted absolute `QATLIB_REAL_SYSROOT` (or `LEAN_SYSROOT`); keep `HOME`, `ELAN_HOME`, and `LAKE_CACHE_DIR` separate per UID. |
| **Git object mirror** | Same trust domain can share `QATLIB_PKG_MIRROR` with per-package single-flight locks (it is a writable maintained mirror). | Share only a read-only Git service or immutable export consumed via `--from DIR` or read-only Git transport; never point a consumer's `QATLIB_PKG_MIRROR` at a read-only export. Scope any needed `safe.directory` to exact paths and never cross-borrow `alternates`. |
| **Native `LAKE_CACHE_DIR`** | Same UID, trust domain, volume, and compatible version can share one writable native cache; all writers and maintenance jobs must use the exact same path and lock inode. | **Do not point two UIDs at one read-only or group-writable `LAKE_CACHE_DIR`.** Keep writable native caches per UID; for cross-UID reuse, enable Section 2.2's `QATLIB_LOCKED_PACKAGE_POOL` (`EXPORT=1` / `READ_ONLY=1` with matching `TRUST_DOMAIN` and `0755` ancestor directories) so consumers materialize via CoW/copy and verify through Lake. Never share `checkpoints` across UIDs. |
| **Versioned `qatlib` wheel / venv** | Install into a protected read-only prefix (for example `/opt/qatlib/releases/<ver>/venv`) and create a new version directory on upgrade so in-flight jobs stay intact. | Same: admin installs once into an immutable prefix whose venv, interpreter, and parents are non-writable to consumers. Never import from personal dev checkouts or relocate venvs with absolute shebangs across hosts. |
| **Admission & pool ledger** | Managed builds compete on one ledger **only if they resolve the exact same `ledger.lock`**. Unmanaged processes still require kernel cgroup bounds. | Each UID maintains its own ledger. Split physical hardware across sibling kernel cgroups first, then let each UID's ledger govern admission inside its own domain. |

### Two hard boundaries that trip up co-located hosts

1. **Why cross-UID callers cannot directly share one read-only `LAKE_CACHE_DIR`**
   - `qatlib prepare` validates writability and temporary-file creation under `artifacts/` and `outputs/`, and managed invocations inject `LAKE_ARTIFACT_CACHE=true`;
   - `.fetch.lock` and single-flight locks open with `a+b`, while bare Lake processes do not participate in `qatlib` maintenance locks;
   - Linux defaults to `fs.protected_hardlinks=1`, blocking cross-UID hardlinks to another UID's files (and any shared writable inode could corrupt every consumer).
2. **Silent double-scheduling (even under the same UID)**
   - `qatlib` resolves its pool ledger by path: `${QATLIB_HOME:-~/.qatlib}/state/pool`, overridden by `XDG_STATE_HOME` / `XDG_CACHE_HOME` or an existing legacy `~/.cache/qatlib-env/pool`. **Even under the same UID, giving a Runner its own `XDG_CACHE_HOME` splits dev and CI onto two blind ledgers** that both observe the same host `MemAvailable` and oversubscribe RAM.
   - Kernel cgroups follow actual process membership: if a system-service Runner accidentally connects to an interactive user's `systemd --user` manager, child builds can move into `user-<uid>.slice` and escape the CI slice ceiling. Always verify `/proc/<pid>/cgroup` for real compiler PIDs, and keep production system Runners disconnected from interactive user managers.

## 5. Kernel-first budgets and operational guardrails

1. **Split kernel budgets before tuning software admission**: Use standard systemd drop-ins to assign finite `MemoryHigh`, `MemoryMax`, `MemorySwapMax`, and `CPUQuota` to both the interactive domain (such as `user-<uid>.slice`) and the CI slice (`qatlas-ci.slice`) so that:

   ```text
   CI ceiling + dev ceiling + host reserve <= physical RAM
   ```

   For example, a 64 GiB workstation can start with **8 GiB host reserve + 24 GiB interactive dev + 32 GiB CI**, then refine from measured `memory.events` and PSI.
2. **Disk capacity and same-volume Trash**: Linux cgroup I/O throttling does not cap disk space; manage capacity via separate volumes, project quotas, soft/hard watermarks, and scheduled maintenance. **Moving expired files to same-volume Trash does not immediately free physical filesystem blocks**—verify real relief using volume `available_bytes` before and after, not logical directory totals.
3. **Forbidden shortcuts**:
   - Never write host-wide `/proc/sys/vm/drop_caches` on shared machines;
   - Never put automatic `memory.reclaim` writes on the per-job hot path;
   - Never relax hard admission by subtracting `inactive_file` from `memory.current` (see [cgroup memory accounting](runner-troubleshooting.md#note-memory));
   - Never share a writable pool ledger or mutable `.lake` across UIDs.
