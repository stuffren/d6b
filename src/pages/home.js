import { env } from '../env.js';
import { api, getJSON } from '../lib/data.js';
import { siteConfig } from '../lib/site.js';
import { takeLast, prevDate, cnDate } from '../lib/date.js';
import { loadLadder } from '../lib/ladder.js';
import { headerHTML, mountHeader } from '../components/header.js';
import { footerHTML } from '../components/footer.js';
import { statCardsHTML } from '../components/stat-cards.js';
import { ladderTableHTML } from '../components/ladder-table.js';

const FEATURED_POST_IDS = ['018', '019', '020', '021', '022', '023'];

const MOBILE_QUERY = '(max-width: 768px)';

export function ladderDays() {
  return window.matchMedia(MOBILE_QUERY).matches ? env.mobileLadderDays : env.homeLadderDays;
}

function entryCardsHTML(posts) {
  if (!posts || !posts.length) return '';
  const cards = posts.map((post) => `
<a class="entry-card" href="${env.basePath}posts/${post.id}/">
  <span class="entry-label">${post.title}</span>
  <span class="entry-desc">${post.summary || ''}</span>
</a>`).join('');
  return `<section class="entry-cards">${cards}</section>`;
}

function bodyHTML(data) {
  const dates = takeLast(data.calendar.dates, ladderDays());
  return `
${statCardsHTML({ today: data.today, yesterday: data.yesterday })}
<section class="block">
  <h2 class="block-title">最近 ${dates.length} 个交易日连板天梯</h2>
  <div class="table-wrap">
    ${ladderTableHTML({ dates, tiers: data.ladder.tiers, cells: data.ladder.cells, latest: data.today.date })}
  </div>
</section>
${entryCardsHTML(data.featuredPosts)}`.trim();
}

export default {
  async load() {
    const calendar = await api.calendar();
    const stats = await api.stats();

    const latest = calendar.latest;
    const windowCount = Math.max(env.homeLadderDays, env.mobileLadderDays);
    const windowDates = takeLast(calendar.dates, windowCount);
    const ladder = await loadLadder((m) => api.ladder(m), windowDates);

    const today = stats.days.find((d) => d.date === latest);
    const prev = prevDate(stats.days.map((d) => d.date), latest);
    const yesterday = prev ? stats.days.find((d) => d.date === prev) : null;

    let featuredPosts = [];
    try {
      const allPosts = await getJSON('posts.json');
      featuredPosts = FEATURED_POST_IDS
        .map((id) => allPosts.find((p) => p.id === id))
        .filter(Boolean);
    } catch (_) {}

    return { calendar, stats, ladder, today, yesterday, featuredPosts };
  },

  title() {
    return '连板天梯';
  },

  description() {
    return 'A股连板天梯，按板数档位展示最近7个交易日的连板梯队，数据每个交易日更新。';
  },

  header() {
    return headerHTML({ categories: siteConfig.categories, currentPath: '/' });
  },

  render(data) {
    const dates = takeLast(data.calendar.dates, ladderDays());
    return `
<div class="page page-home">
  <h1 class="page-title">A股连板天梯</h1>
  <p class="page-lead">${cnDate(data.today.date)} · 涨停 ${data.today.limit_up_count} 家，最高 ${data.today.max_board} 板，连板 ${data.today.lianban_count} 家</p>
  <div class="home-body">
    ${bodyHTML(data)}
  </div>
</div>`.trim();
  },

  footer() {
    return footerHTML({ text: siteConfig.footer });
  },

  mount(el, data) {
    mountHeader(el);

    const body = el.querySelector('.home-body');
    if (!body) return;

    let lastDays = ladderDays();
    const mql = window.matchMedia(MOBILE_QUERY);

    const onChange = () => {
      const days = ladderDays();
      if (days === lastDays) return;
      lastDays = days;
      body.innerHTML = bodyHTML(data);
    };

    mql.addEventListener('change', onChange);
  }
};