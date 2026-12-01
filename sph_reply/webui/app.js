/* 视频号评论助手 —— 页面外壳：路由、定时刷新、顶栏（账号切换、用户菜单）、横幅、添加账号与扫码、主题。 */
'use strict';

const Shell = {
  view: null,
  viewName: '',
  route: '',
  pollTimer: 0,
  failures: 0,
  dismissed: new Set(),
  scopeSig: '',
  meSig: '',
};

const MODE_LIVE = {review: '等你确认后发', delay: '自动发送中', auto: '自动发送中'};
const MODE_LABEL = {review: '我确认后发', delay: '延迟自动发', auto: '全自动'};
const MODE_SHORT = {review: '确认后发', delay: '延迟发', auto: '全自动'};      // 「各号不同：1 个全自动 · 1 个延迟发」
const OWNED_HINT = '已被其他用户绑定';

/** 「全部账号」时我名下各号实际用的回复方式（服务端的 mode_counts）：shown＝顶栏亮哪个（各号不同时 null），
 *  text＝「各号不同：1 个全自动 · 1 个延迟发」（号多的在前）。单个号、旧的单账号模式、名下还没有号时照 st.mode 亮。 */
function modeMix(st) {
  const counts = !st.account && st.mode_counts;
  const used = counts ? ['auto', 'delay', 'review'].filter(m => counts[m] > 0).sort((a, b) => counts[b] - counts[a]) : [];
  if (used.length > 1) return {shown: null, mixed: true, text: '各号不同：' + used.map(m => counts[m] + ' 个' + MODE_SHORT[m]).join(' · ')};
  return {shown: used[0] || st.mode, mixed: false, text: ''};
}

// ---- 主题 ----

function storedTheme() {
  try { return localStorage.getItem('sph-theme'); } catch (e) { return null; }
}

function applyTheme(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  const b = $('#theme');
  if (b) b.setAttribute('aria-pressed', String(theme === 'dark'));
}

function initTheme() {
  const saved = storedTheme();
  const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  applyTheme(saved || (prefersDark ? 'dark' : 'light'));
  $('#theme').addEventListener('click', () => {
    const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    applyTheme(next);
    try { localStorage.setItem('sph-theme', next); } catch (e) { /* 不记也行 */ }
  });
}

// ---- 现在看哪个号 ----

function storedAccount() {
  try {
    const v = localStorage.getItem('sph-account');
    return v && v !== 'all' && Number.isInteger(Number(v)) ? Number(v) : 'all';
  } catch (e) { return 'all'; }
}

function rememberAccount(v) {
  try { localStorage.setItem('sph-account', String(v)); } catch (e) { /* 不记也行 */ }
}

/** 换一个号看：重新读状态，再把当前页面按新的号重画（评论页丢掉选中的那条）。 */
App.setAccount = async (value, quiet) => {
  const next = value === 'all' ? 'all' : Number(value);
  if (next === App.account) return;
  if (Shell.view && Shell.view.dirty && Shell.view.dirty()) {
    const ok = await confirmBox('改动还没保存', '换到别的账号，这一页刚才的改动就不要了。', '不保存，换过去', true);
    if (!ok) return;
  }
  App.account = next;
  App.postMap = null;
  rememberAccount(next);
  await poll();
  const {name, params} = parseHash();
  if (name === 'comments' && params.id) { delete params.id; history.replaceState(null, '', '#/comments' + query(params)); }
  mount(name, params);
  if (!quiet) {
    const x = App.acct(next);
    toast(next === 'all' ? '现在看全部账号' : '现在只看「' + acctName(x && x.account.nickname) + '」', 'info');
  }
};

// ---- 路由 ----

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, '');
  const [path, qs] = raw.split('?');
  const params = Object.fromEntries(new URLSearchParams(qs || ''));
  const m = /^accounts\/(\d+)\/settings$/.exec(path);
  if (m) return {name: 'account-settings', params: Object.assign(params, {id: m[1]})};
  return {name: VIEWS[path] ? path : 'overview', params};
}

async function onRoute() {
  const {name, params} = parseHash();
  if (Shell.view && Shell.viewName === name && Shell.view.update && name !== 'account-settings') {
    Shell.view.update(params);
    return;
  }
  if (Shell.view && Shell.view.dirty && Shell.view.dirty()) {
    const back = Shell.route;
    const ok = await confirmBox('改动还没保存', '离开这一页，刚才的改动就不要了。', '不保存，离开', true);
    if (!ok) { history.replaceState(null, '', back); return; }
  }
  mount(name, params);
}

function mount(name, params) {
  closePop();
  if (modalOpen) closeModal();      // 浏览器后退或点了弹窗里的链接：换页时把弹窗关掉
  if (Shell.view && Shell.view.unmount) Shell.view.unmount();
  const view = VIEWS[name];
  Shell.view = view;
  Shell.viewName = name;
  Shell.route = location.hash || '#/overview';
  document.body.classList.toggle('fit', !!view.fit);
  setTitle(view.title);
  const navName = view.nav || name;
  document.querySelectorAll('#nav a').forEach(a => {
    if (a.dataset.view === navName) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  });
  $('#app').classList.remove('nav-open');
  $('#menu').setAttribute('aria-expanded', 'false');
  const root = $('#view');
  root.replaceChildren();
  root.scrollTop = 0;
  window.scrollTo(0, 0);
  view.mount(root, params);
  if (App.state && view.refresh) view.refresh(App.state);
}

/** 页面标题（顶栏和浏览器标签）。页面读到数据后可以换成更具体的名字。 */
function setTitle(text) {
  $('#title').textContent = text;
  document.title = text + ' · CraneTalk';
}
App.setTitle = setTitle;

/** 只改地址栏，不重新渲染页面（评论页选中某一条时用）。 */
App.setParams = params => {
  const hash = '#/' + Shell.viewName + query(params);
  if (hash !== location.hash) history.replaceState(null, '', hash);
  Shell.route = hash;
};

// ---- 定时刷新 ----

/** fresh：自己刚做完操作，要服务器跳过 3 秒的状态缓存现算（定时轮询不带，读缓存就够了）。 */
async function poll(fresh) {
  clearTimeout(Shell.pollTimer);
  try {
    let st;
    try {
      st = await api('GET', '/state' + App.q(fresh ? {fresh: 1} : {}));
    } catch (e) {
      // 选中的号已解绑、转给了别人或被删掉：回到「全部账号」
      if (e.status !== 404 || App.account === 'all') throw e;
      App.account = 'all';
      rememberAccount('all');
      toast('之前选中的账号已经看不到了（可能已解绑或转给了别人），现在看全部账号', 'info');
      st = await api('GET', '/state');
      Shell.remount = true;
    }
    Shell.failures = 0;
    App.offset = st.now - Date.now() / 1000;
    App.state = st;
    renderShell(st);
    if (Shell.remount && Shell.view) { Shell.remount = false; const {name, params} = parseHash(); mount(name, params); }
    else if (Shell.view && Shell.view.refresh) Shell.view.refresh(st);
  } catch (e) {
    Shell.failures++;
    if (Shell.failures >= 2 || !App.state) renderOffline(e.message);
  }
  Shell.pollTimer = setTimeout(poll, document.hidden ? 15000 : Shell.failures ? Math.min(20000, 4000 * Shell.failures) : 4000);
}

