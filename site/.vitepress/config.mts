import { readdirSync } from 'node:fs';
import { defineConfig, type HeadConfig } from 'vitepress';
import { renderSearchIndex } from './search.mjs';
import { siteMetadata } from './site-metadata.mjs';

const basePath = (process.env.VITEPRESS_BASE || '/qatlib-tools/').replace(/^\/+|\/+$/g, '');
const base = basePath ? `/${basePath}/` : '/';
const cleanUrls = process.env.VITEPRESS_CLEAN_URLS !== 'false';

const adrPageNames = readdirSync(new URL('../../docs/adr/', import.meta.url))
  .filter((name) => /^\d{4}-[a-z0-9-]+\.md$/.test(name))
  .map((name) => name.slice(0, -3));
// Existing site/src directories may still contain pages from before an ADR rename.
const staleAdrPages = `**/docs/adr/!(${['index', ...adrPageNames].join('|')}).md`;

const pngIcons = ['light', 'dark'].flatMap((theme) =>
  ['32x32', '16x16'].map((size): HeadConfig => [
    'link',
    {
      rel: 'icon',
      type: 'image/png',
      sizes: size,
      href: `${base}favicon-${theme}-${size}.png`,
      media: `(prefers-color-scheme: ${theme})`,
    },
  ]),
);

