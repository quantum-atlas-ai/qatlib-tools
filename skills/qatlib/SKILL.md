---
name: qatlib
description: >-
  Prepare, verify, search, collaborate on, and manage caches or self-hosted runners for locked
  Lean 4 workspaces using the `qatlib` CLI. Use when initializing or adopting a Lean 4 project
  (`qatlib init`), materializing dependencies or troubleshooting `prepare`/`doctor`, editing
  Lean files with scoped verification, bounded custom scripts, or retrieval (`qatlib check`, `build`,
  `run`, `retrieve`), handling hung remote CI, managing concurrent agent worktrees or safe Trash-based
  reclamation, inspecting or publishing Lake/R2 caches, operating self-hosted runners (`qatlib runner`), or
  running pre-release simulations. Not for modifying public releases or PyPI packages without
  explicit approval.
---

# Qatlib

Use the installed `qatlib` CLI for Lean 4 workspace setup, resource-managed verification, local source retrieval, cache inspection, managed runner operations, exact-head PR evidence, and pre-release simulation.

Keep rules version-matched: run `qatlib skills get qatlib` (or `qatlib skills get qatlib --reference <topic>`) to read the exact guide bundled with the installed `qatlib` package, and `qatlib docs --list` for the full human-readable handbook.

## Non-negotiable workspace rules

These apply across every task and are stated here once:

1. **Never stall on hung remote CI or infra failures.** When remote CI hangs or fails for infrastructure reasons, record `waiting for CI`, the exact commit SHA, and the run URL in the task or PR, then move to independent work. Do not poll in a loop and do not pull a full-repository cold build back onto a local workstation.
2. **Keep every worktree's `.lake` private.** Never copy, share, or symlink `.lake` across worktrees. Share read-only artifacts through `LAKE_CACHE_DIR` and locked Git objects through `QATLIB_PKG_MIRROR`.
3. **Prefer a controlled proxy over public mirrors.** Use a controlled local/runner proxy (`HTTP_PROXY` / `HTTPS_PROXY` or runner-scoped checkout proxy) as the primary network path. `QATLIB_GITHUB_PREFIX` only fetches allowlisted public Lean dependencies anonymously and must never receive private repository credentials.
4. **Separate trust domains and require explicit authorization for heavy or publishing actions.** Never run `qatlib check --full --allow-local-heavy`, `qatlib cache publish`, `qatlib pr merge`, or public release actions without explicit approval.
5. **Reclaim worktrees through the system Trash only.** Never bypass Trash with `rm` or plain `git worktree remove` unless explicitly authorized.

## Quick routing (load only the reference you need)

Read only the reference matching your current task via `qatlib skills get qatlib --reference <topic>` (or directly from `references/<topic>.md`). Do not load unrelated references into context.

| Reference | Load when | Do NOT load for |
| --- | --- | --- |
| [`getting-started`](references/getting-started.md) | Installing `qatlib`, creating or adopting a Lean 4 project (`qatlib init`), running first `prepare`/`doctor`, configuring `qatlib.toml` inheritance, wiring an external workspace hook (`qatlib prepare --hook`), or setting up proxy/mirror access | Routine Lean proof edits, multi-worktree merges, or R2 cache publishing |
| [`verify-and-ci`](references/verify-and-ci.md) | Editing `.lean` files, searching locked declarations (`qatlib retrieve`), narrowing minimal imports, running scoped `check`/`build` or bounded custom scripts (`qatlib run`), applying the early-stop counterexample workflow, or handling remote CI queues/hangs | Worktree reclamation, batch integration, or R2 publishing |
| [`collaborate`](references/collaborate.md) | Running concurrent agent worktrees, sparse-checkout before first checkout, single-writer shared catalog discipline, small-batch integration, exact-head `qatlib pr`, pre-release simulation (`qatlib check --simulation`), or 6-point safe worktree reclamation | Single-file Lean debugging or cache miss triage |
| [`cache-ops`](references/cache-ops.md) | Diagnosing cache misses (`qatlib cache inspect`), selecting a verified public baseline (`ready.json`), running `--no-build` truth checks, restoring documentation snapshots, or publishing caches from protected CI | Routine Lean proof writing or source promotion review |
| [`runner-ops`](references/runner-ops.md) | Inspecting self-hosted Runner status without `sudo` (`qatlib runner doctor`), planning or running Runner-UID maintenance (`maintain`), staging systemd units (`render`), running job `preflight`, or tuning co-located dev + Runner resource budgets | Routine Lean proof edits or PR source promotion |

## Exit codes

| Exit | Meaning and immediate action |
| --- | --- |
| `0` | Completed cleanly (for `prepare --hook`, still inspect `receipt` and `ready_for` in case setup was deferred). |
| `1` | Operational failure, policy block, or verification error; read diagnostics before retrying. |
| `2` | Invalid CLI arguments or plan schema; fix invocation rather than retrying. |
| `69` | Missing, invalid, or stale dependency, lock, cache, Runner status snapshot, documentation snapshot, or retrieval index; inspect with `doctor`, `runner doctor`, or `cache inspect`. |
| `75` | Local admission pool is busy, Runner maintenance deferred for an active job/lock, or Skills maintenance lock is busy; wait with a bounded `--wait-admission SEC` or yield to another task. |
| `78` | Locked Lean toolchain missing; install explicitly with `qatlib prepare --install-toolchain` when authorized. |
| `124` | Step deadline elapsed; narrow scope or inspect slow phase rather than blindly re-running. |
| `130` / `143` | Signal termination (`SIGINT` / `Ctrl-C`, or `SIGTERM`); write transactions abort cleanly without leaving partial state. |
