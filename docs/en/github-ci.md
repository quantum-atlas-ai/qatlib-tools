# GitHub workflows in this repository

This page is for maintainers of this repository and for anyone wiring downstream CI. If you are a contributor checking the status of your current commit, see [Pull requests](pull-requests.md). If you are a reviewer deciding whether an earlier conclusion still applies and whether a merge is safe now, see [Reviewing concurrent commits](forge.md). For the commands that register a self-hosted runner, see [Self-hosted runners](runner.md).

## Events, jobs, permissions, and what a green check shows

| | `CI` (`.github/workflows/ci.yml`) | `Documentation` (`.github/workflows/docs.yml`) |
| --- | --- | --- |
| When it runs | Opening, updating or reopening a PR targeting `main`, a push to `main`, a version tag, or a manual run | Pushes to `main` that modify `*.md`, `docs/**`, `site/**`, or this workflow file, as well as manual `workflow_dispatch` runs |
| Path filter | None. Even a documentation-only pull request runs this workflow | Yes. A push to `main` outside those paths does not build the site |
| Runner | Linux jobs for the private Tools Staging repository use the self-hosted role. Public repositories and fork PRs use GitHub-hosted runners | Only the private Tools Staging build uses that role. Public builds and deployments use GitHub-hosted runners |
| Permissions | Top-level `contents: read` | Top-level `contents: read`, `pages: write`, and `id-token: write` |
| Jobs | `test` (lockfile check, wheel build, pytest, clean-venv smoke), `wheel-smoke` (Linux Python 3.11 / Windows / macOS smoke on the same wheel), and `Native Windows unit tests` (full native Windows pytest suite) | `build` builds the VitePress site. `deploy` runs only when the repository is public and `github.ref` is `refs/heads/main`, using the `github-pages` environment |
| What green means | Daily Linux tests and wheel smoke passed. Tag and manual CI additionally check native Windows and macOS | A successful `build` confirms that the site builds. A successful `deploy` confirms that the public repository's `main` branch published the site to Pages |

The separate `Documentation checks` workflow (`.github/workflows/docs-check.yml`) builds the VitePress site with clean URLs enabled and disabled on pull requests targeting `main` or on manual dispatch. It uses `contents: read` and does not deploy to Pages.

Daily CI builds and tests on Python 3.12 and installs the same wheel on Linux Python 3.11. Tags and manual CI add native Windows tests and Windows/macOS wheel installs. Checkout uses `persist-credentials: false`.

CI prints the ordinal, total, source basename and line before each test starts setup. Tests taking at least ten seconds also report elapsed time. Progress messages omit parameter values, environment data and command lines. Set `QATLIB_TEST_PROGRESS=1` before running pytest locally to see the same markers.

Cache, Mathlib and compiler integration tests use a preinstalled Lean 4.35.0. Each writes a temporary lock before resolving the local installation. A host with only Elan proxies and no matching installation reports a skip. A mismatched or incomplete installation or a timeout fails the check. Review skips before claiming real integration coverage. The compiler version probe has 15 seconds, each thread comparison build has 90 seconds and individual cache test commands have 120 seconds. Supervised subprocesses in one fixture share a 180-second deadline.

## Publishing Python distributions

Both workflows require manual dispatch from `main` in the public repository. `testpypi.yml` takes the full commit SHA of a PEP 440 prerelease that passed push CI on `main`. `release.yml` takes an existing annotated tag for a formal version. It verifies the tag object, the commit it resolves to, that commit's ancestry on `main`, and its exact CI result. Both workflows verify the version, lockfile, and changelog.

Before the first upload, register a pending Trusted Publisher for `qatlib` on each index. Use the public repository `quantum-atlas-ai/qatlib-tools` on both. Set the workflow and environment to `testpypi.yml` / `testpypi` on TestPyPI and `release.yml` / `pypi` on PyPI. Restrict both GitHub environments to `main`, require reviewers (with self-review prevention optional by workflow), and protect formal release tags. A pending publisher does not reserve the project name.

The formal workflow creates the GitHub Release before the `pypi` environment approves the upload. Both jobs download the wheel and sdist from the same Actions artifact and verify their SHA-256 hashes. If an upload completes partially, retain the original run and its artifacts. Compare existing files with `SHA256SUMS.txt` before addressing missing files, and pause if any digest differs. After publication, download and verify the distributions from both sites.

## Which workflow a pull request runs

For PRs against `main`, both `CI` and `Documentation checks` use the [default GitHub activity types](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request). Opening a PR, pushing new commits or reopening it triggers the checks. A change in draft status alone does not trigger either workflow. A newer run of the same workflow for that PR cancels the older one. Check the commit and attempt when reading results.

