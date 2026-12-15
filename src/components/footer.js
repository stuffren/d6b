import { esc } from '../lib/format.js';
import { env } from '../env.js';
import { FOOTER_PAGES, pageHref } from '../lib/about-pages.js';

function sitemapHref() {
  const base = !env.basePath || env.basePath === '/' ? '/' : env.basePath;
  return `${base}sitemap.xml`;
}

export function footerHTML({ text }) {
  const links = FOOTER_PAGES.map(
    (p) => `<a href="${pageHref(env.basePath, p.id)}">${esc(p.label)}</a>`
  ).join('<span class="site-footer-sep">·</span>');
  const sitemap = `<a href="${sitemapHref()}" target="_blank" rel="noopener">网站地图</a>`;
  return `<footer class="site-footer">
  <p class="site-footer-copy">${esc(text)}</p>
  <p class="site-footer-links">${links}<span class="site-footer-sep">·</span>${sitemap}</p>
</footer>`;
}