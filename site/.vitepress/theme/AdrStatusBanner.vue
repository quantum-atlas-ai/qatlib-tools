<script setup>
import { computed } from 'vue';
import { useData, withBase } from 'vitepress';

const { frontmatter, page, localeIndex } = useData();

const english = computed(() => localeIndex.value === 'en');
const adrMatch = computed(() =>
  /(?:^|\/)docs\/adr\/(\d{4})-[a-z0-9-]+\.md$/.exec(page.value.relativePath),
);
const adrNumber = computed(() => adrMatch.value?.[1] ?? '');
const status = computed(() => {
  const raw = frontmatter.value?.status;
  return typeof raw === 'string' ? raw.trim().toLowerCase() : '';
});
const visible = computed(() => Boolean(adrNumber.value && status.value));
const statusLabel = computed(() => {
  if (english.value) {
    return {
      accepted: 'Accepted',
      proposed: 'Proposed',
      superseded: 'Superseded',
      deprecated: 'Deprecated',
    }[status.value] ?? status.value;
  }
  return {
    accepted: '已采纳 · accepted',
    proposed: '提案中 · proposed',
    superseded: '已取代 · superseded',
    deprecated: '已废弃 · deprecated',
  }[status.value] ?? status.value;
});
const statusClass = computed(() => {
  if (status.value === 'accepted') return 'qt-badge--accepted';
  if (status.value === 'proposed') return 'qt-badge--proposed';
  return 'qt-badge--muted';
});
const indexHref = computed(() =>
  withBase(english.value ? '/en/docs/adr/' : '/docs/adr/'),
);
</script>

<template>
  <aside
    v-if="visible"
    class="qt-adr-banner"
    :aria-label="english ? 'Architecture decision metadata' : '架构决策元数据'"
  >
    <div class="qt-adr-banner__meta">
      <span class="qt-adr-banner__id">ADR {{ adrNumber }}</span>
      <span class="qt-badge" :class="statusClass">{{ statusLabel }}</span>
    </div>
    <a class="qt-adr-banner__back" :href="indexHref">
      {{ english ? '← All Architecture Decisions' : '← 全部架构决策' }}
    </a>
  </aside>
</template>
