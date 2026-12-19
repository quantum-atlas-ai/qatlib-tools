<script setup lang="ts">
import { computed, ref } from 'vue';
import { useData } from 'vitepress';

const { lang } = useData();
const isZh = computed(() => !lang.value.toLowerCase().startsWith('en'));

type PlatformKey = 'all' | 'linux-x86_64' | 'windows-x86_64' | 'macos-aarch64';

interface BaselineEntry {
  key: Exclude<PlatformKey, 'all'>;
  snapshotId: string;
  snapshotSha: string;
  repository: string;
  ref: string;
  commit: string;
  lean: string;
  lake: string;
  platform: string;
  architecture: string;
  shard: string;
  targets: string[];
  publishedAt: string;
  publishRun: string;
  gateRuns: string[];
}

// Verified synthetic fixture from tests/fixtures/cache-ready/ready.json (qatlib.cache-ready/v1)
const fixtureBaselines: BaselineEntry[] = [
  {
    key: 'linux-x86_64',
    snapshotId: 'sha256:e50c8862560c1c6682bb1f1b79fa22f4dadbec5413b3792de19b9b42a4d6ca3e',
    snapshotSha: 'e50c8862560c1c66',
    repository: 'example/lean-project',
    ref: 'refs/heads/main',
    commit: '111111111111',
    lean: 'leanprover/lean4:v4.35.0',
    lake: '5.0.0',
    platform: 'linux',
    architecture: 'x86_64',
    shard: 'root',
    targets: ['Example'],
    publishedAt: '2026-12-03T00:00:00Z',
    publishRun: 'https://example.org/lean-project/runs/20',
    gateRuns: ['https://example.org/lean-project/runs/19'],
  },
];

const activeFilter = ref<PlatformKey>('all');
const copiedCmd = ref(false);

const filters = computed(() => [
  { key: 'all' as PlatformKey, label: isZh.value ? '全部平台 (1)' : 'All targets (1)' },
  { key: 'linux-x86_64' as PlatformKey, label: 'linux / x86_64' },
  { key: 'windows-x86_64' as PlatformKey, label: 'windows / x86_64' },
  { key: 'macos-aarch64' as PlatformKey, label: 'macos / aarch64' },
]);

const visibleBaselines = computed(() =>
  activeFilter.value === 'all'
    ? fixtureBaselines
    : fixtureBaselines.filter((item) => item.key === activeFilter.value),
);

const cliSnippet = computed(() =>
  [
    'qatlib cache ready --source https://cache.example.org/ready.json --json',
    'lake --no-build build Example',
  ].join('\n'),
);

async function copySnippet() {
  if (typeof navigator === 'undefined' || !navigator.clipboard) return;
  try {
    await navigator.clipboard.writeText(cliSnippet.value);
    copiedCmd.value = true;
    setTimeout(() => {
      copiedCmd.value = false;
    }, 1800);
  } catch {
    copiedCmd.value = false;
  }
}
</script>

<template>
  <section class="qt-board" :aria-label="isZh ? '缓存基线就绪看板' : 'Cache readiness board'">
    <header class="qt-board__header">
      <div class="qt-board__title-wrap">
        <span class="qt-board__schema">qatlib.cache-ready/v1</span>
        <span class="qt-badge qt-badge--proposed">
          {{ isZh ? '合成演示数据 · tests/fixtures/cache-ready/ready.json' : 'Synthetic fixture · tests/fixtures/cache-ready/ready.json' }}
        </span>
      </div>
      <p class="qt-board__subtitle">
        {{
          isZh
            ? '仅展示“正式门禁通过 + 预编译工件完整发布”后的就绪基线。切换平台可观察无就绪记录时的只读空态。'
            : 'Only lists baselines whose formal gates passed and whose artifacts finished publishing. Filter platforms to see how absent baselines surface.'
        }}
      </p>
      <div class="qt-board__filters" role="tablist">
        <button
          v-for="item in filters"
          :key="item.key"
          type="button"
          role="tab"
          :aria-selected="activeFilter === item.key"
          class="qt-pill-btn"
          :class="{ 'is-active': activeFilter === item.key }"
          @click="activeFilter = item.key"
        >
          {{ item.label }}
        </button>
      </div>
    </header>

    <div v-if="visibleBaselines.length" class="qt-board__list">
      <article v-for="entry in visibleBaselines" :key="entry.snapshotId" class="qt-board__card">
        <div class="qt-board__card-top">
          <div class="qt-board__repo">
            <strong>{{ entry.repository }}</strong>
            <code>{{ entry.ref }}</code>
          </div>
          <span class="qt-badge qt-badge--accepted">ready</span>
        </div>

        <dl class="qt-board__meta">
          <div>
            <dt>{{ isZh ? '平台 / 架构' : 'Platform / Arch' }}</dt>
            <dd><code>{{ entry.platform }}/{{ entry.architecture }}</code></dd>
          </div>
          <div>
            <dt>{{ isZh ? '锁定工具链' : 'Pinned Toolchain' }}</dt>
            <dd><code>{{ entry.lean }}</code></dd>
          </div>
          <div>
            <dt>{{ isZh ? '目标集合' : 'Targets' }}</dt>
            <dd><code>{{ entry.targets.join(', ') }}</code></dd>
          </div>
          <div>
            <dt>{{ isZh ? '发布时间 (UTC)' : 'Published (UTC)' }}</dt>
            <dd><code>{{ entry.publishedAt }}</code></dd>
          </div>
          <div>
            <dt>{{ isZh ? '提交 / 分片' : 'Commit / Shard' }}</dt>
            <dd><code>{{ entry.commit }}… · {{ entry.shard }}</code></dd>
          </div>
          <div>
            <dt>{{ isZh ? '快照摘要' : 'Snapshot Digest' }}</dt>
            <dd><code>sha256:{{ entry.snapshotSha }}…</code></dd>
          </div>
        </dl>

        <div class="qt-board__evidence">
          <span>{{ isZh ? '证据字段：' : 'Evidence links:' }}</span>
          <code>publish_run</code>
          <code>gate_runs[{{ entry.gateRuns.length }}]</code>
          <code>artifact_manifest_sha256</code>
          <code>lock_sha256</code>
        </div>
      </article>
    </div>

    <div v-else class="qt-board__empty">
      <strong>
        {{ isZh ? '该平台当前没有已发布的就绪基线' : 'No published ready baseline for this platform yet' }}
      </strong>
      <p>
        {{
          isZh
            ? '按 qatlib.cache-ready/v1 契约，索引只收录已就绪快照，不写 pending/error 行。客户端运行 qatlib cache ready 时会返回 recommended: null（退出码仍为 0），调用方据此决定等待发布或退回本地受管编译。'
            : 'Under qatlib.cache-ready/v1, the index contains only ready snapshots—never pending or error rows. Clients receive recommended: null (exit 0) and decide whether to wait or run a managed local build.'
        }}
      </p>
    </div>

    <footer class="qt-board__footer">
      <div class="qt-board__cmd-head">
        <span>
          {{
            isZh
              ? '消费端两步闭环：先读推荐基线，再以 lake --no-build 核验真实命中'
              : 'Consumer verification loop: read the recommended baseline, then prove reuse with lake --no-build'
          }}
        </span>
        <button type="button" class="qt-copy-btn" @click="copySnippet">
          {{ copiedCmd ? (isZh ? '已复制' : 'Copied') : (isZh ? '复制命令' : 'Copy') }}
        </button>
      </div>
      <pre class="qt-board__pre"><code>{{ cliSnippet }}</code></pre>
    </footer>
  </section>
</template>
