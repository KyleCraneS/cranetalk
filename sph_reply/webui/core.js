/* 视频号评论助手 —— 界面基础件：建节点、调接口、格式化、图表、提示与弹窗。
 * 粉丝写的文字一律用 textContent 放进页面，这里没有任何 innerHTML。 */
'use strict';

const SVG_NS = 'http://www.w3.org/2000/svg';
const $ = (sel, root) => (root || document).querySelector(sel);

function applyAttrs(el, attrs) {
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'text') el.textContent = v;
    else if (k === 'class') el.setAttribute('class', v);
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else if (k === 'dataset') Object.assign(el.dataset, v);
    else if (k === 'value' && 'value' in el) el.value = v;
    else if (v === true) el.setAttribute(k, '');
    else el.setAttribute(k, v);
  }
}

function addKids(el, kids) {
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

/** 建一个 HTML 节点。h('div', {class: 'x', onclick: fn}, 子节点…) */
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  applyAttrs(el, attrs);
  return addKids(el, kids);
}

/** 建一个 SVG 节点。 */
function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVG_NS, tag);
  applyAttrs(el, attrs);
  return addKids(el, kids);
}

function icon(name, extra) {
  return s('svg', {class: 'ic' + (extra ? ' ' + extra : ''), 'aria-hidden': 'true'}, s('use', {href: '#i-' + name}));
}

// ---- 调接口 ----

class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.status = status;
    this.data = data || {};
  }
}

/** 页面刚打开时，趁「读状态」还在路上，先把第一个页面要的数据请求发出去（和状态并行）。页面真要读时直接拿这份。 */
const Prefetched = new Map();
function prefetch(path) {
  const p = request('GET', path);
  p.catch(() => { /* 没人用到就算了；真有人读时会拿到同一个失败 */ });
  Prefetched.set(path, {p, at: Date.now()});
}

async function api(method, path, body) {
  if (method === 'GET' && Prefetched.has(path)) {
    const hit = Prefetched.get(path);
    Prefetched.delete(path);
    if (Date.now() - hit.at < 15000) return hit.p;
  }
  return request(method, path, body);
}

async function request(method, path, body) {
  const opts = {method, headers: {'X-Requested-With': 'sph-reply'}};
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch('/api' + path, opts);
  } catch (e) {
    throw new ApiError('连不上评论助手，可能是网络断了或服务器正在重启。', 0);
  }
  let data = {};
  try { data = await res.json(); } catch (e) { /* 没有内容 */ }
  if (res.status === 401 && data.login) { location.replace('/login'); throw new ApiError('登录已过期，请重新登录', 401, data); }
  if (!res.ok) throw new ApiError(data.error || ('出错了（' + res.status + '）'), res.status, data);
  return data;
}

/** 一条评论的接口地址：评论 id 只在一个账号里唯一，所以要带上账号。 */
const cpath = (aid, cid, tail) => '/accounts/' + aid + '/comments/' + encodeURIComponent(cid) + (tail || '');
/** 评论在页面里的唯一标识（地址栏、选中、多选都用它）。 */
const ckey = c => c.account_id + ':' + c.id;
function splitKey(key) {
  const text = String(key || ''), i = text.indexOf(':');
  const aid = Number(text.slice(0, i));
  return i > 0 && Number.isInteger(aid) ? {aid, cid: text.slice(i + 1)} : null;
}

// ---- 格式化 ----

const pad2 = n => String(n).padStart(2, '0');
const fmtNum = n => (n === null || n === undefined ? '—' : Number(n).toLocaleString('en-US'));

function clock(ts) {
  const d = new Date(ts * 1000);
  return pad2(d.getHours()) + ':' + pad2(d.getMinutes());
}

function dateOf(ts) {
  const d = new Date(ts * 1000);
  return pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
}

function sameDay(a, b) {
  const x = new Date(a * 1000), y = new Date(b * 1000);
  return x.getFullYear() === y.getFullYear() && x.getMonth() === y.getMonth() && x.getDate() === y.getDate();
}

/** 今天的显示 20:45，今年别的日子显示 11-08 20:45，不是今年的带年份 2025-11-17 08:38。 */
function fmtTime(ts, now) {
  if (!ts) return '';
  const at = now || Date.now() / 1000;
  return sameDay(ts, at) ? clock(ts) : dayLabel(ts, at) + ' ' + clock(ts);
}

