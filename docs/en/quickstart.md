# Five-minute check

This page has one goal: in a **checkout of this tools repository**, verify that the unified `qatlib` CLI is installed and can read the offline handbook, locate the packaged Agent Skill, and run read-only diagnostics. Nothing on this page downloads a Lean toolchain or compiles Lean.

Start in the checkout root of `qatlib-tools` (where `pyproject.toml`, `docs/`, and `skills/qatlib/SKILL.md` live) with `uv` and Python 3.11 or newer installed (GitHub CI uses Python 3.12).

## 1. Install this checkout

From the checkout root, run:

```bash
uv tool install .
```

`uv` creates an isolated tool environment for the single public `qatlib` entry point (also invocable as `python -m qatlib`) without modifying files in the checkout.

Open a fresh terminal and confirm the installation:

```bash
qatlib --version
qatlib --help
```

Check that the version matches your chosen checkout. The top-level commands are `init`, `runner`, `prepare`, `build`, `check`, `run`, `doctor`, `retrieve`, `pr`, `cache`, `docs`, `skills`. Preview a locked project scaffold with `qatlib init MyDemo --dry-run --json`. If the shell cannot find `qatlib`, add the directory printed by `uv tool dir --bin` to `PATH` (see [Install](install.md)).

New projects pin [Qatlib v2026.12.9](https://github.com/quantum-atlas-ai/qatlib/releases/tag/v2026.12.9). The example imports only `Qatlib.Concepts.Circuit.Reversible.QuantumCircuit.ReversibleCopy.Bennett` and calls `bennett_gate_count` to check the gate count for computing, copying and uncomputing. Dependency preparation and cache downloads can still cover the whole package. With `--preset minimal` the example imports only `Init`. Run `qatlib init . --preset qatlib --dry-run --json` to review a pin change in an existing project. The tool leaves the dependency lock intact. For a smaller first check, see [restoring selected modules](build.md#qatlib-module-cache).

For pinning a Git commit, verifying a wheel SHA-256, configuring Windows PowerShell UTF-8 and short paths, or installing a downstream repository's pinned tools version, see [Install](install.md).

## 2. Read the offline handbook and Agent Skill path

```bash
qatlib docs --list
qatlib docs --skill-path
```

- `qatlib docs --list` prints one Chinese topic name per line (without `.md`), including `quickstart`, `worktrees`, `pull-requests`, and `github-ci`. Pass a topic name to read it (for example, `qatlib docs worktrees`), or run `qatlib docs` with no topic to print `README.md`. The English handbook lives under `/en/` on the docs site.
- `qatlib docs --skill-path` (or `qatlib skills path qatlib`) prints the absolute path to the packaged `skills/qatlib/SKILL.md`, so AI agents and orchestrators can load the exact version-matched Plan A Skill (inspect offline anytime with `qatlib skills list` or `qatlib skills get qatlib`).

## 3. Run read-only diagnostics in a Lean project

From any Lean 4 project checkout, run:

```bash
qatlib doctor --project /path/to/lean-project --json
```

`doctor` is strictly local and read-only: **it never downloads a toolchain, fetches dependencies, or acquires a pool lease**. Key JSON blocks include:

| Field | What it reports |
| --- | --- |
| `toolchain` | Pinned `lean-toolchain` release and local completeness (exits `78` if missing; never triggers an implicit Elan shim download) |
| `host_capability` | Native isolation tier on this host (such as `linux-cgroup-v2` or `windows-job-object`) |
| `config` | Resolved `qatlib.toml` multi-layer inheritance, effective resource limits, provenance, and `paths` |
| `pool` | Current shared verification pool usage and ceiling |
| `prepare_receipt` | Freshness of `.lake/qatlib/prepare-receipt.json` in this worktree |
| `packages` / `cache` | Locked dependency checkouts and local `LAKE_CACHE_DIR` artifact health |

When you are ready to prepare a Lean checkout:

```bash
# If doctor reports toolchain_missing (exit 78), authorize explicit installation
qatlib prepare --install-toolchain --json
# Once the pinned toolchain is installed
qatlib prepare --json
```

## Exit codes and structured receipts

The canonical exit-code table (`0`/`1`/`2`/`69`/`75`/`78`/`124`/`130`/`143`) and `--json` / `QATLIB_RESULT` contracts live in `qatlib --help`, the site's **CLI & Exit Codes** page, and [Build Environment, Caching, and Resource Control](build.md). During initial setup, watch mainly for `78` (missing pinned toolchain—run `qatlib prepare --install-toolchain`) and `75` (local pool busy—queue with `--wait-admission`).

## How long the first Lean build takes

With these three steps complete, the tools installation is verified. Running `qatlib prepare` or `qatlib build` for the first time in a Lean repository is what may download the pinned toolchain, materialize locked dependencies, and unpack or compile artifacts; warm shared caches make subsequent worktrees much faster. Continue with [A second worktree](worktrees.md).

## Where to go next

- To edit and verify a Lean repository (standalone or inside Orca), open [A second worktree](worktrees.md).
- To contribute changes to `qatlib-tools` itself, open [Pull requests](pull-requests.md) and see the [contributing guide](../../CONTRIBUTING.en.md#self-test).
