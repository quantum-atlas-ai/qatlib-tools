# A second worktree: one complete edit in a Lean repository

This walkthrough assumes a **Lean repository** that pins `qatlib-tools` and has the single `qatlib` CLI installed (see [Five-minute check](quickstart.md) to verify the tools checkout itself). We follow one concrete edit: when `lakefile.toml` sets `srcDir = "src"`, the source file `src/MyLib/Facts.lean` corresponds to module `MyLib.Facts`. Because package names, library targets, and module namespaces are independent in Lake, substitute your real path and module name (see [Reading `lakefile.toml`](build.md#lakefile)).

<!-- diagram:orca-workflow -->

Whether you open a worktree manually with `git worktree add` or let **Orca** manage workspaces, **every worktree owns its own mutable `.lake/packages`, `.lake/build`, and per-invocation temp directory**, while safely sharing the global Lean toolchain, `QATLIB_PKG_MIRROR`, and content-addressed `LAKE_CACHE_DIR`. Never copy `.lake` across worktrees or expose `.lake` through `sharedDirectories` (see [Resource usage and cross-volume layout](install.md#resource-footprint) and [Windows cross-volume setups and long paths](build.md#windows)).

## 1. Create the worktree (standalone Git or Orca hook)

### Option A: Standalone terminal with native `git worktree`

From your primary checkout root:

```bash
git worktree add -b fix/facts-note ../mylib-facts-check
cd ../mylib-facts-check
```

On Windows with `LongPathsEnabled=0`, enable repository-local long paths first (`git config --local core.longpaths true`; see [Install](install.md#windows-powershell)).

### Large repositories and sparse checkout

Reuse an existing suitable worktree for read-only jobs. Queue heavy checkouts one at a time per host storage volume. Keep time spent waiting in the checkout queue separate from the timeout for worktree setup. Start setup after Git has finished writing the new worktree. On a saturated volume, queue cold dependency materialization and cache prewarming in the same I/O lane.

Enable cone sparse checkout **before the first checkout** when the task needs only a few directories. From the primary checkout, choose the directories that contain the task's Lean sources, local path dependencies, and scripts.

```bash
git worktree add --no-checkout -b fix/sparse-facts ../mylib-sparse
git -C ../mylib-sparse sparse-checkout init --cone
git -C ../mylib-sparse sparse-checkout set src tests
git -C ../mylib-sparse checkout fix/sparse-facts
```

Cone mode includes each selected directory's entire subtree and the files immediately inside its ancestors, including the repository root. Selecting a directory that mixes source and large data includes both. Enabling sparsity after a full checkout still costs the initial full set of writes. Where a host cannot enable sparse checkout before populating a new tree, use a supported setup path or create the sparse tree with Git and attach it to the host.

### Option B: Automatic preparation via Orca `orca.yaml`

Install the pinned toolchain and prewarm the exact dependency commits in a persistent `QATLIB_PKG_MIRROR` during an authorized preparation window. Give the setup shell that mirror path and an absolute `LAKE_CACHE_DIR`. Set the hook policy in the project's root `qatlib.toml`.

```toml
schema = 1

[prepare.hook]
profile = "edit"
offline = true

[profiles.edit]
cache_mode = "local"
```

```yaml
setupAgentStartupPolicy: wait-for-setup
scripts:
  setup: |
    set -eu
    exec qatlib prepare --hook -C "${ORCA_WORKTREE_PATH:-$PWD}" --json
```

- When the host starts in the project root, run `qatlib prepare --hook`. In the example, the setup script passes the host's path through `-C` (also spelled `--project`).
- Standard Git linked worktrees can read dependency objects from the verified main checkout. For a bare repository, separate Git directory, or container mount, use `--from DIR` to specify a local source. It overrides `QATLIB_SOURCE_ROOT`, and relative paths resolve from the target project.
- Profile selection uses `--profile`, `QATLIB_PROFILE`, the active hook profile, then `[defaults].profile`. The root project owns `[prepare.hook]` and `[defaults]`. Combining offline preparation with `--install-toolchain` returns `2`.
- Read the credential-free receipt at the JSON result's `receipt` path. The usual path is `.lake/qatlib/prepare-receipt.json`. If the worktree lock times out, the attempt writes its own receipt so the lock owner can finish independently.
- An exit status of `0` can include `status: "deferred"`. Check `ready_for.locked_dependencies` and `ready_for.warm_cache`. Once the locked dependencies are ready, use the same profile inputs and cache path to run a target-specific check such as `lake --no-build build MyLib.Facts`. Schedule unfinished preparation separately if it exceeds the hook budget (`QATLIB_HOOK_TIMEOUT`, 90 seconds by default).

## 2. Inspect locally before downloading anything

```bash
qatlib doctor --json
```

`doctor` is strictly offline and read-only—**it never fetches dependencies, invokes Lake builds, or triggers an implicit Elan download**:
- If the pinned `lean-toolchain` release is missing or incomplete, it fails fast with exit code **`78`** (`toolchain_missing`) and prints the explicit install command.
- Otherwise it reports toolchain health, locked dependency & mirror status, resolved `qatlib.toml` inheritance provenance, pool capacity, host isolation tier, `prepare_receipt` freshness, `resource_summary` (volume watermarks, pool budget, `lake_reuse` flags, and optional duplicate measurement), and volume alignment (`hardlink_eligible` vs `copy_fallback`; see [Cross-worktree resource governance](resource-governance.md)).

If Lake reports **“No server olean generated. Ensure the module system is enabled.”**, inspect `missing_server_olean_descriptor`, `missing_local_server_olean`, or `missing_cache_server_olean`: `module` files require `.olean.server`, while legacy non-`module` files may only have base `.olean` files.

## 3. Materialize dependencies and restore caches

From the new worktree root (pass `--install-toolchain` explicitly when authorized if the pinned toolchain is not installed yet):

```bash
qatlib prepare --json
```

- `prepare` streams `QATLIB_PHASE` JSON progress to `stderr`, materializes `lake-manifest.json` dependencies (with per-package single-flight locking on `QATLIB_PKG_MIRROR`), restores configured caches, and checks cold-module count strictly across the root project's transitive import closure (never counting unimported test files inside dependencies).
- `--hook` writes a preparation receipt. `--offline` materializes missing Git packages from verified local sources and reuses local artifacts. An absent pin or broken object store fails with exit code `69`. See [Offline preparation with Lake 5](build.md#offline-prepare).

## 4. Build one target under managed admission

```bash
qatlib build MyLib.Facts --wait-admission 300
```

`qatlib build` reads `.lake/qatlib/prepare-receipt.json` and rejects redirected unsafe receipts (`status == "unsafe"`) immediately; it then runs `prepare` (or, with `--no-prepare`, confirms locked dependencies are materialized), checks the resource budget, requests a lease from the local pool (exiting `75` with `retryable: true` if busy; `--wait-admission SECONDS` waits up to that deadline), and runs Lake under the host's native supervision tier (Linux cgroup v2 / Windows Job Object). With `enableArtifactCache = true` and `restoreAllArtifacts = false`, large `.olean` artifacts stay in shared `LAKE_CACHE_DIR` rather than duplicating into every worktree (see [Cache read, write, and restore flags](build.md#cache-flags)).

## 5. Edit one file and verify with `--no-build`

Edit a docstring line in `src/MyLib/Facts.lean` without changing imports, then elaborate that single file without allowing Lake to trigger implicit dependency builds:

```bash
qatlib check src/MyLib/Facts.lean --no-prepare
```

- `qatlib check FILE.lean --no-prepare` runs managed `lake --no-build lean FILE.lean` and forwards semantic Lean options placed after `--` (for example, `-- -DwarningAsError=true`). Missing dependency artifacts return exit code `69` cleanly instead of triggering a cold rebuild.
- To run both a scoped module build and scoped EnvLint together:

```bash
qatlib check --module MyLib.Facts
```

Do not run bare `lean`, and do not judge cache readiness by scanning `.lake/build` for `.olean` files—Lake 5 serves cached artifacts directly from `LAKE_CACHE_DIR`, and `lake --no-build` is the sole authority on whether a target needs rebuilding (see [Incremental builds and single-file checks](build.md#incremental-build)).

<a id="worktree-reclamation"></a>

## 6. Reclaim worktrees safely

Keep `fix/facts-note` for the PR walkthrough. For other worktrees, check all six conditions before authorizing reclamation. Keep candidates with any missing or conflicting evidence.

1. **Identity and intent.** Bind the approved path to its canonical path, filesystem identity, Git common directory and registration, HEAD, branch, and host workspace ID where applicable. Start from `git worktree list --porcelain -z` or explicit roots. Protect the primary checkout, pinned or reserved worktrees, open PRs, active tasks, mounts, and unknown registrations or redirects.
2. **No active users.** Check host sessions, terminals, queued tasks, and processes using the checkout or its Git admin directory. On Linux, inspect process working directories, roots, open file descriptors and memory maps under `/proc`. Use equivalent evidence on other platforms. Require visibility into all relevant processes, freeze new work in a maintenance window, and repeat the checks immediately before moving the directory.
3. **No `qatlib` leases.** Use `qatlib doctor --json` and check the pool ledgers used by relevant workers, including `QATLIB_HOME/state/pool` and the XDG or legacy location when applicable. Correlate the owner, process identity, and descendants with the candidate. A worker may use `--project` from another directory. Check for active prepare operations and locks too.
4. **Clean Git state and workspace.** Read NUL-separated `git status --porcelain=v1 -z --untracked-files=all --ignore-submodules=none` with optional locks, fsmonitor, and lazy fetch disabled. Inspect the shared stash, in-progress Git operations, index flags, ignored user files, submodules, and nested repositories. Review skip-worktree or assume-unchanged entries manually unless you can prove their contents are safe. Check outgoing and incoming Git object borrowing. Inspect `objects/info/alternates` and `GIT_ALTERNATE_OBJECT_DIRECTORIES` in relevant external repositories and workers, resolving relative entries against their object directory. Keep a repository or worktree that supplies objects to any live borrower.
5. **Recoverable commits.** Verify the exact remote refs and the associated PR state. Prove ancestry against the verified remote base SHA or, for squash and rebase merges, verify the original PR head, integrated changes, and a retrievable ref for any commits you need to preserve. Check detached commits, local refs and the worktree reflog for history whose only copy is local. Preserve the necessary refs before proceeding.
6. **Frozen dry run and auditable execution.** Record approved exact paths, Git admin registrations, commit evidence, expected disk use, and the intended commands. Recheck the frozen plan under the maintenance lock. For standalone worktrees, move only approved paths to the system Trash, for example with `trash-put`, and verify each Trash record and its contents. Compare the complete set from `git worktree prune --dry-run --verbose --expire=now` to the approved Git registrations whose directories were successfully moved. Run prune only when those sets match exactly within the same maintenance window. Check the remaining registrations and refs afterward. A move to same-volume Trash can leave free space unchanged.

Normal `git worktree remove` and host deletion commands can bypass the Trash. For Orca-managed worktrees, coordinate the host's handoff and require a supported Trash path before moving a checkout. Keep the registration and checkout if the host cannot confirm that path. Keep shared mirrors and `LAKE_CACHE_DIR` outside per-worktree cleanup.

## What you have now

You have diagnosed, prepared, built one module, and verified one single-file edit in an isolated worktree on branch `fix/facts-note`. Next, push and open a draft PR in [First draft](pull-requests.md), or consult [Build, cache, and budget](build.md) for `qatlib.toml` multi-layer inheritance, the nine Lake cache flag combinations, and Windows cross-volume behavior.
