# Docs, bibliography, and Lean 4 retrieval

In Lean 4 engineering, finding candidate leads and establishing mathematical truth are strictly separate concerns: **every text match, index hit, type-pattern result, or literature link is only a source retrieval lead—never a substitute for Lean elaboration, an ordinary `module` consumer check, and kernel axiom auditing**. This page describes the recommended stack across cold source lookup, compiled structural search, `doc-gen4` snapshot reuse, and `[CiteKey]` bibliography hygiene.

<a id="lexical-index"></a>

## Cold source lookup and locked dependency search

In a cold worktree without compiled artifacts (or even without Lean installed), the fastest, zero-maintenance baseline combines `rg` (ripgrep) with `git grep` on exact revisions from `lake-manifest.json`:

```bash
# 1. Search current worktree sources, docstrings, or [CiteKey] tags
rg -n -F --glob '*.lean' 'postselection' MyLib

# 2. Search a locally materialized locked dependency at its exact manifest SHA (offline)
REV=$(python3 -c 'import json; pkgs=json.load(open("lake-manifest.json"))["packages"]; print(next(p["rev"] for p in pkgs if p["name"]=="Qatlib"))')
GIT_NO_LAZY_FETCH=1 GIT_ALLOW_PROTOCOL='' \
  git -C .lake/packages/Qatlib grep -n -F -e 'EventProbability' "$REV" -- '*.lean'
```

- **Record provenance separately**: Distinguish hits in uncommitted root files from hits at a pinned dependency SHA. If a dependency is missing or checked out at the wrong commit, run `qatlib doctor --json` and restore the lock via `qatlib prepare` rather than trusting a mismatched checkout.
- **Built-in offline declaration index (`qatlib retrieve index` / `query`)**: For declarative `lakefile.toml` projects where you repeatedly filter by declaration kind, package, or `[CiteKey]`, build and query the lightweight local SQLite index without starting Lean or using the network:

```bash
qatlib retrieve index -C . --changed --json
qatlib retrieve query "unitary trace" --kind theorem --limit 10 --json
qatlib retrieve query --cite PaperKey --repo Qatlib --json
```

- **Inspect surrounding context**: Open the matched file to inspect enclosing `section` `variable` declarations, `open` namespaces, and `public` / `@[expose]` visibility. Macro expansions and compiler-generated declarations may not appear literally in source; confirm usability with `qatlib check File.lean --no-prepare`.

<a id="literature-snapshots"></a>

## Versioned literature snapshots

`qatlib retrieve literature` reads a curated, local snapshot without a Lake project, Lean, or a network connection. Obtain the snapshot directory and its trusted SHA-256 ID through independently controlled channels, such as an artifact store and a reviewed repository revision that pins the ID.

```bash
qatlib retrieve literature lookup 2411.00001v2 --snapshot ./snapshot --snapshot-id "$PIN" --json
qatlib retrieve literature search 'phase correction' --concept phase --limit 5 \
  --snapshot ./snapshot --snapshot-id "$PIN" --json
qatlib retrieve literature audit 2411.00001v1 --locator 'Eq. (7.1)' \
  --snapshot ./snapshot --snapshot-id "$PIN" --json
```

- `lookup` resolves an arXiv ID or URL, citation alias, or publisher DOI. A bare identifier returns a bibliographic match. Select an exact arXiv revision with a versioned identifier or `--version vN` to see its claims, mapped interfaces, and recorded errata. A publisher DOI identifies the work only.
- `search` ranks exact declaration names first, then lexical matches. Filters such as `--concept`, `--oracle`, and `--resource-field` match entire tags. `RELATED_ONLY` results contain source-written headers, scope, and links to a fixed Git commit. Lean elaboration, kernel proof audit, and scientific review require separate evidence.
- `audit` reports `AFFECTED` or `FIXED_IN` for a selected revision. `SOURCE_VERSION_UNKNOWN` means the work is indexed but the requested text is outside the query's version scope. `NO_MATCH` means this snapshot contains no matching record. Missing, corrupted, and untrusted snapshots exit with code `69`.
- `--limit` caps each result list, including lists nested within lookup results, to 1–100 entries (default 10). The `results` array has a further 512 KiB limit in compact JSON. `total` counts top-level matches and `truncated` reports any truncation. The explicitly selected source remains available even when the version list is truncated.