App.refresh = () => poll(true);

document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });

/** 每秒刷新页面上所有倒计时。 */
function tick() {
  const now = App.now();
  document.querySelectorAll('[data-until]').forEach(el => {
    const secs = Number(el.dataset.until) - now;
    el.textContent = el.dataset.fmt === 'words' ? (secs > 0 ? inWords(secs) : '马上') : (secs > 0 ? countdown(secs) : '00:00');
  });
  if (App.state) renderSubtitle(App.state);
}

// ---- 顶栏和侧栏 ----

function renderSubtitle(st) {
  const d = new Date(App.now() * 1000);
  const eng = st.engine;
  let sync = '';
  if (st.account) {
    if (st.account.login_required) sync = '登录失效，暂停同步';
    else if (st.account.managed_elsewhere) sync = '另一个程序在管理这个号';
    else if (eng.syncing) sync = '正在同步…';
    else if (eng.last_sync_at) sync = ago(eng.last_sync_at, App.now()) + '同步';
  } else if (!eng.accounts) {
    sync = '还没有绑定账号';
  } else {
    sync = eng.accounts + ' 个账号' + (eng.syncing ? ' · 正在同步…' : eng.last_sync_at ? ' · ' + ago(eng.last_sync_at, App.now()) + '同步' : '');
  }
  // 同步情况放前面：顶栏挤的时候被截掉的是日期，不是状态
  $('#subtitle').textContent = (sync ? sync + ' · ' : '') + (d.getMonth() + 1) + ' 月 ' + d.getDate() + ' 日 周' + WEEK[d.getDay()] + ' ' + clock(App.now());
  $('#subtitle').title = $('#subtitle').textContent;
}

function renderShell(st) {
  const sm = st.summary, eng = st.engine, list = st.accounts || [];
  const single = st.account;
  renderSubtitle(st);

  const setBadge = (el, n) => { el.hidden = !n; el.textContent = n > 99 ? '99+' : n; };
  setBadge($('#nav-todo'), sm.todo);
  setBadge($('#nav-leads'), sm.leads_open);
  // 导航数字只算「需要重新扫码」（服务端的 state），和账号页左栏平台数字上的红色提示、「N 个需要重新扫码」同一个口径；
  // 「需要处理」在账号页另有一句，不进这个数字
  const gone = list.filter(needsScan).length;
  setBadge($('#nav-accounts'), gone);
  $('#nav-accounts').title = gone ? gone + ' 个号需要重新扫码' : '';
  $('#nav-admin').hidden = !App.isAdmin();
  $('#brand-sub').textContent = st.demo ? '演示模式' : App.isAdmin() ? '管理员' : '多平台评论助手';

  // 侧栏底部：账号概况，点了去账号页
  const elsewhere = list.filter(x => acctState(x).key === 'elsewhere').length;
  $('#acct-av').textContent = list.length;
  $('#acct-k').textContent = App.isAdmin() ? '全部用户的账号' : '我的账号';
  $('#acct-name').textContent = list.length ? list.length + ' 个账号' : '还没有账号';     // 不止视频号了
  $('#acct').classList.toggle('is-off', gone > 0);
  $('#acct-meta').replaceChildren(
    !list.length ? h('span', {}, icon('plus'), '去添加账号')
      : gone ? h('span', {class: 'bad'}, icon('alert'), gone + ' 个需要重新扫码')
        : elsewhere ? h('span', {class: 'warn'}, icon('shield'), elsewhere + ' 个由别的程序管理')
          : h('span', {class: 'ok'}, icon('check'), '全部在线'),
    h('span', {class: 'acct-go', 'aria-hidden': 'true'}, '管理', icon('chev')));
  $('#acct').setAttribute('aria-label', '账号管理：' + (list.length ? list.length + ' 个账号' + (gone ? '，' + gone + ' 个需要重新扫码' : '，全部在线') : '还没有账号'));

  // 回复方式：「全部账号」时是总开关，亮的是我名下各号实际用的那一个；各号不同时三个都不亮
  const modeBox = $('#mode'), mix = modeMix(st);
  modeBox.querySelectorAll('button').forEach(b => b.setAttribute('aria-checked', String(b.dataset.mode === mix.shown)));
  modeBox.setAttribute('aria-label', single ? '回复方式（只改「' + acctName(single.nickname) + '」）'
    : st.me ? '回复方式（' + (mix.mixed ? mix.text + '；' : '') + '我名下的号一起改）' : '回复方式（我的默认设置）');
  modeBox.title = single ? '只改这个号的回复方式'
    : st.me ? (mix.mixed ? mix.text + '。点一个，名下的号全部改成它' : '全部账号：点一个，名下的号全部改成它')
      : '全部账号：改的是我的默认设置，单独设过的号不跟着变';
  $('#mode-delay').textContent = '延迟 ' + st.delay_minutes + ' 分钟自动发';

  // 暂停 / 同步
  const none = !list.length;
  const pause = $('#pause');
  pause.classList.toggle('btn--primary', !!eng.paused && !none);
  pause.disabled = none;
  pause.querySelector('use').setAttribute('href', eng.paused ? '#i-send' : '#i-pause');
  $('#pause-text').textContent = single ? (eng.paused ? '恢复自动发送' : '暂停自动发送') : (eng.paused ? '全部恢复' : '全部暂停');
  pause.title = eng.paused ? '恢复后，排好时间的回复会按顺序发出' : single ? '暂停这个号的自动发送；同步和 AI 拟稿照常' : '暂停全部账号的自动发送；同步和 AI 拟稿照常';
  const sync = $('#sync');
  sync.disabled = none || eng.syncing || !!(single && (single.login_required || single.managed_elsewhere));
  sync.classList.toggle('is-busy', !!eng.syncing);
  $('#sync-text').textContent = eng.syncing ? '正在同步' : '立即同步';
  sync.title = single ? '马上同步这个号的评论' : '马上同步全部账号的评论';

  // 状态标签
  const live = $('#live');
  let tone = '', text = MODE_LIVE[mix.shown] || '';
  if (none) { tone = 'is-slate'; text = '还没有账号'; }
  else if (single && single.managed_elsewhere) { tone = 'is-amber'; text = '另一个程序在管理'; }
  else if (single && single.login_required) { tone = 'is-rose'; text = '需要重新扫码'; }
  else if (!single && gone) { tone = 'is-rose'; text = gone + ' 个号需要重新扫码'; }
  else if (eng.paused) { tone = 'is-amber'; text = single ? '自动发送已暂停' : '全部已暂停'; }
  else if (mix.shown === 'review') { tone = 'is-slate'; }
  else if (eng.blocked) { tone = 'is-amber'; text = eng.blocked.length > 14 ? '暂时不发' : eng.blocked; }
  else if (mix.mixed) { tone = 'is-slate'; text = mix.text; }      // 各号不同：暂停、要扫码、暂时不发更要紧，先显示那些（按钮组的提示里照样写着）
  live.className = 'live ' + tone;
  live.title = eng.blocked && mix.shown !== 'review' ? eng.blocked : mix.mixed ? mix.text : '';
  $('#live-text').textContent = text;
  live.hidden = false;

  renderScope(st);
  renderMe(st);
  renderBanners(st);
}

