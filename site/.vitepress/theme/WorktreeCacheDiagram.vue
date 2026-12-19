<script setup>
import { computed } from 'vue';
import { useData } from 'vitepress';

const { localeIndex } = useData();
const en = computed(() => localeIndex.value === 'en');
</script>

<template>
  <figure class="qt-diagram" :aria-label="en ? 'Multi-worktree isolation and shared Lake 5 cache architecture' : '多工作树隔离与共享 Lake 5 缓存架构图'">
    <svg viewBox="0 0 880 420" role="img" class="qt-diagram__svg" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <marker id="qt-arr" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--qt-diag-arrow)" />
        </marker>
        <marker id="qt-arr-teal" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--qt-diag-accent)" />
        </marker>
      </defs>

      <!-- Tier 1: Isolated Worktrees -->
      <text x="20" y="22" class="qt-svg-eyebrow">
        {{ en ? '1. PER-WORKTREE MUTABLE ISOLATION (NEVER SHARED)' : '1. 每棵工作树独占可变状态（绝不跨树共享 .lake）' }}
      </text>

      <!-- Worktree A -->
      <rect x="20" y="34" width="405" height="106" rx="12" class="qt-svg-card" />
      <rect x="34" y="46" width="96" height="22" rx="11" class="qt-svg-pill-core" />
      <text x="82" y="61" text-anchor="middle" class="qt-svg-pill-text-core">Worktree A</text>
      <text x="142" y="61" class="qt-svg-title">{{ en ? 'Feature branch / Orca worker' : '特性分支 / Orca Worker' }}</text>
      <text x="36" y="88" class="qt-svg-mono">.lake/packages/  ·  .lake/build/</text>
      <text x="36" y="108" class="qt-svg-mono">.lake/qatlib/prepare-receipt.json</text>
      <text x="36" y="128" class="qt-svg-muted">{{ en ? 'Private checkout, lockfile pin & temp staging' : '独立依赖检出、锁校验与调用临时目录' }}</text>

      <!-- Worktree B -->
      <rect x="455" y="34" width="405" height="106" rx="12" class="qt-svg-card" />
      <rect x="469" y="46" width="96" height="22" rx="11" class="qt-svg-pill-core" />
      <text x="517" y="61" text-anchor="middle" class="qt-svg-pill-text-core">Worktree B</text>
      <text x="577" y="61" class="qt-svg-title">{{ en ? 'Review branch / standalone shell' : '审阅分支 / 独立终端' }}</text>
      <text x="471" y="88" class="qt-svg-mono">.lake/packages/  ·  .lake/build/</text>
      <text x="471" y="108" class="qt-svg-mono">.lake/qatlib/prepare-receipt.json</text>
      <text x="471" y="128" class="qt-svg-muted">{{ en ? 'Parallel checks with zero mutable collision' : '并行验证互不踩踏，独立构建输出' }}</text>

      <!-- Connectors Tier 1 -> Tier 2 -->
      <line x1="160" y1="140" x2="160" y2="174" class="qt-svg-line" marker-end="url(#qt-arr)" />
      <line x1="340" y1="140" x2="410" y2="174" class="qt-svg-line" marker-end="url(#qt-arr)" />
      <line x1="540" y1="140" x2="470" y2="174" class="qt-svg-line" marker-end="url(#qt-arr)" />
      <line x1="720" y1="140" x2="720" y2="174" class="qt-svg-line" marker-end="url(#qt-arr)" />

      <!-- Tier 2: Shared Host Trust Domain -->
      <rect x="20" y="176" width="840" height="114" rx="14" class="qt-svg-zone" />
      <text x="36" y="198" class="qt-svg-eyebrow">
        {{ en ? '2. SHARED HOST TRUST DOMAIN (SINGLE-FLIGHT LOCKED)' : '2. 同宿主共享信任域（按包 / 按对象单飞加锁）' }}
      </text>

      <!-- Box 2A: LAKE_CACHE_DIR -->
      <rect x="36" y="210" width="268" height="66" rx="10" class="qt-svg-inner" />
      <text x="50" y="232" class="qt-svg-title-sm">LAKE_CACHE_DIR (CAS)</text>
      <text x="50" y="250" class="qt-svg-mono-sm">artifacts/*.ltar · outputs/&lt;scope&gt;/</text>
      <text x="50" y="267" class="qt-svg-muted-sm">{{ en ? 'Verified by Lake --no-build' : '原生内容寻址 · 以 Lake --no-build 为准' }}</text>

      <!-- Box 2B: PKG MIRROR -->
      <rect x="318" y="210" width="256" height="66" rx="10" class="qt-svg-inner" />
      <text x="332" y="232" class="qt-svg-title-sm">QATLIB_PKG_MIRROR</text>
      <text x="332" y="250" class="qt-svg-mono-sm">LAKE_PKG_URL_MAP (transport only)</text>
      <text x="332" y="267" class="qt-svg-muted-sm">{{ en ? 'Per-package lock; pins stay immutable' : '包级互斥锁 · 绝不改写 manifest 锁' }}</text>

      <!-- Box 2C: POOL LEDGER -->
      <rect x="588" y="210" width="256" height="66" rx="10" class="qt-svg-inner" />
      <text x="602" y="232" class="qt-svg-title-sm">{{ en ? 'Managed Verification Pool' : '受管验证算力池' }}</text>
      <text x="602" y="250" class="qt-svg-mono-sm">cgroup v2 / Job Object · ledger.lock</text>
      <text x="602" y="267" class="qt-svg-muted-sm">{{ en ? 'Exit 75 backpressure · --wait-admission' : '退出码 75 背压 · --wait-admission 排队' }}</text>

      <!-- Connectors Tier 2 -> Tier 3 -->
      <line x1="210" y1="290" x2="210" y2="324" class="qt-svg-line-accent" marker-start="url(#qt-arr-teal)" />
      <line x1="650" y1="290" x2="650" y2="324" class="qt-svg-line-dashed" marker-end="url(#qt-arr)" />

      <!-- Tier 3: Remote Read vs Trusted Write Boundary -->
      <rect x="20" y="326" width="405" height="76" rx="12" class="qt-svg-card-teal" />
      <rect x="34" y="338" width="118" height="20" rx="10" class="qt-svg-pill-accent" />
      <text x="93" y="352" text-anchor="middle" class="qt-svg-pill-text-accent">{{ en ? 'READ-ONLY' : '匿名只读消费' }}</text>
      <text x="164" y="352" class="qt-svg-title-sm">{{ en ? 'R2 / S3 Buckets & Mathlib CDN' : 'R2 / S3 公共缓存与 Mathlib CDN' }}</text>
      <text x="36" y="374" class="qt-svg-mono-sm">qatlib.toml extends: builtin:qatlib · repo:&lt;pkg&gt;#&lt;path&gt;</text>
      <text x="36" y="392" class="qt-svg-muted-sm">{{ en ? 'Zero write credentials in developer worktrees' : '普通工作树零写密钥 · 显式多层 TOML 继承' }}</text>

      <rect x="455" y="326" width="405" height="76" rx="12" class="qt-svg-card-warn" />
      <rect x="469" y="338" width="128" height="20" rx="10" class="qt-svg-pill-warn" />
      <text x="533" y="352" text-anchor="middle" class="qt-svg-pill-text-warn">{{ en ? 'TRUSTED CI ONLY' : '受信流水线专写' }}</text>
      <text x="608" y="352" class="qt-svg-title-sm">qatlib cache publish</text>
      <text x="471" y="374" class="qt-svg-mono-sm">--expect-head &lt;FULL_SHA&gt; · isolated write key</text>
      <text x="471" y="392" class="qt-svg-muted-sm">{{ en ? 'Upload objects → verify digest → publish manifest' : '先验门禁与摘要 → 传不可变对象 → 原子发清单' }}</text>
    </svg>
    <figcaption class="qt-diagram__cap">
      {{
        en
          ? 'Mutable .lake trees stay isolated per worktree, while content-addressed Lake artifacts, package mirrors, and pool leases are shared safely under explicit trust boundaries.'
          : '每棵工作树严格隔离可变 .lake 目录，跨树仅在显式信任域内单飞复用内容寻址工件、包镜像与受管算力池；只读消费与受信 CI 写入彻底隔离。'
      }}
    </figcaption>
  </figure>
</template>
