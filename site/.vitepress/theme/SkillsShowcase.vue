<script setup lang="ts">
import { computed, ref } from 'vue';
import { useData } from 'vitepress';

const { lang } = useData();
const isZh = computed(() => !lang.value.toLowerCase().startsWith('en'));

type TopicKey = 'router' | 'getting-started' | 'verify-and-ci' | 'collaborate' | 'cache-ops' | 'runner-ops';

interface SkillTopic {
  key: TopicKey;
  file: string;
  badgeZh: string;
  badgeEn: string;
  titleZh: string;
  titleEn: string;
  summaryZh: string;
  summaryEn: string;
  whenZh: string;
  whenEn: string;
  cmd: string;
}

const topics: SkillTopic[] = [
  {
    key: 'router',
    file: 'skills/qatlib/SKILL.md',
    badgeZh: '顶层路由入口',
    badgeEn: 'Top-level router',
    titleZh: '全局硬规则与按需路由',
    titleEn: 'Hard workspace rules & task router',
    summaryZh: '一次性声明 5 条不可违背的工作区红线（挂起 CI 记 SHA 切走、.lake 私有、受控代理优先、重任务/发布授权、回收站清理）与退出码速查，引导 Agent 只按当前任务按需加载单份专题。',
    summaryEn: 'States the five non-negotiable workspace rules once (never stall on hung CI, private .lake, controlled proxy over mirrors, explicit authorization for heavy/publish actions, Trash-only cleanup) and routes agents to one reference on demand.',
    whenZh: '任何 AI Agent 刚接入项目、首次读取同版本 `qatlib` 契约时。',
    whenEn: 'Whenever an AI agent starts work in a Lean 4 repository using `qatlib`.',
    cmd: 'qatlib skills get qatlib',
  },
  {
    key: 'getting-started',
    file: 'references/getting-started.md',
    badgeZh: '专题 1/5',
    badgeEn: 'Ref 1/5',
    titleZh: '项目初始化、准备与外部宿主钩子',
    titleEn: 'Init, prepare & external host hooks',
    summaryZh: '覆盖 `qatlib init`（create/adopt 双模式与 `--dry-run --json` 预览）、`doctor`/`prepare`、多层 `qatlib.toml` 继承、`prepare --hook` 通用接入以及代理与公开镜像操作细则。',
    summaryEn: 'Covers `qatlib init` (create/adopt + `--dry-run --json`), `doctor`/`prepare`, multi-layer `qatlib.toml` inheritance, generic `prepare --hook` setup, and proxy/mirror usage.',
    whenZh: '新建或接管 Lean 项目、排障首次准备、配置 Orca/IDE 钩子或网络出口时。',
    whenEn: 'Creating or adopting a Lean project, troubleshooting first prepare, wiring host hooks, or configuring network access.',
    cmd: 'qatlib skills get qatlib --reference getting-started',
  },
  {
    key: 'verify-and-ci',
    file: 'references/verify-and-ci.md',
    badgeZh: '专题 2/5',
    badgeEn: 'Ref 2/5',
    titleZh: '源码检索、局部验证、早停反例与 CI 排障',
    titleEn: 'Retrieval, scoped checks, early-stop & CI',
    summaryZh: '规范先用 `qatlib retrieve` 检索再收窄导入、按改动范围执行 `check`/`build`、小切片形式化与遇反例即停 SOP，以及处理远端 CI 排队/基础设施故障的标准动作。',
    summaryEn: 'Guides local `qatlib retrieve` lookup, scoped `check`/`build`, small-slice formalization with early-stop counterexample verification, and handling remote CI queues or infra hangs.',
    whenZh: '修改 `.lean` 文件、查找已有定理、排查类型/证明失败或遇到慢/挂起的远端 CI 时。',
    whenEn: 'Editing `.lean` files, looking up declarations, applying early-stop checks, or reacting to slow/hung remote CI.',
    cmd: 'qatlib skills get qatlib --reference verify-and-ci',
  },
  {
    key: 'collaborate',
    file: 'references/collaborate.md',
    badgeZh: '专题 3/5',
    badgeEn: 'Ref 3/5',
    titleZh: '多工作树并发、精确 PR、预发布模拟与安全回收',
    titleEn: 'Parallel worktrees, exact PRs, simulation & Trash',
    summaryZh: '总结并行工作树队列与稀疏检出、共享目录单写者与小批整合、精确 40 位 SHA `qatlib pr checks/merge`、隔离预发布模拟 `check --simulation` 与 6 项回收前检查。',
    summaryEn: 'Covers concurrent worktree discipline, sparse checkout, single-writer catalog rules, exact-SHA `qatlib pr`, isolated `check --simulation` rehearsals, and 6-point Trash reclamation.',
    whenZh: '多 Agent 并行工作树协作、批合并 PR、演练源码晋升或清理已完成工作树时。',
    whenEn: 'Coordinating concurrent worktrees, merging PRs by exact head SHA, rehearsing promotions, or reclaiming finished worktrees.',
    cmd: 'qatlib skills get qatlib --reference collaborate',
  },
  {
    key: 'cache-ops',
    file: 'references/cache-ops.md',
    badgeZh: '专题 4/5',
    badgeEn: 'Ref 4/5',
    titleZh: '缓存诊断、就绪基线、文档预热与受信发布',
    titleEn: 'Cache triage, baselines, doc preheat & publish',
    summaryZh: '说明 `cache inspect`、`cache ready`、`cache get-mathlib`、`lake --no-build` 真实命中验证、多工作树原生缓存复用（`restoreAllArtifacts = false`）、`preheat-docs`/`restore-docs` 快照流与受保护 CI 原子发布规则。',
    summaryEn: 'Documents `cache inspect`, `cache ready`, `cache get-mathlib`, `lake --no-build` truth checks, multi-worktree native cache reuse (`restoreAllArtifacts = false`), `preheat-docs`/`restore-docs`, and atomic protected-CI cache publishing.',
    whenZh: '排查缓存未命中、按 `ready.json` 选择编译基线、预热或恢复文档快照与发布 R2 缓存时。',
    whenEn: 'Diagnosing cache misses, selecting a `ready.json` baseline, handling doc-gen4 snapshots, or publishing R2 caches.',
    cmd: 'qatlib skills get qatlib --reference cache-ops',
  },
  {
    key: 'runner-ops',
    file: 'references/runner-ops.md',
    badgeZh: '专题 5/5',
    badgeEn: 'Ref 5/5',
    titleZh: '自托管 Runner 无 sudo 运维与同机混部治理',
    titleEn: 'Zero-sudo Runner ops & co-located budgets',
    summaryZh: '说明 `qatlib runner doctor/maintain/render/preflight`、双模式 systemd 单元与零参数 Polkit 控制边界、版本化只读 wheel 部署，以及同机混部开发与 CI 时的账本拆分与内核 cgroup 上限。',
    summaryEn: 'Covers `qatlib runner doctor/maintain/render/preflight`, dual-mode systemd units with least-privilege Polkit wrappers, versioned wheel installs, and co-located dev + CI ledger and kernel cgroup boundaries.',
    whenZh: '无 `sudo` 检查 Runner 快照、规划或应用定时保洁、生成部署单元，或排查同机开发与 CI 资源争用时。',
    whenEn: 'Inspecting Runner health without `sudo`, scheduling maintenance, staging systemd units, or tuning co-located dev + CI hosts.',
    cmd: 'qatlib skills get qatlib --reference runner-ops',
  },
];

