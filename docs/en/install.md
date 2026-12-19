# Install Qatlib Tools

Qatlib Tools ships a single public CLI, `qatlib` (also invocable as `python -m qatlib`), covering workspace preparation, managed builds and checks, local diagnostics, cache and documentation snapshot handling, exact-head PR guards, the offline handbook, and the version-matched Agent Skill (`skills/qatlib/SKILL.md`). Lake installs the [Qatlib mathematics library](https://github.com/quantum-atlas-ai/qatlib) as a project dependency, and Elan manages the Lean toolchain from `lean-toolchain`.

Have Git, Python 3.11+, and enough disk space for your Lean project. Run `uv tool install .` from a tools checkout to install it into an isolated [uv](https://docs.astral.sh/uv/getting-started/installation/) environment. Downstream projects can install from a pinned Git commit below or from a wheel with a verified SHA-256 from [Tools Releases](https://github.com/quantum-atlas-ai/qatlib-tools/releases). The planned PyPI distribution name is `qatlib`; use the sources above until the first PyPI release.

## Choose a compatible package

For the commands below, select a revision whose `pyproject.toml` names the distribution `qatlib` and declares the `qatlib` console script. A matching wheel starts with `qatlib-`. Earlier releases named `qatlib-tools` provide separate commands such as `qatlib-env` and `qatlib-retrieve`. Use the handbook from that release if the project still pins it.

Use a fresh virtual environment for the unified CLI. The two distributions share Python import paths. Installing both can overwrite files, and removing either can leave the other incomplete even when `pip check` succeeds. If both were installed, recreate the environment from the project's chosen lock.

## Linux

Run from the Lean project root after setting `TOOLS_SHA` to the full pinned commit SHA:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install "git+https://github.com/quantum-atlas-ai/qatlib-tools.git@${TOOLS_SHA}"
.venv/bin/python -m pip check
.venv/bin/qatlib --version
.venv/bin/qatlib doctor --json
.venv/bin/qatlib prepare --install-toolchain --json
```

Install [Elan from its official releases](https://github.com/leanprover/elan/releases) before running `prepare --install-toolchain`. Without `--install-toolchain`, a missing pinned release fails immediately with exit code `78` (`toolchain_missing`) rather than letting an Elan shim download in the background. Once preparation succeeds, check a representative module with `.venv/bin/qatlib check File.lean --no-prepare`.

## Windows PowerShell

Use [Git for Windows](https://gitforwindows.org/), Python 3.11+, and official Elan. Run from the project root after setting `$ToolsSha`:

```powershell
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install "git+https://github.com/quantum-atlas-ai/qatlib-tools.git@$ToolsSha"
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\qatlib.exe --version
.\.venv\Scripts\qatlib.exe doctor --json
.\.venv\Scripts\qatlib.exe prepare --install-toolchain --json
.\.venv\Scripts\qatlib.exe check File.lean --no-prepare
```

You can invoke `.venv\Scripts\qatlib.exe` directly. Managed builds run inside a Windows Job Object and default `heavy_patterns` to empty. If a shared repository config sets POSIX-only patterns, override `heavy_patterns = []` in your personal configuration and confirm with `qatlib doctor --json`.

Use a short path such as `D:\lean\project`. With system `LongPathsEnabled=0`, Git for Windows can still check out long paths via `git -c core.longpaths=true clone <URL> D:\lean\project`. That `-c` flag applies only to that Git invocation and its children; pass it again for subsequent Git commands or persist it with `git config --local core.longpaths true`. Other tools depend on the OS toggle and their own `longPathAware` manifest. Run `qatlib prepare` separately in each worktree; across volumes, Lake falls back to copying artifacts it cannot hard-link.

Use UTF-8 for scripts and documentation. In Windows PowerShell 5.1, `[IO.File]::WriteAllText(path, text, [Text.UTF8Encoding]::new($false))` writes UTF-8 without a BOM. Check LF, CRLF, and `.gitattributes` with `git ls-files --eol`. Lean 4.35 and Mathlib normalize CRLF to LF for source cache inputs, and Windows dependency materialization sets `core.autocrlf=input` on Git children while honoring explicit dependency attributes. See [Windows builds and caches](build.md#windows).

<a id="network-proxy"></a>
<a id="optional-public-lean-git-mirror"></a>

## Controlled Proxy (Preferred) and Optional Public Lean Git Mirror

On restricted networks, **configuring a controlled network proxy (`HTTP_PROXY` / `HTTPS_PROXY`, or a runner-scoped checkout proxy) is always the preferred solution**: a controlled proxy covers authenticated private repositories, Elan toolchain downloads, CI checkouts, and ordinary Git/curl traffic without rewriting repository URLs.

**Public Git mirror prefixes are strictly a fallback for anonymous public Lean dependencies**—they never solve private repository access, authenticated CI, Elan downloads, or R2 traffic. `qatlib prepare` uses upstream URLs by default; opt into a trusted HTTPS mirror prefix only when a controlled proxy is unavailable and only public Lean dependencies are fetched:

```bash
# Public Lean Git dependencies only
QATLIB_GITHUB_PREFIX="https://ghfast.top/" qatlib prepare --json
# Clear the variable to disable the mirror and fall back to direct / proxy
QATLIB_GITHUB_PREFIX="" qatlib prepare --json
```

In PowerShell, set `$env:QATLIB_GITHUB_PREFIX` (precedence: `QATLIB_GITHUB_PREFIX`, legacy alias `QATLAS_GITHUB_PREFIX`, then direct; an empty canonical variable disables the alias). For scoped Mathlib restores, you may also pass `--gh-proxy URL` or `--no-gh-proxy` to `qatlib cache get-mathlib Mathlib.Init`. The prefix must end in `/` and contain no credentials, query, or fragment; only allowlisted public Lean URLs at exact 40-character pins use the mirror, `lake-manifest.json` is never mutated, and private credentials are never sent. If a mirror returns 403/404 or times out, clear the prefix and use a controlled proxy or direct access.

For reusing verified local Git sources across multiple worktrees on the same host, configure `QATLIB_PKG_MIRROR` (per-package single-flight locking); see [Offline preparation with Lake 5](build.md#offline-preparation-with-lake-5).

## Wheels, packaged Skill, and official toolchain archives

Obtain the wheel SHA-256 from the official Release or a trusted manifest, verify it with `sha256sum` or `Get-FileHash -Algorithm SHA256`, and install with `-m pip install <wheel>` inside your virtual environment. To build from source, run `uv build`. After installing:

- Run `qatlib docs install` to read this handbook page offline;
- Run `qatlib docs --skill-path` to locate the version-matched `skills/qatlib/SKILL.md` for Codex, Claude, Antigravity, or Orca bots.

If Elan cannot fetch a Lean release directly, obtain the official platform archive (`.zip` on Windows, `.tar.zst` with `zstd` on Linux) and its official SHA-256 from [Lean Releases](https://github.com/leanprover/lean4/releases), verify the digest independently, and import it into Elan; Tools' Git mirror setting applies only to public Lean Git fetches.

<a id="resource-footprint"></a>

## Resource usage and cross-volume layout

On Windows, you can keep your user profile and shared caches on `C:` while placing the primary checkout and additional worktrees on `D:`. On Linux and macOS, you can likewise keep shared caches under `$HOME` and place worktrees on a larger data volume. Each worktree maintains its own `.lake` directory while sharing the global toolchain and caches. When artifacts are restored across volumes, Lake falls back to copying files, which consumes disk space on the destination volume; see [Windows cross-volume setups and long paths](build.md#windows) for details.

The table below reports measured resource usage on Windows with Lean `v4.35.0` across initial dependency preparation, a targeted module build, and spot checks in two worktrees. Actual usage varies with your dependency graph, cache hit rate, and build concurrency:

| Scope & Location | Component | Measured Footprint |
| --- | --- | ---: |
| Shared (`C:` / home directory by default) | Lean toolchain under `~/.elan` | ~3.26 GiB |
| Shared | R2/Lake cached artifacts under `~/.cache/lake` | ~0.90 GiB |
| Shared | Mathlib `.ltar` archives under `~/.cache/mathlib` | ~0.43 GiB |
| Shared | `uv` and Python runtime | ~0.52 GiB |
| **Shared total** | Net volume growth after initial preparation | **~5.1–5.6 GiB** |
| Primary checkout (can live on `D:`) | Primary checkout with `.git` (0.52 GiB), `.venv`, and unpacked `.lake/packages` (7.10 GiB) | ~7.6 GiB |
| Per additional worktree (can live on data volume) | Source checkout with shallow dependencies, vs. fully unpacked dependency artifacts | ~3.6 GiB (~10.0 GiB unpacked) |
| Memory (single process) | Peak single-process working set during dependency preparation, targeted build, and two-worktree checks | ~0.45–0.54 GiB |
| Memory (build process group) | Peak combined working set across build-related processes during the same run | ~1.00–1.29 GiB |

Note: Per-directory figures use logical file sizes, whereas the shared total reflects net volume usage. Because combined working sets sum sampled per-process measurements, shared memory pages may be counted more than once. When adding worktrees, budget disk space according to how much of the dependency cache each worktree will unpack. For Linux multi-worktree native cache measurements (80–83% physical block reduction at 8 worktrees) and co-located Runner budgets, see [Cross-worktree resource governance and co-located reuse](resource-governance.md); for parallel build sizing and admission control, see [Multiple Worktrees and Concurrency Budgets](build.md#note-concurrency).
