# How Shared Work Enters a Public Library

## Division of Responsibilities with Per-Repository Promotion Guides

This guide describes the general technical workflow by which shared work moves from an incubation repository into a staging validation repository, and subsequently enters a public library as part of an official release. Mechanisms shared across projects—whole-file dependency collection, consumer probes written as ordinary Lean modules, incremental bibliography merging, and cross-library conflict checks—are documented centrally in this handbook. Concrete directory layouts, metadata requirements, review roles, and admission criteria are maintained by each repository's own `promote` skill, which links back to this handbook.

## Phase 1: Migrating Whole Files and Validating in the Staging Repository

Migration starts from the modules slated for publication and recursively collects in-project dependencies along the `import` chain, distinguishing which modules are already provided by the receiving repository or its external dependencies. Source code should be migrated as complete `.lean` files, preserving all instances, documentation comments, and private helper lemmas within each file. If a dependency is missing, or if a different implementation already exists at the target path in the receiving repository, resolve the interface conflict before continuing the migration; for dependencies and unmigrated modules left behind in the source repository, record the reasons so the receiving side can review them.

When a project adapter is available, you can call the Python interface `qatlib_search.promotion_closure.candidate_closure` to help assemble the migration closure: the caller first verifies the dependency lock, then passes the candidate modules, source library root, and applicable import rules. This interface parses source code strictly in read-only mode. Under normal conditions, it returns a dependency-first list of whole files along with each file's import relationships; if any error is detected, it returns only the diagnostics and the import relationships read so far, leaving the migration list empty.

