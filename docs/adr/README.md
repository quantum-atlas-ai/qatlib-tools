# 架构与理念决策记录（ADR）

本目录与根仓[**领域词表**](../../GLOSSARY.md)共同承担 `qatlib-tools` 的使命、长期理念与架构边界定义（英文版见 [English ADRs](../en/adr/README.md)）：

- 凡不违背已接受 ADR 的命令瘦身、实现重构、手册润色与 Skill 演进，均可按常规工程评审推进。
- 若需实质改变仓库的核心定位、能力边界或长期契约，须经维护者确认，并以追加新 ADR 的方式注明取代关系。

| 编号 | 决策主题 | 状态 | 取代 |
| --- | --- | --- | --- |
| [0001](0001-pragmatic-tooling-handbook-and-skills.md) | qatlib CLI、工程手册与 Skill 一起发布 | accepted | — |
| [0002](0002-lake-cache-and-source-promotion.md) | 沿用 Lake 构建机制，分别交付源码和缓存 | accepted | — |
| [0003](0003-workspace-preparation-and-verification.md) | 不绑死外部工具和运行环境，qatlib 提供通用接入接口 | accepted | — |
| [0004](0004-scoped-verification-and-build-baselines.md) | 兼顾单机与分布式协作：日常做局部验证，新任务从稳定编译基线开始 | accepted | — |
