# qatlib-tools Domain Glossary

This glossary defines the shared vocabulary for Lean project preparation, build artifact reuse, and cross-repository collaboration in `qatlib-tools`. See also the [Architecture Decision Records](docs/en/adr/README.md) and the [Chinese Glossary](GLOSSARY.md).

## Workspaces and External Tools

Developers can run `qatlib` directly from a plain terminal, through an **Agent Orchestrator** or **Coding Agent**, or from a CI runner. Whether a project runs locally, inside a container, under WSL, on a remote server, or in the cloud, directories and runtime environments are managed externally; once pointed at a project directory, `qatlib` handles preparation and verification and provides retrieval, cache, and collaboration helpers.

**External Tool**:
Collective name in this project for an **Agent Orchestrator** or a **Coding Agent**.
_Avoid_: host

**Agent Orchestrator**:
An **External Tool** that launches, switches between, and coordinates multiple **Coding Agent** sessions while assigning project directories or branches to them—for example Orca, T3 Code, Conductor, and Paradev (formerly Superset).
_Avoid_: orchestration host, workspace orchestrator

**Coding Agent**:
An **External Tool** that directly reads and edits code and runs development tasks inside a project directory—for example Claude Code, Codex, and Cursor's agent features.

**Workspace**:
A working context opened inside an **Agent Orchestrator** for a task, tying together a target project directory and the chat or terminal sessions sharing it. That directory may be the main checkout, a separate **Worktree**, or an ordinary folder; one directory may back multiple sessions or workspaces at once.
_Avoid_: orchestration workspace, worktree

**Worktree**:
A Git working directory with its own independent checkout state (isolating edited files, though not process-level resource isolation).
_Avoid_: working copy

## Dependencies and Caching

**Locked Dependency**:
A dependency package pinned by Lake to an exact revision. For Git dependencies, the pinned revision is a specific commit in its **Dependency Source**.

**Dependency Source**:
The canonical upstream Git repository recorded by a project for a dependency.
_Avoid_: mirror URL

**Dependency Mirror**:
A copy of a **Dependency Source** that serves the exact same **Locked Dependency** commit (it only needs the required Git objects, not the full repository history).

**Build Artifact**:
Output files produced by Lake when compiling a Lean module; when the source, Lean version, imported dependencies, compiler options, and complete build inputs all match and the artifact is intact, Lake can reuse it instead of recompiling.

**Shared Build Cache**:
A shared cache that lets multiple **Worktrees** or multiple machines reuse **Build Artifacts** read-only (deployed as either a local machine cache or a remote cache).
_Avoid_: shared repo, shared build directory

**Cache Manifest**:
A mapping record linking build inputs to their corresponding **Build Artifacts**.
_Avoid_: dependency lock

**Cache Restore**:
The process of fetching existing **Build Artifacts** according to a **Cache Manifest** so the local Lake build can reuse them (a successful restore makes reuse possible, while Lake still decides whether a target actually skips rebuilding).

## Promotion and Publishing

**Promotion**:
The process of submitting mature, reusable Lean source modules from a downstream repository for verification and merge into an upstream target repository.
_Avoid_: cache publishing

**Cache Publishing**:
The process in which an authorized automated pipeline publishes verified **Build Artifacts** and their **Cache Manifest** to a remote **Shared Build Cache** for downstream reuse.

**Cutover to Upstream**:
After an upstream repository merges and formally releases **Promoted** modules, the downstream step of updating its **Locked Dependency** to that release, confirming direct imports work, and removing duplicate local source files.
_Avoid_: lock bump, bump-only update

## Verification and Baselines

**Scoped Verification**:
Checking only the modules affected by a change and their necessary dependencies: confirming they build and pass the Lean kernel, and—according to project configuration—checking for `sorry` placeholders, verifying theorems rely only on permitted standard axioms, and running applicable lints, tests, or downstream interface checks.

**Formal Acceptance**:
Running all required project checks in a clean environment against the pinned Lean version, **Locked Dependencies**, and valid build inputs for the code slated to merge or release: modules must build, proofs must pass the Lean kernel with no `sorry` placeholders, theorems must depend only on permitted standard axioms, and required lints, tests, and downstream interface checks must pass.

**Stable Build Baseline**:
An exact source revision that has passed **Formal Acceptance** and whose required **Build Artifacts** can already be fetched from the remote **Shared Build Cache** and matched by Lake for reuse.
_Avoid_: latest main commit
