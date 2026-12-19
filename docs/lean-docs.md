# Lean 文档、书目与源码检索

在 Lean 4 工程中，“找线索”与“证明成立”是两件职责完全不同的事：**任何文本、索引、类型模式或文献检索命中都只是源码线索（Source Retrieval Lead），不能替代 Lean 编译器的名称解析、普通 `module` 消费者验证与内核公理审计**。本页说明冷态源码查找、编译后结构化检索、`doc-gen4` 文档快照复用以及 `[CiteKey]` 书目规约的推荐组合。

<a id="lexical-index"></a>

## 冷态源码查找与锁定依赖检索

在尚未编译（甚至未安装 Lean）的冷工作树中，最轻、最快且零维护负担的检索方式是直接使用 `rg`（ripgrep）与锁定提交上的 `git grep`，同时核对当前工作树与 `lake-manifest.json` 锁状态：

```bash
# 1. 在当前工作树中冷态搜索声明、注释或 [CiteKey]（显式限定源码根目录）
rg -n -F --glob '*.lean' 'postselection' MyLib

# 2. 按 lake-manifest.json 锁定提交只读检索本地已有依赖对象（禁止隐式拉网）
REV=$(python3 -c 'import json; pkgs=json.load(open("lake-manifest.json"))["packages"]; print(next(p["rev"] for p in pkgs if p["name"]=="Qatlib"))')
GIT_NO_LAZY_FETCH=1 GIT_ALLOW_PROTOCOL='' \
  git -C .lake/packages/Qatlib grep -n -F -e 'EventProbability' "$REV" -- '*.lean'
```

- **先查工作树，再查锁定依赖**：在结果中分别记录当前项目未提交源码与锁定依赖的精确 Git SHA；如果某个依赖尚未物化或检出 HEAD 与 `lake-manifest.json` 不一致，应先用 `qatlib doctor --json` 核对锁状态，再通过 `qatlib prepare` 按锁补齐，不要把错锁目录里的内容当作当前版本的接口。
- **使用内置离线声明索引（`qatlib retrieve index` / `query`）**：对于声明式 `lakefile.toml` 项目，需要反复按声明种类、所属包或 `[CiteKey]` 筛选时，可直接用仓内自带的离线 SQLite 索引（不启动 Lean、不联网）：

```bash
qatlib retrieve index -C . --changed --json
qatlib retrieve query "unitary trace" --kind theorem --limit 10 --json
qatlib retrieve query --cite PaperKey --repo Qatlib --json
```

- **打开源码复核上下文**：命中声明后务必打开原文件，连同外层 `section` 的 `variable`、`open` 与模块可见性（`public` / `@[expose]`）一并核对。宏展开、结构体自动生成项与编译器派生声明可能不以字面形式出现，最终仍以 `qatlib check File.lean --no-prepare` 为准。

<a id="literature-snapshots"></a>

## 版本化文献快照

`qatlib retrieve literature` 读取经过策展的本地快照，无需 Lake 项目、Lean 或网络连接。应从独立受控的渠道取得快照目录与可信的 SHA-256 快照 ID，例如从工件库获取快照，从经过审阅的仓库提交获取锁定的 ID。

```bash
qatlib retrieve literature lookup 2411.00001v2 --snapshot ./snapshot --snapshot-id "$PIN" --json
qatlib retrieve literature search 'phase correction' --concept phase --limit 5 \
  --snapshot ./snapshot --snapshot-id "$PIN" --json
qatlib retrieve literature audit 2411.00001v1 --locator 'Eq. (7.1)' \
  --snapshot ./snapshot --snapshot-id "$PIN" --json
```

