---
layout: home
title: "Qatlib Tools · Engineering handbook and reusable Lean 4 tooling"
titleTemplate: false
description: "Reusable Lean 4 tooling born from Qatlib practice—one focused qatlib CLI, a human-first engineering handbook, and version-matched Agent Skills."

hero:
  name: "qatlib-tools"
  text: "Reusable Lean 4 tooling born from Qatlib practice"
  tagline: "Initialize or adopt projects, reuse native Lake caches, and verify scoped changes with one version-matched CLI, handbook, and Agent Skill."
  actions:
    - theme: brand
      text: Five-minute check →
      link: /en/docs/quickstart
    - theme: alt
      text: 12-Command CLI
      link: /en/cli
    - theme: alt
      text: Agent Skills
      link: /en/skills
    - theme: alt
      text: Cache Board
      link: /en/cache-board

features:
  - title: Start or adopt projects with qatlib init
    details: Scaffolds locked Lean 4 projects in empty directories; safely adds qatlib.toml or emits a reviewable diff for existing Lake repositories without overwriting locks.
    link: /en/cli
    linkText: Explore init & full CLI
  - title: Human handbook vs. bundled Agent Skills
    details: This site is written for humans with concepts and diagrams; the bundled Plan A Skill (1 router + 5 on-demand references) ships inside the wheel with SHA-256 verification.
    link: /en/skills
    linkText: Explore bundled Skills
  - title: Native Lake 5 caching & ready baselines
    details: Keeps .lake private per worktree while sharing LAKE_CACHE_DIR read-only; select published baselines via ready.json and prove reuse with lake --no-build.
    link: /en/cache-board
    linkText: Open Cache Readiness Board
  - title: Isolated promotion simulation & local retrieval
    details: Rehearse upstream promotions in private sandboxes with Lake native --packages overrides, and query locked Lean sources offline with qatlib retrieve.
    link: /en/docs/promotion
    linkText: Read promotion & simulation
  - title: One edit in a second worktree
    details: Spin up an isolated worktree in a locked Lean repository, reuse shared caches, build one module, and verify edits quickly with --no-build.
    link: /en/docs/worktrees
    linkText: Walk through one edit
  - title: Zero-sudo Runner ops & resource governance
    details: Host-neutral `qatlib runner` brings zero-sudo snapshots and self-maintaining timers, paired with native Lake cache reuse and kernel cgroup budget splitting.
    link: /en/docs/resource-governance
    linkText: Read governance & Runners
---

<div class="vp-doc qt-home-wrap">

<section class="qt-home-section">

<div class="qt-brand-strip">
  <div class="qt-brand-strip__id">
    <img src="/quantumatlas-emblem-light.svg" alt="QuantumAtlas Emblem" class="qt-brand-strip__emblem qt-brand-strip__emblem--light" />
    <img src="/quantumatlas-emblem-dark.svg" alt="QuantumAtlas Emblem" class="qt-brand-strip__emblem qt-brand-strip__emblem--dark" />
    <div class="qt-brand-strip__copy">
      <strong>QuantumAtlas · Companion Engineering Tooling for Qatlib</strong>
      <span>Shares visual design and brand assets with the Qatlib portal; defaults smoothly to Qatlib caches while letting any Lean 4 repository override endpoints and profiles.</span>
    </div>
  </div>
  <div class="qt-brand-strip__links">

