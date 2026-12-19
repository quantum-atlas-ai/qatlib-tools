---
title: Bundled Agent Skills (Plan A)
description: Version-matched qatlib Skill packaged for AI coding agents and orchestrators—1 top-level router plus 5 on-demand references, with transactional maintenance commands.
---

# Bundled Agent Skills (Plan A)

`qatlib-tools` intentionally separates human-readable engineering documentation from agent instructions: **this static site is written for humans** with concepts, diagrams, and tutorials, while the **bundled Agent Skill is written for AI coding agents**, shipped directly inside the Python wheel and sdist with a SHA-256 catalog so agent guidance never drifts from the installed CLI.

<SkillsShowcase />

## Why Plan A (1 Top-Level Router + 5 On-Demand References)

- **Single source of truth for hard rules**: Five workspace-wide non-negotiable rules (never stall on hung CI, keep `.lake` private per worktree, prefer a controlled proxy over public mirrors, require explicit approval for heavy/publish actions, and reclaim worktrees through system Trash) live once in `SKILL.md` rather than being duplicated across pages.
- **Minimal context footprint**: Agents read the concise top-level router first, then load only the single `references/<topic>.md` matching the active task—keeping proof-editing sessions free of unrelated R2 publishing or cleanup details.
- **Transactional local maintenance**: `qatlib skills` manages installed project copies atomically with digest checks, automatic backup recording on upgrades, and Trash-based uninstallation.

## `qatlib skills` Maintenance Commands

| Subcommand | Purpose & Key Options |
| --- | --- |
| `qatlib skills list [--json]` | Lists the Skills packaged in the installed `qatlib` distribution along with their bundle SHA-256. |
| `qatlib skills path qatlib [--json]` | Prints the absolute path to the packaged `SKILL.md` so Codex, Claude Code, Antigravity, or Orca bots can reference it directly with **zero copies**. |
| `qatlib skills get qatlib [--references \| --reference TOPIC]` | Prints `SKILL.md` or a single reference (`getting-started`, `verify-and-ci`, `collaborate`, `cache-ops`, `runner-ops`) offline in the terminal. |
| `qatlib skills installed [-C PROJECT \| --dir DIR] [--json]` | Inspects managed status in `<project>/.agents/skills` or an explicit `--dir` (current, older, drifted, unmanaged, or pending recovery). |
| `qatlib skills install qatlib [-C PROJECT \| --dir DIR] [--dry-run] [--json]` | Installs the bundled Skill into a project or explicit directory; preview writes first with `--dry-run --json`. |
| `qatlib skills update qatlib [-C PROJECT \| --dir DIR] [--dry-run] [--json]` | Upgrades only intact older managed copies while saving `backup_path`; stops safely if manual edits or a newer version are detected. |
| `qatlib skills uninstall qatlib [-C PROJECT \| --dir DIR] [--dry-run] [--json]` | Removes only intact managed copies via the system Trash, leaving unrelated custom Skills untouched. |

## Quick Integration Examples

::: code-group

```bash [Zero-copy direct reference (recommended for trials)]
# Print the exact packaged SKILL.md path for your agent or bot config
qatlib skills path qatlib

# Read one reference topic offline on demand
qatlib skills get qatlib --reference verify-and-ci
```

```bash [Install into a project's .agents/skills/]
# 1. Preview planned writes without touching disk
qatlib skills install qatlib -C /path/to/lean-project --dry-run --json

# 2. Install and verify managed state
qatlib skills install qatlib -C /path/to/lean-project --json
qatlib skills installed -C /path/to/lean-project --json
```

:::

::: tip Complementary Human Handbook
For design rationale, architecture diagrams, and platform troubleshooting guides, read the [Handbook overview](/en/guide), the [CLI & exit codes reference](/en/cli), and the [four Architecture Decision Records](/en/docs/adr/).
:::
