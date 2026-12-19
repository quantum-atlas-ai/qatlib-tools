# Getting Started, Initialization, and Workspace Hooks

Use this reference when creating a new Lean 4 project, adopting `qatlib` into an existing Lean 4 repository, troubleshooting initial setup (`prepare`/`doctor`), or connecting an external workspace orchestrator.

## 1. Create or adopt a project (`qatlib init`)

`qatlib init [DIR]` inspects the target directory and automatically picks one of two safe modes:

- **Empty or new directory (`mode=create`)**: Scaffolds a minimal Lean 4 project with `lean-toolchain`, `lakefile.toml` (`enableArtifactCache = true`, `restoreAllArtifacts = false`), locked `lake-manifest.json`, and `qatlib.toml`.
  - Default `--preset qatlib` configures the pinned public Qatlib package and read-only public cache.
  - Use `--preset minimal` for a standalone Lean 4 project with no Qatlib dependency (`extends = []`).
- **Existing Lean 4 repository (`mode=adopt`)**: Never overwrites existing Lean source files, `lean-toolchain`, `lakefile`, or `lake-manifest.json`.
  - By default, adds only a missing `qatlib.toml`.
  - When `--preset qatlib` requires editing an existing `lakefile.toml`, `init` emits a minimal unified diff (`patch_required`) for explicit review; after applying it, resolve only that dependency with native `lake --keep-toolchain update Qatlib`.
- **Non-empty directory without a Lake file**: Refuses with `native_init_required`; run native `lake init` first.

Always preview filesystem actions before writing when operating autonomously:

```bash
qatlib init MyProject --dry-run --json
qatlib init MyProject --non-interactive --json
```

`init` stays offline by default. Pass `--prepare` only when network access and locked toolchain installation are authorized.

## 2. Prepare and diagnose a workspace

Inspect local state without downloading anything (fast metadata check by default; pass `--verify-cache` only when deep artifact-JSON integrity inspection is explicitly needed):

```bash
qatlib doctor -C . --json
```

Materialize locked dependencies and restore caches:

```bash
# Standard preparation (uses [defaults] from qatlib.toml)
qatlib prepare -C . --json

# Offline preparation from a verified local mirror or primary checkout
qatlib prepare -C . --from /path/to/primary-or-mirror --offline --json

# Explicit toolchain installation when exit 78 reports a missing release
qatlib prepare -C . --install-toolchain --json
```

When invoked inside a linked Git worktree without `--from`, `qatlib prepare` resolves the main checkout safely through Git common-dir validation.

## 3. Configuration layering (`qatlib.toml`)

Use versioned TOML inheritance (`schema = 1`):

```toml
schema = 1
extends = ["builtin:qatlib", "repo:Dependency#qatlib-export.toml"]

[defaults]
profile = "local"

[profiles.local]
cache_mode = "local"

[prepare.hook]
profile = "local"
offline = true
```

- Each `repo:` layer is read from that dependency's locked local Git object, never from an unverified remote branch.
- For a Lean DSL `lakefile.lean`, declare `package`, `source_roots`, and `targets` under `[project]`.
- Set `LAKE_CACHE_DIR` to an absolute shared path on the host (or empty string to explicitly disable shared cache).

## 4. Generic external tool / orchestrator hooks

`qatlib` core does not hardcode any specific IDE or orchestrator. Any workspace host that supports a post-create or setup hook should invoke a single short command and let `qatlib.toml` own the policy:

```sh
qatlib prepare --hook --json
```

Pass `--from "$SOURCE_ROOT"` (or set `QATLIB_SOURCE_ROOT`) only if the host creates standalone clones rather than linked Git worktrees. Always read `receipt` and `ready_for` in the JSON output even on exit `0` — a deferred hook reports when a follow-up preparation step is still needed.

## 5. Proxy and mirror commands

Per top-level rule #3 in `SKILL.md`, configure a controlled proxy first and use `QATLIB_GITHUB_PREFIX` only as an anonymous fallback for allowlisted public Lean repositories (`qatlib`, `mathlib4`, `physlib`, `batteries`, etc.) at exact 40-character SHAs:

```bash
QATLIB_GITHUB_PREFIX="https://mirror.example/" qatlib prepare -C . --json
QATLIB_GITHUB_PREFIX="" qatlib prepare -C . --json
```

Clear `QATLIB_GITHUB_PREFIX=""` immediately if a mirror returns HTTP 403/404/5xx.