When synchronizing bibliographic references, invoke the Python helper module `qatlib_env.promotion` (or integrate it into your repository's promotion script) to precheck target `docs/references.bib` against the incremental file in read-only mode: merging preserves existing bytes verbatim and appends only unrecorded raw entries, blocking the write on same-key content conflicts. Meanwhile, the incremental repository continues to validate references jointly against the locked public bibliography and its own incremental file; see [Incremental Bibliography](lean-docs.md#bibliography) for details.

Beyond running the project's static checks and build, staging validation must verify the actually exposed interfaces from the perspective of an external ordinary `module`. For example, import and exercise the candidate module in `verification/Consumer.lean`:

```lean
module
import MyLib.Facts

#check MyLib.Facts.some_fact
```

```bash
qatlib prepare --json
qatlib check verification/Consumer.lean --no-prepare --json
```

A consumer probe should cover realistic call patterns with minimal imports: restate key theorem signatures with `example`, invoke functions promised to be computable from an ordinary `def`, and verify definitions promised to unfold using `rfl` or restricted `simp`. Using plain `import` ensures that the probe strictly respects the visibility boundaries downstream consumers actually face (see [Module Visibility](build.md#modules)). At runtime, `qatlib check` validates the target Lean file under managed resource isolation using already-prepared dependency artifacts. When intentional interface renames are involved, record an explicit migration table (`old`, `new`, `reason`) in the promotion notes.

<a id="check-export"></a>

### Checking Development-Only Legacy Interfaces

When refactoring and renaming, the source repository may—per project conventions—retain legacy aliases or test-forwarding files for one release cycle to leave migration headroom for work in progress. Such transitional items must be explicitly marked with a standalone line comment `-- promotion: dev-only`, and their old names, new names, and paths must be recorded in the current batch's migration list. When exporting to the receiving repository, strip all marked temporary aliases and forwarding files and update consumers to use the new interfaces; `@[deprecated]` declarations maintained by the public library under its own compatibility policy may remain as usual.

```bash
rg -n '^[[:space:]]*--[[:space:]]*promotion:[[:space:]]*dev-only\b' MyLib/Facts.lean verification/Consumer.lean
```

Cover every target Lean file exported in the current batch, including new files not yet tracked by Git. When strict skipping of block comments and string literals is needed, call the built-in read-only Python checker `qatlib_env.promotion.check_export`. After the scan passes, cross-check the old names and paths against the migration list to confirm that no transitional items were left unmarked, then run the ordinary-module consumer probe.

## Rehearsing the Downstream Switch Ahead of Release (`qatlib check --simulation`)

Once upstream changes are staged as a candidate commit or reviewed overlay closure, rehearse the downstream switch in private sandboxes without touching real repositories or publishing prematurely:

```bash
# Zero-write preview of plan digest and planned workspace paths
qatlib check --simulation plan.json --dry-run --json

# Execute the rehearsal using Lake 4.35 native --packages overrides
qatlib check --simulation plan.json --json
```

- **Scenario A (`mode: "candidate"`)**: tests an existing upstream candidate commit or verified snapshot;
- **Scenario B (`mode: "overlay"`)**: overlays a reviewed closure and optional patch onto a locked upstream base to build a private candidate.

Both modes freeze the downstream checkout, apply optional downstream patches, isolate retired files, verify that downstream probes actually load `.olean` files from the candidate provider, and run conflict and axiom audits (emitting `qatlib.promotion-simulation/v1`). **Source promotion and cache publication remain decoupled**: merge the real downstream switch and remove superseded files only after the official upstream release lands and its artifacts are published via `qatlib cache publish --expect-head <40-char SHA>`.

## Phase 2: Updating Dependency Locks to the Official Release and Retiring Old Copies

Before the formal switch, confirm that the official upstream release, its full commit SHA, and the corresponding precompiled artifacts can all be retrieved. Both sequences below happen in a **downstream checkout that depends on the public library**. Acceptance on the pre-release repository stays in the tree from the previous phase.

### Upgrade a dependency that is already checked out

The working directory is a downstream worktree where this direct Git dependency is already checked out. Update the target dependency with native Lake and verify the manifest diff and checked-out revision:

```bash
lake update MyLib
git diff lake-manifest.json
git -C .lake/packages/MyLib rev-parse HEAD
```

Confirm that `lake-manifest.json` changed only for the expected package and that `.lake/packages/MyLib`'s `HEAD` matches the 40-character Git SHA recorded in the manifest.

### Verify the lock and scan conflicts in a separate clean worktree

The working directory is a clean checkout whose dependencies are not prepared yet. Prepare dependencies and shared caches from the lock first, confirm state with `qatlib doctor`, and scan cross-library conflicts with `qatlib check --against`:

```bash
qatlib prepare --json
qatlib doctor --json
```

`qatlib prepare` materializes locked dependency sources and configured caches from `lake-manifest.json` and `qatlib.toml`, and `qatlib doctor` verifies the toolchain, dependency state, and prepare receipt. Once verified, the locked commit SHA, cache preparation, and subsequent builds refer to the exact same version.

Within the same downstream PR, switch `import` and `open` statements, fully qualified names, tests, and project metadata over to the upstream public interfaces, while retiring local legacy sources, temporary aliases, and empty shell modules. After confirming that all local bibliography keys slated for deletion are already included in full upstream, check reverse references in unmodified files. Finally, run conflict checks and the project gate against the updated lock:

```bash
qatlib check --against MyLib --json
qatlib check --full --no-prepare --json
```

| Check | What It Verifies |
| --- | --- |
| `qatlib prepare` | Prepares locked dependency sources and precompiled caches according to `lake-manifest.json` and `qatlib.toml` inheritance |
| `qatlib doctor --json` | Verifies the locked toolchain, host isolation capability, shared pool state, and current worktree prepare receipt |
| `qatlib check --against MyLib` | Scans local sources against locked dependency `MyLib` for residual same-path modules, duplicate explicit public declarations, and global syntax conflicts |
| `qatlib check --full` / consumer probes | Runs project static checks, test drivers, builds, and ordinary-`module` consumer probes |

Only by switching the dependency lock, interface call sites, retired local copies, and bibliography changes together in a single validated PR can the downstream main branch continuously provide complete, usable interfaces. All commands above are independent preparation and verification steps; fix any failures before merging.