Linux jobs use labels declared in the workflows. Same-repository jobs in private Staging stay in the self-hosted queue. The existing Windows and macOS tasks on manual and version-tag CI still consume hosted capacity. You can [check routing from a workstation](runner.md#ci-route).

`docs.yml` builds the site when a push to `main` touches one of the listed paths, and it can also run manually. The `deploy` job runs only on `refs/heads/main` in a public repository.

## Who configures a credential, which entry uses it, and when

| Credential | Who configures it | Which entry uses it | When it is needed |
| --- | --- | --- | --- |
| A person's `gh` login | The person running the command | `gh pr create`, `gh pr ready`, `gh pr checks` | Opening a draft pull request, marking it ready, and viewing checks for the current commit |
| `GITHUB_TOKEN` | GitHub Actions, from the workflow `permissions` | This repository's GitHub workflows | `CI` reads repository contents, the Pages deploy job has Pages permissions, and the GitHub Release job has contents write permission |
| Runner registration token | Someone authorized to create a registration token for that repository, or an already authenticated `gh` session | `setup_runner.sh register` | Once, while registering a self-hosted runner |
| `GITEA_MIRROR_SSH_KEY` | The downstream repository's secret administrator | Optional `python -m qatlib_env.ci mirror` helper module, or a downstream mirror workflow step | See *Optional Gitea mirror* below. This is separate from GitHub's `GITHUB_TOKEN` |
| R2 write key | Someone authorized to publish the shared cache | `qatlib cache publish --expect-head <SHA>` (and compatible CI publish paths) | On a downstream `main` push or `workflow_dispatch`, and only when that package's write key is present. It is not given to every collaborator |
| `QATLIB_PKG_MIRROR` | The host or lane environment | The dependency source mirror | When fetching locked Git dependencies from the local mirror. It does not rewrite the GitHub website URL, and it does not push `main` to Gitea |

You can also configure an optional GitHub fetch rewrite on the host with `git config url.<mirror>.insteadOf`. `setup_runner.sh init` writes an `insteadOf` rule for `https://github.com/` on the lane account only when `QATLIB_GITHUB_MIRROR` is set. That rewrite applies while fetching; the Gitea push described below is a separate action.

## Wiring `qatlib` into a downstream repository

See [Cross-repository R2 caching](r2-cache.md) for native Lake and managed workflows, and [Actions stage timing and cache fallback](actions-timing.md) for job timings and recompilation evidence.

`ci.yml` in this repository does not invoke downstream Lean builds. Downstream Lean repositories install their pinned `qatlib` version and compose the single CLI commands directly:

| Command | Role |
| --- | --- |
| `qatlib prepare --json` | Materializes locked dependencies from `lake-manifest.json` and restores shared R2 caches declared in `qatlib.toml` |
| `qatlib check --lint --json` / `qatlib check --test --json` | Runs repository static checks or test drivers under host admission and process isolation |
| `qatlib build --no-prepare --json` | Compiles build targets and emits structured `QATLIB_PHASE` timing records |
| `qatlib cache restore-docs --base-url <URL> --snapshot <KEY> --output <DIR>` | Restores a verified HTML/API documentation snapshot by manifest and SHA-256 without initializing Lean |
| `qatlib cache publish --expect-head <40-char SHA>` | Publishes newly compiled artifacts and manifests to the configured R2 backend after guarding the exact head SHA |

Required check names and draft-skipping conditions belong to each downstream repository's own workflow, not to `CI / test` in this repository. Legacy workflows that still invoke the internal helper module `python -m qatlib_env.ci` (`lint` / `build` / `build-gate` / `mirror`) during migration should converge onto the standard `qatlib` subcommands and native workflow `if:` expressions.

`prepare`, `build`, and `check` enforce local resource admission and expect a runner whose resource limits are already in place. For runner registration, see [Self-hosted runners](runner.md). For directory rules covering the dependency mirror and artifact caches, see [Three caches and worktrees](build.md#cache-layout).

## Optional Gitea mirror

Downstream repositories that mirror `main` pushes to a self-hosted Gitea instance can call a dedicated mirror workflow step or `python -m qatlib_env.ci mirror`. That helper returns without pushing unless all of these conditions hold:

- `GITEA_MIRROR_SSH_KEY` is set
- the event name is `push`
- the ref is `refs/heads/main`

The mirror URL comes from `GITEA_MIRROR_URL`, falling back to `gitea_mirror_url` from configuration. The host key comes from `GITEA_KNOWN_HOST` or `SSH_KNOWN_HOSTS`; when both are empty, the command prints why it skipped and returns.

When these conditions hold, the command uses that key to run `git push --force`, updating the mirror's `refs/heads/main` from the current `HEAD` and `refs/tags/*` from the local tags. `--force` makes the mirror's `main` branch and tags match this push. If the push fails, the function prints `::warning::` and returns; that failure does not cause `lint` to exit with a nonzero status.

This key authorizes that Gitea mirror alone. It does not grant merge permission on GitHub, and it is neither a runner registration token nor an R2 write key.

## Changes that ask a maintainer to review

`.github/CODEOWNERS` assigns maintainers to both language versions of the [glossary](../../GLOSSARY.en.md) and [architecture decision records](adr/README.md), as well as `.github/`. When repository rules enable Code Owners, GitHub requires their review before merging changes to those paths.

On pull requests and ordinary main pushes the Tools tests and wheel smoke run on Linux. The configured private staging runner also handles both VitePress variants for same-repository pull requests. Fork pull requests use GitHub-hosted runners. A manual CI run or a version tag additionally runs the native Windows suite and the Windows and macOS wheel installations. Before either TestPyPI or PyPI publication, the release workflow checks that all three native jobs succeeded for the exact source commit.