- `lookup` 可解析 arXiv ID 或 URL、引文别名和出版社 DOI。仅提供标识时返回书目信息。用带版本的标识或 `--version vN` 指定 arXiv 版本后，可查看该版的命题、关联接口和已记录的勘误。出版社 DOI 仅用于定位作品。
- `search` 优先返回完整声明名的精确命中，其余结果按词法命中排序。`--concept`、`--oracle` 和 `--resource-field` 匹配完整标签。`RELATED_ONLY` 提供源码中写出的签名、覆盖范围和固定 Git 提交下的链接。Lean 精化、内核证明审计与科学语义审阅各需独立证据。
- `audit` 对指定版本返回 `AFFECTED` 或 `FIXED_IN` 的记录。`SOURCE_VERSION_UNKNOWN` 表示快照收录了作品，但查询超出了版本范围。`NO_MATCH` 表示当前快照内没有匹配记录。快照缺失、损坏或不符合可信摘要时，退出码为 `69`。
- `--limit` 限制每个结果列表的长度，包括 `lookup` 的嵌套列表，取值为 1–100，默认 10。`results` 数组的紧凑 JSON 表示另有 512 KiB 上限。`total` 给出顶层命中数，`truncated` 标记任何截断。即使版本列表被截断，显式选中的来源仍会返回。

导出时提供经过审阅的策展 JSON，以及通过独立渠道批准的原始字节摘要。导出器先校验数据，再在已存在的父目录下把 `index.jsonl` 与 `manifest.json` 一次性安装到新目录。重复导出相同内容是幂等的。清单将索引摘要与策展记录中的仓库、提交、来源日期、工具链、依赖锁摘要和覆盖范围绑定。请通过可信渠道分发返回的 `snapshot_id`。

```bash
qatlib retrieve literature export curated.json --curation-sha256 "$APPROVED_SHA256" \
  --to ./snapshot --json
```

v1 策展对象包含 `schema_version: 1`、GitHub 仓库 URL `source_repository`、完整小写 Git SHA `source_commit`、ISO 日期 `source_date`、`lean_toolchain`、`dependency_lock_sha256`、`scope` 和 `papers`。每篇论文有 `paper_id`、`title`、无版本的 `arxiv_id`、字符串列表 `aliases` 和 `dois`，以及下表中的记录列表。

| 列表 | 每条记录的字段 |
| --- | --- |
| `sources` | 精确的 `version`、规范 arXiv PDF `url`、PDF 的 `sha256` |
| `claims` | 唯一 `id`、收录的 `version`、`locators`、`summary`、`coverage`、记录接口全名的 `interfaces` |
| `interfaces` | `fqn`、`module`、Lean 源码相对路径 `path`、`line`、`source_hash`、`source_signature`、有序的 `variable_context`、固定为 null 的 `type`、`coverage`、`machine_scope`、`assumptions`、固定为 `not_attested` 的 `proof_audit` 与 `semantic_review`、`concepts`、`oracle`、`resource_fields`、可为 null 的 `success_event` 与 `probability`、存放 HTTPS 链接的 `consumers` |
| `errata` | 唯一 `id`、`kind`、`summary`、记录 `version` 与 `locators` 的 `affected` 和 `fixed_in`、记录 `kind`（`counterexample`、`repair` 或 `public_revision`）、`summary` 与 HTTPS `url` 的 `evidence`、可为 null 的 `correction_fqn`、ISO 日期 `checked_on`、记录旧条目 ID 的 `supersedes` |

`coverage` 取 `mapped`、`partial_support`、`restricted` 或 `unmapped`。策展方在批准输入前核实实际来源仓库、提交、依赖和 PDF 字节。导出器校验批准的字节和内部引用。索引最多 16 MiB，每篇论文记录最多 128 KiB。

使用同一套快照路径与 ID 可以启动只读 stdio MCP。适配器随基础安装提供，启动时读取一次快照。将 MCP 客户端的命令设为 `qatlib` 并传入下方参数。三个工具 `qatlib_lookup_paper`、`qatlib_search_interface` 和 `qatlib_check_errata` 返回与 CLI JSON 中的 `data` 字段相同的结构化内容。支持 [MCP 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) 与 [2025-06-18](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle) 的 stdio 握手。

```bash
qatlib retrieve literature serve-mcp --snapshot /path/to/snapshot --snapshot-id "$PIN"
```

## 类型形状与交互式检索（本地 Loogle 与 `lean-lsp-mcp`）

当工作树已经通过 `qatlib prepare` 恢复缓存并具备已编译工件，需要按**类型形状、结论模式或当前证明目标（proof state）**找引理时，优先复用成熟的 Lean 4 上游生态，而不是重复造封闭索引：

