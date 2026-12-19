# Multi-Agent Collaboration, Promotion Simulation, and Worktree Reclamation

Use this reference when coordinating multiple concurrent agent worktrees, integrating batches, checking exact-head PR evidence, simulating an upstream release before cutover, or safely reclaiming finished worktrees.

## 1. Concurrent worktree discipline

- **One writer per worktree.** Reuse a clean existing worktree for read-only inspection; give every editing agent its own dedicated worktree with its own private `.lake`. Before scaling concurrency, inspect `qatlib doctor --json` (`resource_summary`: volume watermarks, compile pool, and optional `package_measurement`); if the host also runs a self-hosted Runner, load [`runner-ops`](runner-ops.md).
- **Serialize heavy checkouts per storage volume.** Start setup timeouts only after Git finishes materializing files.
- **Apply sparse-checkout before the first checkout on large repositories.** Adding sparsity after a full checkout still pays the full initial checkout cost:

```bash
git worktree add --no-checkout /path/to/wt -b topic-branch BASE_SHA
git -C /path/to/wt sparse-checkout init --cone
git -C /path/to/wt sparse-checkout set <task-sources> <path-deps> <scripts>
git -C /path/to/wt checkout
```

- **Single writer for shared root catalogs.** Avoid having many concurrent PRs edit the same central aggregator/index file; keep leaf PRs isolated and update shared catalogs in small, serialized integration batches.
- **Small-batch integration and split on failure.** Merge independent leaf slices in small batches to amortize serial queue cost; if a batch fails, bisect and isolate the failing slice instead of blocking healthy peers.

## 2. Exact-head PR evidence and conditional merge

Use native forge tools (`gh` / `tea`) for routine PR reading and comments. Use `qatlib pr` when commit-exact check verification or race-free merge is required:

```bash
qatlib pr checks 123 --expect-head FULL_40_SHA --json
qatlib pr merge 123 --expect-head FULL_40_SHA --method squash --delete-branch --json
```

Only call `qatlib pr merge` after verifying all required checks on that exact SHA and obtaining explicit merge authorization.

## 3. Pre-release simulation (`qatlib check --simulation`)

Before publishing a refactored or promoted upstream candidate to a public repository, validate downstream cutover in an isolated sandbox without touching official branches, locks, or `ready.json`:

```bash
qatlib check --simulation PLAN.json --dry-run --json
qatlib check --simulation PLAN.json --json
```

- Supports **Scenario A (`mode="candidate"`)** for an existing candidate upstream commit/branch and **Scenario B (`mode="overlay"`)** for assembling a reviewed file closure onto an upstream baseline.
- Uses Lake native `--packages FILE` (`type=path`) overrides in private `state/simulations/<run-id>/` storage, verifying upstream build, retired duplicate source removal, cross-package conflict scans, ordinary `module` consumer probes, and kernel axiom audits.
- Simulation receipts (`qatlib.promotion-simulation/v1`) are local handoff evidence only and never advance public `ready.json` or publish caches.

## 4. Safe worktree reclamation (6-point Trash checklist)

Before reclaiming any finished worktree, verify all six conditions under a maintenance lock:

1. **Identity & intent**: Bind the exact checkout path to its host identity and confirmed completion/approval.
2. **Zero active references**: Confirm no live sessions, processes, open file descriptors, memory maps, or `qatlib` admission leases touch the path.
3. **Clean working tree**: Inspect NUL-separated `git status`, `git stash list`, ignored files, and nested Git repositories for unrecovered work.
4. **No broken Git object borrowing**: Check both directions of `.git/objects/info/alternates` so removing this tree cannot orphan another checkout.
5. **Verified commit recoverability**: Confirm commits exist on authoritative remote refs (or verify exact integrated diff for squash/rebase merges).
6. **Trash-only removal & verified prune**: Freeze the dry-run list, move approved directories to the system Trash, verify every Trash record, and run `git worktree prune` only after `git worktree prune --dry-run --verbose --expire=now` lists exclusively the verified Trash-moved registrations.

Never reclaim a host-managed worktree through a path that bypasses Trash when the host lacks a verified Trash workflow.