const selectedKey = ref<TopicKey>('router');
const copied = ref(false);

const activeTopic = computed(
  () => topics.find((item) => item.key === selectedKey.value) ?? topics[0],
);

async function copyActiveCmd() {
  if (typeof navigator === 'undefined' || !navigator.clipboard) return;
  try {
    await navigator.clipboard.writeText(activeTopic.value.cmd);
    copied.value = true;
    setTimeout(() => {
      copied.value = false;
    }, 1800);
  } catch {
    copied.value = false;
  }
}
</script>

<template>
  <section class="qt-skills-ui" :aria-label="isZh ? '随包 Agent Skill 架构浏览器' : 'Bundled Agent Skill explorer'">
    <div class="qt-skills-ui__split">
      <div class="qt-skills-ui__lane qt-skills-ui__lane--human">
        <span class="qt-badge qt-badge--tier-core">{{ isZh ? '人类阅读 · 本静态站' : 'For Humans · This Handbook' }}</span>
        <h4>{{ isZh ? '讲清背景、原理、图示与完整教程' : 'Concepts, architecture diagrams & step-by-step guides' }}</h4>
        <p>
          {{
            isZh
              ? '面向开发者与维护者：用清晰排版、架构图、平台对照和可复制示例讲清楚“为什么这样设计”与“如何安全落地”。'
              : 'Designed for developers and maintainers: explains design trade-offs, architecture diagrams, platform capabilities, and reproducible walkthroughs.'
          }}
        </p>
      </div>
      <div class="qt-skills-ui__lane qt-skills-ui__lane--agent">
        <span class="qt-badge qt-badge--tier-native">{{ isZh ? 'AI Agent · 随包 Skill（Plan A）' : 'For AI Agents · Bundled Skill (Plan A)' }}</span>
        <h4>{{ isZh ? '1 顶层路由 + 5 按需专题，同版本零漂移' : '1 top-level router + 5 on-demand references, version-locked' }}</h4>
        <p>
          {{
            isZh
              ? '随 Python wheel 一同打包并校验 SHA-256 清单；Agent 按需读取单份参考，省上下文、不重复拷贝规则，并用 qatlib skills 原子安装与升级。'
              : 'Packaged directly inside the wheel with a SHA-256 catalog. Agents load only the single reference they need and manage copies atomically via qatlib skills.'
          }}
        </p>
      </div>
    </div>

    <div class="qt-skills-ui__tabs" role="tablist">
      <button
        v-for="item in topics"
        :key="item.key"
        type="button"
        role="tab"
        :aria-selected="selectedKey === item.key"
        class="qt-skills-tab"
        :class="{ 'is-active': selectedKey === item.key }"
        @click="selectedKey = item.key"
      >
        <span class="qt-skills-tab__badge">{{ isZh ? item.badgeZh : item.badgeEn }}</span>
        <span class="qt-skills-tab__name">{{ item.key === 'router' ? 'SKILL.md' : item.key }}</span>
      </button>
    </div>

    <div class="qt-skills-ui__detail">
      <div class="qt-skills-ui__detail-head">
        <div>
          <code class="qt-skills-ui__file">{{ activeTopic.file }}</code>
          <h4>{{ isZh ? activeTopic.titleZh : activeTopic.titleEn }}</h4>
        </div>
        <button type="button" class="qt-copy-btn" @click="copyActiveCmd">
          {{ copied ? (isZh ? '已复制命令' : 'Copied') : (isZh ? '复制读取命令' : 'Copy command') }}
        </button>
      </div>

      <p class="qt-skills-ui__summary">{{ isZh ? activeTopic.summaryZh : activeTopic.summaryEn }}</p>
      <p class="qt-skills-ui__when">
        <strong>{{ isZh ? '适用时机：' : 'Load when: ' }}</strong>
        {{ isZh ? activeTopic.whenZh : activeTopic.whenEn }}
      </p>
      <pre class="qt-board__pre"><code>{{ activeTopic.cmd }}</code></pre>
    </div>
  </section>
</template>