/** 日期：今年显示 11-08，不是今年的带年份 2025-11-17。 */
function dayLabel(ts, now) {
  const sameYear = new Date(ts * 1000).getFullYear() === new Date((now || Date.now() / 1000) * 1000).getFullYear();
  return sameYear ? dateOf(ts) : fullDate(ts);
}

function fullDate(ts) {
  const d = new Date(ts * 1000);
  return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
}

/** 03:12 这样的倒计时。超过一小时显示 1:03:12。 */
function countdown(sec) {
  sec = Math.max(0, Math.round(sec));
  const hrs = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), r = sec % 60;
  return (hrs ? hrs + ':' + pad2(m) : pad2(m)) + ':' + pad2(r);
}

/** 「3 分 12 秒后」「7 分后」「2 小时后」。 */
function inWords(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return sec + ' 秒后';
  if (sec < 600) return Math.floor(sec / 60) + ' 分 ' + (sec % 60 ? (sec % 60) + ' 秒' : '') + '后';
  if (sec < 3600) return Math.round(sec / 60) + ' 分后';
  return Math.round(sec / 360) / 10 + ' 小时后';
}

/** 「2 分钟前」「3 天前」。 */
function ago(ts, now) {
  const d = Math.max(0, now - ts);
  if (d < 60) return '刚刚';
  if (d < 3600) return Math.floor(d / 60) + ' 分钟前';
  if (d < 86400) return Math.floor(d / 3600) + ' 小时前';
  return Math.floor(d / 86400) + ' 天前';
}

// ---- 微信表情 ----

const WX_EMOJI = new Map(Object.entries({
  '微笑': '🙂', '强': '👍', '弱': '👎', '玫瑰': '🌹', '爱心': '❤️', '心碎': '💔', '握手': '🤝', '抱拳': '🙏', '合十': '🙏',
  '鼓掌': '👏', '偷笑': '🤭', '呲牙': '😁', '憨笑': '😄', '大哭': '😭', '流泪': '😢', '捂脸': '🤦', '笑脸': '😊',
  '奸笑': '😏', '旺柴': '🐶', '加油': '💪', '庆祝': '🎉', '礼物': '🎁', '太阳': '☀️', '月亮': '🌙', '咖啡': '☕',
  '色': '😍', '惊讶': '😮', '疑问': '❓', '发怒': '😠', '尴尬': '😅', '调皮': '😜', '可怜': '🥺', '拥抱': '🤗', '赞': '👍',
  'OK': '👌', '胜利': '✌️', '耶': '✌️', '666': '🤙', '吃瓜': '🍉', '机智': '😎', '皱眉': '😟', '哇': '🤩', '破涕为笑': '😂',
}));
const WX_CODE = new Map(Object.entries({
  strong: '👍', weak: '👎', rose: '🌹', heart: '❤️', handclap: '👏', share: '🤝', ok: '👌', v: '✌️', hug: '🤗',
  sun: '☀️', moon: '🌙', gift: '🎁', coffee: '☕', kiss: '😘', love: '❤️', break: '💔', jump: '🎉',
}));

/** 把 [强]、/:strong 这类微信表情代码换成 emoji 显示。查表用 Map，评论里写 /:constructor 也只是普通文字。
 *  小红书的表情码多一个 R（[偷笑R]）：去掉 R 能对上的也换（评论页的抖音、小红书评论另外画成平台的表情图，见 views.js richText）。 */
function showText(text) {
  return String(text || '')
    .replace(/\[([^\[\]]{1,8})\]/g, (all, name) => WX_EMOJI.get(name) || (name.endsWith('R') && WX_EMOJI.get(name.slice(0, -1))) || all)
    .replace(/\/:([A-Za-z]{1,12})/g, (all, name) => WX_CODE.get(name.toLowerCase()) || all);
}

// ---- 小部件 ----

function hashOf(text) {
  let n = 0;
  for (const ch of String(text || '')) n = (n * 31 + ch.codePointAt(0)) >>> 0;
  return n;
}

const AV_COLORS = ['rose', 'sky', 'amber', 'violet', 'jade', 'coral', 'slate'];

