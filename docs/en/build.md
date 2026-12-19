# Build Environment, Caching, and Resource Control

For post-build axiom allowlists, zero-`sorry` gates, downstream interface checks, and kernel replay, see [Lean proof verification and axiom auditing](verification.md).

This page serves as a topic-by-topic reference manual. For a hands-on walkthrough in a second worktree or Orca workspace, start with [Open a second worktree in a Lean repository](worktrees.md). Expected timing for an initial Lean toolchain download or dependency build is covered at the end of the [five-minute check](quickstart.md).

<!-- diagram:worktree-cache -->

For shared build artifacts and documentation snapshots, see [Cross-repository R2 caching](r2-cache.md). To identify where time goes during a restore or rebuild, see [Actions stage timing and cache fallback](actions-timing.md). For multi-worktree native cache measurements and co-located Runner boundaries, see [Cross-worktree resource governance and co-located reuse](resource-governance.md).

<a id="lakefile"></a>

## How to Read `lakefile.toml`

In the Lake build system, top-level fields in `lakefile.toml` declare package-wide metadata and default behaviors, while `[[lean_lib]]` entries define individual library build targets and `[[require]]` entries declare external dependencies. Note that Lake keeps the package name, library target name, and Lean module namespace independent of one another—they do not need to match.

In the typical configuration below, all Lean source files live under `src/`, so the source path `src/MyLib/Facts.lean` maps directly to the Lean module path `MyLib.Facts`:

```toml
name = "ExampleProject"
version = "0.1.0"
defaultTargets = ["MyLib"]
srcDir = "src"
enableArtifactCache = true
restoreAllArtifacts = false

[[lean_lib]]
name = "MyLib"
roots = ["MyLib"]
globs = ["MyLib.*"]
```

| Field | Default and Core Purpose |
| --- | --- |
| Package `name`, `version` | `name` must be declared explicitly in TOML configurations; `version` defaults to `0.0.0` when omitted. Note that the Lean compiler toolchain version is pinned independently by `lean-toolchain` in the project root and is unaffected by this field. |
| Package `defaultTargets` | The default target list Lake builds when running `lake build` without explicit target arguments; defaults to `[]` when omitted in TOML. Every entry must match an actual declared library or other buildable target. |
| Package and library `srcDir` | Both default to `"."`. The package-level `srcDir` is resolved relative to the package root, whereas the library-level `srcDir` is resolved relative to the package-level `srcDir`. Lake combines the two to locate module source files. |
| Package and library `moreLeanArgs` | Both default to `[]`. During a build, package-level arguments are passed to the Lean compiler first, followed by library-level arguments. Because these flags are hashed in full into the build trace, changing them can invalidate existing build artifacts. |
| Package and library `weakLeanArgs` | Both default to `[]`. They follow the same package-then-library ordering, but are placed before regular Lean arguments when invoking the compiler. Unlike regular arguments, weak arguments are excluded from the build trace hash, making them suitable only for auxiliary options that never alter artifact semantics or verification outcomes. |
| Library `name`, `roots` | `name` uniquely identifies the library target; when `roots` is omitted, `name` also serves as the default root module. `roots` explicitly declares the list of root modules governed by the library—all declared root modules and their submodules belong to this library. |
| Library `globs` | Glob rules specifying which modules to enumerate actively when building the library. When omitted, Lake loads only the `roots` themselves and recursively builds the modules they actually import. Setting `"MyLib.*"` enumerates both the root module and all of its submodules, whereas `"MyLib.+"` enumerates only its submodules. Without an umbrella root module that aggregates imports across the library, Lake does not scan the full directory tree by default. |
| `[[require]]` and `lake-manifest.json` | Declares external dependency names and their sources (Git repositories, local file paths, or package registries); Git dependencies accept `rev` to target a specific branch, tag, or commit hash. Once dependency resolution completes, Lake locks the resolved sources and exact checked-out revisions of all direct and transitive dependencies in `lake-manifest.json`. Committing this manifest to version control is essential for consistent team builds; to upgrade a specific dependency, run `lake update <package>` and carefully review the resulting manifest diff. |