To create a snapshot, supply reviewed curation JSON and its independently approved byte digest. The exporter validates the curation and installs both `index.jsonl` and `manifest.json` together in a new directory under an existing parent. An identical export can be repeated safely. The manifest binds the index digest to the stated repository, commit, source date, toolchain, lock digest, and coverage scope. Distribute the returned `snapshot_id` through the trusted channel.

```bash
qatlib retrieve literature export curated.json --curation-sha256 "$APPROVED_SHA256" \
  --to ./snapshot --json
```

The v1 curation object has `schema_version: 1`, `source_repository` (GitHub repository URL), `source_commit` (full lowercase Git SHA), `source_date` (ISO date), `lean_toolchain`, `dependency_lock_sha256`, `scope`, and `papers`. Each paper records its `paper_id`, `title`, unversioned `arxiv_id`, string lists `aliases` and `dois`, and the following record lists.

| List | Fields in each entry |
| --- | --- |
| `sources` | Exact `version`, canonical arXiv PDF `url`, PDF `sha256` |
| `claims` | Unique `id`, indexed `version`, `locators`, `summary`, `coverage`, interface FQNs in `interfaces` |
| `interfaces` | `fqn`, `module`, relative Lean `path`, `line`, `source_hash`, `source_signature`, ordered `variable_context`, `type` set to null, `coverage`, `machine_scope`, `assumptions`, `proof_audit` and `semantic_review` set to `not_attested`, `concepts`, `oracle`, `resource_fields`, nullable `success_event` and `probability`, and HTTPS links in `consumers` |
| `errata` | Unique `id`, `kind`, `summary`, `affected` and `fixed_in` entries with `version` and `locators`, `evidence` entries with `kind` (`counterexample`, `repair`, or `public_revision`), `summary` and HTTPS `url`, nullable `correction_fqn`, ISO date `checked_on`, and IDs in `supersedes` |

`coverage` is one of `mapped`, `partial_support`, `restricted`, or `unmapped`. Curators check the source repository, commit, dependencies, and PDF bytes before approving curation. The exporter verifies the approved bytes and their internal references. The index is limited to 16 MiB and each paper record to 128 KiB.

Start the optional stdio MCP server with the same pinned directory. It is included in the base install and loads the snapshot once. Configure the MCP client's command as `qatlib` and use the arguments below. The three tools `qatlib_lookup_paper`, `qatlib_search_interface`, and `qatlib_check_errata` return the same structured data as CLI JSON's `data` field. The server supports the [MCP 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) and [2025-06-18](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle) stdio handshakes.

```bash
qatlib retrieve literature serve-mcp --snapshot /path/to/snapshot --snapshot-id "$PIN"
```

## Type-shaped and proof-state retrieval (local Loogle & `lean-lsp-mcp`)

Once a worktree has prepared caches and compiled imports, delegate structural type search and interactive proof context to mature upstream Lean 4 tools rather than maintaining bespoke indexes:

1. **Native Lean commands and tactics**: Use `#check` to inspect known signatures and `exact?` / `apply?` inside the active proof goal to find matching lemmas in scope.
2. **Local Loogle for custom / multi-package projects**: Build the standalone `loogle` binary for your pinned `lean-toolchain` once, then query a scoped module root inside the prepared worktree via `lake env`:

```bash
lake env /path/to/loogle --json \
  --module MyLib.TargetSubtree \
  --index-file /path/to/worktree-cache/TargetSubtree.loogle-index \
  'DifferentiableOn, Integrable'
```

3. **Agent-facing `lean-lsp-mcp` (v0.33.0+)**: For interactive proving sessions, attach a worktree-scoped stdio `lean-lsp-mcp` server for hover, goals, diagnostics, and local Loogle search. For private projects, explicitly pin the custom root module and block public fallback:

```bash
LEAN_LOOGLE_LOCAL=true \
LEAN_LOOGLE_LOCAL_ONLY=true \
LEAN_LOOGLE_MODULE=MyLib.TargetSubtree \
uvx lean-lsp-mcp==0.33.0 --transport stdio --lean-project-path /abs/path/to/worktree
```

> Note: Building a local Loogle index for large Mathlib-based projects can spike memory above 10 GiB on first build. Schedule index creation outside peak build pool usage and bind each MCP instance strictly to one worktree root so `.lake` directories never cross-contaminate.

<a id="doc-gen"></a>

