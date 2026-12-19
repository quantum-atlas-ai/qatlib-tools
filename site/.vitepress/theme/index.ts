import DefaultTheme from 'vitepress/theme';
import AdrStatusBanner from './AdrStatusBanner.vue';
import CacheReadinessBoard from './CacheReadinessBoard.vue';
import LanguageSwitcher from './LanguageSwitcher.vue';
import OrcaWorkflowDiagram from './OrcaWorkflowDiagram.vue';
import SkillsShowcase from './SkillsShowcase.vue';
import WorktreeCacheDiagram from './WorktreeCacheDiagram.vue';
import { h } from 'vue';
import './custom.css';

export default {
  extends: DefaultTheme,
  Layout() {
    return h(DefaultTheme.Layout, null, {
      'nav-bar-content-after': () => h(LanguageSwitcher),
      'doc-before': () => h(AdrStatusBanner),
    });
  },
  enhanceApp({ app }) {
    app.component('WorktreeCacheDiagram', WorktreeCacheDiagram);
    app.component('OrcaWorkflowDiagram', OrcaWorkflowDiagram);
    app.component('CacheReadinessBoard', CacheReadinessBoard);
    app.component('SkillsShowcase', SkillsShowcase);
  },
};