[Qatlib Portal ↗](https://quantum-atlas-ai.github.io/qatlib/)
[Handbook](/en/guide)
[Four ADRs](/en/docs/adr/)

  </div>
</div>

<p class="qt-eyebrow">UNIFIED CLI · FIVE-MINUTE START</p>

## One `qatlib` entry point, initialized and checked in five minutes

<div class="qt-split">
<div class="qt-split__copy">

`qatlib` (also invocable as `python -m qatlib`) brings project scaffolding, self-hosted Runner ops, dependency preparation, resource-managed checks and custom script runs, local retrieval, cache and doc-snapshot ops, exact-head PR guards, offline docs, and Skill maintenance under **12 top-level commands**.

**Naming & network boundary**: This Python CLI is separate from the [Qatlib mathematics library](https://github.com/quantum-atlas-ai/qatlib) installed by Lake and the Lean toolchain managed by Elan. On restricted networks, **configuring a controlled proxy (`HTTP_PROXY` / `HTTPS_PROXY`) is the primary solution**; public mirror prefixes only serve anonymous public Lean dependencies. See [Install, proxy & footprint](/en/docs/install#network-proxy).

<div class="qt-note">

Try locally without mutating global config: `qatlib init MyDemo --dry-run --json` previews every file with zero writes, and `qatlib skills path qatlib` prints the exact packaged Skill path.

</div>

</div>
<div class="qt-split__code">

::: code-group

```bash [Linux / macOS]
# Install from the checkout root (no Lean download)
uv tool install .
qatlib --version
qatlib init MyDemo --preset minimal --dry-run --json
qatlib skills list --json
qatlib doctor --json
```

```powershell [Windows PowerShell]
$env:PYTHONUTF8 = '1'
uv tool install .
qatlib --version
qatlib init MyDemo --preset minimal --dry-run --json
qatlib skills list --json
qatlib doctor --json
```

:::

</div>
</div>

</section>

<section class="qt-home-section">

<p class="qt-eyebrow">ARCHITECTURE · ADR 0002 &amp; 0003</p>

## Per-worktree isolation with shared native Lake 5 caching

<WorktreeCacheDiagram />

</section>

<section class="qt-home-section">

<p class="qt-eyebrow">CAPABILITY-TIERED EXECUTION · ADR 0003</p>

## How platforms constrain build tasks

The preparation and verification interfaces are available on all three platforms. Process-tree cleanup and hard resource limits depend on the operating system and execution environment.

<div class="qt-matrix-scroll">

| Capability tier | Linux | macOS | Native Windows |
| --- | --- | --- | --- |
| Unified CLI, offline docs & bundled Skills (`qatlib` / `docs` / `skills`) | <span class="qt-badge qt-badge--tier-core">Consistent core</span> | <span class="qt-badge qt-badge--tier-core">Consistent core</span> | <span class="qt-badge qt-badge--tier-core">Consistent core</span> |
| Locked toolchain, dependencies & shared caches | <span class="qt-badge qt-badge--tier-core">Consistent core</span> | <span class="qt-badge qt-badge--tier-core">Consistent core</span> | <span class="qt-badge qt-badge--tier-core">Consistent core</span> |
| Managed builds, single-file checks, retrieval & `doctor` | <span class="qt-badge qt-badge--tier-core">Consistent core</span> | <span class="qt-badge qt-badge--tier-core">Consistent core</span> | <span class="qt-badge qt-badge--tier-core">Consistent core</span> |
| Process-tree cleanup | <span class="qt-badge qt-badge--tier-native">POSIX supervision</span> | <span class="qt-badge qt-badge--tier-native">POSIX supervision</span> | <span class="qt-badge qt-badge--tier-native">Windows Job Object</span> |
| Hard CPU and memory limits per task | <span class="qt-badge qt-badge--tier-native">cgroup v2 (with available controllers)</span> | <span class="qt-badge qt-badge--tier-guided">Requires an environment with hard limits</span> | <span class="qt-badge qt-badge--tier-native">Windows Job Object</span> |

</div>

<div class="qt-note">

Tasks that require hard limits verify enforcement capability before launching. See [ADR 0003](/en/docs/adr/0003-workspace-preparation-and-verification) for the integration contract and [Install, proxy & footprint](/en/docs/install) for platform setup and measurements.

</div>

</section>

<section class="qt-home-section">

<p class="qt-eyebrow">GOVERNANCE · SINGLE SOURCE OF TRUTH</p>

## Four architecture decisions and a shared glossary

Each lasting rule lives in one prominent place to prevent copy-paste drift. Refactoring, CLI slimming, handbook edits, and Skill updates proceed through routine engineering review as long as they honor these accepted decisions.

<div class="qt-adr-grid">

<div class="qt-adr-card">
<div class="qt-adr-card__head"><span class="qt-adr-card__num">ADR 0001</span><span class="qt-badge qt-badge--accepted">accepted</span></div>

[**Ship the qatlib CLI, handbook, and Skills together**](/en/docs/adr/0001-pragmatic-tooling-handbook-and-skills)

Downstream repositories pin the tools and own their source layout, review process, and merge rules.

</div>

<div class="qt-adr-card">
<div class="qt-adr-card__head"><span class="qt-adr-card__num">ADR 0002</span><span class="qt-badge qt-badge--accepted">accepted</span></div>

[**Build on Lake mechanics and separate source promotion from cache publishing**](/en/docs/adr/0002-lake-cache-and-source-promotion)

Each worktree owns its writable state and reuses artifacts read-only from a shared build cache. Promoted source must pass verification in the target repository.

</div>

<div class="qt-adr-card">
<div class="qt-adr-card__head"><span class="qt-adr-card__num">ADR 0003</span><span class="qt-badge qt-badge--accepted">accepted</span></div>

[**Stay independent of external tools and environments via generic integration interfaces**](/en/docs/adr/0003-workspace-preparation-and-verification)

Call the same interfaces from a terminal, coding agent, orchestrator, or CI runner. Project preparation and build constraints reflect the execution environment.

</div>

<div class="qt-adr-card">
<div class="qt-adr-card__head"><span class="qt-adr-card__num">ADR 0004</span><span class="qt-badge qt-badge--accepted">accepted</span></div>

[**Scale across single-machine and distributed workflows with scoped verification and stable baselines**](/en/docs/adr/0004-scoped-verification-and-build-baselines)

Scoped verification gives quick feedback. Merges and releases require formal acceptance in a clean environment. A stable baseline also requires artifacts that Lake can retrieve and verify for reuse.

</div>

</div>

[**Shared glossary**](/en/glossary) · [**Full ADR index**](/en/docs/adr/) · [**Bundled Agent Skills**](/en/skills) · [**Cache Readiness Board**](/en/cache-board)

</section>

</div>
