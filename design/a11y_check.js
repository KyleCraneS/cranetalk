/* 介面无障碍快检：在浏览器控制台（或 javascript_tool）里对当前页面执行，返回问题清单。
 * 检查：文字对比（普通字 4.5:1、大字 3:1）、输入框有没有标签、只有图标的按钮有没有名字、
 * 窄屏（≤860px）时可点区域是否至少 44px、页面是否横向溢出。
 * 用法：把整个文件内容粘进去执行，结果是一个对象。 */
(() => {
  const lum = c => {
    const m = c.match(/[\d.]+/g).map(Number);
    const a = m.slice(0, 3).map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
    return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
  };
  const bgOf = el => {
    while (el) {
      const b = getComputedStyle(el).backgroundColor;
      const m = b.match(/[\d.]+/g);
      if (m && (m.length < 4 || +m[3] > 0.9)) return b;
      el = el.parentElement;
    }
    return getComputedStyle(document.body).backgroundColor;
  };
  const ratio = el => {
    const f = lum(getComputedStyle(el).color), b = lum(bgOf(el));
    return (Math.max(f, b) + 0.05) / (Math.min(f, b) + 0.05);
  };
  const visible = el => {
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && cs.opacity !== '0';
  };
  const lowContrast = [], seen = new Set();
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('[aria-hidden="true"]') || !visible(el)) continue;
    const own = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
    if (!own) continue;
    const cs = getComputedStyle(el), fs = parseFloat(cs.fontSize), big = fs >= 24 || (fs >= 18.66 && +cs.fontWeight >= 700);
    const k = ratio(el);
    if (k < (big ? 3 : 4.5)) {
      const key = el.className + '|' + cs.color;
      if (!seen.has(key)) { seen.add(key); lowContrast.push({el: String(el.className).slice(0, 40) || el.tagName, text: el.textContent.trim().slice(0, 16), ratio: +k.toFixed(2)}); }
    }
  }
  const unlabeled = [...document.querySelectorAll('input:not([type=hidden]),textarea,select')]
    .filter(i => visible(i) || i.closest('label'))
    .filter(i => !i.getAttribute('aria-label') && !(i.id && document.querySelector('label[for="' + CSS.escape(i.id) + '"]')) && !i.closest('label'))
    .map(i => i.outerHTML.slice(0, 80));
  const unnamedButtons = [...document.querySelectorAll('button')]
    .filter(b => visible(b) && !b.textContent.trim() && !b.getAttribute('aria-label') && !b.getAttribute('title')).length;
  const smallTargets = {};
  if (innerWidth <= 860) {
    for (const el of document.querySelectorAll('button, a[href], input, select, textarea, [role=tab], [role=radio]')) {
      if (!visible(el) || el.classList.contains('skip') || el.closest('label.search, label.tell')) continue;
      const r = el.getBoundingClientRect();
      if (r.height < 44) { const k = (String(el.className).split(' ')[0] || el.tagName) + ' ' + Math.round(r.height) + 'px'; smallTargets[k] = (smallTargets[k] || 0) + 1; }
    }
  }
  return {width: innerWidth, overflowX: document.documentElement.scrollWidth > innerWidth, lowContrast, unlabeled, unnamedButtons, smallTargets};
})();
