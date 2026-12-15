export const ABOUT_ROOT_ID = 'about';

export const ABOUT_PAGES = [
  { id: 'about', label: '关于', inNav: true },
  { id: 'disclaimer', label: '免责声明', inNav: false },
  { id: 'contact-us', label: '联系我们', inNav: false },
  { id: 'privacy-policy', label: '隐私政策', inNav: false }
];

export const ABOUT_PAGE_IDS = ABOUT_PAGES.map((p) => p.id);

export const FOOTER_PAGES = ABOUT_PAGES.filter((p) => !p.inNav);

export function aboutPageById(id) {
  return ABOUT_PAGES.find((p) => p.id === id) || null;
}

export function aboutRoutePath(id) {
  return `/${id}/`;
}

export function pageHref(basePath, id) {
  const base = !basePath || basePath === '/' ? '/' : `${basePath.replace(/\/$/, '')}/`;
  return `${base}${id}/`;
}