[Lake v4.35 Reference](https://lean-lang.org/doc/reference/4.35.0/Build-Tools-and-Distribution/Lake/) · [TOML Decoder](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Load/Toml.lean) · [Library and Argument Configuration](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Config/LeanLib.lean)

<a id="modules"></a>

## Module Public Interfaces

In the Lean v4.35 module system, source files declared with `module` may only import files that also adopt the `module` convention. Refactoring or migrating a project should therefore proceed bottom-up: modularize low-level foundational dependencies first, then advance upward through higher-level consumer modules.

Inside a `module`, all symbol and theorem declarations default to `private`. To expose names to downstream modules, mark individual declarations with `public` or place a group of declarations inside a `public section` block. When downstream modules need to inherit an imported module's public interface transitively, re-export it with `public import`. Whenever downstream code needs to unfold the definition of a specific constant or theorem, verify that the defining module marks it with `@[expose]`, and validate this thoroughly with concrete examples that rely on unfolding. Pay special attention to unit tests: ordinary non-`module` files are permitted to read private declarations from `module` files directly, so writing unit tests in non-`module` files can easily mask visibility failures that genuine downstream `module` consumers would hit at compile time.

[Lean v4.35 Modules Reference](https://lean-lang.org/doc/reference/4.35.0/Source-Files-and-Modules/)

<a id="incremental-build"></a>

## Incremental Builds and Single-File Checking

When you run `qatlib build <Module>` (which runs managed `lake build <Module>`), Lake builds the target module and its dependency chain bottom-up using the source import graph and input trace hashes, reusing any matching local or cached artifacts directly. Keep imports limited to the leaf modules actually needed; before compiling, run `qatlib doctor --json` to inspect the locked toolchain, dependency pins, pool capacity, and local estimates.

To check a single file under active editing without triggering cascading builds, run `qatlib check <File.lean> --no-prepare` (managed `lake --no-build lean <File.lean>`, forwarding semantic Lean options placed after `--`). Missing prerequisites exit `69` immediately; build them selectively via `qatlib build <Module>` and rerun `qatlib check <File.lean> --no-prepare`. To run both a scoped module build and scoped EnvLint, run `qatlib check --module <Mod...>`. Never invoke bare `lean` or judge readiness by walking `.lake/build`, which misses artifacts served directly from shared `LAKE_CACHE_DIR`.

[Lake v4.35 CLI Implementation](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/CLI/Main.lean)

<a id="qatlib-run"></a>

### Running Custom Commands Under Hard Limits (`qatlib run`)

Keep standard builds, single-file checks, and project lint/test drivers on `qatlib build` and `qatlib check`. When a repository needs to run custom verification, IR/C export, or numerical probe scripts (such as `lake env bash ...` or `lake env python3 ...`) inside the same local admission pool, lease-loss abort path, process-tree cleanup, and strict per-task OS hard limits, use `qatlib run`:

```bash
qatlib run -C . --cpu 1 --memory-mib 4096 --timeout 1500 --wait-admission 600 -- \
  lake env bash scripts/verify-ir.sh
```

- **Explicit separator and defaults**: Requires `--` before `PROGRAM [ARG...]` (executed directly as `argv`, never implicitly wrapped in a shell). Supports `-C DIR` (default: cwd), `--profile`, `--cpu` (default `1`), `--memory-mib` (default `4096`, minimum `2048`), `--timeout` (default `300`s), and `--wait-admission`; an enclosing `QATLIB_STAGE_DEADLINE` continues to bound both admission wait and execution.
- **Locked runtime without implicit prepare**: When `-C` contains `lean-toolchain`, `qatlib run` injects the installed pinned toolchain, cache environment, and applicable POSIX compiler overlay, but **never** runs `prepare`, fetches from the network, or publishes remote caches (prepare prerequisites explicitly with `qatlib prepare`). `lake env ...` is permitted; bare `lake build` (without targets) and `lake lint`/`lake test` exit `2` and point to `qatlib build`/`check`.
- **Strict per-task hard limits (no fake protection)**: `--cpu` and `--memory-mib` bound only the current task and never enlarge the shared pool. Linux requires a verified per-invocation systemd user scope (on managed Runners, verify the user scope respects the tenant's parent slice); native Windows uses the Job Object launch gate and hard limits (refusing non-empty `heavy_patterns`); macOS and Linux environments lacking per-task hard controllers refuse before launching the workload. Never nest `qatlib build`, `check`, or `run` inside a `qatlib run` child script, which would acquire a second lease on the same pool.
- **Verbatim pass-through and exit codes**: Does not offer `--json`; `stdin`, `stdout`, `stderr`, and child exit codes pass through verbatim (POSIX signals normalize to `128 + signal`). Control-plane exits (`2` usage, `75` pool busy/wait timeout, `78` missing toolchain, `124` supervisor deadline) are distinguished from child exits via `stderr` diagnostics.

### CI admission waits and structured failure results

Set `--wait-admission` on the command that acquires the shared pool lease:

```bash
qatlib prepare --profile ci --wait-admission 1200 --json
qatlib build --profile ci --no-prepare --allow-local-heavy --wait-admission 1200
qatlib check --full --profile ci --no-prepare --allow-local-heavy --wait-admission 1200
```

`--wait-admission SECONDS` bounds total waiting time for host memory and pool leases in one invocation (`0` tries once; omitting it fails immediately on host memory pressure while pool waits default to `QATLIB_POOL_WAIT_TIMEOUT` = 300s). Task, pool, and CPU hard ceilings always apply.

After restoring locked caches, `qatlib prepare` counts cold modules strictly across the **root project's transitive import closure** (never counting unimported test files inside dependencies) and accepts archive timestamps from clean, lock-matched dependencies; Lake validates actual inputs by `depHash` and `--no-build`.

Parse the single `stderr` JSON line prefixed with `QATLIB_RESULT ` (or `stdout` with `--json`) for `exit_code`, `category`, and `retryable`:

| Exit code | Category | Meaning |
| --- | --- | --- |
| `75` | `resource_admission` | Pool is full or available host memory is temporarily insufficient (`retryable: true`; retry with `--wait-admission`) |
| `69` | `cache_admission` | Cache, lock, or snapshot unavailable, or `--no-build` confirmed a rebuild is needed (`retryable: true` on transient transport timeouts) |
| `78` | `toolchain_missing` | Pinned `lean-toolchain` release missing or mismatched (never implicitly downloaded via Elan shim; run `qatlib prepare --install-toolchain`) |
| `1` | `resource_admission` | Unauthorized heavy local run (pass `--allow-local-heavy` after approval), static budget exceeded, missing required hard limits, or lost lease |
| `1` | `command_failed` | Lean/Lake compilation, lint, test, or axiom audit failed; inspect diagnostics |
| `124` | `timeout` | Module or stage deadline elapsed; cancellation preserves signal exit codes |

On Linux, managed execution prefers a systemd user scope with CPU and memory controllers or sufficient enclosing cgroup v2 hard limits. Set `QATLIB_USE_SYSTEMD_SCOPE=1` on a controller-enabled Linux runner when hard limits are mandatory.

With an official pinned Mathlib dependency, run `qatlib cache get-mathlib Mathlib.Init` to restore one module and its transitive imports. The command materializes missing dependencies from the existing lock. On first use, building the Mathlib cache client runs under the local resource pool, process timeouts, and platform resource controls. Use `--gh-proxy URL` for supported public Git fetches or `--no-gh-proxy` to turn off the Qatlib GitHub prefix.

### Large local builds on a prepared worktree

Obtain approval for heavy local execution first. If the entire job is already authorized and the dependencies have been prepared, a full reservation can avoid the cost of walking the import graph and opening thousands of traces. For example, in the library root replace `MyLib` with your Lake target.

Use the first command with prepared dependencies in the same worktree. The second targets the workspace interface when you need to reserve the full resource budget.

```bash
qatlib build --no-prepare --allow-local-heavy --no-checkpoint-save MyLib
```

```bash
python -m qatlib.env.workspace run --no-prepare --allow-local-heavy --reserve-full-budget \
  --no-checkpoint-save --jobs 2 --lean-threads 2 --memory-budget 16GiB \
  --json -- lake build MyLib
```

- `--reserve-full-budget` checks the Git checkout and dependency locks and budgets all requested compiler slots, including the maximum configured heavy slots. A mismatched checkout, a cloud-only policy or insufficient capacity stops the command. Pool leases, CPU and memory limits, timeouts and Lake trace validation still apply. The receipt reports unknown cache counts as `null`. Keep the standard path for estimates, cold-module and reverse-dependency counts.
- On POSIX the managed Lake worker count follows `--jobs`. Each Lean invocation separately receives `--lean-threads` and its share of the memory budget. If a single proof needs more memory, reduce the number of jobs before retrying. Increasing the heavy slot limit does not increase per-process memory.
- On POSIX, use the compiler overlay with `--jobs 6 --lean-threads 2 --memory-budget 36GiB --heavy-patterns '*LargeTable.lean' --heavy-jobs 1 --heavy-job-slots 3` for exceptional files. Ordinary compilers reserve one slot and receive a 6,144 MiB Lean limit. One matching compiler can reserve three slots and receive 18,432 MiB while the three remaining slots handle ordinary tasks. Threads per compiler and the aggregate task cap stay fixed. Slots are released on process exit. The default weight is one. Higher weights require a matching pattern, at least 2 GiB per slot and a weight no larger than the total slot count. This allocation applies to compiler processes using the overlay. Direct Lean invocations retain their separate controls.
- When several heavy modules queue ahead of ordinary modules, add `--lake-lookahead 3` to the weighted POSIX configuration above. Lake then has nine dispatch workers sharing six compiler slots. With six heavy submissions, one heavy compiler can occupy three slots while three ordinary compilers use the remaining slots. The option defaults to zero, cannot exceed `--jobs`, and requires `--heavy-job-slots` greater than one. Waiting wrappers count towards the aggregate memory limit. Longer bursts can still fill the dispatch window.
- Use `--no-checkpoint-save` for repeated fixes in the same worktree. It skips the automatic checkpoint scan and ZIP write after success, failure or interruption. Keep the worktree’s `.lake/build` and Lake cache, fix the error and rerun the same command. Lake decides which outputs to rebuild from the inputs and traces. No additional ZIP is available from this run if you delete the outputs or switch worktrees. This flag is mutually exclusive with `--checkpoint-on-failure`. Preparation still restores existing checkpoints. Use `--no-prepare` as above when dependencies are already prepared.
- `--checkpoint-on-failure` keeps successful outputs in the worktree without archiving them. A failed or interrupted command still archives newly completed modules when possible. Leave this flag off for recovery across fresh worktrees. Without new traces the automatic checkpoint step reports `unchanged` and leaves the previous archive untouched. Restore verifies its contents before writing.
- Run preparation and compilation in sequence on an I/O-bound disk. Time dependency checkout, unpacking, admission, actual Lean work and recovery separately. The standard build, lint and kernel audit remain required for a complete verification.

### Paired build cost checks

Run the same version 1 incremental benchmark specification against two prepared, disposable checkouts on the same runner. Retain both reports. Pair runs by case name and assign repeated trials to the same group. Alternate the order of the checkouts between trials. Keep cache state and resource limits fixed. A small warm check can be described as follows.

```json
{
  "schema_version": 1,
  "measure_rss": true,
  "measure_storage": false,
  "cases": [
    {
      "name": "trial-1", "group": "register", "cwd": ".",
      "cache": "warm", "change": "new_leaf",
      "fingerprint_files": ["Check.lean"],
      "commands": {"lean_check": ["lake", "--no-build", "lean", "Check.lean"]}
    }
  ]
}
```

Place the spec next to the Lake configuration. Add trial-2 and trial-3 for the default three-pair minimum. Run trusted specs under the usual controls. The following example requires the median of the paired elapsed-time ratios and the largest paired RSS ratio to stay within a chosen budget.

```bash
python -m qatlib.env.incremental_bench spec.json > candidate.json
python -m qatlib.env.build_regression baseline.json candidate.json \
  --phase lean_check --max-time-ratio 1.10 --max-rss-ratio 1.05
```

Ratios are candidate divided by baseline. The example ceilings are configurable. For `lake_build`, use `--max-extra-modules 0` to reject increases in reported Built counts. The manager records a digest of commands and selected environment settings. It cannot verify hardware equivalence or the declared cache state. Check those independently. GNU time on Linux reports the largest single-process RSS in KiB, which excludes simultaneous usage by other processes. Disable storage scans to avoid walking the whole build tree between short trials. Exit codes are 0 for a pass, 1 for an exceeded budget and 2 for invalid comparisons. Missing, failed or inconsistent trials are never silently discarded.

Each phase retains a 128 KiB diagnostic tail. A separate counter reads every byte, deduplicating module names by digest without exporting them. When `output_truncated` is true, the module budget requires both `stream_complete` and `built_stream.complete` and matching byte totals. Lines over 128 KiB, more than 131,072 distinct modules, and truncated legacy reports make the count unavailable. Failed jobs retain their observed progress but cannot pass the gate. Quiet commands may hide build events, so zero reported events cannot establish that nothing was rebuilt.

<a id="cache-flags"></a>

## Cache Read/Write and Restoration Flags

The two core flags governing artifact cache behavior—`enableArtifactCache` (corresponding to `LAKE_ARTIFACT_CACHE`) and `restoreAllArtifacts` (corresponding to `LAKE_RESTORE_ARTIFACTS`)—are defined exclusively at the package level; individual `[[lean_lib]]` targets do not repeat these fields. During a build, Lake computes the effective value of each flag independently for **every package** participating in the build: it reads the package's own explicit configuration first, falling back to the workspace default if unset; the workspace default checks the corresponding environment variable first and finally falls back to the root package's field. The two resolution chains are independent and evaluated in strict order.

| Package Being Built | Lookup Precedence (First Valid Setting Wins) |
| --- | --- |
| Root Package | Root package explicit setting → Corresponding environment variable → Lake default behavior |
| Dependency Package | Dependency explicit setting → Corresponding environment variable → Root package setting → Lake default behavior |

When parsing environment variables, Lake recognizes `true`, `false`, `1`, and `0` as boolean values; empty values or unrecognized strings are treated as unset. Note an important subtlety: if the root package explicitly declares `restoreAllArtifacts = false`, exporting `LAKE_RESTORE_ARTIFACTS=1` in the environment will not override the root package's own setting, yet that environment variable still serves as the workspace default—leaking into and affecting any dependency packages that do not explicitly configure the flag. Conversely, any explicit setting declared by a dependency package itself always takes precedence over both environment variables and the root package configuration.

Once resolved through this two-level hierarchy, the two flags yield nine behavioral combinations. Assuming a module target that supports caching by default, no reusable artifacts in the local worktree, and a hit in the shared cache, Lake operates as follows:

| Resolved `enableArtifactCache` | `restoreAllArtifacts` Unset | `restoreAllArtifacts = false` | `restoreAllArtifacts = true` |
| --- | --- | --- | --- |
| **Unset** (cache readable, not writable) | Reads from the shared cache and restores the full set of local artifacts | Same as left (read-only path still restores all artifacts locally) | Same as left; restores the full set of local artifacts |
| **`true`** (cache readable and writable) | Uses large files such as `.olean` directly from the shared cache; restores only lightweight artifacts required on disk such as `.ilean` | Same as left (recommended mode; saves substantial disk space) | Restores the full set of artifacts to the local worktree regardless of file size |
| **`false`** (cache neither readable nor writable) | Falls back completely to worktree-local compilation and hash tracking | Same as left (local build and trace tracking) | Same as left (`restoreAllArtifacts` does not re-enable a disabled shared cache) |

In writable mode (`enableArtifactCache = true`), a cold build (cache miss) still compiles the target locally first and then automatically writes and registers the generated artifacts into the content-addressed shared cache pool. Disabling full restoration (`restoreAllArtifacts = false`) primarily governs routine reuse on subsequent cache hits; it does not mean every build output can stay off the local disk—targets that editor integration relies on locally (such as `.ilean`) are still fetched into the worktree on demand. In addition, if a remote hit provides only a compressed `.ltar` archive without unpacked, directly consumable artifacts, Lake unpacks it in the current worktree before continuing; likewise, specific commands that repackage or publish artifacts may explicitly trigger local restoration.

For cache storage paths, both bare Lake and `qatlib` follow `LAKE_CACHE_DIR`'s three-state semantics: **non-empty** uses the explicit shared cache directory; **unset** follows the active Elan toolchain or system cache; an **explicit empty string `""`** disables shared cache discovery and falls back to `.lake/cache` inside the worktree. `qatlib prepare` and `qatlib build` inject `LAKE_ARTIFACT_CACHE=true` as the workspace default while leaving `LAKE_RESTORE_ARTIFACTS` unset so explicit package-level settings keep final authority. Multi-worktree projects should set `enableArtifactCache = true` and `restoreAllArtifacts = false` in their root package.

[Package Configuration](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Config/PackageConfig.lean) · [Resolution Order](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Config/Monad.lean) · [Workspace and Cache Location](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Config/Workspace.lean) · [Module Artifact Read/Write](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Build/Module.lean)

<a id="qatlib-module-cache"></a>

### Restore selected Qatlib modules in a downstream project

Install the project's pinned Lean toolchain. From an empty directory, create a project, restore the exact module used by its example and check the file.

```bash
qatlib init FirstCircuit
qatlib cache get-qatlib -C FirstCircuit --with-mathlib Qatlib.Concepts.Circuit.Reversible.QuantumCircuit.ReversibleCopy.Bennett
qatlib check -C FirstCircuit --no-prepare FirstCircuit.lean
```

For an existing project, skip the first step. From its root omit `-C FirstCircuit` and pass one or more fully qualified module names from your imports. This command requires an official Qatlib Git commit pinned in `lake-manifest.json`. It may materialize missing dependency sources at those pins. Omit `--with-mathlib` when upstream artifacts are ready. That flag permits bootstrapping the official Mathlib cache client and requests the direct Mathlib imports of the selected Qatlib modules. Prepare other boundaries such as Physlib and Archive first. The selector rejects the Qatlib root, facets and file names.

If local artifacts exist, Lake checks them with downloads and builds disabled. Remote recovery uses only a matching revision or input-tree manifest. The tool registers the complete hash mapping and lets Lake fetch artifacts along the selected targets. A miss stops the command. Retry the same selection once the missing artifacts are available. A partial restore never records a full-package receipt. Regular `qatlib prepare` and `qatlib init --prepare` still use general preparation.

#### Select signed artifacts for the entire project

Use this mode when the project pins the official Qatlib Git SHA directly and already has matching upstream Git checkouts and the same compiler environment. Obtain the original verification receipt, detached signature and complete Lake mapping from the release. Verify the fingerprint of an independently trusted Ed25519 public key and keep it outside the project. The command uses OpenSSL 3. Stop if any evidence is unavailable.

```bash
# Run at the project root. The variables name the original local files.
qatlib cache get-qatlib --project-inputs --receipt "$RECEIPT" \
  --signature "$SIGNATURE" --trusted-key "$PUBLIC_KEY" \
  --plan-from "$FULL_MAPPING" --json
```

`--plan-from` verifies a local mapping offline and lists direct roots, transitive modules, source paths, embedded consumers and digests. Omit `--plan-from "$FULL_MAPPING"` to check the complete remote mapping and fetch only missing Qatlib archives in the closure. Each archive must pass both Lake's native hash and the signed SHA-256 check. Lake checks the targets without compiling. The tool then checks each module's signed compiler outputs. Local hits still require Lake and signature verification. General preparation and explicit module requests retain their existing behavior.

Coverage includes all tracked and unignored Lean files in the Git checkout, including roots, tests, examples and scripts. The scanner reads top-level Python Lean string literals and named `PROBE_SOURCE` and `LEAN_SOURCE` literals, including names ending with either suffix. Materialize generated consumers and snippets from other languages as visible `.lean` files first. Unresolved probes, ignored Lean files, aggregate imports and dependency drift stop preparation. Use a direct Qatlib dependency in `lakefile.toml` and the same upstream dependency set pinned by Qatlib. Other packages still require their own cache setup. Results always report `complete_revision: false`. Run whole-library acceptance separately.

<a id="cache-layout"></a>
## Three Cache Types and Worktrees

| Cache Source | Core Data Flow and Storage Topology |
| --- | --- |
| Local Lake artifact cache | Lake first indexes its artifact mapping table by build input hash, then locates bulky binary outputs such as `.olean` and IR files inside the shared global cache directory by content hash. Under the "read/write enabled, full restore disabled" mode described earlier, cache hits let Lake consume these large files directly without copying them into every worktree. This content-addressed design is highly portable and relies neither on filesystem reflinks nor on cross-volume hard links. |
| R2 cloud artifacts via `qatlib prepare` | Each worktree checks out its own dependency sources strictly according to `lake-manifest.json`, with per-package single-flight locking on `QATLIB_PKG_MIRROR`. For packages configured with remote R2 storage, `prepare` probes **exact commit → same-input mapping → topological ancestor** and treats **only** HTTP `404` as a confirmed miss. Verified objects install into `LAKE_CACHE_DIR/artifacts` and register via `lake cache add`; matching local checkpoints provide an independent fast path. |
| Mathlib ecosystem cache | Downloads and unpacks precompiled Mathlib archives via `lake exe mathlib/cache get`. Under the standard Lake layout, unpacked build outputs live under `.lake/packages/mathlib/.lake/build/` in the current worktree; compressed archives and unpacked outputs occupy separate disk space. |

Keep each worktree's `.lake/packages`, `.lake/build`, and setup state private. Place shared mirrors and caches in persistent host directories within a single trust domain. See [Safe worktree reclamation](worktrees.md#worktree-reclamation) before moving a checkout.

<a id="offline-prepare"></a>

### Offline preparation with Lake 5

Set `QATLIB_PKG_MIRROR` to a persistent host directory. In an authorized online preparation window, run `qatlib prepare --profile local --json` in a fresh checkout of the same lock to populate the mirror's `.lake/packages/<name>` repositories. Use a local profile with `cache_mode = "local"` to skip remote artifact restoration in that window. Check that the mirror holds the exact commits and their object histories.

`qatlib prepare --profile local --offline --json` uses only the installed toolchain, local Git sources and local artifacts. Before starting Lake, it checks every missing Git dependency's canonical repository identity and exact commit, reads the locked snapshot's objects, and checks the commit ancestry. Git validates the required historical objects during the full transfer. An upstream URL in the lock identifies the repository, and transport uses verified local `file://` URLs, including across volumes. Shallow, promisor, redirected or borrowed object stores are rejected. An explicit `LAKE_PKG_URL_MAP` must use verified local sources for the named locked Git packages. Missing sources, missing pins, and corrupt required objects exit `69` without network fallback.

Lake materializes packages privately under the worktree lock. `qatlib` checks the resulting HEADs and compares the manifest byte for byte. Existing exact Git checkouts and local path dependencies can be reused. An incomplete or different checkout with content is left for inspection before retrying. Use trusted Lake project configuration and host-level network isolation if it can launch arbitrary processes.

For local artifacts, set `LAKE_CACHE_DIR` to an absolute cache path and set `enableArtifactCache = true` and `restoreAllArtifacts = false` in the root `lakefile.toml`. Check package-specific settings and `LAKE_RESTORE_ARTIFACTS` for overrides. Local checkpoints and existing artifacts remain available offline. Verify the actual target with `--no-build` after checking the [Orca receipt](worktrees.md).

<a id="github-acceleration"></a>

## Public GitHub Acceleration

Prefer a controlled network proxy first; when only anonymous public Lean Git dependencies need acceleration, follow [Controlled Proxy and Optional Public Lean Git Mirror](install.md#network-proxy).

<a id="windows"></a>

## Windows Cross-Volume Setups and Long Paths

In typical Windows deployments, developers often place the cache directory on the system drive (for example, `C:\lake-cache`) while keeping active worktrees on a separate data drive (for example, `D:\work\project`). Because NTFS restricts hard links to a single volume, attempting to create a cross-volume hard link fails with an error analogous to POSIX `EXDEV` (the exact Windows error code and message vary by calling layer). Placing the cache and worktrees on different drives is nevertheless a valid, fully supported configuration—the key is understanding how each build stage behaves across volume boundaries:

| Stage | Cross-Volume Behavior and Handling |
| --- | --- |
| Lake reading shared artifacts directly | Lake reads target artifact files directly from the cache volume without creating cross-volume hard links, so splitting the cache and worktrees across drives has no adverse impact. |
| Lake materializing artifacts or writing back to cache | When restoring missing `.ilean` files or performing a full restore, Lake tries to create a hard link first and transparently falls back to copying the full file into the worktree if cross-volume linking fails. Likewise, when registering newly compiled outputs into the shared cache, Lake writes the artifact byte stream directly into the cache whenever a hard link cannot be established. Note that if full restore mode is enabled, this copy fallback consumes real disk space on the worktree volume. |
| Installing R2 cloud artifacts via `prepare` | Although temporary state for downloading artifact hash mappings may live inside the worktree, binary artifact downloads and staging directories always reside inside `LAKE_CACHE_DIR`. Verified staged files publish into `artifacts/` atomically via non-overwriting `os.link` on POSIX and **same-volume atomic `rename` on Windows** (distinct from Lake's own cross-volume hard-link→copy restore fallback). **This publishing step has no cross-volume copy fallback**, so never symlink or redirect `artifacts/` onto another drive—keep all of `LAKE_CACHE_DIR` on one writable local NTFS volume. |

To avoid path-length issues caused by deeply nested directories on Windows, place workspaces and cache directories near drive roots under short base paths whenever possible. Keep the boundary between the two Windows long-path mechanisms distinct: setting `core.longpaths=true` in Git for Windows lifts path-length limits only for Git's own operations, whereas removing the legacy 260-character `MAX_PATH` limit across Win32 APIs requires both enabling `LongPathsEnabled` in the system registry and having each executable explicitly declare `longPathAware` in its application manifest. Long-path compatibility must therefore be verified separately across Lake, Python, external archive extraction utilities, and the system Recycle Bin. Note also that enabling long-path support does not lift NTFS's physical restriction against cross-volume hard links.

[Lake save/restore implementation](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Build/Common.lean) · [Windows hard links](https://learn.microsoft.com/en-us/windows/win32/fileio/hard-links-and-junctions) · [Win32 path length limitation](https://learn.microsoft.com/en-us/windows/win32/fileio/maximum-file-path-limitation) · [Git for Windows](https://gitforwindows.org/git-cannot-create-a-file-or-directory-with-a-long-path.html)

When cloning a repository with deeply nested paths for the first time, run `git clone --config core.longpaths=true <URL>` so the setting takes effect from the initial checkout and is inherited automatically by linked worktrees of that repository. Python environment creation has its own cross-volume path: if the `uv` cache lives on `C:` while a virtual environment lives on `D:`, `uv` falls back to copying files when cross-volume hard links fail. It may still print a hard-link fallback warning after a successful install, and those copied files consume disk space on the virtual environment's volume.

Keep the following line-ending, cache-reuse, and multi-worktree behaviors in mind on Windows:

- **Lake and Mathlib `CRLF → LF` line-ending normalization**: When diagnosing unexpected cache misses, run `git ls-files --eol` to inspect index line endings, worktree line endings, and `.gitattributes` rules. Even when `core.autocrlf=true` checks out LF index blobs as CRLF files in the worktree, Lean 4.35's Lake calls `crlfToLf` along `Module.recFetchInput → Hash.ofText`. The normalized source hash is one input to `depHash`. Mathlib's `Cache/Hashing.lean` likewise applies `crlfToLf` before computing its download cache keys. Consequently, whenever the Git revision and objects, target platform, dependency lock, and compiler flags match, LF and CRLF checkouts share the exact same R2 manifest and Lake module cache keys. Cache lookups rely on Git object hashes and native Lake keys rather than adding a separate raw-byte lock over checked-out working tree files. Note that the root repository's `.gitattributes` applies only to its own files—each Lake Git dependency checks out files under its own attributes. On Windows, when `qatlib prepare` materializes locked Git dependencies through Lake, it sets `core.autocrlf=input` for that child process so newly checked-out dependencies preserve upstream stored line endings (while honoring explicit upstream attributes), and existing CRLF checkouts continue to compare normalized content when checking for local modifications.
- **Native cache reuse and cross-volume copy fallback**. In a native Lean `4.35.0` test on Windows, LF and CRLF checkouts of the same module produced identical `depHash` digests, and Lake reported `Reused` in the CRLF worktree. When restoring the `.ilean` from a `C:` shared cache into a `D:` worktree, Lake logged error `4037` for the hard-link attempt. It copied the file and exited successfully. For measured disk and memory figures, see [Resource usage and cross-volume layout](install.md#resource-footprint).
- **Concurrent `prepare` locking and cache reuse**. On Windows, worktrees preparing against the same shared cache serialize preparation through `.fetch.lock` in the cache directory. Incremental builds in separate worktrees can still run concurrently. Run `qatlib prepare` in each worktree so it restores artifacts for that worktree. The cold-module estimate scans only the root project's transitive import closure, accepts archived outputs from clean, lock-matched dependency checkouts, and checks root project output timestamps against source and configuration timestamps. Lake validates inputs and artifacts by `depHash` when it uses them.

[Lake 4.35 module inputs](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Build/Module.lean) · [Lake 4.35 text hash](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/Build/Trace.lean) · [Mathlib 4.35 cache hashing](https://github.com/leanprover-community/mathlib4/blob/56a005855ea17e0b0958f73ec801ae140b0a1679/Cache/Hashing.lean)

On Windows, managed `qatlib build` and `qatlib check` runs—as well as cache-preparation runs that invoke compilation—execute through native Lake while using a Windows Job Object to enforce hard CPU and memory limits across the entire process group. Because the default configuration ships with a non-empty list of heavy-module matching patterns and Windows lacks the dedicated POSIX compiler wrapper required to allocate isolated execution slots for matched heavy modules or inject per-invocation `-M` memory caps, managed Lake fails fast if it detects non-empty heavy-module rules on Windows. On Windows hosts, explicitly set `heavy_patterns = []` in `qatlib.toml` or `~/.qatlib/env.toml` and verify that the setting has taken effect via `qatlib doctor --json`. For details on Job Object process-tree initialization and lifecycle cleanup, see [Runner Process Isolation](runner.md#windows-job-object).

<a id="note-concurrency"></a>

## Multiple Worktrees and Concurrency Budgets

During concurrent builds, `qatlib` requests scheduling leases from the **resolved build pool ledger** based on the total core count (`jobs × lean_threads`) and the declared memory budget. For example, two simultaneous build jobs each configured with 4 processes and 4 threads account for 32 CPU quota units in that ledger. Note that the ledger is **path-scoped** rather than automatically host-wide across different UIDs or divergent `XDG_CACHE_HOME` settings: only callers resolving the exact same `ledger.lock` share one software ledger, while OS-level CPU quotas, hard memory limits, and timeout termination are enforced by each platform's native backend. For co-located dev + Runner ledger pitfalls and kernel budget splitting, see [Cross-worktree resource governance and co-located reuse](resource-governance.md).

Before scaling up concurrency or invoking heavy targets, run `qatlib doctor --json` and `qatlib cache inspect --json` to inspect host headroom, pool leases, and cache readiness. Platform enforcement capabilities also differ: Linux pairs cgroup v2 transient scopes with a dedicated compiler wrapper for fine-grained heavy-module slot reservation and memory clamping, whereas macOS lacks an OS-level aggregate process-group hard memory limit equivalent to Linux cgroups or Windows Job Objects. Workloads requiring strict hard memory isolation should therefore run on operating systems capable of enforcing rigid resource limits.

[Runner and Process Troubleshooting](runner.md)

<a id="configuration"></a>

## Configuration Precedence and Multi-Layer `qatlib.toml` Inheritance

With no explicit configuration present, `qatlib` computes the baseline host resource pool automatically:
- **Memory Pool**: Takes the smaller of "available host memory after subtracting the host system reserve" and "the strictest visible cgroup memory quota," rounded down to whole MiB. The host reserve applies specifically to the system-level physical memory metric and equals the larger of `2 GiB` or `10%` of total physical RAM.
- **CPU Pool**: Reads physical/logical core count, CPU affinity, system `cpuset` assignment, and cgroup CPU quotas, taking the intersection of cores permitted across all four constraints.

Under the default scheduling policy, a single build invocation typically receives roughly half of the system's available CPU and memory pool:
- **CPU budget allocation**: Capped at 8 cores per build; when capacity permits, at least 2 cores are always reserved for foreground host responsiveness.
- **Memory budget allocation**: Capped at 16 GiB per build; if the global memory pool has less than 4 GiB available, the budget is bounded strictly by actual detected capacity.
- **Thread and process sizing**: Each Lean compiler process is assigned at most 2 concurrent threads by default (automatically falling back to 1 thread on single-core constrained hosts), while parallel job count is further bounded by a capacity model estimating roughly 4 GiB of memory per compiler process. If available system resources fall below admission thresholds, `qatlib` blocks and refuses to schedule the run (exit `75` if pool or memory admission times out)—free up host resources first or move the task to a machine with sufficient capacity. Run `qatlib doctor --json` at any time to emit a machine-readable report showing host capability, pool leases, active configuration provenance, and prepare receipt freshness.

### Explicit N-Layer `qatlib.toml` Inheritance

To allow downstream repositories and sub-projects to reuse upstream R2 cache coordinates, promotion policies, and budget constraints without hardcoding a fixed three-tier hierarchy, `qatlib.toml` supports explicit acyclic `extends` lists:

```toml
schema = 1
extends = [
  "builtin:qatlib",
  "repo:MyUpstream#qatlib.toml",
]

[budget]
max_cold_modules = 15
max_reverse_modules = 15
require_explicit_local_heavy = true
```

- `builtin:qatlib` pulls in the built-in Qatlib default cache coordinates and promotion policy; non-Qatlib repositories simply omit it and declare their own `[cache.*]` tables.
- `repo:<pkg>#<path>` resolves `<path>` strictly from the **locked checkout** of Lake dependency `<pkg>` recorded in `lake-manifest.json` (never from unpinned network URLs or parent directory traversal), recursively following its `extends` DAG with cycle detection and deterministic field-level merging.
- For backward compatibility, repositories that still carry `[tool.qatlib-env]` in `pyproject.toml` or a legacy `qatlib-env.toml` continue to load cleanly until migrated to `qatlib.toml`.

The configuration layers below are ordered strictly **from lowest to highest precedence**; when the same key appears in multiple layers, higher-precedence layers unconditionally override lower ones. Use `qatlib doctor --json` to inspect effective values and provenance:

| Precedence (Low to High) | Configuration Layer | Scope and Resolution Rules |
| :---: | --- | --- |
| 1 (Lowest) | Defaults and project inference | Conservative defaults dynamically probed from host hardware and cgroup limits; parses library roots, test roots, and `srcDir` from `lakefile.toml`, and adheres to the repository's [Architecture Decision Records](adr/README.md). |
| 2 | Runner compatibility config | External Runner instance configuration file pointed to by `QATLIB_RUNNER_CONFIG`. |
| 3 | User-level host settings | Reads `~/.qatlib/env.toml` first. When `QATLIB_HOME` is set, keys in `$QATLIB_HOME/env.toml` override matching keys from the default file. |
| 4 | Shared project policy (`qatlib.toml` DAG) | Resolves `qatlib.toml` and its explicit `extends` DAG (`builtin:qatlib`, `repo:<pkg>#<path>`). Legacy `[tool.qatlib-env]` / `qatlib-env.toml` files remain readable as a fallback. |
| 5 | Worktree-local overrides | `.qatlib-env.local.toml` in an individual worktree root. When a secondary worktree does not define its own file, it inherits the primary checkout's local file read-only. |
| 6 | Environment variable overrides | Ephemeral per-host or CI environment variables such as `QATLIB_POOL_BUDGET_MIB`, `QATLIB_POOL_CPU`, `QATLIB_JOBS`, and `QATLIB_LEAN_THREADS` (which takes precedence over native `LEAN_NUM_THREADS`). |
| 7 (Highest) | Per-invocation CLI flags | Ephemeral flags passed directly on the command line at runtime, such as `--profile`, `--wait-admission`, `--no-prepare`, or `--allow-local-heavy`. |

- **Threshold semantics and ad-hoc overrides**: Setting `max_cold_modules` or `max_reverse_modules` to `0` strictly forbids local cold builds or reverse-dependency rebuilds of that category. During ad-hoc debugging, override caps via `QATLIB_MAX_COLD_MODULES` and `QATLIB_MAX_REVERSE_MODULES`. Misspelled unknown keys or mismatched field types fail fast at startup and pinpoint the offending file and field path.
- **Heavy-build exemptions and exit codes**: `--allow-local-heavy` applies only to the current invocation and remains bound by the global pool, OS cgroup/Job Object limits, and lease timeouts. `qatlib` uses stable exit codes across all commands: `0` success, `1` build/verification failure, `2` usage/argument error, `69` warm cache or snapshot unavailable (cold-build budget blocked), `75` temporary admission/pool wait timeout (retryable), `78` locked Lean toolchain missing or host configuration incomplete (fail fast without implicit Elan download), and `124` timeout.

<a id="local-paths"></a>

## Local Data Directories

Run `qatlib doctor --json` to inspect the resolved absolute paths for each local storage area; `doctor` is strictly read-only and creates no directories on disk. In the table below, the tool home directory denotes `${QATLIB_HOME:-~/.qatlib}`:

| Data Category | Default Location | Path Overrides and Compatibility Rules |
| --- | --- | --- |
| User configuration file | `~/.qatlib/env.toml` | Keys in `$QATLIB_HOME/env.toml` override matching keys from the default file. |
| R2 credentials file | `${QATLIB_HOME:-~/.qatlib}/secrets` | `QATLIB_R2_KEY_FILE` takes highest precedence. Read-only cache restores on public buckets need no credentials; write keys are only read during `qatlib cache publish`. |
| Build pool state and lease ledger | `${QATLIB_HOME:-~/.qatlib}/state/pool/ledger.json` and `ledger.lock` | When `XDG_STATE_HOME` or `XDG_CACHE_HOME` is set, resolves to `qatlib-env/pool` under that XDG directory (or existing legacy `~/.cache/qatlib-env/pool`). Even under the same UID, diverging `XDG_CACHE_HOME` values split callers into separate ledgers; see [Cross-worktree resource governance](resource-governance.md). |
| Cross-worktree duplicate sample receipt | `${QATLIB_HOME:-~/.qatlib}/state/package-measurement.json` | Written atomically by `python -m qatlib.env.inventory scan --exact --measure` (`<= 64 KiB`, 24h TTL) and read in sub-millisecond time by `qatlib doctor --json` under `resource_summary.package_measurement`. |
| Worktree preparation receipt | `<worktree>/.lake/qatlib/prepare-receipt.json` | Written atomically by `qatlib prepare` / `qatlib prepare --hook`. Contains manifest/config hashes, mirror sources, and host capability; never stores credentials. |
| Retrieval index database | `${QATLIB_HOME:-~/.qatlib}/retrieve/<corpus-key>.sqlite3` | See [Searching Lean code and documentation](lean-docs.md) for ripgrep, local Loogle, `lean-lsp-mcp`, and `doc-gen4` `api-docs.db` usage. |
| Lake artifacts and local checkpoints | `LAKE_CACHE_DIR` (or active toolchain default) | `LAKE_CACHE_DIR` takes highest precedence (an empty string `LAKE_CACHE_DIR=""` disables Lake caching); when unset, follows the active `elan` toolchain's default cache directory. |

Concurrent managed builds within the same trust and scheduling domain should resolve the same pool ledger and lock file (across separate UIDs or cgroups, split hardware ceilings at the kernel layer first). Before archiving or relocating a ledger directory, drain all active builds in that pool and align tool versions across callers. Each engineering repository continues to own the Git branch and working-tree state of its own worktrees.
