# Architecture Decision Records (ADRs)

Together with the root [**Glossary**](../../../GLOSSARY.en.md), this directory defines the mission, lasting principles, and architectural boundaries of `qatlib-tools` (Chinese version: [中文 ADR](../../adr/README.md)):

- Refactoring, CLI simplification, handbook edits, and Skill updates that honor accepted ADRs proceed through standard engineering review.
- Material changes to repository mission, capability boundaries, or long-term contracts require maintainer agreement and a new ADR explicitly marking what it supersedes.

| ID | Decision | Status | Supersedes |
| --- | --- | --- | --- |
| [0001](0001-pragmatic-tooling-handbook-and-skills.md) | Ship the qatlib CLI, handbook, and Skills together | accepted | — |
| [0002](0002-lake-cache-and-source-promotion.md) | Build on Lake mechanics and separate source promotion from cache publishing | accepted | — |
| [0003](0003-workspace-preparation-and-verification.md) | Stay independent of external tools and environments via generic integration interfaces | accepted | — |
| [0004](0004-scoped-verification-and-build-baselines.md) | Scale across single-machine and distributed workflows with scoped verification and stable baselines | accepted | — |
