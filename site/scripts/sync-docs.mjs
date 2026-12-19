import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const siteDir = path.resolve(__dirname, '..');
const repoRoot = path.resolve(siteDir, '..');
const srcDir = path.join(siteDir, 'src');

const TOPICS = [
  'quickstart',
  'install',
  'worktrees',
  'pull-requests',
  'github-ci',
  'actions-timing',
  'build',
  'resource-governance',
  'r2-cache',
  'verification', 'verifier-api', 'verifier',
  'lean-docs',
  'forge',
  'runner',
  'runner-troubleshooting',
  'promotion',
];

const adrFiles = fs.readdirSync(path.join(repoRoot, 'docs/adr'))
  .filter(name => /^\d{4}-[a-z0-9-]+\.md$/.test(name)).sort();
const pages = new Map();
for (const [locale, suffix] of [['', ''], ['en/', '.en']]) {
  pages.set(`README${suffix}.md`, `${locale}guide.md`);
  pages.set(`GLOSSARY${suffix}.md`, `${locale}glossary.md`);
  pages.set(`CONTRIBUTING${suffix}.md`, `${locale}contributing.md`);
  for (const topic of TOPICS) {
    pages.set(`docs/${locale}${topic}.md`, `${locale}docs/${topic}.md`);
  }
  pages.set(`docs/${locale}adr/README.md`, `${locale}docs/adr/index.md`);
  for (const name of adrFiles) {
    pages.set(`docs/${locale}adr/${name}`, `${locale}docs/adr/${name}`);
  }
}

function copyMapped(relSrc, relDest) {
  let raw = fs.readFileSync(path.join(repoRoot, relSrc), 'utf8');
  const guideTitle = { 'README.md': '手册首页', 'README.en.md': 'Handbook' }[relSrc];
  if (guideTitle) {
    raw = raw.replace(/^<div align="center">\r?\n[\s\S]*?\r?\n<\/div>\r?\n\r?\n---\r?\n/,
      () => `# ${guideTitle}\n`);
  }
  const sourceDir = path.posix.dirname(relSrc);
  const transformed = raw
    .replace(/<!--\s*diagram:worktree-cache\s*-->/g, '<WorktreeCacheDiagram />')
    .replace(/<!--\s*diagram:orca-workflow\s*-->/g, '<OrcaWorkflowDiagram />')
    .replace(/\]\(([^)]+)\)/g, (full, target) => {
    if (/^(?:[\w+.-]+:|\/|#)/.test(target)) return full;
    const [, relative, anchor = ''] = /^([^#]+)(#.*)?$/.exec(target) ?? [];
    if (!relative) return full;
    const sourcePath = path.posix.join(sourceDir, relative);
    const destination = pages.get(sourcePath);
    if (destination) return `](/${destination}${anchor})`;
    if (sourcePath === 'LICENSE') {
      return `](https://github.com/quantum-atlas-ai/qatlib-tools/blob/main/LICENSE${anchor})`;
    }
    return full;
  });
  const fullDest = path.join(srcDir, relDest);
  fs.mkdirSync(path.dirname(fullDest), { recursive: true });
  fs.writeFileSync(fullDest, transformed, 'utf8');
}

fs.mkdirSync(path.join(srcDir, 'en'), { recursive: true });
const assetsDir = path.join(repoRoot, '.github/assets');
const publicDir = path.join(srcDir, 'public');
// Regenerate public files so retired assets do not carry over between builds.
fs.rmSync(publicDir, { recursive: true, force: true });
fs.mkdirSync(publicDir, { recursive: true });
for (const asset of [
  'qatlib-tools-wordmark.svg',
  'qatlib-tools-wordmark-dark.svg',
  'qatlib-tools-social-preview.png',
  'quantumatlas-emblem-light.svg',
  'quantumatlas-emblem-dark.svg',
  'favicon/favicon-adaptive.svg',
  'favicon/favicon.ico',
  'favicon/favicon-light-16x16.png',
  'favicon/favicon-light-32x32.png',
  'favicon/favicon-dark-16x16.png',
  'favicon/favicon-dark-32x32.png',
  'favicon/apple-touch-icon.png',
]) {
  fs.copyFileSync(path.join(assetsDir, asset), path.join(publicDir, path.basename(asset)));
}

// Copy landing & reference pages crafted for VitePress root
for (const page of [
  'index.md',
  'en/index.md',
  'cli.md',
  'en/cli.md',
  'skills.md',
  'en/skills.md',
  'cache-board.md',
  'en/cache-board.md',
]) {
  fs.copyFileSync(path.join(siteDir, 'base-pages', page), path.join(srcDir, page));
}

// Keep the legacy locale entry out of the VitePress pages and sitemap.
fs.cpSync(path.join(siteDir, 'base-pages/zh'), path.join(publicDir, 'zh'), { recursive: true });

for (const [source, destination] of pages) {
  copyMapped(source, destination);
}

console.log('Synced single-source Markdown files into site/src/ successfully.');