/** 头像：有图用图，没图用昵称第一个字，底色由昵称决定（同一个人永远同一个颜色）。size 可以是 sm / xs / lg。 */
function avatar(name, url, size) {
  const first = Array.from(String(name || '').trim())[0] || '匿';
  const cls = 'av av-' + AV_COLORS[hashOf(name) % AV_COLORS.length] + (size ? ' av--' + size : '');
  const el = h('span', {class: cls, 'aria-hidden': 'true'}, first);
  if (url && /^https?:\/\//.test(url)) {
    const img = h('img', {src: url, alt: '', loading: 'lazy', referrerpolicy: 'no-referrer'});
    img.addEventListener('error', () => img.remove());
    el.append(img);
  }
  return el;
}

function pill(kind, iconName, text, title) {
  return h('span', {class: 'pill p-' + kind, title}, iconName ? icon(iconName) : null, text);
}

function tile(kind, iconName, cls) {
  return h('span', {class: (cls || 'tile') + ' t-' + kind}, icon(iconName));
}

/** btn('保存', {kind: 'primary sm', icon: 'send', onclick}) */
function btn(label, opts) {
  opts = opts || {};
  return h('button', {type: 'button', class: 'btn' + (opts.kind ? ' btn--' + opts.kind.split(' ').join(' btn--') : '') + (opts.cls ? ' ' + opts.cls : ''),
                      onclick: opts.onclick, title: opts.title, disabled: opts.disabled, 'aria-label': opts.aria},
           opts.icon ? icon(opts.icon) : null, label ? h('span', {text: label}) : null,
           opts.count !== undefined ? h('span', {class: 'cnt', text: opts.count}) : null);
}

/** 按钮在请求进行中变灰，结束后恢复。出错用提示条说明。 */
async function busy(button, task) {
  if (button) { button.disabled = true; button.classList.add('is-busy'); }
  try {
    return await task();
  } catch (e) {
    toast(e.message || '出错了', 'err');
    return undefined;
  } finally {
    if (button) { button.disabled = false; button.classList.remove('is-busy'); }
  }
}

function iconBtn(iconName, label, onclick, cls) {
  return h('button', {type: 'button', class: 'icon-btn' + (cls ? ' ' + cls : ''), 'aria-label': label, title: label, onclick}, icon(iconName));
}

const STATUS = {
  pending: {label: '正在拟稿', kind: 'mute', icon: 'spark'},
  drafted: {label: '待确认', kind: 'draft', icon: 'edit'},
  approved: {label: '等待发送', kind: 'wait', icon: 'clock'},
  sending: {label: '发送中', kind: 'wait', icon: 'send'},
  sent: {label: '已回复', kind: 'ok', icon: 'check'},
  skipped: {label: '已忽略', kind: 'mute', icon: 'x'},
  flagged: {label: '需人工', kind: 'human', icon: 'alert'},
  failed: {label: '发送失败', kind: 'err', icon: 'alert'},
};
const LEAD = {phone: '留了手机号', wechat: '留了微信或 QQ', intent: '有购买意向'};
const LEAD_STATUS = {'': '未跟进', done: '已跟进', invalid: '无效'};

function statusPill(status) {
  const st = STATUS[status] || STATUS.pending;
  return pill(st.kind, st.icon, st.label);
}

function empty(iconName, title, text, action) {
  return h('div', {class: 'empty'}, h('span', {class: 'empty-i'}, icon(iconName)), h('b', {text: title}),
           text ? h('p', {text}) : null, action || null);
}

function skeleton(lines) {
  return h('div', {class: 'skel', 'aria-hidden': 'true'}, Array.from({length: lines || 3}, () => h('i')));
}

function meter(pct, label) {
  return h('div', {class: 'meter', role: 'img', 'aria-label': label},
           h('i', {style: 'width:' + Math.max(0, Math.min(100, pct)).toFixed(1) + '%'}));
}

// ---- 提示条 ----

