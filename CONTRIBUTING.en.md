# Contributing

Before changing a shared tool, check which version downstream projects lock and how they invoke it. Keep each command focused on one contract so it composes cleanly with native tools. Project-specific gates and conventions stay in each downstream repository.

Before proposing a change, consult the [glossary](GLOSSARY.en.md) and accepted [architecture decision records](docs/en/adr/README.md). Material changes to repository principles require maintainer agreement and a new ADR stating what it supersedes.

<a id="self-test"></a>

## Local self-test matching CI

Use Python 3.12 from the checkout root of this repository. The sequence matches the `test` job in `.github/workflows/ci.yml`:

The first sync installs locked dependencies, including Hatchling’s editable build helper `editables`. An empty cache may require access to PyPI. The second sync uses the verified environment for this project only and runs offline. CI still builds the sdist and wheel and tests the wheel in a separate environment.

```bash
export UV_PYTHON=3.12
uv lock --check
uv sync --locked --no-install-project
uv sync --locked --no-build-isolation-package qatlib --offline
uv build --no-build-isolation --python .venv/bin/python --offline
uv run --no-sync python -m pytest -q -rs
version=$(uv run --no-sync cz version --project)
uv run --no-sync python scripts/smoke_wheel.py "dist/qatlib-${version}-py3-none-any.whl" \
  --version "$version" --workdir .wheel-venv-ci
```

On success, every command exits 0. `scripts/smoke_wheel.py` installs the wheel in a clean virtual environment, verifies that only the single `qatlib` entry point is installed, checks `--version` and `--help`, confirms `qatlib docs` matches `README.md` and `docs/` byte-for-byte, and verifies that `qatlib docs --skill-path` resolves to the packaged `skills/qatlib/SKILL.md`. You can spot-check any topic directly:

```bash
qatlib docs quickstart | cmp docs/quickstart.md -
```

`.github/workflows/ci.yml` also runs the native Windows unit test suite (`Native Windows unit tests` on `windows-latest`) and smoke-tests the same wheel on Linux Python 3.11, Windows, and macOS. VitePress builds run in `.github/workflows/docs-check.yml` with clean URLs enabled and disabled; Pages deployment rules are documented in [GitHub workflows](docs/en/github-ci.md).

Without `uv`, build and test in a separate virtual environment (this omits `uv lock --check` and the wheel smoke script, so run the `uv` sequence once available):

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e . build pytest hatchling jsonschema
.venv/bin/python -m build
.venv/bin/python -m pytest -q -rs --ignore=tests/migrated_dev/test_migrated_dev_smoke_packages.py
```

Build before running pytest so wheel-inspection tests read the distribution built from the current worktree.

The public hygiene check flags credentials and personal absolute paths. Pass extra case-insensitive terms via `QATLIB_HYGIENE_DENYLIST` (one per line) and check staged content before committing:

```bash
QATLIB_HYGIENE_STAGED=1 uv run --no-sync pytest -q tests/test_public_hygiene.py
```

Opening a draft, recording verification results, and checking the exact head SHA are covered in [Pull requests](docs/en/pull-requests.md).