1. **Lean 原生策略与命令**：在当前文件上下文中用 `#check` 核对已知声明类型，用 `exact?` / `apply?` 在当前导入环境下搜索可闭环目标的引理。
2. **本地 Loogle（自定义私有/多包项目）**：按目标 `lean-toolchain` 构建一次独立 `loogle` 二进制，在已准备好的工作树中通过 `lake env` 指向窄根模块与独立索引路径查询：

```bash
lake env /path/to/loogle --json \
  --module MyLib.TargetSubtree \
  --index-file /path/to/worktree-cache/TargetSubtree.loogle-index \
  'DifferentiableOn, Integrable'
```

3. **面向 AI 智能体的 `lean-lsp-mcp`（v0.33.0+）**：在活跃证明会话中，通过 stdio 启动工作树级 `lean-lsp-mcp` 获取 hover、goals、诊断与本地 Loogle 检索；处理私有项目时务必显式指定根模块并关闭公网回退：

```bash
LEAN_LOOGLE_LOCAL=true \
LEAN_LOOGLE_LOCAL_ONLY=true \
LEAN_LOOGLE_MODULE=MyLib.TargetSubtree \
uvx lean-lsp-mcp==0.33.0 --transport stdio --lean-project-path /abs/path/to/worktree
```

> 注意：本地 Loogle 首次建索引内存开销较大（上游 Mathlib 样本峰值约十余 GiB），请与本机受管构建池预算错峰安排，且每个活跃工作树独立绑定自己的项目根，避免跨树误读其他工作树的 `.lake`。

<a id="doc-gen"></a>

## 文档注释、网站链接与 `doc-gen4` 快照复用

