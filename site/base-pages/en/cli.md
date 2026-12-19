# `qatlib` CLI & Exit Codes

`qatlib` (also invocable as `python -m qatlib`) is the single public entry point of this package. It organizes daily Lean 4 worktree, native Lake 5 cache, self-hosted Runner ops, documentation snapshot, pre-release simulation, and exact-head PR workflows into **12 top-level commands**, shipped together with the bilingual handbook and bundled Agent Skill (`skills/qatlib/SKILL.md`).

<OrcaWorkflowDiagram />

## All 12 Top-Level Commands

<div class="qt-cli-grid">

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib init [DIR]</code><span class="qt-badge qt-badge--tier-native">create / adopt</span></div>

Inspects the target directory automatically: scaffolds a locked Lean 4 project in an empty directory (`mode=create`, `--preset qatlib|minimal`), or safely attaches `qatlib.toml` / emits a reviewable unified diff for an existing Lake repo (`mode=adopt`, never overwriting source files or locks). Supports `--dry-run`, `--non-interactive`, `--json`, and explicit `--prepare`.

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib runner doctor | maintain | render | preflight</code><span class="qt-badge qt-badge--tier-core">zero-sudo Runner ops</span></div>

Thin lifecycle wrapper for self-hosted Runners: `doctor --snapshot FILE [--max-age SEC]` reads non-secret health snapshots without `sudo`; `maintain --config FILE [--apply]` plans or applies bounded retention as the Runner UID and publishes `status.json`; `render --config FILE --output DIR` stages `user` or `system` systemd units plus opt-in fixed Polkit wrappers; `preflight` checks in-job watermarks, tools, and anonymous network reachability (see [Self-hosted runners](/en/docs/runner#qatlib-runner)).

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib prepare</code><span class="qt-badge qt-badge--tier-native">idempotent · hook</span></div>

Verifies the pinned toolchain, materializes `lake-manifest.json` dependencies, and restores shared caches. `--offline` materializes exclusively from verified local Git sources (`--from DIR` / `QATLIB_SOURCE_ROOT` / `QATLIB_PKG_MIRROR`); `--install-toolchain` explicitly authorizes toolchain installation; `--hook` runs bounded `[prepare.hook]` setup and writes `.lake/qatlib/prepare-receipt.json`.

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib build [TARGET...]</code><span class="qt-badge qt-badge--tier-core">managed build</span></div>

Builds explicit or profile-default Lake targets under local pool leases and cold-build budgets. Use `--no-prepare` when dependencies are already materialized, `--wait-admission SEC` to queue for slots, and `--allow-local-heavy` to explicitly authorize heavy local tasks.

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib check ...</code><span class="qt-badge qt-badge--tier-core">scoped / simulation</span></div>

Select exactly one mode: `FILE.lean [-- LEAN_ARGS]` (managed `lake --no-build lean`), `--module MOD` (targeted build + scoped EnvLint), `--lint`, `--test`, `--full`, `--against PKG` cross-library conflict scan, or `--simulation PLAN.json [--dry-run]` (isolated pre-release rehearsal using Lake native `--packages` overrides).

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib run ... -- PROGRAM [ARG...]</code><span class="qt-badge qt-badge--tier-core">bounded custom command</span></div>

Runs custom audit, IR, or probe scripts (such as `lake env bash ...`) inside the same local pool and strict per-task OS hard limits as `build` and `check`. Requires an explicit `--`, with `-C DIR`, `--profile`, `--cpu` (default `1`), `--memory-mib` (default `4096`, minimum `2048`), `--timeout` (default `300`s), and `--wait-admission`. Injects the pinned Lean/Lake runtime when `-C` contains `lean-toolchain` without implicit prepare/network fetches, does not add `--json`, and passes streams and exit codes through verbatim (see [Running Custom Commands](/en/docs/build#qatlib-run)).

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib doctor [--verify-cache] [--json]</code><span class="qt-badge qt-badge--accepted">local read-only</span></div>

Inspects the pinned toolchain (exiting `78` if missing), locked dependencies and local mirrors, resolved `qatlib.toml` inheritance provenance, shared pool state, host isolation tier, prepare receipt, and bounded `resource_summary` (volume watermarks, pool budget, `lake_reuse`, and optional duplicate measurement) without network access or lease acquisition. Defaults to a sub-second fast metadata path (`verification_mode: "fast"`); pass `--verify-cache` for full artifact-JSON verification and build estimation.

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib retrieve index | query | literature</code><span class="qt-badge qt-badge--accepted">offline lookup &amp; MCP</span></div>

Offline lookup without starting Lean: `index [-C PATH] [--changed]` and `query [TEXT...]` search local `lakefile.toml` source indexes; `literature lookup|search|audit|export|serve-mcp` reads digest-pinned versioned literature snapshots and ships a zero-extra-dependency stdlib read-only stdio MCP server.

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib cache ...</code><span class="qt-badge qt-badge--tier-core">6 cache &amp; doc ops</span></div>

- `inspect [-C PATH] [--remote]`: check input fingerprints and probe public manifests anonymously;
- `ready [--source URL | --file PATH]`: read published `ready.json` baselines (see [Cache Readiness Board](/en/cache-board));
- `get-mathlib Mathlib.MOD [--gh-proxy URL | --no-gh-proxy]`: restore one locked Mathlib module under local resource controls;
- `preheat-docs --config TOML` / `restore-docs`: precompute and verify-restore `doc-gen4` analysis/HTML snapshots (schema 1/2);
- `publish --expect-head FULL_SHA`: atomic publishing strictly from protected CI with write credentials.

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib pr checks | merge</code><span class="qt-badge qt-badge--tier-core">exact-head guard</span></div>

Reads commit-bound check evidence across GitHub and Gitea (distinguishing skipped, queued, and missing jobs); `merge --expect-head FULL_SHA [--method squash|merge|rebase] [--delete-branch]` enforces the exact 40-character head SHA server-side.

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib docs [TOPIC]</code><span class="qt-badge qt-badge--accepted">offline handbook</span></div>

Reads the packaged handbook offline with `--lang zh|en`; `--list` enumerates topics, `--path` prints a topic file path, and `--skill-path [NAME]` locates the bundled Skill.

</div>

<div class="qt-cli-card">
<div class="qt-cli-card__cmd"><code>qatlib skills ...</code><span class="qt-badge qt-badge--tier-native">7 Skill actions</span></div>

Manages the bundled Plan A Agent Skill: `list`, `get NAME [--references | --reference TOPIC]`, `path NAME`, `installed`, `install`, `update`, and `uninstall` (with `-C PROJECT` / `--dir DIR`, `--dry-run --json` previews, and Trash-based uninstall—see [Bundled Agent Skills](/en/skills)).

</div>

</div>

::: tip Native Tool Boundary
Keep routine full-text source searches on `rg` / `git grep`, type-shaped lookup on local Loogle / `lean-lsp-mcp`, and routine PR creation, commenting, and branch management on `gh` / Gitea CLI and your workspace host (see [ADR 0001](/en/docs/adr/0001-pragmatic-tooling-handbook-and-skills)).
:::

## Exit Codes & Structured Output Contract

This section is the single reference for exit codes and JSON output envelopes:

- **Standard `--json` output**: prints a schema `1` JSON object to `stdout` (`schema, command, status, exit_code, retryable, data, diagnostics`).
- **Promotion simulation receipts**: `qatlib check --simulation PLAN.json --json` emits its dedicated `qatlib.promotion-simulation/v1` envelope.
- **Progress and error lines on `stderr`**: preparation logs timed `QATLIB_PHASE {...}` lines; managed execution and admission error paths emit a single-line `QATLIB_RESULT {...}` record on `stderr` (direct-return commands such as usage exit `2`, snapshot miss `69`, or simulation receipts do not guarantee a `QATLIB_RESULT` line).
- **`qatlib run` pass-through contract**: `qatlib run` omits `--json` and forwards `stdin`/`stdout`/`stderr` and child exit codes verbatim (normalizing POSIX signals to `128 + signal`); control-plane exits (`2`, `75`, `78`, `124`) are distinguished from child exits via `stderr` diagnostics.

| Exit | Typical `category` | `retryable` | Meaning & Recommended Action |
| --- | --- | --- | --- |
| <span class="qt-badge qt-badge--accepted">0</span> | — | — | Completed or read-only observation succeeded. Always inspect JSON `status` and key fields: `prepare --hook` may report `deferred`, `init --dry-run` may report `patch_required`, and `cache ready` may return `recommended: null`. |
| <span class="qt-badge qt-badge--danger">1</span> | `resource_admission` / `command_failed` / `remote_inspection` | `false` | Build/check failure, static policy refusal, unauthorized heavy local work, digest/schema mismatch, or remote inspection error. |
| <span class="qt-badge qt-badge--proposed">2</span> | `usage` | `false` | Invalid CLI flags, mutually exclusive options, or malformed query input; fix the invocation rather than retrying. |
| <span class="qt-badge qt-badge--proposed">69</span> | `cache_admission` / `snapshot_unavailable` | Transient transport only | Missing dependency, cache, doc snapshot, or retrieval index; incomplete offline source; missing/invalid/stale `runner doctor` status snapshot; or Lake `--no-build` (child exit 3) confirming a rebuild is required. |
| <span class="qt-badge qt-badge--tier-core">75</span> | `resource_admission` | `true` | Local build pool full, host memory temporarily tight, `runner maintain` coordination busy (preserving prior `last_success_at`), or Skills maintenance lock busy; retry with `--wait-admission SEC` or yield. |
| <span class="qt-badge qt-badge--danger">78</span> | `toolchain_missing` | `false` | Pinned `lean-toolchain` release missing or incomplete (never downloaded implicitly); authorize installation with `qatlib prepare --install-toolchain`. |
| <span class="qt-badge qt-badge--proposed">124</span> | `timeout` | `false` | Child process, simulation stage, Runner maintenance, or SQLite query deadline elapsed; narrow scope or inspect `QATLIB_PHASE` and `doctor --json`. |
| <span class="qt-badge qt-badge--muted">130 / 143</span> | — | `false` | OS/user signal termination (`SIGINT` / `Ctrl-C` = `130`, `SIGTERM` = `143`, outside the CLI-defined exit list); `init` and `skills` write transactions abort cleanly without leaving partial state. |

## Common Configuration Snippets

::: code-group

```yaml [Generic external host hook (e.g. orca.yaml)]
setupAgentStartupPolicy: wait-for-setup
scripts:
  setup: |
    set -eu
    exec qatlib prepare --hook --json
```

```toml [Project qatlib.toml]
schema = 1
extends = ["builtin:qatlib", "repo:UpstreamPkg#qatlib-export.toml"]

[defaults]
profile = "local"

[prepare.hook]
profile = "local"
offline = true

[profiles.local]
jobs = 1
lean_threads = 2
cache_mode = "local"
```

:::