function toast(message, kind, action) {
  const root = $('#toasts');
  const el = h('div', {class: 'toast toast--' + (kind || 'ok')},
               icon(kind === 'err' ? 'alert' : kind === 'info' ? 'bell' : 'check'),
               h('span', {text: message}),
               action ? h('button', {type: 'button', class: 'toast-a', text: action.label,
                                     onclick: () => { el.remove(); action.run(); }}) : null,
               h('button', {type: 'button', class: 'toast-x', 'aria-label': '关闭', onclick: () => el.remove()}, icon('x', 'ic--s')));
  root.append(el);
  while (root.children.length > 4) root.firstChild.remove();
  setTimeout(() => el.remove(), kind === 'err' ? 8000 : action ? 7000 : 3500);
}

// ---- 弹窗 ----

let modalOpen = null;
let modalSeq = 0;

/** 把焦点还给打开弹窗的那个按钮。按钮在弹窗开着时被重画了（定时刷新），就按 data-fk 找它的替身。 */
function focusBack(el, key) {
  let target = el && el.isConnected ? el : null;
  if (!target && key) target = document.querySelector('[data-fk="' + CSS.escape(key) + '"]');
  if (target) target.focus(); else { const v = $('#view'); if (v) v.focus(); }
}

function closeModal(result, replacing) {
  if (!modalOpen) return;
  const m = modalOpen;
  modalOpen = null;
  m.el.remove();
  document.removeEventListener('keydown', m.onKey, true);
  if (!replacing) focusBack(m.last, m.lastKey);
  if (m.onClose) m.onClose(result);
}

const FOCUSABLE = 'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])';

/** 打开一个弹窗。焦点留在弹窗里，按 Esc 或点外面关闭，关掉后焦点回到打开它的按钮。
 * 从一个弹窗换到下一个弹窗（选平台 → 扫码）时，焦点最后回到最初那个按钮。 */
function modal(opts) {
  const prev = modalOpen;
  const inherited = prev && prev.el.contains(document.activeElement) ? prev : null;
  closeModal(undefined, true);
  const last = opts.returnTo || (inherited ? inherited.last : document.activeElement);
  const lastKey = inherited ? inherited.lastKey : (last && last.dataset ? last.dataset.fk : '');
  const titleId = 'modal-t-' + (++modalSeq);
  const box = h('div', {class: 'modal' + (opts.wide ? ' modal--wide' : '') + (opts.cls ? ' ' + opts.cls : ''), role: opts.alert ? 'alertdialog' : 'dialog',
                        'aria-modal': 'true', 'aria-labelledby': titleId},
                h('header', {class: 'modal-h'}, opts.icon ? tile(opts.tone || 'jade', opts.icon) : null, h('h2', {id: titleId, text: opts.title}),
                  iconBtn('x', '关闭', () => closeModal())),
                h('div', {class: 'modal-b'}, opts.body),
                opts.actions ? h('footer', {class: 'modal-f'}, opts.actions) : null);
  const el = h('div', {class: 'overlay', onmousedown: e => { if (e.target === el && !opts.sticky) closeModal(); }}, box);
  const onKey = e => {
    if (e.key === 'Escape' && !opts.sticky) { e.preventDefault(); e.stopPropagation(); closeModal(); return; }
    if (e.key !== 'Tab') return;
    const items = Array.from(box.querySelectorAll(FOCUSABLE)).filter(n => !n.disabled && n.offsetParent !== null);
    if (!items.length) return;
    const first = items[0], end = items[items.length - 1];
    if (!box.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
    else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); end.focus(); }
    else if (!e.shiftKey && document.activeElement === end) { e.preventDefault(); first.focus(); }
  };
  modalOpen = {el, box, onKey, last, lastKey, onClose: opts.onClose};
  document.addEventListener('keydown', onKey, true);
  $('#modal-root').append(el);
  const focus = box.querySelector('[data-focus]') || box.querySelector('.modal-b input:not([type=radio]):not([type=checkbox]), .modal-b textarea, .modal-f .btn--primary') || box.querySelector('.modal-b button') || box.querySelector('button');
  if (focus) focus.focus();
  return box;
}

/** 弹窗还开着、内容要整个换掉时用（扫码弹窗在几个状态之间切换）。焦点放到新内容里第一个合适的位置。 */
function modalFocus(box) {
  if (!box || !box.isConnected) return;
  if (box.contains(document.activeElement) && document.activeElement !== document.body) return;
  const focus = box.querySelector('[data-focus]') || box.querySelector('.modal-f .btn--primary') || box.querySelector('.modal-b button, .modal-f button');
  if (focus) focus.focus();
}

