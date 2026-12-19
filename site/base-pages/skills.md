---
title: 随包 Agent Skills（Plan A）
description: 面向 AI 编码智能体与编排器的同版本 qatlib Skill：1 个顶层路由入口 + 5 份按需专题，附完整安装、升级与校验命令。
---

# 随包 Agent Skills（Plan A）

`qatlib-tools` 将面向人类的静态工程手册与面向 AI 编码智能体的操作规范明确分开：**本站面向人类阅读**，讲清原理、边界与图示；**随包 Skill 面向 AI 智能体**，按同版本打包进 Python wheel 与 sdist，并附带 SHA-256 清单校验，确保智能体读到的永远是当前已安装 `qatlib` 的真实契约。

<SkillsShowcase />

## 为什么采用 Plan A（1 顶层路由 + 5 按需专题）

- **单点维护硬规则**：5 条跨任务不可违背的工作区红线（挂起 CI 记 SHA 切走、每树 `.lake` 私有、受控代理优先于公开镜像、重任务与发布显式授权、回收站安全清理）只在顶层 `SKILL.md` 声明一次，避免多处复制后漂移。
- **按需加载省上下文**：智能体默认只读短小的顶层路由入口，再根据当前任务仅拉取对应的 1 份 `references/<topic>.md`，避免把无关的 R2 发布或回收细则塞进日常证明会话。
- **同版本安全托管**：通过 `qatlib skills` 的事务化维护命令管理项目内副本，自动校验摘要并在升级时保留上一版本备份，卸载走系统回收站。

## `qatlib skills` 维护命令全览

| 子命令 | 作用与关键参数 |
| --- | --- |
| `qatlib skills list [--json]` | 列出当前已安装 `qatlib` 包内随附的 Skill 清单与版本摘要。 |
| `qatlib skills path qatlib [--json]` | 输出随包 `SKILL.md` 的绝对路径，便于直接在 Codex、Claude Code、Antigravity 或 Orca Bot 中引用，**无需复制文件**。 |
| `qatlib skills get qatlib [--references \| --reference TOPIC]` | 在终端离线打印 `SKILL.md` 或指定专题（`getting-started`、`verify-and-ci`、`collaborate`、`cache-ops`、`runner-ops`）。 |
| `qatlib skills installed [-C PROJECT \| --dir DIR] [--json]` | 只读检查目标目录中的 Skill 托管状态（当前匹配、旧版可升、人工修改漂移、未托管或待恢复事务）。 |
| `qatlib skills install qatlib [-C PROJECT \| --dir DIR] [--dry-run] [--json]` | 将随包 Skill 安装到指定项目的 `.agents/skills/` 或显式 `--dir` 目录；建议先用 `--dry-run --json` 预览写入计划。 |
| `qatlib skills update qatlib [-C PROJECT \| --dir DIR] [--dry-run] [--json]` | 仅升级校验完好的旧版托管副本，并记录旧版 `backup_path`；发现人工修改或更新版本时会停止并交由维护者确认。 |
| `qatlib skills uninstall qatlib [-C PROJECT \| --dir DIR] [--dry-run] [--json]` | 仅卸载完整受管副本，通过系统回收站安全移出，绝不误删手工维护的其他 Skill。 |

## 快速接入示例

::: code-group

```bash [零复制直接引用（推荐试用）]
# 查看随包 Skill 绝对路径，直接填进 Agent 或 Bot 配置
qatlib skills path qatlib

# 按需离线阅读某一专题
qatlib skills get qatlib --reference verify-and-ci
```

```bash [安装到项目仓库的 .agents/skills/]
# 1. 先只读预览将写入哪些文件
qatlib skills install qatlib -C /path/to/lean-project --dry-run --json

# 2. 确认后正式安装，后续随 qatlib 升级执行 update
qatlib skills install qatlib -C /path/to/lean-project --json
qatlib skills installed -C /path/to/lean-project --json
```

:::

::: tip 规则与文档分工
如需了解每一条规则背后的完整背景、跨平台差异与排障步骤，请参阅对应的[工程手册总览](/guide)、[CLI 与退出码速查](/cli)以及[四篇架构决策记录（ADR）](/docs/adr/)。
:::
