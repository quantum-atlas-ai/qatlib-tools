<script setup>
import { computed } from 'vue';
import { useData } from 'vitepress';

const { localeIndex } = useData();
const en = computed(() => localeIndex.value === 'en');
</script>

<template>
  <figure class="qt-diagram" :aria-label="en ? 'Conflict-free Orca and standalone host workflow' : 'Orca 与独立宿主无冲突协作时序图'">
    <svg viewBox="0 0 880 248" role="img" class="qt-diagram__svg" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <marker id="qt-step-arr" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--qt-diag-accent)" />
        </marker>
      </defs>

      <text x="20" y="22" class="qt-svg-eyebrow">
        {{ en ? 'CONFLICT-FREE LIFECYCLE · STANDALONE CLI & ORCA COEXISTENCE' : '无冲突协作链路 · 独立终端与 Orca 共用同一套幂等契约' }}
      </text>

      <!-- Step 1 -->
      <rect x="20" y="38" width="194" height="156" rx="12" class="qt-svg-card" />
      <rect x="34" y="52" width="60" height="20" rx="10" class="qt-svg-pill-core" />
      <text x="64" y="66" text-anchor="middle" class="qt-svg-pill-text-core">STEP 1</text>
      <text x="34" y="94" class="qt-svg-title-sm">{{ en ? 'Host Owns Tree' : '宿主创建工作树' }}</text>
      <text x="34" y="116" class="qt-svg-mono-sm">orca.yaml setup</text>
      <text x="34" y="134" class="qt-svg-mono-sm">git worktree add</text>
      <text x="34" y="158" class="qt-svg-muted-sm">{{ en ? 'Orca owns branches,' : 'Orca 管生命周期与侧聊' }}</text>
      <text x="34" y="174" class="qt-svg-muted-sm">{{ en ? 'items & archival' : '独立终端直接用 Git' }}</text>

      <line x1="214" y1="116" x2="238" y2="116" class="qt-svg-line-accent" marker-end="url(#qt-step-arr)" />

      <!-- Step 2 -->
      <rect x="242" y="38" width="194" height="156" rx="12" class="qt-svg-card-teal" />
      <rect x="256" y="52" width="60" height="20" rx="10" class="qt-svg-pill-accent" />
      <text x="286" y="66" text-anchor="middle" class="qt-svg-pill-text-accent">STEP 2</text>
      <text x="256" y="94" class="qt-svg-title-sm">qatlib prepare</text>
      <text x="256" y="116" class="qt-svg-mono-sm">--hook --json</text>
      <text x="256" y="134" class="qt-svg-mono-sm">prepare-receipt.json</text>
      <text x="256" y="158" class="qt-svg-muted-sm">{{ en ? 'Exit 78 if toolchain' : '缺工具链秒退 78（禁隐装）' }}</text>
      <text x="256" y="174" class="qt-svg-muted-sm">{{ en ? 'missing; zero secrets' : '写原子无凭据回执' }}</text>

      <line x1="436" y1="116" x2="460" y2="116" class="qt-svg-line-accent" marker-end="url(#qt-step-arr)" />

      <!-- Step 3 -->
      <rect x="464" y="38" width="194" height="156" rx="12" class="qt-svg-card" />
      <rect x="478" y="52" width="60" height="20" rx="10" class="qt-svg-pill-core" />
      <text x="508" y="66" text-anchor="middle" class="qt-svg-pill-text-core">STEP 3</text>
      <text x="478" y="94" class="qt-svg-title-sm">qatlib check / build</text>
      <text x="478" y="116" class="qt-svg-mono-sm">check File.lean</text>
      <text x="478" y="134" class="qt-svg-mono-sm">--no-prepare</text>
      <text x="478" y="158" class="qt-svg-muted-sm">{{ en ? 'Verify receipt & pool' : '复验回执后申请池租约' }}</text>
      <text x="478" y="174" class="qt-svg-muted-sm">{{ en ? 'lease (75 / 69 / 124)' : '结构化退码 75 / 69 / 124' }}</text>

      <line x1="658" y1="116" x2="682" y2="116" class="qt-svg-line-accent" marker-end="url(#qt-step-arr)" />

      <!-- Step 4 -->
      <rect x="686" y="38" width="174" height="156" rx="12" class="qt-svg-card" />
      <rect x="700" y="52" width="60" height="20" rx="10" class="qt-svg-pill-core" />
      <text x="730" y="66" text-anchor="middle" class="qt-svg-pill-text-core">STEP 4</text>
      <text x="700" y="94" class="qt-svg-title-sm">qatlib pr</text>
      <text x="700" y="116" class="qt-svg-mono-sm">pr checks &lt;URL&gt;</text>
      <text x="700" y="134" class="qt-svg-mono-sm">pr merge --expect…</text>
      <text x="700" y="158" class="qt-svg-muted-sm">{{ en ? 'Exact-SHA guard;' : '精确提交核验与条件合并' }}</text>
      <text x="700" y="174" class="qt-svg-muted-sm">{{ en ? 'gh/Orca own routine PR' : '常规协作仍交 gh 与 Orca' }}</text>

      <!-- Bottom read-only bar -->
      <rect x="20" y="208" width="840" height="28" rx="8" class="qt-svg-bar" />
      <text x="440" y="226" text-anchor="middle" class="qt-svg-mono-sm">
        {{ en ? 'Read-only anytime: qatlib doctor --json  ·  qatlib cache inspect  ·  qatlib docs --skill-path  ·  rg / Loogle / lean-lsp-mcp' : '随时只读核查：qatlib doctor --json  ·  qatlib cache inspect  ·  qatlib docs --skill-path  ·  rg / 本地 Loogle / lean-lsp-mcp' }}
      </text>
    </svg>
    <figcaption class="qt-diagram__cap">
      {{
        en
          ? 'Whether triggered automatically by Orca setup hooks or invoked manually in a plain Git worktree, every step follows the same idempotent receipt and exit-code contract.'
          : '无论由 Orca 的 scripts.setup 自动触发，还是在普通 Git 工作树中手动调用，准备、验证与提交守卫均走同一条幂等回执与结构化退出码契约。'
      }}
    </figcaption>
  </figure>
</template>