/** 问一句「确定吗」。返回 Promise<boolean>。 */
function confirmBox(title, text, okLabel, danger) {
  return new Promise(resolve => {
    let answered = false;
    const done = v => { answered = true; closeModal(); resolve(v); };
    const cancel = btn('取消', {onclick: () => done(false)});
    if (danger) cancel.setAttribute('data-focus', '');       // 删除、解绑这类：焦点先停在「取消」，回车不会误操作
    modal({
      title, icon: danger ? 'alert' : 'check', tone: danger ? 'amber' : 'jade', alert: !!danger,
      body: h('p', {class: 'modal-p', text}),
      actions: [cancel, btn(okLabel || '确定', {kind: 'primary', onclick: () => done(true)})],
      onClose: () => { if (!answered) resolve(false); },
    });
  });
}

// ---- 平台、账号的小部件 ----

/** 平台的字标（不用任何平台的商标图案）：一个字＋设计系统里的一种底色。 */
const PLATFORM_LOOK = {channels: ['coral', '视'], douyin: ['slate', '抖'], kuaishou: ['amber', '快'], xiaohongshu: ['rose', '红'], bilibili: ['sky', 'B'], heybox: ['jade', '盒'], taobao: ['violet', '淘']};

function platformMark(code, size) {
  const look = PLATFORM_LOOK[code] || ['slate', '?'];
  return h('span', {class: 'pm t-' + look[0] + (size ? ' pm--' + size : ''), 'aria-hidden': 'true'}, look[1]);
}

/** 账号的显示名：昵称为空时用占位，不出现「」。 */
const acctName = name => name || '未命名账号';

/** 评论、线索、作品来自哪个账号：小头像＋昵称。 */
function acctTag(name, url) {
  const label = acctName(name);
  return h('span', {class: 'acct-tag', title: '账号：' + label}, avatar(label, url, 'xs'), h('span', {class: 'sr', text: '账号 '}), h('span', {class: 'acct-tag-n', text: label}));
}

/** 账号状态（服务端 /api/state、总览算好的 state）的文字、颜色、图标：账号页、账号切换器、设置页页头都用这一套。 */
const ACC_STATE = {
  ok: {label: '正常', tone: 'jade', icon: 'check'},
  login_required: {label: '需要重新扫码', tone: 'rose', icon: 'qr'},
  elsewhere: {label: '别的程序在管', tone: 'amber', icon: 'shield'},
  attention: {label: '需要处理', tone: 'amber', icon: 'alert'},
  paused: {label: '已暂停', tone: 'slate', icon: 'pause'},
};

/** 一个号的状态：有服务端算好的 entry.state 就照它（和账号页一致：要重新扫码 > 别的程序在管 > 需要处理 > 已暂停 > 正常）；
 * 没有（旧的单账号回应）才按引擎的标记推，顺序同上。返回 {key, label, tone, icon}。 */
function acctState(entry) {
  const a = entry.account || {}, e = entry.engine || {};
  let key = entry.state;
  if (!ACC_STATE[key]) key = a.login_required ? 'login_required' : a.managed_elsewhere ? 'elsewhere' : e.paused ? 'paused' : 'ok';
  return Object.assign({key}, ACC_STATE[key]);
}

/** 这个号要不要重新扫码（导航数字、横幅、回复框的「重新扫码」都用它，和账号页的「需要重新扫码」同一个判断）。 */
const needsScan = entry => acctState(entry).key === 'login_required';

/** 下拉面板（账号切换、用户菜单）：点外面、按 Esc 或 Tab 离开时关闭，Esc 关闭后焦点回到按钮。 */
let popOpen = null;

function closePop(focusAnchor) {
  if (!popOpen) return;
  const p = popOpen;
  popOpen = null;
  p.panel.remove();
  p.anchor.setAttribute('aria-expanded', 'false');
  document.removeEventListener('mousedown', p.outside, true);
  document.removeEventListener('keydown', p.key, true);
  if (focusAnchor && p.anchor.isConnected) p.anchor.focus();
  if (p.onClose) p.onClose();
}