Lean 源码使用两类文档注释：`/-! ... -/` 是模块文档，交代文件职责、主要定义与依赖关系；`/-- ... -/` 紧贴具体声明，说明语义、前提条件与用法。在传统 Markdown 注释中，可用反引号包裹声明的完整限定名（例如 `` `MyLib.Facts.some_fact` ``），构建站点时由 `doc-gen4` 依据已分析环境解析链接目标（参见 [doc-gen4 分析实现](https://github.com/leanprover/doc-gen4/blob/0e1ffe2e4ba5ecfdfaf15c65b8d3805dbb7134ae/DocGen4/Process/Analyze.lean#L164-L171) 与 [文档链接渲染](https://github.com/leanprover/doc-gen4/blob/0e1ffe2e4ba5ecfdfaf15c65b8d3805dbb7134ae/DocGen4/Output/DocString.lean#L167-L228)）。编辑器 LSP hover 不含网站路由和书目索引；希望在 hover 中也能直达论文时，可在注释中附 DOI 或 arXiv 的普通 Markdown 链接。

启用 Verso 的文件可使用 `{name}` 角色由编译器校验名称，并与传统注释并存；扩大使用前请分别验证错拼拦截、hover 渲染与最终站点链接。

构建或本地开发文档站时，可使用 `qatlib cache restore-docs` 在**无需安装 Lean 的机器上**先校验并原子恢复 `doc-gen4` 的精确 HTML 或增量分析快照（含 `api-docs.db`）：

```bash
qatlib cache restore-docs \
  --snapshot <SNAPSHOT_ID> \
  --source https://cache.example.com/docs \
  --to ./doc-output --json
```

- 也可通过 `--manifest /path/to/manifest.json` 从可信本地清单恢复；清单固定 `schema = 1`、`snapshot`、`kind`（`html` 或 `analysis`）、相对归档路径 `archive` 与 64 位 `sha256`。
- 工具在独立暂存目录完成 SHA-256 校验与路径安全检查后原子安装至空目标目录；明确缺失返回退出码 `69`（`status: "miss"`），由项目工作流决定是否回退本地生成（详见[Cloudflare R2 跨仓缓存](r2-cache.md)）。
- 对于已完成分析的 `doc-gen4` `api-docs.db` 快照，也可直接只读查询已构建版本的声明名、模块、位置与 docstring，而无需重新启动 Lean。

<a id="bibliography"></a>

## 书目引用和增量合并

文档与源码注释中统一用 `[CiteKey]` 引用 `docs/references.bib`；需精确定位时在引用键后补充定理号、公式号或页码，例如 `[CiteKey], Theorem X`。`doc-gen4` 生成的文献锚点形如 `references.html#ref_<CiteKey>`（参见 [doc-gen4 书目页面实现](https://github.com/leanprover/doc-gen4/blob/0e1ffe2e4ba5ecfdfaf15c65b8d3805dbb7134ae/DocGen4/Output/References.lean#L75-L84)）。形式化定理与论文陈述是否严格一致，仍须回读固定版本的原文。

多层级仓库中，下游开发仓可只维护增量书目文件，校验时叠加锁定的上游公开基线核对缺键、同文件重复键与同键异文；成果向上游晋升时，将经核验的新条目原文无损合并进接收仓的 `docs/references.bib`，待下游升级依赖锁后再清退已收录的重复增量条目（完整流程见[共享成果如何进入公开库](promotion.md)）。

## 从版本化声明查到一次可重放的调用

有编译声明清单的项目可在现有源码索引旁增加独立的能力目录。
由消费项目导出可信的 `qatlib-capabilities/v1` JSON Lines 文件。
把数据库放在仓库外。以下检索和浏览命令只读本地数据，首次写入和后续更新须显式执行。

```sh
db="$HOME/library.sqlite"
qatlib retrieve catalog --db "$db" --input capabilities.jsonl
qatlib retrieve search --db "$db" '受控非门 基态' --filter register --json
qatlib retrieve search --db "$db" --filter Circuit.Gates.Cnot.BasisAction
qatlib retrieve inspect --db "$db" run_cnot_block --depth 2
qatlib retrieve search --db "$db" --children Circuit.Gates --library @installed --json
qatlib retrieve search --db "$db" --children Circuit.Gates.Cnot --json
qatlib retrieve search --db "$db" --filter Circuit.Gates.Cnot.BasisAction --filter different-wires
qatlib retrieve browse --db "$db" --port 8000
qatlib retrieve review --db "$db" --focus compress_tensor --json
qatlib retrieve review --db "$db" --json
qatlib retrieve catalog --db "$db" --input next.jsonl --changed
```

从已写出的 Lean 目标找引理时，可以使用 `premises`。它只比较所选版本登记的正式类型，剥去开头的定理名。指定唯一的库命名空间，若同一库有多个版本，改用检索结果中的完整版本键。

```sh
qatlib retrieve premises --db "$db" --library Qatlib --exclude Qatlib.Papers \
  --view symbols '∀ x, Qatlib.Foundations.PureStateMath.Ket x = ψ' --json
```

`words` 拆分局部标识符，`symbols` 增加限定名称，`topics` 还使用已识别的 Unit 和专题。采用二元词频、逆文档频率加权和余弦排序，忽略出现在超过五分之一候选中的词项（小库保留单例）。可重复传入 `--context 模块名`，只保留静态导入闭包中的条目。遇到论文目标可用 `--exclude` 隐去已有证明所在的模块。命中仅提供候选，仍需通过 `goal` 或 `plan` 确认可用性。

使用 `--context` 时，增加 `--suggest-imports` 可在同一份 `--limit` 结果内比较已有导入与其他候选。先取两组中得分最高的结果，再交替选取，某组耗尽后由另一组补齐。每项的 `in_context` 表示目标模块在已有导入范围内，`additional_modules` 是单独采用这项建议时需额外导入的本库模块数，包含目标模块及其传递依赖。可用 `import_command` 查看相应导入。该计数只根据当前版本的静态依赖图计算，不代表实际下载或重编数量。

重复查询可加 `--cache "$HOME/premises.idx"`。首次调用建立索引，换库版本、目录快照或排除条件后使用新缓存文件。旧目录仍可读。用相同输入运行一次上面的增量构建即可生成压缩的类型表，减少大库首次加载时的读盘量。

每条声明保留实际模块、完整名称、库版本、来源、假设所在的完整陈述、文献和分类。
语义词表由项目提供。词法排序采用 SQLite FTS5 BM25，概念向量采用归一化的同义词和
数学标签，余弦相似度参加重排。精确名称优先。`--filter` 可以重复使用，以交集筛选
路径、领域、表示或论文绑定。`--exclude` 可排除被测试论文的模块子树。检索无命中
只表示在本次候选范围内未找到。私有辅助项需要 `--private`，不提供调用建议。
浏览页面只绑定回环地址，不提供执行源码的网络接口。按大类、专题、对象、性质逐级浏览，
再选表示或条件。星号表示已有路径标注。界面默认按当前项目锁筛选，切换到全部版本可
查看其他快照。选中条目时仍会检查实际文件，缺失、过期或版本不符时不提供调用片段。
索引内容变更后请刷新页面。

可直接输入完整模块名，也可使用 `--filter Tiny.Math` 限定模块后继续按词语搜索。
项目投影可在 `module` 记录的 `previous_modules` 中列出该版本已退役的完整导入路径。
同一版本的旧路径必须唯一，且不能同时指向仍在使用的模块。更新投影后用
`catalog --changed` 重新载入。旧路径与当前路径均可用于 `search` 定位和排除，
返回的调用片段只采用所选版本的现行导入。声明全名仍优先精确匹配。
仅有现行路径的旧索引可直接按现行模块查询。

`--children` 根据实际归类生成下一层，并按库和版本统计非私有、非兼容名称的候选。
同一声明可以进入多个对象，子项数不一定能直接相加。CLI 默认查询所有快照，用
`--library @installed` 限定已匹配的库版本。通过 `--limit` 和 `--offset` 翻页，
`more` 表示当前候选池还有条目。空检索词的分类浏览可遍历完整结果。文本检索先取
最多 400 个全文匹配并另保留精确匹配。

`review` 分库检查签名文本，保留源声明的绑定参数及上下文，分开处理定义和定理。
重复使用 `--focus` 可比较不同名称或不同库的版本。对照包括类型差异、表示标签、
数学入口和检查范围内的证明调用者。候选节省上限仅按声明身份计数。迁移前应在
每个下游锁上重放调用并检查表示、量词、误差和单位。

### 检查编译环境

仅对受信任的项目与输入运行以下命令。先准备好依赖与所需编译产物。以下操作在项目
的临时目录内运行受控的 `lake --no-build lean`。默认使用本包的资源管控入口。
需要原有受控运行器的工作区可显式加 `--runner qatlib-env`。

```sh
qatlib retrieve graph --db "$db" Qatlib.Concepts.GateVocabulary.LocalReflectionGates
qatlib retrieve uses --db "$db" applyGate_cnotGate_ket --edge proof --depth 2 --json
qatlib retrieve goal --db "$db" --file Goal.lean --branches 8 --timeout 120 --json
qatlib retrieve plan --db "$db" --file Goal.lean --steps 5 --attempts 100 --json
```

`graph` 读取指定模块的类型和证明体，单独记录没有可见证明体的情形。要反查实际
消费者，请把消费模块也交给 graph。变更快照后重新检查。仅有 import 不计入证明引用。
`Goal.lean` 是普通 module，含一个 example 或 theorem，证明中的单独一行写
`qatlib_goal`。可用 `--query` 给出检索文本或多次传 `--using` 指定候选。
候选按结论和目标中出现的常量重排，依次尝试应用、对变换后的局部变量特化及改写。
每个步骤记录当前上下文、战术、实例化项及剩余目标。单个战术可以包含化简。
`used` 列出在证明项中找到的候选声明。必须确认引用、剥离搜索器后重新编译原始调用、
通过公理检查，才能将 JSON 的 `closed` 设为真。部分匹配、资源不足和超时均不表示数学结论。

未指定提示时，如果首个候选已经导入，先在原导入范围中尝试，再按需加载其他模块。
两次尝试共享总时间和尝试次数上限。结果中的 `phases` 记录各阶段的新增导入与结果。
显式指定查询或候选时只运行一次搜索。

对于使用持久 Lean 语言服务的项目，`--runner qatlib-lsp` 可以复用当前项目的
编辑器诊断会话。搜索与重放分别使用独立文档，保留相同的导入前缀以节省重新加载的
时间。诊断反馈只用于迭代开发。交付仍须在受测提交上运行项目的编译和独立公理检查。
