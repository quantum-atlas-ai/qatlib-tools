## v0.7.0 (2026-12-19)

- Consolidate CLI operations under the single `qatlib` command and `qatlib` distribution package, while preserving backwards-compatible `qatlib_env`, `qatlib_forge`, `qatlib_lsp`, and `qatlib_search` Python module imports.
- Add `qatlib retrieve objects` to search precompiled definitions, exact module imports, types, documentation notes, and compiled usage references at the project's pinned Qatlib revision.
- Add `qatlib cache get-qatlib --project-inputs` to restore signed Qatlib archives matching a Lean project's discovered import closure without source compilation.
- Add versioned capability search (`qatlib retrieve`), bounded parallel compiler scheduling, offline locked wheelhouse reuse, isolated Mathlib cache preparation, and portable CI routing.
- Preserve `python -m qatlib_lsp remote-check` and optimize Lean lexical comment/string scanning.

## v0.6.1 (2026-12-09)

- Reduce repeated Lean source scanning during duplicate declaration checks while preserving declaration and module comparisons.

## v0.6.0 (2026-12-09)

- Add the authenticated `qatlib-lsp remote-check` client for exact development source groups, including local import closure, source digest, and actual axiom-audit evidence.
- Resolve public documentation-only revisions to the nearest compatible deployed mathematical snapshot; report requested and effective revisions separately and reject mathematical or dependency drift.
- Recognize a warm Lake native cache only when the complete revision mapping, module identities, and materialized artifact receipts match.

## v0.5.0 (2026-12-09)

- Extract the persistent Lean language-service lifecycle and diagnostics into the independent `qatlib_lsp` package and `qatlib-lsp` CLI.
- Retain the existing `qatlib-env server` and `qatlib-env check --server` compatibility routes with a bumped, isolated daemon protocol.

## v0.4.1 (2026-12-08)

- Accept the exact Git-pinned Metadata v4 bibliography projection in offline proof retrieval; reject arbitrary symlinks, mismatched Public locks and modified Metadata files.

## v0.4.0 (2026-12-08)

- Add project-owned validation hooks and independent axiom auditing for single-library Lean repositories; no implicit paper-specific validation.
- Bind cache publication to a successful declared verification and exact readback of both manifest aliases.
- Add exact expected upstream revision, reject unrelated lock drift, and check mapped retired declarations and conflicting module paths.

## v0.3.1 (2026-12-05)

- Publish Lake's current root-package archives before inherited revisions and keep repaired mappings within the package's cache scope.
- Allow cache recovery with locked dependencies while skipping the root-package revision and checkpoint restores.

## v0.3.0 (2026-11-25)

- Add `qatlib-env install-toolchain` to install the Lean release pinned by the project through official Elan or from a local archive verified against its SHA-256 digest.
- Add `--gh-proxy` and `--no-gh-proxy` for locked public Lean Git dependencies. The optional mirror fetches pinned commits anonymously and leaves private Git, API, and artifact-cache traffic on their configured routes.
- Add `qatlib-env check --server FILE` for repeatable single-file JSON diagnostics from the existing Unix Lean server. The default `check` continues to run the full project gate.
- Normalize CRLF for local checkpoint, preparation, server, and retrieval identities. Read workspace TOML as UTF-8 and improve matching of upstream declarations during source conflict checks.
- Refresh the bilingual installation, worktree, build, and verification guides, including Windows cross-volume cache behavior.
- Refresh the handbook's branding, language switcher, navigation, and Chinese search.
- Document cross-repository R2 caching and Actions fallback diagnosis in both languages, with native Lake and managed CI examples.
- Add `qatlib-env cache inspect` to compute the committed input-tree hash and optionally probe both public Lake manifest aliases.
- Add `qatlib-env doctor` to report worktree cache readiness, incomplete Lake artifacts, and hardlink or copy behavior in text or JSON.
- Report cache recovery, no-build verification, fallback, and audit timings in `qatlib-env ci build`. Use the configured upload service for authenticated publication when reads and writes use separate endpoints.
- Include Actions run attempts and per-step durations in `qatlib-forge pr checks`.
- Allow CI to select a self-hosted test runner through repository configuration. Move snapshot export out of the Tools checkout.

## v0.2.0 (2026-11-23)

- Add `qatlib-env server-check` for single-file Lean diagnostics and `qatlib-env server status` and `stop` for daemon management.
- Wait for the current Lean document version to finish processing before returning diagnostics. Recover stale sockets and shut down the Lean worker cleanly.
- Add `qatlib-lean-tools retrieve` for direct Lean source lookup by qualified name or module, with written signatures, docstrings, and JSON output.
- Report the initial toolchain and worktree cache state and per-phase timings through `qatlib-lean-tools env --json`, `env prepare --json`, and `env run --json`.
- Allow Lake to validate shared artifacts during `lake --no-build lean` checks, including in fresh linked worktrees, while retaining lock and resource checks.

v0.1.0 (2026-11-21)
-------------------

- Establish the version baseline for the shared Lean environment, forge, and source retrieval tools.