function openPop(anchor, panel, opts) {
  opts = opts || {};
  const again = popOpen && popOpen.anchor === anchor;
  closePop();
  if (again) return null;
  const outside = e => { if (!panel.contains(e.target) && !anchor.contains(e.target)) closePop(); };
  const key = e => {
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closePop(true); return; }
    if (e.key === 'Tab') { setTimeout(() => { if (popOpen && !panel.contains(document.activeElement)) closePop(); }, 0); return; }
    if (opts.onKey) opts.onKey(e);
  };
  popOpen = {anchor, panel, outside, key, onClose: opts.onClose};
  anchor.setAttribute('aria-expanded', 'true');
  (opts.host || anchor.parentElement).append(panel);
  // 窄屏时面板不能伸出屏幕（不然会出现横向滚动）：超出就往回挪
  const r = panel.getBoundingClientRect(), edge = 12, w = document.documentElement.clientWidth || innerWidth;
  if (r.right > w - edge) panel.style.transform = 'translateX(' + Math.floor(w - edge - r.right) + 'px)';
  else if (r.left < edge) panel.style.transform = 'translateX(' + Math.round(edge - r.left) + 'px)';
  document.addEventListener('mousedown', outside, true);
  document.addEventListener('keydown', key, true);
  return panel;
}

/** 在一组元素里用方向键移动焦点（下拉选单、竖排分页用）。返回是否处理了这个按键。 */
function arrowNav(e, items, vertical) {
  const list = items.filter(n => n.offsetParent !== null);
  if (!list.length) return false;
  const i = list.indexOf(document.activeElement);
  const next = vertical === false ? {ArrowRight: 1, ArrowLeft: -1} : vertical === 'both' ? {ArrowDown: 1, ArrowUp: -1, ArrowRight: 1, ArrowLeft: -1} : {ArrowDown: 1, ArrowUp: -1};
  let to = -1;
  if (e.key in next) to = i < 0 ? 0 : (i + next[e.key] + list.length) % list.length;
  else if (e.key === 'Home') to = 0;
  else if (e.key === 'End') to = list.length - 1;
  if (to < 0) return false;
  e.preventDefault();
  list[to].focus();
  return list[to];
}

/** 重画一块区域，同时保住键盘焦点（定时刷新时用：焦点在卡片的按钮上，重画后还在同一个按钮上）。 */
function keepFocus(container, render) {
  const active = document.activeElement;
  const key = active && container.contains(active) && active.dataset ? active.dataset.fk : '';
  render();
  if (key && !container.contains(document.activeElement)) {
    const again = container.querySelector('[data-fk="' + CSS.escape(key) + '"]');
    if (again) again.focus({preventScroll: true});   // 后台重画只还焦点，不滚动页面（否则往下翻时会被拉回刚点过的分页按钮）
  }
}

/** 一次最多同时跑 n 个请求（账号很多时，逐个读今日数据不把服务器挤爆）。 */
async function eachLimited(items, n, task) {
  const queue = items.slice();
  const workers = Array.from({length: Math.min(n, queue.length)}, async () => {
    while (queue.length) {
      const item = queue.shift();
      try { await task(item); } catch (e) { /* 单个失败不影响别的 */ }
    }
  });
  await Promise.all(workers);
}

async function copyText(text, button) {
  let ok = false;
  try { await navigator.clipboard.writeText(text); ok = true; } catch (e) {
    const area = h('textarea', {class: 'sr', 'aria-hidden': 'true'});
    area.value = text;
    document.body.append(area);
    area.select();
    try { ok = document.execCommand('copy'); } catch (e2) { ok = false; }
    area.remove();
  }
  if (button) button.focus();
  toast(ok ? '已复制' : '没复制成功，请手动选中复制', ok ? 'ok' : 'err');
  return ok;
}

/** 表单上方的错误提示，同时把出错的输入框标出来（aria-invalid，并把提示读给读屏软件）。
 * 输入框原来的 aria-describedby（比如下面的说明文字）保留：错误 id 加在前面，清除时还原。 */
