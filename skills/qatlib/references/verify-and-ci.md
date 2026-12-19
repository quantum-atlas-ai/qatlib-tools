# Daily Lean Verification, Retrieval, and CI Handling

Use this reference when writing or editing Lean 4 files, looking up existing declarations, narrowing imports, running scoped checks, or reacting to slow/hung remote CI.

## 1. Search before writing or widening imports

Never import broad root aggregators (bare `Mathlib`, `Qatlib`, `QatlibDev`) into leaf modules — every new Lean process still rebuilds in-memory indexes, simp sets, and typeclass caches for every transitively imported declaration.

Use `qatlib retrieve` to locate exact declarations without launching Lean (currently supports `lakefile.toml` projects):

```bash
# Build or incrementally refresh a local SQLite index outside the source tree
qatlib retrieve index -C . --changed --json

# Search declarations by keywords, kind, BibTeX key, or repository
qatlib retrieve query "unitary trace" --kind theorem --limit 10 --json
qatlib retrieve query --cite PaperKey --repo Qatlib --json
```

For quick cold-tree searches without an index, `rg -n 'name' --glob '*.lean'` or `git -C PATH grep -n -e 'name' LOCKED_REV -- '*.lean'` also works; verify that the searched revision matches `lake-manifest.json`. Search hits are leads only — confirm actual types, imports, and axioms in an ordinary Lean consumer.

## 2. Scope every local Lean check

Keep local verification proportional to your edit:

```bash
# Elaborate a single file against already-prepared imports
qatlib check Path/To/File.lean --no-prepare

# Pass semantic Lean options after --
qatlib check Path/To/File.lean --no-prepare -- -DwarningAsError=true

# Scoped module build + EnvLint
qatlib check --module MyPkg.Sub.Leaf --no-prepare

# Targeted Lake build
qatlib build MyPkg.Sub.Leaf --no-prepare

# Project-defined lint or test drivers
qatlib check --lint
qatlib check --test

# Bounded custom audit, IR, or probe script sharing the local build pool (explicit -- required; no implicit prepare)
qatlib run -C . --cpu 1 --memory-mib 4096 --timeout 1500 --wait-admission 600 -- lake env bash scripts/check-ir.sh
```

- Respect Lean 4.35 `module` boundaries: separate public statements (`public import`, public definitions/theorems) from private proof steps so proof-only edits do not trigger downstream rebuilds.
- **Custom scripts (`qatlib run`)**: Keep standard builds and EnvLint on `qatlib build` / `qatlib check --module`; use `qatlib run` only for repo-specific verification scripts that need shared-pool admission, strict per-task hard limits (Linux systemd user scope / Windows Job; honestly refused on macOS or containers lacking per-task controllers), and locked Lean/Lake runtime injection without implicit prepare. Never nest `qatlib build`/`check`/`run` inside a `qatlib run` child script (run sequential sibling invocations instead to avoid double-leasing the pool).
- **Shared pool etiquette**: Never hold multiple concurrent large-memory leases inside a single worker (which starves neighboring single-file workers on a shared host pool). Run single-file checks serially with a narrow profile or memory budget rather than stacking parallel checks inside one agent.
- Reserve `qatlib check --full --allow-local-heavy` for explicitly authorized full-tree checks.

## 3. Small-slice formalization and early-stop workflow

When formalizing paper claims or proving non-trivial lemmas, work in small reviewable slices to prevent wasted proof attempts:

1. **Pin the exact source statement first**: Record paper version, section/equation locator, and quantifiers before writing Lean code.
2. **Check existing declarations and known counterexamples**: Query `qatlib retrieve` to reuse existing definitions and avoid duplicating types.
3. **Probe a minimal positive example and missing-hypothesis counterexample early**: Before investing in a long proof, test whether the statement holds on a concrete small case and check whether dropping a suspected premise yields a counterexample.
4. **Stop immediately on a reproducible counterexample**: Verify the counterexample matches the exact stated version, quantifiers, and signs, record a minimal witness and locator, halt the flawed target, and pivot to the corrected statement or documented missing-premise regression.
5. **Distinguish infrastructure gaps from mathematical truth**: Timeouts, missing caches, and retrieval misses are tooling states — never treat them as proof or disproof of a mathematical claim.

## 4. Handling remote CI queues, hangs, and infra failures

- **Draft PRs and local leaf checks** do not need full remote CI to iterate.
- On CI checkout/queue hangs or host infra failures (disk full, proxy timeout, runner offline), apply top-level rule #1 in `SKILL.md`—record `waiting for CI`, commit SHA, and run URL, then switch tasks without blind retries or local full-repo cold builds.

## Verification jobs

A deployed verifier can accept a single Lean file or a group of modules. Keep the relative module paths, Public revision and original task reference together. A queued job ID confirms durable intake. Use the terminal result for the exact revision and source bundle when collecting the proof. For service operators, `qatlib docs verifier` describes the private queue and its gateway boundary.

在已隔离且锁定依赖的 worker 工作区，用 `python -m qatlib.verifier.check <全部提交模块> --consumer <分派方提供的消费文件>` 执行与批次 CI 可共用的定向检查。模块清单包含独立附录，消费文件由 collector 提供。

For a locally operated queue, start one `python -m qatlib.verifier.worker` process per available slot with the installed image digest and Public Git revision. Use `--once` for a single smoke test. Read the same submission ID after timeouts. A terminal result records whether an assigned consumer ran. The bilingual verifier guide gives the image layout and the worker and collector commands.