export default defineConfig({
  ...siteMetadata(base, cleanUrls),
  base,
  srcDir: 'src',
  srcExclude: [staleAdrPages],
  outDir: 'src/.vitepress/dist',
  cleanUrls,
  metaChunk: true,
  lastUpdated: false,
  markdown: {
    theme: 'github-dark',
  },
  head: [
    ['meta', { name: 'theme-color', content: '#263f5f' }],
    ['link', { rel: 'icon', href: `${base}favicon.ico` }],
    ...pngIcons,
    ['link', { rel: 'icon', type: 'image/svg+xml', href: `${base}favicon-adaptive.svg`, sizes: 'any' }],
    ['link', { rel: 'apple-touch-icon', href: `${base}apple-touch-icon.png`, sizes: '180x180' }],
  ],
  themeConfig: {
    logo: {
      light: '/qatlib-tools-wordmark.svg',
      dark: '/qatlib-tools-wordmark-dark.svg',
      alt: 'Qatlib Tools',
    },
    siteTitle: false,
    search: {
      provider: 'local',
      options: {
        _render: renderSearchIndex,
        locales: {
          root: {
            translations: {
              button: { buttonText: '搜索文档', buttonAriaLabel: '搜索文档' },
              modal: {
                noResultsText: '未找到匹配内容',
                resetButtonTitle: '清除查询条件',
                footer: { selectText: '跳转', navigateText: '切换', closeText: '关闭' },
              },
            },
          },
        },
      },
    },
    socialLinks: [
      { icon: 'github', link: 'https://github.com/quantum-atlas-ai/qatlib-tools' },
    ],
  },
  locales: {
    root: {
      lang: 'zh-Hans',
      description: 'Qatlib 工程手册与可复用 Lean 工具',
      themeConfig: {
        nav: [
          { text: '快速开始', link: '/docs/quickstart' },
          { text: 'CLI 速查', link: '/cli' },
          { text: 'Agent Skills', link: '/skills' },
          { text: '缓存看板', link: '/cache-board' },
          { text: '理念与 ADR', link: '/docs/adr/' },
          { text: 'Qatlib 主站', link: 'https://quantum-atlas-ai.github.io/qatlib/' },
        ],
        sidebar: [
          {
            text: '快速上手',
            items: [
              { text: '手册首页', link: '/guide' },
              { text: '五分钟验证', link: '/docs/quickstart' },
              { text: 'CLI 与退出码速查', link: '/cli' },
              { text: '随包 Agent Skills', link: '/skills' },
              { text: '安装、代理与资源占用', link: '/docs/install' },
              { text: '第二棵工作树', link: '/docs/worktrees' },
              { text: '第一张草稿', link: '/docs/pull-requests' },
              { text: '贡献与自测', link: '/contributing' },
            ],
          },
          {
            text: '核心能力与参考',
            items: [
              { text: '编译、缓存与预算', link: '/docs/build' },
              { text: '跨工作树资源治理', link: '/docs/resource-governance' },
              { text: '缓存基线就绪看板', link: '/cache-board' },
              { text: 'Cloudflare R2 跨仓缓存', link: '/docs/r2-cache' },
              { text: '证明复核与编译门禁', link: '/docs/verification' },
              { text: 'Lean 验证服务 API', link: '/docs/verifier-api' },
              { text: '私有验证队列', link: '/docs/verifier' },
              { text: '文档、书目与检索', link: '/docs/lean-docs' },
              { text: '审阅并行提交', link: '/docs/forge' },
              { text: '进入公开库与预演', link: '/docs/promotion' },
            ],
          },
          {
            text: 'CI 与自托管 Runner',
            items: [
              { text: 'GitHub 工作流与 Pages', link: '/docs/github-ci' },
              { text: 'Actions 阶段计时与缓存回退', link: '/docs/actions-timing' },
              { text: '自托管 Runner', link: '/docs/runner' },
              { text: 'Runner 排障', link: '/docs/runner-troubleshooting' },
            ],
          },
          {
            text: '理念与架构治理',
            items: [
              { text: '架构决策记录（ADR）', link: '/docs/adr/' },
              { text: '领域词表', link: '/glossary' },
            ],
          },
        ],
        outline: {
          level: [2, 3],
          label: '本页目录',
        },
        docFooter: {
          prev: '上一篇',
          next: '下一篇',
        },
        darkModeSwitchLabel: '外观主题',
        lightModeSwitchTitle: '切换至浅色模式',
        darkModeSwitchTitle: '切换至深色模式',
        sidebarMenuLabel: '章节导航',
        returnToTopLabel: '回到顶部',
        footer: {
          message: '以 Apache License 2.0 协议开源发布 · 与 Qatlib 配套维护',
        },
      },
    },
    en: {
      lang: 'en',
      link: '/en/',
      description: 'Engineering handbook and reusable Lean tooling for Qatlib',
      themeConfig: {
        nav: [
          { text: 'Quickstart', link: '/en/docs/quickstart' },
          { text: 'CLI', link: '/en/cli' },
          { text: 'Skills', link: '/en/skills' },
          { text: 'Cache Board', link: '/en/cache-board' },
          { text: 'ADRs', link: '/en/docs/adr/' },
          { text: 'Qatlib Portal', link: 'https://quantum-atlas-ai.github.io/qatlib/' },
        ],
        sidebar: [
          {
            text: 'Getting started',
            items: [
              { text: 'Handbook', link: '/en/guide' },
              { text: 'Five-minute check', link: '/en/docs/quickstart' },
              { text: 'CLI & exit codes', link: '/en/cli' },
              { text: 'Bundled Agent Skills', link: '/en/skills' },
              { text: 'Install, proxy & footprint', link: '/en/docs/install' },
              { text: 'A second worktree', link: '/en/docs/worktrees' },
              { text: 'First draft', link: '/en/docs/pull-requests' },
              { text: 'Contributing', link: '/en/contributing' },
            ],
          },
          {
            text: 'Core capabilities',
            items: [
              { text: 'Build, cache, and budget', link: '/en/docs/build' },
              { text: 'Resource governance & co-located reuse', link: '/en/docs/resource-governance' },
              { text: 'Cache readiness board', link: '/en/cache-board' },
              { text: 'Cross-repository R2 caching', link: '/en/docs/r2-cache' },
              { text: 'Proof verification and build gates', link: '/en/docs/verification' },
              { text: 'Lean verifier API', link: '/en/docs/verifier-api' },
              { text: 'Private verification queue', link: '/en/docs/verifier' },
              { text: 'Docs, bibliography, retrieval', link: '/en/docs/lean-docs' },
              { text: 'Review concurrent commits', link: '/en/docs/forge' },
              { text: 'Promotion & simulation', link: '/en/docs/promotion' },
            ],
          },
          {
            text: 'CI and runners',
            items: [
              { text: 'GitHub workflows and Pages', link: '/en/docs/github-ci' },
              { text: 'Actions stage timing and cache fallback', link: '/en/docs/actions-timing' },
              { text: 'Self-hosted runners', link: '/en/docs/runner' },
              { text: 'Runner troubleshooting', link: '/en/docs/runner-troubleshooting' },
            ],
          },
          {
            text: 'Architecture and governance',
            items: [
              { text: 'Architecture Decision Records', link: '/en/docs/adr/' },
              { text: 'Glossary', link: '/en/glossary' },
            ],
          },
        ],
        outline: {
          level: [2, 3],
          label: 'On this page',
        },
        footer: {
          message: 'Released under the Apache License 2.0 · Companion tooling for Qatlib',
        },
      },
    },
  },
});
