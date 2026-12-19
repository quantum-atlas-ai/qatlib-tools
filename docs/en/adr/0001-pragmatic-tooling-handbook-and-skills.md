---
status: accepted
---

# Ship the qatlib CLI, handbook, and Skills together

`qatlib-tools` grew out of Qatlib's day-to-day maintenance of multi-layer Lean 4 repositories. The package includes opt-in presets for Qatlib's public environment; any other project can omit or override them to configure its own cache endpoints, **Dependency Mirrors**, multi-layer configuration inheritance, and **Promotion** routes.

A single streamlined `qatlib` CLI is the sole command-line entry point. Each release ships the CLI, the bilingual engineering handbook, and version-matched Skill guides together. Downstream repositories consume them one way at a pinned version while keeping full control over their own source directory layout, code review process, and merge rules.

Pure Lean public libraries served by this tooling carry zero dependency on, and zero references to, `qatlib-tools`. External users can build and consume those public libraries with standard Lean and Lake alone.

Work that humans or agents can perform cleanly with native tools by following the handbook and Skills stays in documentation rather than turning into thin CLI wrappers. Only frequent workflows that must guard inputs, commits, concurrency, machine resources, or write preconditions across multiple steps earn a dedicated `qatlib` command.