function renderBanners(st) {
  const out = [];
  const add = (key, tone, ic, content, action, closable) => {
    if (closable && Shell.dismissed.has(key)) return;
    out.push(h('div', {class: 'banner banner--' + tone}, icon(ic), h('p', {}, content), action || null,
      closable ? h('button', {type: 'button', class: 'x', 'aria-label': '不再提示', onclick: () => { Shell.dismissed.add(key); renderBanners(App.state); }}, icon('x')) : null));
  };
  const list = st.accounts || [];
  const scope = st.account ? list.filter(x => x.account.id === st.account.id) : list;
  const gone = scope.filter(x => needsScan(x) && !x.account.managed_elsewhere);
  const pname = x => PLATFORM_NAME(x.account.platform);
  if (gone.length && gone.length <= 3) {
    for (const x of gone) {
      // 运营人（role＝operator）替负责人扫：只能更新这个号，扫码框的提示也跟着说「扫到别的号不会绑定」
      add('login:' + x.account.id, 'rose', 'alert', [h('b', {text: '「' + acctName(x.account.nickname) + '」的' + pname(x) + '登录已失效，'}), '这个号的自动回复已经停下。重新扫码后会先同步一次再继续。'],
        btn('重新扫码', {kind: 'primary sm', icon: 'qr', cls: 'banner-act', onclick: e => App.openScan({account: x.account, returnTo: e.currentTarget, operator: x.role === 'operator'})}));
    }
  } else if (gone.length > 3) {
    const names = gone.slice(0, 4).map(x => '「' + acctName(x.account.nickname) + '」').join('') + (gone.length > 4 ? ' 等' : '');
    add('login-many', 'rose', 'alert', [h('b', {text: gone.length + ' 个号的登录已失效：'}), names + '，它们的自动回复已经停下。'],
      h('a', {class: 'btn btn--primary btn--sm banner-act', href: '#/accounts'}, icon('qr'), '去重新扫码'));
  }
  const elsewhere = scope.filter(x => x.account.managed_elsewhere);
  if (st.account && elsewhere.length) {
    add('else:' + st.account.id, 'amber', 'shield', [h('b', {text: '另一个程序正在管理「' + acctName(st.account.nickname) + '」。'}),
      '为了不重复回复，这里只能看，不能同步和发送。关掉那边的程序后，1–2 分钟内这里会自动接手。'], null, true);
  } else if (elsewhere.length) {
    add('else-all', 'amber', 'shield', [h('b', {text: elsewhere.length + ' 个号正由另一个程序管理，'}), '这里只能看，不能同步和发送。'],
      h('a', {class: 'btn btn--sm banner-act', href: '#/accounts'}, '看是哪几个'), true);
  }
  if (!gone.length && st.engine.last_error) add('err:' + st.engine.last_error, 'amber', 'alert', st.engine.last_error, null, true);
  if (st.demo) add('demo', 'sky', 'bell', '这是演示模式：数据是模拟的，不连真实的视频号，发出去的回复也只是假装发送。', null, true);
  if (!st.ai.configured) add('ai', 'amber', 'spark', [h('b', {text: '还没有配置 AI。'}), '现在的回复会从快捷回复里挑；配置方法见 config.toml 的 [ai] 部分。'], null, true);
  // #banners 是 aria-live 区域：内容没变就不重画，不然每 4 秒刷新一次，读屏软件会一遍遍重读
  const sig = out.map(n => n.className + '|' + n.textContent).join('§');
  if (sig === Shell.bannerSig) return;
  Shell.bannerSig = sig;
  keepFocus($('#banners'), () => $('#banners').replaceChildren(...out));
}

function renderOffline(message) {
  const sig = 'offline|' + message;
  if (sig !== Shell.bannerSig) {
    Shell.bannerSig = sig;
    keepFocus($('#banners'), () => $('#banners').replaceChildren(h('div', {class: 'banner banner--rose'}, icon('alert'),
      h('p', {}, h('b', {text: '连不上评论助手。'}), message.replace(/^连不上评论助手，?/, '') || '请检查网络后再试。'),
      btn('重新连接', {kind: 'sm', icon: 'sync', cls: 'banner-act', onclick: e => busy(e.currentTarget, () => poll())}))));
  }
  const live = $('#live');
  live.className = 'live is-rose';
  $('#live-text').textContent = '已断开';
  live.hidden = false;
}

// ---- 顶栏：账号切换 ----

function stackAvatars(list, size) {
  return h('span', {class: 'av-stack', 'aria-hidden': 'true'}, list.slice(0, 3).map(x => avatar(x.account.nickname, x.account.avatar, size || 'sm')));
}

function acctAvatar(x, size) {
  const s = acctState(x);
  return h('span', {class: 'av-wrap'}, avatar(x.account.nickname, x.account.avatar, size || 'sm'), h('i', {class: 'sdot is-' + s.tone, 'aria-hidden': 'true'}));
}

function renderScope(st) {
  const list = st.accounts || [];
  const cur = App.account === 'all' ? null : App.acct(App.account);
  const sig = JSON.stringify([App.account, list.map(x => [x.account.id, x.account.nickname, acctState(x).key])]);
  if (sig === Shell.scopeSig) return;
  Shell.scopeSig = sig;
  const b = $('#scope-btn');
  if (cur) {
    const s = acctState(cur);
    b.replaceChildren(acctAvatar(cur), h('span', {class: 'scope-t', text: cur.account.nickname || '未命名账号'}), icon('chev', 'scope-chev'));
    b.setAttribute('aria-label', '切换账号，当前：' + acctName(cur.account.nickname) + '（' + s.label + '）');
  } else {
    b.replaceChildren(...[list.length ? stackAvatars(list, 'xs') : h('span', {class: 'scope-none', 'aria-hidden': 'true'}, icon('users')),
      h('span', {class: 'scope-t', text: '全部账号'}), list.length ? h('span', {class: 'scope-c num', text: list.length}) : null, icon('chev', 'scope-chev')].filter(Boolean));
    b.setAttribute('aria-label', '切换账号，当前：全部账号（' + list.length + ' 个）');
  }
  b.title = cur ? '现在只看「' + acctName(cur.account.nickname) + '」' : '现在看全部账号';
}