function formError(box, message, field) {
  box.querySelectorAll('[aria-invalid="true"]').forEach(el => {
    el.removeAttribute('aria-invalid');
    if ('descOrig' in el.dataset) {
      if (el.dataset.descOrig) el.setAttribute('aria-describedby', el.dataset.descOrig); else el.removeAttribute('aria-describedby');
      delete el.dataset.descOrig;
    }
  });
  let err = box.querySelector('.form-err');
  if (!message) { if (err) err.hidden = true; return; }
  if (!err) { err = h('div', {class: 'form-err', role: 'alert', id: 'form-err-' + (++modalSeq)}); box.prepend(err); }
  err.hidden = false;
  err.replaceChildren(icon('alert'), h('span', {text: message}));
  if (field) {
    const orig = field.getAttribute('aria-describedby') || '';
    field.dataset.descOrig = orig;
    field.setAttribute('aria-invalid', 'true');
    field.setAttribute('aria-describedby', (err.id + ' ' + orig).trim());
    field.focus();
  }
}

// ---- 图表（全部自己画 SVG，不依赖任何外部库） ----

const nice = max => {
  if (max <= 5) return 5;
  const p = Math.pow(10, Math.floor(Math.log10(max)));
  for (const m of [1, 2, 2.5, 5, 10]) if (max <= m * p) return m * p;
  return 10 * p;
};

