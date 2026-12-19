<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./.github/assets/qatlib-tools-wordmark-dark.svg" />
  <img src="./.github/assets/qatlib-tools-wordmark.svg" alt="Qatlib Tools" width="480" />
</picture>

**Python CLI and engineering handbook for Lean 4 projects**

[![CI](https://github.com/quantum-atlas-ai/qatlib-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/quantum-atlas-ai/qatlib-tools/actions/workflows/ci.yml)
[![Docs](https://github.com/quantum-atlas-ai/qatlib-tools/actions/workflows/docs.yml/badge.svg)](https://github.com/quantum-atlas-ai/qatlib-tools/actions/workflows/docs.yml)
[![Handbook](https://img.shields.io/badge/docs-handbook-263f5f)](https://quantum-atlas-ai.github.io/qatlib-tools/en/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](./LICENSE)

[简体中文](./README.md) ｜ English

</div>

---

## <a id="overview"></a>Pick a path

Qatlib Tools provides the `qatlib` command for [Qatlib](https://github.com/quantum-atlas-ai/qatlib) and other [Lean 4](https://lean-lang.org/) projects. Lake installs the Qatlib mathematics library as a Lean dependency, and Elan manages the Lean toolchain. Install the Python tools from a source checkout, a pinned Git commit, or a verified wheel. The planned PyPI distribution name is `qatlib`. See [Install](docs/en/install.md) for instructions.

Read the English handbook online at <https://quantum-atlas-ai.github.io/qatlib-tools/en/>. `qatlib docs` prints the Chinese README, `qatlib docs --list` lists the offline topics, and `qatlib docs <topic>` prints one of them. `qatlib docs --skill-path` locates the packaged agent skill.

| What you want to do | Open |
| --- | --- |
| Check that the tools run on this machine | [Five-minute check](docs/en/quickstart.md) |
| Edit one module in a Lean repository that already pins the tools | [A second worktree](docs/en/worktrees.md) |
| Open a first draft pull request, or change this tools repository | [Pull requests](docs/en/pull-requests.md) · [Contributing](CONTRIBUTING.en.md) |
| Read this repository's workflows, review a commit, or attach a runner | [GitHub workflows](docs/en/github-ci.md) · [Reviewing concurrent commits](docs/en/forge.md) · [Self-hosted runners](docs/en/runner.md) |
| Manage multi-worktree disk/memory use and co-located dev + CI hosts | [Cross-worktree resource governance](docs/en/resource-governance.md) · `qatlib docs resource-governance --lang en` |
| Share caches across repositories or diagnose a build fallback | [Cross-repository R2 caching](docs/en/r2-cache.md) · [Actions stage timing and cache fallback](docs/en/actions-timing.md) |
| Verify Lean proofs, exported interfaces, and axiom dependencies | [Proof verification and axiom auditing](docs/en/verification.md) · `qatlib docs verification` (Chinese) |

<a id="quickstart"></a>

## Five-minute check

From a checkout of this tools repository, run these three commands in order:

1. `uv tool install .`
2. `qatlib docs --list`
3. `qatlib --version`

In a Lean project, `qatlib doctor --json` reports the toolchain and effective configuration. For pinned commits, wheels, and Windows, see [Install](docs/en/install.md).

## The `qatlib` command

Repository mission, CLI/handbook/Skill boundaries, and architectural trade-offs live in the [architecture decision records](docs/en/adr/README.md) and [glossary](GLOSSARY.en.md).

| Command | What it does |
| --- | --- |
| `qatlib init` | Creates a locked Lean 4 project or safely adopts an existing Lake repository |
| `qatlib runner` | Zero-`sudo` health snapshots, Runner-UID maintenance, systemd unit staging, and job preflight |
| `qatlib prepare` | Materializes locked dependencies and restores caches, including from a host setup hook |
| `qatlib build` / `qatlib check` | Runs resource-managed builds, scoped checks, project gates, and promotion simulations |
| `qatlib run` | Runs custom commands (such as `lake env ...`) inside the shared pool and strict per-task hard limits without implicit prepare |
| `qatlib doctor` | Sub-second read-only inspection of toolchain, lock, config provenance, pool, and volume/cache summary |
| `qatlib retrieve` | Offline local source indexing/search and pinned literature snapshots/MCP without starting Lean |
| `qatlib cache` | Inspects caches, reads `ready.json`, restores doc snapshots, or publishes from trusted CI |
| `qatlib pr` | Reports exact-head checks or merges with a commit guard |
| `qatlib docs` / `qatlib skills` | Reads the offline handbook or installs, updates, and verifies bundled Agent Skills |

Run `qatlib --help` for commands and exit codes.

<a id="configuration"></a>
<a id="artifact-cache"></a>

## Builds, caches, and the local budget

In an Orca or Git worktree, run `qatlib prepare`, then `qatlib build TARGET` or `qatlib check FILE.lean`. Run `qatlib doctor --json` to inspect configuration and pool capacity offline.

Cache switches, the nine restore combinations, Windows cross-volume behavior, the seven configuration layers, and the files under `~/.qatlib` are documented in [Build environment, caching, and resource control](docs/en/build.md). Budget fields are under [Configuration precedence](docs/en/build.md#configuration), and directories are under [Local data directories](docs/en/build.md#local-paths).

<a id="retrieval"></a>

## Retrieval

Search a local copy of the [Metadata object index](https://github.com/quantum-atlas-ai/qatlib-metadata/tree/main/object-index) matching the exact project lock. Omit `--owner` for global definition names. Within a unit the command also searches types, notes and theorems. Verify applicability in Lean before using results.

```sh
qatlib retrieve objects phaseS --objects ../qatlib-metadata/object-index --owner unit/GateVocabulary --limit 1 --json
```

Use `rg` to find declarations in the current worktree and `git grep` to search dependency commits available locally. Verify the types and imports in an ordinary Lean consumer. See [Lean documentation, bibliography, and source retrieval](docs/en/lean-docs.md).

<a id="forge"></a>
<a id="cli-reference"></a>

## Pull requests

To open a first draft, write a verification record that someone else can rerun, and read Checks for the current commit, follow [Pull requests](docs/en/pull-requests.md).

Run `qatlib pr checks PR_REF --expect-head FULL_SHA` to inspect evidence for the reviewed commit. After obtaining merge authorization, pass that same SHA to `qatlib pr merge`. See [Pull requests on GitHub and Gitea](docs/en/forge.md).

<a id="promotion"></a>

## Shared work entering the public library

Follow [How shared work enters the public library](docs/en/promotion.md) for whole-file migration, an ordinary `module` consumer probe, lock verification in a clean worktree, and the lock update after a release.

<a id="field-notes"></a>
<a id="runner"></a>

## Runners

For day-to-day Runner maintenance, use [`qatlib runner`](docs/en/runner.md#qatlib-runner) (`render` for dual-mode systemd units, `maintain` for Runner-UID retention timers, `doctor --snapshot` for zero-`sudo` health checks, and `preflight` inside jobs) paired with a versioned read-only wheel. To attach a host from scratch, follow [Self-hosted runners](docs/en/runner.md) in order:

1. Confirm the controllers and read `--help` from the pinned source.
2. Run `init` and `register` (or stage declarative units with `qatlib runner render`).
3. Match labels, read the effective limits back, and follow [Cross-worktree resource governance](docs/en/resource-governance.md) when sharing a host with interactive development.
4. Verify via `qatlib runner doctor --snapshot` and `qatlib doctor -C <project>` under the lane's service account.

Page-cache accounting, processes left after cancellation, maintenance deferral (`75`), stale snapshots (`69`), and the Windows Job Object are indexed by symptom in [Runner troubleshooting](docs/en/runner-troubleshooting.md).

<a id="self-test"></a>

## Changing this tools repository

Before changing a shared tool, consult the [architecture decision records](docs/en/adr/README.md) and [glossary](GLOSSARY.en.md).

The [contributing guide](CONTRIBUTING.en.md#self-test) lists the local commands that match CI, including a wheel smoke test in a clean environment. `CI / test` also runs for draft and documentation-only pull requests. See [GitHub workflows](docs/en/github-ci.md) for the conditions under which Pages deploys.

This project is released under the [Apache License, Version 2.0](./LICENSE).