function openScopeMenu() {
  const st = App.state;
  if (!st) return;
  const list = st.accounts || [];
  const anchor = $('#scope-btn');
  const options = [];
  const option = (value, label, kids, sub) => {
    const selected = value === App.account;
    const el = h('div', {role: 'option', class: 'opt' + (selected ? ' is-on' : ''), tabindex: '-1', 'aria-selected': String(selected), dataset: {v: value, name: label.toLowerCase()},
      onclick: () => pick(value)}, kids, h('span', {class: 'opt-b'}, h('b', {text: label}), sub ? h('small', {text: sub}) : null),
      selected ? icon('check', 'opt-check') : h('span', {class: 'opt-check'}));
    options.push(el);
    return el;
  };
  const pick = value => { closePop(true); App.setAccount(value); };
  const allOpt = option('all', '全部账号', list.length ? stackAvatars(list, 'xs') : h('span', {class: 'scope-none', 'aria-hidden': 'true'}, icon('users')),
    list.length ? list.length + ' 个号的评论和数据合在一起看' : '还没有绑定账号');
  const groups = [];
  if (App.isAdmin()) {
    const byOwner = new Map();
    for (const x of list) {
      const k = x.owner_id === null || x.owner_id === undefined ? 'none' : x.owner_id;
      if (!byOwner.has(k)) byOwner.set(k, []);
      byOwner.get(k).push(x);
    }
    const meId = st.me && st.me.id;
    const keys = [...byOwner.keys()].sort((a, b) => (a === meId ? -1 : b === meId ? 1 : 0));
    keys.forEach((k, i) => {
      const items = byOwner.get(k);
      const title = k === meId ? '我的号' : k === 'none' ? '没有归属的号' : (items[0].owner_name || '用户 ' + k) + '的号';
      groups.push(h('div', {role: 'group', 'aria-labelledby': 'sg-' + i, class: 'opt-g'}, h('div', {class: 'opt-gt', id: 'sg-' + i, role: 'presentation', text: title}),
        items.map(x => option(x.account.id, acctName(x.account.nickname), acctAvatar(x, 'sm'), acctState(x).label))));
    });
  } else {
    groups.push(...list.map(x => option(x.account.id, acctName(x.account.nickname), acctAvatar(x, 'sm'), acctState(x).label)));
  }
  const listbox = h('div', {role: 'listbox', id: 'scope-list', 'aria-label': '切换账号', class: 'opt-list'}, allOpt, groups);
  let search = null;
  if (list.length > 8) {
    search = h('input', {type: 'search', placeholder: '搜账号昵称', 'aria-label': '搜索账号', 'aria-controls': 'scope-list', oninput: () => {
      const q = search.value.trim().toLowerCase();
      options.forEach(o => { o.hidden = !!q && o.dataset.v !== 'all' && !o.dataset.name.includes(q); });
      listbox.querySelectorAll('.opt-g').forEach(g => { g.hidden = ![...g.querySelectorAll('[role=option]')].some(o => !o.hidden); });
    }});
  }
  const panel = h('div', {class: 'pop scope-pop'},
    search ? h('label', {class: 'search pop-search'}, icon('search'), search) : null,
    listbox,
    h('div', {class: 'pop-f'},
      h('a', {class: 'btn btn--ghost btn--sm', href: '#/accounts', onclick: () => closePop()}, icon('sliders'), '管理账号'),
      btn('添加账号', {kind: 'tint sm', icon: 'plus', onclick: () => { closePop(); App.addAccount(anchor); }})));
  const shown = openPop(anchor, panel, {
    onKey: e => {
      const visible = options.filter(o => !o.hidden);
      if (e.target === search) {
        if (e.key === 'ArrowDown' && visible.length) { e.preventDefault(); visible[0].focus(); }
        if (e.key === 'Enter' && visible.length === 2) { e.preventDefault(); pick(visible[1].dataset.v === 'all' ? 'all' : Number(visible[1].dataset.v)); }
        return;
      }
      if (!listbox.contains(e.target)) return;
      if ((e.key === 'Enter' || e.key === ' ') && e.target.getAttribute('role') === 'option') {
        e.preventDefault();
        pick(e.target.dataset.v === 'all' ? 'all' : Number(e.target.dataset.v));
        return;
      }
      if (e.key === 'ArrowUp' && search && visible[0] === e.target) { e.preventDefault(); search.focus(); return; }
      if (arrowNav(e, visible)) return;
      if (search && e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) search.focus();
    },
  });
  if (!shown) return;
  (options.find(o => o.classList.contains('is-on')) || options[0]).focus();
  // 选项多的时候把选中的那个滚进视野
  const on = options.find(o => o.classList.contains('is-on'));
  if (on) on.scrollIntoView({block: 'nearest'});
}

// ---- 顶栏：我（用户菜单） ----

const ROLE_NAME = {admin: '管理员', member: '成员'};

function renderMe(st) {
  const me = st.me || {};
  const sig = JSON.stringify([me.id, me.display_name, me.username, me.role]);
  if (sig === Shell.meSig) return;
  Shell.meSig = sig;
  const name = me.display_name || me.username || '我';
  const b = $('#me-btn');
  b.replaceChildren(avatar(name, '', 'sm'), h('span', {class: 'me-b'}, h('span', {class: 'me-n', text: name}), h('span', {class: 'me-r', text: ROLE_NAME[me.role] || ''})), icon('chev', 'scope-chev'));
  b.setAttribute('aria-label', '我的账户：' + name + '，' + (ROLE_NAME[me.role] || ''));
}

function openMeMenu() {
  const st = App.state;
  if (!st || !st.me) return;
  const me = st.me, name = me.display_name || me.username;
  const anchor = $('#me-btn');
  const items = [
    h('button', {type: 'button', role: 'menuitem', class: 'mi', tabindex: '-1', onclick: () => { closePop(); passwordModal(anchor); }}, icon('key'), '修改密码'),
    h('button', {type: 'button', role: 'menuitem', class: 'mi', tabindex: '-1', onclick: e => logout(e.currentTarget)}, icon('logout'), '退出登录'),
  ];
  const panel = h('div', {class: 'pop me-pop'},
    h('div', {class: 'me-card'}, avatar(name, '', 'lg'),
      h('div', {}, h('b', {text: name}), h('span', {class: 'num', text: '@' + me.username}),
        h('span', {class: 'me-tags'}, pill(me.role === 'admin' ? 'ok' : 'mute', me.role === 'admin' ? 'shield' : 'user', ROLE_NAME[me.role] || me.role),
          st.demo ? pill('sky', 'bell', '演示模式') : null))),
    h('div', {role: 'menu', 'aria-label': '我的账户', class: 'mi-list'}, items),
    st.demo ? h('p', {class: 'me-note', text: '演示模式会自动以演示管理员登录；退出后可以在登录页换成 staff 登录，看成员的视角。'}) : null);
  const shown = openPop(anchor, panel, {onKey: e => arrowNav(e, items)});
  if (shown) items[0].focus();
}