/** KPI 卡片里的小面积线。tone 是 coral / jade。 */
function sparkArea(values, label, tone) {
  const n = Math.max(values.length, 2), max = Math.max(1, ...values), min = Math.min(0, ...values);
  const pts = values.map((v, i) => [(i / (n - 1)) * 120, 33 - ((v - min) / (max - min || 1)) * 29]);
  const line = pts.map((p, i) => (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join('');
  return h('div', {class: 'kpi-c sp-' + (tone || 'coral')},
           s('svg', {viewBox: '0 0 120 36', preserveAspectRatio: 'none', role: 'img', 'aria-label': label},
             s('path', {class: 'sp-area', d: line + 'L120 36L0 36Z'}), s('path', {class: 'sp-line', d: line})));
}

/** KPI 卡片里的小堆叠柱：自动在下，手动在上。 */
function miniBars(days, label) {
  const n = Math.max(1, days.length), max = Math.max(1, ...days.map(d => d.auto + d.manual));
  const step = 118 / n, w = step * 0.66;
  const autos = [], mans = [];
  days.forEach((d, i) => {
    const x = i * step + (step - w) / 2, a = (d.auto / max) * 34, m = (d.manual / max) * 34;
    if (a > 0) autos.push(s('rect', {x: x.toFixed(2), y: (36 - a).toFixed(2), width: w.toFixed(2), height: a.toFixed(2)}));
    if (m > 0) mans.push(s('rect', {x: x.toFixed(2), y: (36 - a - m - (a ? 0.8 : 0)).toFixed(2), width: w.toFixed(2), height: m.toFixed(2)}));
  });
  return h('div', {class: 'kpi-c'}, s('svg', {viewBox: '0 0 118 36', preserveAspectRatio: 'none', role: 'img', 'aria-label': label},
                                       s('g', {class: 'sb-a'}, autos), s('g', {class: 'sb-m'}, mans)));
}

/** 倒数环：pct 是已经过去的比例。 */
function waitRing(pct, cls, r, label, inner) {
  const size = (r + 3) * 2, c = 2 * Math.PI * r, mid = size / 2;
  return s('svg', {class: cls, viewBox: '0 0 ' + size + ' ' + size, role: 'img', 'aria-label': label},
           s('circle', {class: 'rg-t', cx: mid, cy: mid, r}),
           s('circle', {class: 'rg-p', cx: mid, cy: mid, r, 'stroke-dasharray': (c * Math.max(0.02, Math.min(1, pct))).toFixed(2) + ' ' + c.toFixed(2),
                        transform: 'rotate(-90 ' + mid + ' ' + mid + ')'}),
           inner ? s('path', {d: inner}) : null);
}

/** 近 N 天趋势：新评论是折线（每个点上标数字），回复是堆叠柱（自动在下、手动在上）。 */
function trendChart(days) {
  const n = Math.max(1, days.length), W = 700, H = 200, step = W / n, bw = Math.min(24, step * 0.46);
  const top = nice(Math.max(1, ...days.map(d => Math.max(d.new, d.auto + d.manual))) * 1.08);
  const y = v => H - (v / top) * H;
  let auto = '', man = '', line = '';
  const marks = [];
  days.forEach((d, i) => {
    const cx = step * i + step / 2, x = cx - bw / 2;
    if (d.auto) auto += 'M' + x.toFixed(1) + ' ' + y(d.auto).toFixed(1) + 'h' + bw.toFixed(1) + 'V' + H + 'h-' + bw.toFixed(1) + 'z';
    if (d.manual) man += 'M' + x.toFixed(1) + ' ' + (y(d.auto + d.manual) - (d.auto ? 1.5 : 0)).toFixed(1) + 'h' + bw.toFixed(1) + 'v' + ((d.manual / top) * H).toFixed(1) + 'h-' + bw.toFixed(1) + 'z';
    line += (i ? 'L' : 'M') + cx.toFixed(1) + ' ' + y(d.new).toFixed(1);
    const left = (cx / W * 100).toFixed(2) + '%', topPct = (y(d.new) / H * 100).toFixed(2) + '%', today = i === n - 1;
    marks.push(h('i', {class: 'chart-dot' + (today ? ' is-today' : ''), style: 'left:' + left + ';top:' + topPct}));
    if (n <= 31 && (d.new || today)) marks.push(h('span', {class: 'chart-v' + (today ? ' is-today' : ''), style: 'left:' + left + ';top:' + topPct, text: d.new}));
  });
  const grid = [0, 1, 2, 3, 4].map(k => 'M0 ' + (H * k / 5) + 'H' + W).join('');
  const today = days[n - 1] || {new: 0, auto: 0, manual: 0};
  const label = '近 ' + n + ' 天每天的新评论数（折线），以及自动回复和手动回复的数量（柱）。今天新评论 ' + today.new + ' 条，自动回复 ' + today.auto + ' 条，手动回复 ' + today.manual + ' 条。';
  const every = n > 16 ? Math.ceil(n / 14) : 1;
  return h('div', {class: 'chart'},
           h('div', {class: 'chart-y', 'aria-hidden': 'true'}, [0, 1, 2, 3, 4, 5].map(k => h('span', {style: 'top:' + k * 20 + '%', text: Math.round(top * (5 - k) / 5)}))),
           h('div', {class: 'chart-p'},
             s('svg', {viewBox: '0 0 ' + W + ' ' + H, preserveAspectRatio: 'none', role: 'img', 'aria-label': label},
               s('rect', {class: 't-today', x: (W - step + 3).toFixed(1), y: -8, width: (step - 6).toFixed(1), height: H + 8, rx: 8}),
               s('path', {class: 'g-grid', d: grid}), s('path', {class: 'b-auto', d: auto}), s('path', {class: 'b-man', d: man}),
               s('path', {class: 'g-base', d: 'M0 ' + H + 'H' + W}), s('path', {class: 'l-new', d: line})),
             marks),
           h('div', {class: 'chart-x', 'aria-hidden': 'true', style: 'grid-template-columns:repeat(' + n + ',minmax(0,1fr))'},
             days.map((d, i) => h('span', {class: i === n - 1 ? 'now' : null, text: i === n - 1 ? '今天' : (i % every ? '' : d.date)}))));
}

/** 环形图。parts: [{color: 'var(--c-auto)', value}]。 */
function donut(parts, total, centerLabel, aria) {
  const r = 58, c = 2 * Math.PI * r, gap = parts.filter(p => p.value > 0).length > 1 ? 2 : 0;
  let offset = 0;
  const arcs = parts.filter(p => p.value > 0).map(p => {
    const len = Math.max(0.5, (p.value / Math.max(1, total)) * c - gap);
    const el = s('circle', {cx: 82, cy: 82, r, style: 'stroke:' + p.color, 'stroke-dasharray': len.toFixed(2) + ' ' + c.toFixed(2), 'stroke-dashoffset': (-offset).toFixed(2)});
    offset += (p.value / Math.max(1, total)) * c;
    return el;
  });
  return s('svg', {class: 'donut', viewBox: '0 0 164 164', role: 'img', 'aria-label': aria},
           total ? null : s('circle', {cx: 82, cy: 82, r, style: 'stroke:var(--sunk)'}),
           s('g', {transform: 'rotate(-90 82 82)'}, arcs),
           s('text', {class: 'd-n', x: 82, y: 88, 'text-anchor': 'middle'}, fmtNum(total)),
           s('text', {class: 'd-l', x: 82, y: 108, 'text-anchor': 'middle'}, centerLabel));
}