## Docstrings, site links, and `doc-gen4` snapshot reuse

Lean uses `/-! ... -/` for module documentation (file responsibility, key definitions, dependencies) and `/-- ... -/` directly before declarations (semantics, assumptions, usage). In classic Markdown docstrings, wrap fully qualified names in backticks (for example `` `MyLib.Facts.some_fact` ``) so `doc-gen4` links them against the analyzed environment (see [doc-gen4 analysis](https://github.com/leanprover/doc-gen4/blob/0e1ffe2e4ba5ecfdfaf15c65b8d3805dbb7134ae/DocGen4/Process/Analyze.lean#L164-L171) and [docstring link rendering](https://github.com/leanprover/doc-gen4/blob/0e1ffe2e4ba5ecfdfaf15c65b8d3805dbb7134ae/DocGen4/Output/DocString.lean#L167-L228)). Editor LSP hover does not resolve site routes or bibliography anchors; add plain Markdown links to DOIs or arXiv URLs when hover access matters.

Files opting into Verso can use `{name}` roles checked by the compiler alongside classic docstrings; verify typo rejection, editor hover, and rendered site links before broad adoption.

For documentation pipelines and local site work—even on hosts **without Lean installed**—use `qatlib cache restore-docs` to verify and atomically restore `doc-gen4` HTML or incremental analysis snapshots (including `api-docs.db`):

```bash
qatlib cache restore-docs \
  --snapshot <SNAPSHOT_ID> \
  --source https://cache.example.com/docs \
  --to ./doc-output --json
```

- Pass `--manifest /path/to/manifest.json` to restore from a trusted local manifest instead of `--source`. The manifest schema (`schema = 1`) binds `snapshot`, `kind` (`html` or `analysis`), a safe relative tar `archive` path, and its 64-hex `sha256`.
- `qatlib` verifies the SHA-256 digest and archive path safety in an isolated staging directory before atomically renaming into an unused destination. A missing snapshot returns exit code `69` (`status: "miss"`) so your workflow can decide whether to generate locally (see [Cross-repository R2 caching](r2-cache.md)).
- Completed `doc-gen4` `api-docs.db` SQLite snapshots also serve as a zero-Lean read-only declaration and docstring catalog for that exact build revision.

<a id="bibliography"></a>

## Bibliography citations and incremental merging

Cite entries from `docs/references.bib` using `[CiteKey]`, adding precise locators such as `[CiteKey], Theorem X` when referencing a specific claim. `doc-gen4` renders anchors as `references.html#ref_<CiteKey>` (see [doc-gen4 bibliography rendering](https://github.com/leanprover/doc-gen4/blob/0e1ffe2e4ba5ecfdfaf15c65b8d3805dbb7134ae/DocGen4/Output/References.lean#L75-L84)). Always compare formalized statements against the exact versioned paper text.

Downstream development repositories can maintain incremental bibliography files checked against the locked upstream baseline for missing keys, duplicate keys, and conflicting definitions. During source promotion, merge new verified entries byte-cleanly into the receiving repository's `docs/references.bib` and prune redundant downstream entries after bumping the dependency lock (see [Entering the public library](promotion.md)).

## A versioned declaration catalog

Projects with compiled inventories can supply a trusted `qatlib-capabilities/v1` JSON Lines
projection. Keep this SQLite database outside source repositories and separate from the
lexical index. Use `catalog --changed` to refresh it explicitly. Exact names take priority.
FTS5 BM25 and sparse concept cosine scores use the project's aliases, paths and claims.
Repeat `--filter` for intersections. Use `--exclude` to hold out a module subtree.

```sh
db="$HOME/library.sqlite"
qatlib retrieve catalog --db "$db" --input capabilities.jsonl
qatlib retrieve search --db "$db" 'CX basis action' --filter register --json
qatlib retrieve inspect --db "$db" run_cnot_block --depth 2
qatlib retrieve search --db "$db" --children Circuit.Gates --library @installed --json
qatlib retrieve search --db "$db" --children Circuit.Gates.Cnot --json
qatlib retrieve search --db "$db" --filter Circuit.Gates.Cnot.BasisAction --filter different-wires
qatlib retrieve browse --db "$db" --port 8000
qatlib retrieve review --db "$db" --focus compress_tensor --json
qatlib retrieve review --db "$db" --json
```

Use `premises` to find lemmas from a printed Lean goal. It compares registered types in one revision and strips the leading theorem name. Specify a unique library namespace or the exact version key shown in the search result if several versions are available.

```sh
qatlib retrieve premises --db "$db" --library Qatlib --exclude Qatlib.Papers \
  --view symbols '∀ x, Qatlib.Foundations.PureStateMath.Ket x = ψ' --json
```

`words` splits local identifiers, `symbols` adds qualified names and `topics` also uses recognized Units and topics. Binary term vectors are weighted by inverse document frequency and compared by cosine similarity. Terms above one fifth of the corpus are omitted, retaining singletons for small libraries. Repeat `--context MODULE` to select entries reachable from the supplied imports. Use `--exclude` to hide modules containing existing solutions. The matches are candidates. Check applicability with `goal` or `plan`.

With `--context`, add `--suggest-imports` to compare existing imports and other candidates under one `--limit`. The highest score comes first. The groups then alternate until one runs out, and the other fills any remaining slots. Each result reports `in_context` and `additional_modules`. The latter counts the additional modules in this library for that suggestion alone, including the defining module and its transitive imports. See `import_command` for the import. These are static counts for the selected revision. Actual downloads and rebuilds can differ.

For repeated queries add `--cache "$HOME/premises.idx"`. The first query constructs the index. Select a new cache file when the library revision, catalog or exclusions change. Older catalogs remain readable. One incremental build with the same input creates the compressed table of goal types and reduces disk reads for the first query.

The loopback browser starts with matching library locks. Follow area, topic, object and
operation, then narrow by representation or condition. Stars indicate curated paths.
Switch to all versions to see other snapshots. Reload after a catalog change.

The CLI searches all snapshots by default. Use `--library @installed` to select matching
locks. The file check on individual entries can still detect stale or absent sources.
`--children` lists non-private, non-deprecated choices by version. Counts overlap for
cross-listed entries. Page using `--limit`, `--offset` and the returned `more` flag.
Filter-only queries can traverse a complete path. Text searches rerank up to 400 FTS
matches in addition to exact hits.

Enter a full module name, or combine `--filter Tiny.Math` with search terms.
A projection may list retired imports under `previous_modules` on a `module` record.
Each old path must be unique within that library revision and absent from its current modules.
Reload the projection with `catalog --changed`. Both spellings work for locating or excluding
modules in `search`. Consumer snippets import the current module for the selected version.
Exact declaration names take precedence. Older catalogs support direct current-module lookup.

`review` groups signature text within a library, retaining source binders and context.
Repeat `--focus` to compare different names or revisions. Review the displayed type
diffs, tags, common paths and observed proof callers. Estimates count potentially
redundant declarations only. Verify hypotheses, models, units and every consumer
before migrating.

Only run compiled checks in a trusted project
with prepared artifacts. Supply a module with one example or theorem and a standalone
`qatlib_goal` tactic. Specify `--query` for text or repeat `--using` to select declarations.
The default runner uses local admission. Projects using the previous supervisor can
select `--runner qatlib-env`.

```sh
qatlib retrieve graph --db "$db" Qatlib.Concepts.GateVocabulary.LocalReflectionGates
qatlib retrieve uses --db "$db" applyGate_cnotGate_ket --edge proof --depth 2 --json
qatlib retrieve goal --db "$db" --file Goal.lean --branches 8 --timeout 120 --json
qatlib retrieve plan --db "$db" --file Goal.lean --steps 5 --attempts 100 --json
```

The graph covers only inspected modules. Include consumers to obtain reverse paths.
Type, value and proof references remain separate. Recompute after snapshot changes.
Steps report local goals and the instantiated term. The field `used` contains
candidate names found in the elaborated proof. A closed result requires actual use,
a replay with the search code removed and an accepted axiom report. Search considers
the conclusion and its constants before trying application, specialization on
transformed local variables and rewriting. A single tactic may include simplification.
An exhausted budget leaves applicability undecided.

For a goal without hints, if the leading candidate is already imported, search
tries the existing imports before loading additional modules. Both phases share
the wall deadline and attempt budget. The report lists the imports and outcome
of each phase in `phases`. An explicit query or candidate list runs in one phase.

For iterative checks, `--runner qatlib-lsp` uses the project's persistent language service.
The search and the replay use different documents so their import headers stay stable.
Check the final commit with the project's build and independent axiom audit before delivery.