async function logout(button) {
  await busy(button, async () => {
    await api('POST', '/auth/logout');
    location.replace('/login');
  });
}

function passwordModal(returnTo) {
  const n = ++modalSeq;
  const field = (id, label, auto, hint) => {
    const input = h('input', {class: 'input', type: 'password', id: id + n, autocomplete: auto, maxlength: '128', 'aria-describedby': hint ? id + n + '-h' : null});
    return [input, h('div', {class: 'field'}, h('label', {for: input.id, text: label}), input, hint ? h('span', {class: 'hint', id: id + n + '-h', text: hint}) : null)];
  };
  const [oldIn, oldF] = field('pw-old', '原密码', 'current-password');
  const [newIn, newF] = field('pw-new', '新密码', 'new-password', '至少 8 位，不能和用户名一样。');
  const [againIn, againF] = field('pw-again', '再输入一次新密码', 'new-password');
  const form = h('form', {class: 'stack', style: 'gap:14px', novalidate: true, onsubmit: e => { e.preventDefault(); submit.click(); }}, oldF, newF, againF,
    h('button', {type: 'submit', hidden: true, tabindex: '-1', 'aria-hidden': 'true'}));
  const submit = btn('修改密码', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
    if (!oldIn.value) { formError(form, '请输入原密码。', oldIn); return; }
    if (newIn.value.length < 8) { formError(form, '新密码至少 8 位。', newIn); return; }
    if (newIn.value === oldIn.value) { formError(form, '新密码不能和原密码一样。', newIn); return; }
    if (newIn.value !== againIn.value) { formError(form, '两次输入的新密码不一样，请再输一次。', againIn); return; }
    try {
      await api('POST', '/auth/password', {old: oldIn.value, new: newIn.value});
    } catch (err) {
      const m = err.message;
      formError(form, m, /原密码/.test(m) ? oldIn : /密码/.test(m) && !/次数/.test(m) ? newIn : null);
      return;
    }
    closeModal();
    toast('密码已修改；其他设备上的登录已经退出');
  })});
  modal({title: '修改密码', icon: 'key', body: [h('p', {class: 'modal-p', style: 'margin-bottom:14px', text: '改好后，这个浏览器保持登录，别的设备需要用新密码重新登录。'}), form],
    actions: [btn('取消', {onclick: () => closeModal()}), submit], returnTo});
}

// ---- 顶栏按钮 ----

App.syncNow = button => busy(button, async () => {
  if (App.account === 'all') {
    // 「全部账号」只是安排每个号尽快各自同步（不在这里等），几秒后刷新就能看到结果
    const r = await api('POST', '/sync');
    const skipped = (r.failed || []).map(f => '「' + acctName(f.nickname) + '」' + f.error).join('；');
    if (r.queued) toast('已安排 ' + r.queued + ' 个号尽快同步' + (skipped ? '；' + skipped : ''), skipped ? 'info' : 'ok');
    else toast(skipped || '现在没有能同步的号', 'info');
  } else {
    await api('POST', '/accounts/' + App.account + '/sync');
    toast('同步好了');
  }
  await App.refresh();
  if (Shell.view && Shell.view.load) Shell.view.load();
});

/** 回复方式改完之后的提示尾巴：放进发送队列几条、撤回几条。 */
function modeMoved(r) {
  return (r && r.released ? '；待处理里 ' + r.released + ' 条 AI 拟好的回复已排进发送队列' : '')
    + (r && r.held ? '；已排好的 ' + r.held + ' 条回复改成等你确认' : '');
}

/** 「全部账号」时点回复方式（总开关）：名下的号全部改成它，单独设过的也改。先问服务器会变哪些号、
 *  待处理里有几条 AI 拟稿会排进发送队列，弹框说清楚再改。 */
async function switchAllModes(mode) {
  const label = MODE_LABEL[mode];
  await busy(null, async () => {
    const plan = await api('POST', '/mode', {mode, dry_run: true});
    const names = plan.changes.map(c => '「' + acctName(c.nickname) + '」');
    // 没有号要变（名下还没有号，或者都已经是它）就不问：只改默认，不会多发也不会撤回
    if (names.length) {
      const who = (names.length > 4 ? names.slice(0, 4).join('') + '等 ' + names.length + ' 个号' : names.join('')) + '会切到「' + label + '」，单独设过的号也一起改。';
      const send = mode === 'review'
        ? (plan.hold ? '已排好的 ' + plan.hold + ' 条回复会撤回，等你确认。' : '之后 AI 拟好的回复要你点了才发。')
        : (plan.release ? '待处理里 ' + plan.release + ' 条 AI 拟好的回复会排进发送队列，按发送节奏发出。' : '')
          + (mode === 'auto' ? 'AI 写好的回复不再等你确认。' : '') + '碰到关键词、拿不准的评论仍然转给你。';
      if (!(await confirmBox('全部账号切到「' + label + '」？', who + send, '切到' + label))) return;
    }
    const r = await api('POST', '/mode', {mode});
    const others = App.isAdmin() && App.accounts().some(x => x.owner_id !== App.state.me.id);
    toast((r.changed ? r.changed + ' 个号切到「' + label + '」' : '回复方式改成「' + label + '」') + modeMoved(r)
      + (others ? '。其他用户的号按他们自己的设置' : ''), others ? 'info' : 'ok');
    await App.refresh();
    reloadModeViews();
  });
}

/** 顶栏改了回复方式：正开着的设置页、号的设置页按新值重画（页面上别的没保存的改动留着）；
 *  正开着账号页就马上重读总览，卡片上的「回复方式」当场变，不等定时刷新。
 *  aid：只改了这一个号——只有这个号的设置页里没保存的「回复方式」以新值为准；不给＝全都改了。 */
function reloadModeViews(aid = null) {
  const v = Shell.view;
  if (!v) return;
  if (typeof v.reload === 'function') {
    const hit = aid == null || (Shell.viewName === 'account-settings' && v.aid === Number(aid));
    v.reload(hit ? ['reply.mode'] : []);
  } else if (Shell.viewName === 'accounts' && typeof v.load === 'function') {
    v.load(true);
  }
}

function bindTop() {
  $('#mode').addEventListener('click', async e => {
    const b = e.target.closest('button[data-mode]');
    if (!b || !App.state) return;
    const st = App.state, mode = b.dataset.mode, label = MODE_LABEL[mode], mix = modeMix(st);
    if (mode === mix.shown) return;
    const single = App.account !== 'all' ? App.acct(App.account) : null;
    if (!single && st.me) { await switchAllModes(mode); return; }
    if (mode === 'auto' && !(await confirmBox('切到「全自动」？', (single ? '「' + acctName(single.account.nickname) + '」切到全自动后，' : '') + 'AI 写好的回复会直接排进发送队列，按发送节奏发出，不再等你确认；待处理里 AI 拟好的回复也一起排进去。拿不准的评论仍然转给你。', '切到全自动'))) return;
    await busy(null, async () => {
      if (single) {
        const r = await api('PUT', '/accounts/' + single.account.id + '/settings', {overrides: {reply: {mode}}});
        toast('「' + acctName(single.account.nickname) + '」改成「' + label + '」（只改这个号）' + modeMoved(r));
      } else {
        const r = await api('PUT', '/settings', {reply: {mode}});         // 旧的单账号模式：没有使用者，也没有别的号
        toast('回复方式改成「' + label + '」' + modeMoved(r));
      }
      await App.refresh();
      reloadModeViews(single ? single.account.id : null);
    });
  });
  $('#pause').addEventListener('click', e => busy(e.currentTarget, async () => {
    const paused = !App.state.engine.paused;
    if (App.account === 'all') {
      await api('POST', '/pause', {paused});
      toast(paused ? '全部账号已暂停自动发送，同步和拟稿照常' : '全部账号已恢复自动发送');
    } else {
      await api('POST', '/accounts/' + App.account + '/pause', {paused});
      toast(paused ? '这个号已暂停自动发送，同步和拟稿照常' : '这个号已恢复自动发送');
    }
    await App.refresh();
  }));
  $('#sync').addEventListener('click', e => App.syncNow(e.currentTarget));
  // 「跳到主要内容」：地址栏的 # 是路由用的，不能真的跳到 #view，直接把焦点放过去
  $('.skip').addEventListener('click', e => { e.preventDefault(); $('#view').focus(); });
  $('#scope-btn').addEventListener('click', () => openScopeMenu());
  $('#me-btn').addEventListener('click', () => openMeMenu());
  $('#menu').addEventListener('click', () => {
    const open = $('#app').classList.toggle('nav-open');
    $('#menu').setAttribute('aria-expanded', String(open));
    if (open) { const first = $('#nav a'); if (first) first.focus(); }
  });
  $('#app').addEventListener('click', e => {
    if ($('#app').classList.contains('nav-open') && !e.target.closest('.side') && !e.target.closest('#menu')) {
      $('#app').classList.remove('nav-open');
      $('#menu').setAttribute('aria-expanded', 'false');
    }
  });
}

// ---- 添加账号：选平台 → 扫码 →（二次验证）→ 完成 ----

/** 每个平台用手机上的哪个 App 扫码。 */
const SCAN_APP = {channels: '微信', douyin: '抖音', kuaishou: '快手', xiaohongshu: '小红书', bilibili: '哔哩哔哩', heybox: '小黑盒', taobao: '淘宝'};
const scanApp = code => SCAN_APP[code] || PLATFORM_NAME(code);

App.addAccount = trigger => {
  const st = App.state;
  // 只列已开放的平台；还在接入的（快手、淘宝）先不显示
  const plats = ((st && st.platforms) || [{code: 'channels', name: '视频号', enabled: true}]).filter(p => p.enabled);
  const cards = plats.map((p, i) => h('button', {type: 'button', class: 'pf', 'data-focus': i === 0 ? '' : null,
      onclick: () => App.openScan({platform: p.code, back: true})},
    platformMark(p.code, 'lg'), h('span', {class: 'pf-b'}, h('b', {text: p.name}), h('span', {text: '用手机' + scanApp(p.code) + '扫码绑定'})),
    icon('chev', 'pf-go')));
  modal({title: '添加账号', icon: 'plus', wide: true, returnTo: trigger,
    body: [h('p', {class: 'modal-p', text: '选择要绑定的平台。绑定的号归你管理' + (App.isAdmin() ? '（管理员也能看到全部用户的号）' : '，别的成员看不到') + '。'}),
      h('div', {class: 'pf-grid'}, cards)],
    actions: [btn('关闭', {onclick: () => closeModal()})]});
};

const SCAN_TEXT = {
  starting: '正在准备二维码…',
  waiting: '用手机微信扫一扫，在手机上选好要绑定的视频号。',
  scanned: '已扫码，请在手机上点「确认登录」。',
  no_account: '这个微信下没有能登录的视频号。请换用视频号管理员的微信，点「换一张」重新扫码；手机上如果让你选视频号，选好后点「确认登录」。',
  verifying: '正在验证，请稍等…',
  expired: '二维码过期了。点「换一张」重新获取，不限次数。',
};
const scanWaiting = platform => (platform === 'channels' ? SCAN_TEXT.waiting : '打开手机上的' + scanApp(platform) + '，用「扫一扫」扫这个二维码。');

/** 扫码绑定（或给已有的号重新扫码）。opts: {platform, account, returnTo, back, operator}
 * operator：运营人替负责人重新扫码，只能更新这个号（扫到别的号不会绑定）。
 * 二维码会换（抖音约 60 秒换一张）：扫码状态里的 qr_version 变了就重新取图，图片网址带 ?v=版本号。 */
App.openScan = opts => {
  opts = opts || {};
  const target = opts.account || null;
  const platform = opts.platform || (target && target.platform) || 'channels';
  const pname = PLATFORM_NAME(platform), app = scanApp(platform);
  let loginId = null, timer = 0, alive = true, fails = 0, shownKey = '', done = false, qrVer = 0, reloads = 0;
  // 刚按了「换一张」：底部按钮会重画，新码出来后焦点放回新的「换一张」上（不然键盘焦点会跳到「换个平台」）
  let refocus = false, lastRefresh = null;
  // 换码或重新开始时加一：之前发出、还在路上的状态查询带回来的是旧状态，直接丢掉
  let pollGen = 0;
  const qr = h('div', {class: 'qr'});
  const state = h('p', {class: 'qr-state', role: 'status'});
  const stepsEl = h('ol', {class: 'qr-steps', 'aria-hidden': 'true'});
  const stage = h('div', {class: 'scan-stage'});
  const foot = h('div', {class: 'foot-slot'});
  const title = target ? '重新扫码：「' + acctName(target.nickname) + '」' : '扫码绑定' + pname;
  const hint = target ? '请用管理「' + acctName(target.nickname) + '」的' + app + '扫码。'
    + (opts.operator ? '扫到别的号不会绑定，也不会改动这个号。' : '扫到别的号会另外绑定，不会盖掉这个号。') : '';
  const box = modal({title, icon: 'qr', cls: 'scan', returnTo: opts.returnTo,
    body: [target ? h('p', {class: 'scan-hint', text: hint}) : null,
      stage, state, stepsEl],
    actions: [foot],
    onClose: () => { alive = false; clearTimeout(timer); }});

  const steps = verify => {
    const names = verify ? ['扫码', '手机上确认', '验证', '完成'] : ['扫码', '手机上确认', '完成'];
    return at => stepsEl.replaceChildren(...names.map((t, i) => h('li', {class: i < at ? 'is-done' : i === at ? 'on' : ''}, h('i', {text: i + 1}), t)));
  };
  let drawSteps = steps(false);
  const close = btn('关闭', {onclick: () => closeModal()});
  const backBtn = () => (opts.back ? btn('换个平台', {kind: 'ghost', icon: 'back', onclick: () => App.addAccount(opts.returnTo)}) : null);
  const mark = b => { b.setAttribute('data-focus', ''); return b; };
  const retry = label => mark(btn(label || '换一张', {kind: 'primary', icon: 'sync', onclick: () => start()}));
  // 扫码还没结束时「换一张」：同一次扫码换新二维码（start() 会拿回同一次扫码、同一张码）；已经结束了就重新开始
  const refreshQr = button => busy(button, async () => {
    refocus = true;
    if (!loginId) { start(); return; }
    clearTimeout(timer);
    pollGen++;
    let r;
    try {
      r = await api('POST', '/accounts/login/' + encodeURIComponent(loginId) + '/refresh');
    } catch (e) {
      if (alive) start();
      return;
    }
    if (!alive) return;
    shownKey = '';
    if (typeof r.qr_version === 'number') qrVer = r.qr_version;
    show(r);
    clearTimeout(timer);
    timer = setTimeout(pollLogin, 1200);
  });
  const refresh = primary => {
    const b = btn('换一张', {kind: primary ? 'primary' : '', icon: 'sync', onclick: () => refreshQr(b)});
    lastRefresh = b;
    return primary ? mark(b) : b;
  };
  const setFoot = (...buttons) => foot.replaceChildren(...buttons.filter(Boolean));
  const qrImage = () => {
    const img = h('img', {src: '/api/accounts/login/' + encodeURIComponent(loginId) + '/qr.png?v=' + qrVer + (reloads ? '&r=' + reloads : ''),
      alt: '绑定' + pname + '的二维码，用手机' + app + '扫一扫'});
    img.addEventListener('error', () => {
      if (!alive || !img.isConnected) return;
      // 图片没取到（网络抖了一下、二维码还没生成好）：说明一句，给「重新加载」，不用整个重来
      const again = btn('重新加载', {kind: 'sm', icon: 'sync', onclick: () => {
        if (!alive || !fail.isConnected) return;
        reloads++;
        fail.replaceWith(qrImage());
        modalFocus(box);
      }});
      const fail = h('div', {class: 'qr-fail', role: 'alert'}, h('p', {text: '二维码没加载出来'}), again);
      img.replaceWith(fail);
    });
    return img;
  };
  const showQr = (dim, overlay) => {
    // 还没放图、或者平台换了码（qr_version 变了）：重新取图
    if (loginId && (qr.dataset.v !== String(qrVer) || !qr.querySelector('img, .qr-fail'))) {
      qr.replaceChildren(qrImage());
      qr.dataset.v = String(qrVer);
    }
    qr.classList.toggle('is-dim', !!dim);
    const old = qr.querySelector('.qr-ov');
    if (old) old.remove();
    if (overlay) qr.append(h('span', {class: 'qr-ov'}, icon(overlay[0]), overlay[1]));
    if (!stage.contains(qr)) stage.replaceChildren(qr);
  };

  const verifyForm = st => {
    // 网站是明文 http：这里只收短信验证码（只能输口令的验证，登录器会直接以出错结束）
    const input = h('input', {class: 'input verify-in num', id: 'verify-in', type: 'text', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: '6', pattern: '[0-9]*', 'data-focus': '', 'aria-describedby': 'verify-h'});
    const form = h('form', {class: 'verify', novalidate: true, onsubmit: e => { e.preventDefault(); send(); }},
      h('div', {class: 'verify-h'}, tile('amber', 'phone'),
        h('div', {}, h('h3', {text: '平台要求短信验证'}),
          h('p', {id: 'verify-h', text: '验证码已经发到这个号绑定的手机上，输入 6 位数字。'}))),
      h('div', {class: 'field'}, h('label', {for: 'verify-in', text: '短信验证码'}), input));
    const submit = btn('提交验证码', {kind: 'primary', icon: 'check', onclick: () => send()});
    const send = () => busy(submit, async () => {
      const value = input.value.trim();
      if (!/^\d{6}$/.test(value)) { formError(form, '请输入短信里的 6 位数字验证码。', input); return; }
      let r;
      try {
        r = await api('POST', '/accounts/login/' + encodeURIComponent(loginId) + '/verify', {code: value});
      } catch (e) {
        formError(form, e.message, input);
        return;
      }
      shownKey = '';
      if (typeof r.qr_version === 'number') qrVer = r.qr_version;
      show(r);
      pollGen++;   // 提交前发出的状态查询带回来的是旧状态，丢掉
      if (alive && !done) { clearTimeout(timer); timer = setTimeout(pollLogin, 1200); }
    });
    stage.replaceChildren(form);
    if (st.error) formError(form, st.error, input);
    setFoot(close, submit);
    input.focus();
  };

  const show = st => {
    const s = st.state;
    // 等扫码、已扫码时二维码版本号也算在内（换码要重画）；输验证码时不算（不然输到一半被重画）
    const key = s + '|' + (st.error || '') + '|' + (st.verify_kind || '') + '|' + (s === 'waiting' || s === 'scanned' || s === 'no_account' ? (st.qr_version || 0) + (st.has_qr === false ? 'n' : '') : '');
    if (key === shownKey) return;
    shownKey = key;
    if (st.verify_kind && drawSteps.verify !== true) { drawSteps = steps(true); drawSteps.verify = true; }
    if (s === 'starting' || (s === 'waiting' && st.has_qr === false)) {
      stage.replaceChildren(qr);
      qr.classList.remove('is-dim');
      qr.replaceChildren(h('span', {class: 'qr-skel', 'aria-hidden': 'true'}));
      delete qr.dataset.v;
      state.textContent = SCAN_TEXT.starting;
      drawSteps(0);
      setFoot(backBtn(), close);
    } else if (s === 'waiting') {
      showQr(false);
      state.textContent = scanWaiting(platform);
      drawSteps(0);
      setFoot(backBtn(), refresh(false), close);
    } else if (s === 'scanned') {
      showQr(true, ['check', '已扫码']);
      state.textContent = SCAN_TEXT.scanned;
      drawSteps(1);
      setFoot(refresh(false), close);
    } else if (s === 'no_account') {
      // 扫码的微信下没有视频号（或手机上还没选号）：说清楚，换一张是主按钮；手机上选好号确认的话照样会成功
      showQr(true, ['alert', '没有视频号']);
      state.textContent = SCAN_TEXT.no_account;
      drawSteps(1);
      setFoot(backBtn(), close, refresh(true));
    } else if (s === 'verify_required') {
      state.textContent = '平台要求再验证一次，验证完就绑定好了。';
      drawSteps(2);
      verifyForm(st);
      return;
    } else if (s === 'verifying') {
      stage.replaceChildren(h('div', {class: 'scan-wait'}, h('span', {class: 'spin', 'aria-hidden': 'true'}), h('p', {text: SCAN_TEXT.verifying})));
      state.textContent = SCAN_TEXT.verifying;
      setFoot(close);
    } else if (s === 'ok') {
      done = true;
      const nick = acctName(st.nickname);
      stage.replaceChildren(h('div', {class: 'scan-done'}, h('span', {class: 'scan-ok', 'aria-hidden': 'true'}, icon('check')),
        h('h3', {text: target && target.id === st.account_id ? '「' + nick + '」重新登录好了' : '已绑定「' + nick + '」'}),
        h('p', {text: target && target.id === st.account_id ? '助手会先同步一次，再接着自动回复。'
          : '助手会先同步一次评论。新绑定的号先用「我确认后发」：AI 拟好的回复，要你点了才发。'}),
        st.note ? h('div', {class: 'callout callout--amber'}, icon('alert'), h('div', {}, h('b', {text: '扫到的是另一个号'}), h('p', {text: st.note}))) : null));
      state.textContent = (target ? '重新扫码成功：' : '绑定成功：') + nick;
      drawSteps(drawSteps.verify ? 3 : 2);
      const finish = mark(btn('完成', {kind: 'primary', onclick: () => closeModal()}));
      const settings = st.account_id ? h('a', {class: 'btn', href: '#/accounts/' + st.account_id + '/settings', onclick: () => closeModal()}, icon('sliders'), '设置这个号') : null;
      setFoot(settings, finish);
      finish.focus();
      App.refresh();
      return;
    } else if (s === 'expired') {
      showQr(true, ['clock', '已过期']);
      state.textContent = st.error || SCAN_TEXT.expired;
      setFoot(backBtn(), close, retry('换一张'));
    } else {
      // error：被拒绝（号已被别人绑定）只给「关闭」；其他错误可以换一张再试
      const refused = (st.error || '').includes(OWNED_HINT);
      stage.replaceChildren(h('div', {class: 'callout callout--rose scan-err', role: 'alert'}, icon('alert'),
        h('div', {}, h('b', {text: refused ? '这个号不能绑定' : '登录没有成功'}),
          refused && st.nickname ? h('p', {text: '你扫的是「' + st.nickname + '」。'}) : null,
          h('p', {text: st.error || '请重新扫码。'}))));
      state.textContent = refused ? '这个号已经被其他用户绑定。' : '登录没有成功。';
      const shut = refused ? mark(btn('关闭', {kind: 'primary', onclick: () => closeModal()})) : close;
      setFoot(refused ? null : backBtn(), shut, refused ? null : retry('重新扫码'));
      if (refused) { shut.focus(); return; }
    }
    if (refocus) {
      // 新码还没出来（准备中）：焦点先不挪，免得落到「换个平台」上被回车误按
      if (s === 'starting' || (s === 'waiting' && st.has_qr === false)) return;
      refocus = false;
      if (lastRefresh && lastRefresh.isConnected) { lastRefresh.focus(); return; }
    }
    modalFocus(box);
  };

  const pollLogin = async () => {
    if (!alive || !loginId) return;
    const gen = pollGen;
    let st;
    try {
      st = await api('GET', '/accounts/login/' + encodeURIComponent(loginId));
    } catch (e) {
      if (!alive || gen !== pollGen) return;
      if (e.status === 404) { show({state: 'error', error: e.message}); return; }
      fails++;
      state.textContent = '网络有点问题，正在重试…' + (fails > 2 ? '（' + e.message + '）' : '');
      if (fails >= 3) setFoot(close, btn('现在重试', {kind: 'primary', icon: 'sync', onclick: () => { fails = 0; clearTimeout(timer); pollLogin(); }}));
      timer = setTimeout(pollLogin, Math.min(10000, 1500 * fails));
      return;
    }
    if (!alive || gen !== pollGen) return;
    if (fails) { fails = 0; shownKey = ''; }
    if (typeof st.qr_version === 'number') qrVer = st.qr_version;
    show(st);
    if (['ok', 'expired', 'error'].includes(st.state)) return;
    timer = setTimeout(pollLogin, st.state === 'verify_required' ? 3000 : 1500);
  };

  const start = async () => {
    clearTimeout(timer);
    pollGen++;
    loginId = null;
    shownKey = '';
    done = false;
    qrVer = 0;
    reloads = 0;
    show({state: 'starting'});
    try {
      const body = {platform};
      if (target) body.account_id = target.id;
      loginId = (await api('POST', '/accounts/login', body)).login_id;
    } catch (e) {
      if (!alive) return;
      shownKey = 'start-error';
      stage.replaceChildren(h('div', {class: 'callout callout--rose scan-err', role: 'alert'}, icon('alert'), h('div', {}, h('b', {text: '没能开始扫码'}), h('p', {text: e.message}))));
      state.textContent = '没能开始扫码。';
      setFoot(backBtn(), close, retry('重试'));
      modalFocus(box);
      return;
    }
    pollLogin();
  };
  start();
};

// ---- 键盘 ----

function bindKeys() {
  document.addEventListener('keydown', e => {
    if (modalOpen || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === 'Escape' && $('#app').classList.contains('nav-open')) {
      $('#app').classList.remove('nav-open');
      $('#menu').setAttribute('aria-expanded', 'false');
      $('#menu').focus();
      return;
    }
    if (/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) return;
    if (e.key === '?') {
      e.preventDefault();
      const row = (k, t) => h('li', {style: 'display:flex;justify-content:space-between;padding:6px 0'}, h('span', {text: t}), h('span', {class: 'kbd', text: k}));
      modal({title: '快捷键', icon: 'keyboard', body: h('ul', {}, row('J / ↓', '下一条评论'), row('K / ↑', '上一条评论'), row('R', '开始写回复'),
        row('Ctrl + Enter', '发送回复'), row('/', '搜索评论'), row('Esc', '离开输入框 / 关闭弹窗'), row('?', '打开这个说明')),
        actions: [btn('知道了', {kind: 'primary', onclick: () => closeModal()})]});
    }
  });
}

// ---- 启动 ----

window.addEventListener('beforeunload', e => {
  if (Shell.view && Shell.view.dirty && Shell.view.dirty()) { e.preventDefault(); e.returnValue = ''; }
});

App.account = storedAccount();
initTheme();
bindTop();
bindKeys();
window.addEventListener('hashchange', onRoute);
// 状态和第一个页面的数据同时去读，不排队（页面真要读时从 prefetch 的结果里拿）
{
  const first = parseHash(), view = VIEWS[first.name];
  if (view && view.prefetch) view.prefetch(first.params).forEach(prefetch);
}
poll().then(() => onRoute());
setInterval(tick, 1000);
