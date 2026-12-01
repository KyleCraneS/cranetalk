/* 视频号评论助手 —— 总览和评论工作台。其余页面在 pages.js。 */
'use strict';

/** 页面之间共用的状态。app.js 会把 refresh / openScan / addAccount / syncNow / setParams 换成真正的实现。 */
const App = {
  state: null,
  offset: 0,
  postMap: null,
  account: 'all',           // 现在看哪个号：'all' 或账号 id（数字）。存在 localStorage
  now() { return Date.now() / 1000 + this.offset; },
  go(hash) { location.hash = hash; },
  refresh: async () => {},
  openScan: () => {},
  addAccount: () => {},
  syncNow: async () => {},
  setParams: () => {},
  /** 接口地址后面的查询参数，自动带上当前账号。 */
  q(params) { return query(Object.assign({}, params || {}, {account: this.account === 'all' ? '' : this.account})); },
  isAdmin() { return !!(this.state && this.state.me && this.state.me.role === 'admin'); },
  accounts() { return (this.state && this.state.accounts) || []; },
  /** 看得到、在运行的号里找一个；解绑的号找不到（返回 undefined）。 */
  acct(aid) { return this.accounts().find(x => x.account.id === Number(aid)); },
  /** 这个号现在能不能发回复；不能的话返回原因。 */
  blocked(aid) {
    const x = this.acct(aid);
    if (!x) return '这个账号已解绑，不能再发回复';
    if (x.account.managed_elsewhere) return '另一个程序正在管理这个号，这里不能发送';
    if (x.account.login_required) return '「' + acctName(x.account.nickname) + '」登录失效了，先重新扫码';
    return '';
  },
  postKey: p => p.account_id + ':' + p.export_id,
  async posts(force) {
    if (!this.postMap || force) {
      const data = await api('GET', '/posts' + this.q());
      this.postMap = new Map(data.items.map(p => [this.postKey(p), p]));
    }
    return this.postMap;
  },
};

const VIEWS = {};
const query = params => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== '') q.set(k, v);
  const text = q.toString();
  return text ? '?' + text : '';
};
/** 某条评论在评论页的地址。c 要有 account_id 和 id。 */
const commentLink = (c, tab) => '#/comments' + query({tab: tab || 'all', id: ckey(c)});
/** 「全部账号」时，每条数据旁边标上它是哪个号的。只看一个号时不标（顶栏已经写着了）。 */
const showAcct = () => App.account === 'all' && App.accounts().length !== 1;

function cardHead(tone, iconName, title, sub, extra) {
  return h('header', {class: 'card-h'}, tile(tone, iconName),
           h('div', {}, h('h2', {class: 'card-t', text: title}), sub ? h('p', {class: 'card-s', text: sub}) : null),
           extra ? h('div', {class: 'card-x'}, extra) : null);
}

function thumb(post, index) {
  const el = h('span', {class: 'th th-' + ((index || 0) % 3 + 1), 'aria-hidden': 'true'}, icon('playo'));
  const url = post && (post.cover || post.cover_url);
  if (url && /^https?:\/\//.test(url)) {
    const img = h('img', {src: url, alt: '', loading: 'lazy', referrerpolicy: 'no-referrer'});
    img.addEventListener('error', () => img.remove());
    el.append(img);
  }
  return el;
}

/** 抖音、小红书、快手、小黑盒评论的正文：表情码（[赞]、[偷笑R]、[cube_doge]）换成平台自己的表情小图（emoji.js 的 PLATFORM_EMOJI），
 *  其余照 showText（视频号、表里没有的码）。返回一串节点和文字，给 h() 当孩子。
 *  emotes：接口给的表情表（B站，{'[doge]': 图片地址}）；是有内容的普通对象时先用它（空表＝照 PLATFORM_EMOJI，抖音、小红书详情也会带空表），地址只认 i0–i2.hdslb.com 的 https。 */
function richText(text, aid, emotes) {
  const str = String(text || '');
  const own = emotes && typeof emotes === 'object' && !Array.isArray(emotes) && Object.keys(emotes).length ? emotes : null;
  const x = App.acct(aid);
  const table = own ? null : x && typeof PLATFORM_EMOJI !== 'undefined' ? PLATFORM_EMOJI[x.account.platform] : null;
  if (!table && !own) return [showText(str)];
  const out = [];
  let last = 0;
  // 小黑盒的码带组名（[cube_doge]、[grandemoji_做个好梦]），比别的平台的长，单独一个正则（有 table 时 x 一定在）
  const codes = own ? /\[[^\[\]]{1,20}\]/g
    : x.account.platform === 'heybox' ? /\[(?:cube|heygirl|grandemoji|bigemoji)_[^\[\]]{1,10}\]/g : /\[[^\[\]]{1,8}\]/g;
  for (const m of str.matchAll(codes)) {
    const found = own ? own[m[0]] : table.get(m[0]);
    const url = own ? (typeof found === 'string' && /^https:\/\/i[0-2]\.hdslb\.com\//.test(found) ? found : null) : found;
    if (!url) continue;
    if (m.index > last) out.push(showText(str.slice(last, m.index)));
    const img = h('img', {class: 'emo', src: url, alt: m[0], title: m[0], loading: 'lazy', referrerpolicy: 'no-referrer'});
    img.addEventListener('error', () => img.replaceWith(showText(img.alt)));
    out.push(img);
    last = m.index + m[0].length;
  }
  if (last < str.length) out.push(showText(str.slice(last)));
  return out;
}

/** 评论或楼中楼带不带图（接口给的 images：存在我们服务器上的；images_missing：平台给过、还没存到的张数）。 */
const hasImages = x => (Array.isArray(x.images) && x.images.length > 0) || Number(x.images_missing) > 0;

/** 评论或楼中楼下面的图片：点开新标签页看原图；还没存到的说一句去平台看。没有图就是 null。 */
function msgImages(x) {
  if (!hasImages(x)) return null;
  const urls = (Array.isArray(x.images) ? x.images : []).filter(u => typeof u === 'string' && u.startsWith('/api/'));
  const miss = Number(x.images_missing) || 0;
  return h('div', {class: 'msg-imgs'},
    urls.map(u => {
      const img = h('img', {src: u, alt: '评论里的图片', loading: 'lazy', referrerpolicy: 'no-referrer'});
      const link = h('a', {class: 'msg-img', href: u, target: '_blank', rel: 'noopener', title: '看原图'}, img);
      img.addEventListener('error', () => link.remove());
      return link;
    }),
    miss ? h('span', {class: 'msg-img-miss', text: (miss > 1 ? miss + ' 张图片' : '图片') + ' · 到平台查看'}) : null);
}

/** 作品的名字。没写描述的作品用发布日期来区分。 */
const postName = p => (p && p.title) || (p && (p.create_time || p.time) ? dayLabel(p.create_time || p.time, App.now()) + ' 发布的作品（无标题）' : '无标题的作品');

/** 一条动态（事件记录）用什么图标和颜色。 */
function eventLook(ev) {
  const m = ev.message;
  if (ev.level === 'error') return ['rose', 'alert'];
  if (ev.level === 'warn') return ['amber', 'alert'];
  if (m.startsWith('自动回复')) return ['jade', 'bot'];
  if (m.startsWith('手动回复')) return ['deep', 'edit'];
  if (m.includes('同步')) return ['sky', 'sync'];
  if (m.includes('规则')) return ['amber', 'tag'];
  if (m.includes('登录')) return ['slate', 'key'];
  if (m.includes('暂停')) return ['amber', 'pause'];
  if (m.includes('恢复')) return ['jade', 'check'];
  return ['slate', 'list'];
}

function splitEvent(message) {
  const i = message.indexOf('：');
  return i > 0 && i < 40 ? [message.slice(0, i), message.slice(i + 1)] : [message, ''];
}

/** 一条评论现在的处理情况，用一句话说给人听。 */
function reasonLine(c) {
  if (c.status === 'sent' && c.followup) return '粉丝又追问了';
  if (c.status === 'drafted') return c.edited ? '你改过，等你点发送' : 'AI 拟好了，等你确认';
  if (c.status === 'pending') return c.reason || 'AI 正在拟回复';
  if (c.status === 'approved') return '到点自动发出';
  if (c.status === 'sending') return '正在发送';
  return c.reason || '';
}

// =====================================================================
// 总览
// =====================================================================

VIEWS.overview = {
  title: '总览',
  /** 选了几天的统计：记在浏览器里，默认 14 天。 */
  storedDays() {
    let days = 0;
    try { days = Number(localStorage.getItem('sph-days')); } catch (e) { /* 读不到就用默认 */ }
    return [7, 14, 30].includes(days) ? days : 14;
  },
  /** 这一页要读的数据（总览只用「待你处理」前 5 条、「最近发出」前 4 条，所以只要这么多）。 */
  paths(days) {
    return ['/stats' + App.q({days}), '/posts' + App.q(), '/events' + App.q({limit: 8}),
      '/comments' + App.q({tab: 'todo', limit: 5}), '/comments' + App.q({tab: 'sent', limit: 4})];
  },
  prefetch() { return this.paths(this.storedDays()); },
  mount(root) {
    this.days = this.storedDays();
    this.data = null;
    this.cards = {};
    const grid = h('div', {class: 'grid'});
    for (const [key, tag] of [['hero', 'section'], ['todo', 'section'], ['kpis', 'section'], ['trend', 'section'], ['dest', 'section'],
                              ['heat', 'section'], ['run', 'section'], ['works', 'section'], ['feed', 'section']]) {
      const el = h(tag, {class: key === 'kpis' ? 'kpis' : 'card ' + key});
      if (key !== 'kpis') el.append(skeleton(4));
      this.cards[key] = el;
      grid.append(el);
    }
    root.append(grid);
    this.load();
    this.timer = setInterval(() => this.load(), 30000);
  },
  unmount() { clearInterval(this.timer); },

  async load() {
    try {
      const [stats, posts, events, todo, sent] = await Promise.all(this.paths(this.days).map(path => api('GET', path)));
      App.postMap = new Map(posts.items.map(p => [App.postKey(p), p]));
      this.data = {stats, posts: posts.items, events: events.items, todo: todo.items, sent: sent.items.slice(0, 4)};
      this.lastTodo = App.state ? App.state.summary.todo : null;
      this.renderAll();
    } catch (e) {
      if (!this.data) {
        this.cards.trend.replaceChildren(empty('alert', '数据没有读出来', e.message,
          btn('重试', {icon: 'sync', onclick: e2 => busy(e2.currentTarget, () => this.load())})));
      }
    }
  },

  refresh(state) {
    this.renderHero(state);
    this.renderRun(state);
    if (!this.data) return;
    this.renderKpis(state);
    if (this.lastTodo !== state.summary.todo) this.load();
  },

  renderAll() {
    const st = App.state;
    if (!st) return;
    this.renderHero(st);
    this.renderTodo(st);
    this.renderKpis(st);
    this.renderTrend();
    this.renderDest();
    this.renderHeat(st);
    this.renderRun(st);
    this.renderWorks();
    this.renderFeed();
  },

  // ---- 接下来 60 分钟 ----
  renderHero(st) {
    const el = this.cards.hero;
    const now = App.now();
    const queue = st.queue || [];
    if (!App.accounts().length && App.account === 'all') {
      // 第一次使用：还没有绑定任何号
      el.className = 'card hero hero--first';
      el.replaceChildren(cardHead('jade', 'users', '先绑定一个视频号', '绑定之后，这里会显示接下来要发出的回复'),
        h('div', {class: 'first-use'},
          h('ol', {class: 'first-steps'},
            h('li', {}, h('b', {text: '扫码绑定'}), h('span', {text: '用手机微信扫一下，选好要交给助手的视频号。'})),
            h('li', {}, h('b', {text: '助手同步评论'}), h('span', {text: '新评论进来后，AI 按你的人设拟好回复。'})),
            h('li', {}, h('b', {text: '按你的方式发出'}), h('span', {text: '先「我确认后发」，熟悉之后再改成自动。'}))),
          btn('添加账号', {kind: 'primary lg', icon: 'plus', onclick: e => App.addAccount(e.currentTarget)})));
      return;
    }
    const sub = queue.length ? queue.length + ' 条回复在排队，到点自动发出'
      : st.mode === 'review' ? '当前是「我确认后发」，回复要你点了才发' : '现在没有排队的回复';
    const parts = [cardHead('jade', 'send', '接下来 60 分钟', sub)];

    if (!queue.length) {
      const drafted = st.summary.status.drafted;
      const text = st.mode === 'review'
        ? 'AI 写好的回复会放进「待处理」，你看过点发送才会发出。'
        : st.mode === 'delay' ? '新评论进来后，AI 写好的回复会在这里倒数 ' + st.delay_minutes + ' 分钟再发，期间你可以改或撤回。'
          : '新评论进来后，AI 写好就会排进这里，按发送节奏依次发出。';
      parts.push(h('div', {class: 'hero-empty'}, tile('jade', 'clock'),
        h('div', {}, h('b', {text: drafted ? '有 ' + drafted + ' 条回复等你确认' : '现在没有排队的回复'}), h('p', {text})),
        drafted ? btn('去确认', {kind: 'primary sm', icon: 'check', onclick: () => App.go('#/comments?tab=todo')})
          : btn('立即同步', {kind: 'sm', icon: 'sync', onclick: e => App.syncNow(e.currentTarget)})));
      const sent = this.data ? this.data.sent : [];
      if (sent.length) {
        parts.push(h('div', {class: 'recent'}, h('h3', {}, icon('check'), '最近发出的回复'),
          h('ul', {}, sent.map(c => h('li', {}, h('a', {href: commentLink(c, 'sent')}, avatar(c.nickname, c.avatar, 'sm'),
            h('span', {style: 'min-width:0'}, h('span', {class: 'q', text: (c.nickname || '粉丝') + '：' + showText(c.content)}), h('span', {class: 'a', text: c.draft})),
            h('time', {text: c.sent_at ? ago(c.sent_at, now) : ''})))))));
      }
      el.className = 'card hero';
      el.replaceChildren(...parts);
      return;
    }

    const next = queue[0];
    const nextAcct = App.acct(next.account_id);
    const eng = nextAcct ? nextAcct.engine : st.engine;
    const loginGone = !!(nextAcct && nextAcct.account.login_required);
    const secs = (next.send_after || now) - now;
    const waitTotal = Math.max(60, (st.mode === 'delay' ? st.delay_minutes * 60 : 600));
    const stopped = eng.paused || loginGone;
    let kicker = '下一条', who = '后回复';
    if (next.sending) { kicker = '正在发送'; who = '正在回复'; }
    else if (loginGone) { kicker = '登录失效'; who = '重新扫码后回复'; }
    else if (eng.paused) { kicker = '已暂停'; who = '恢复后回复'; }
    else if (eng.blocked) { kicker = '暂时不发'; who = eng.blocked + '，之后回复'; }
    const timeEl = h('div', {class: 'next-time num' + (secs <= 0 || stopped ? ' is-now' : '')});
    if (next.sending) timeEl.textContent = '发送中';
    else if (stopped) timeEl.textContent = '暂停中';
    else if (secs <= 0) timeEl.textContent = '马上';
    else { timeEl.dataset.until = next.send_after; timeEl.dataset.fmt = 'clock'; timeEl.textContent = countdown(secs); }

    const clockCard = h('div', {class: 'next-clock'},
      h('span', {class: 'next-k'}, icon(stopped ? 'pause' : 'clock'), kicker), timeEl,
      h('div', {class: 'next-who'}, who, h('b', {text: next.nickname || '粉丝'})),
      waitRing(1 - Math.max(0, secs) / waitTotal, 'next-ring', 21, '等待进度', 'M31 17l-7.2 7.2M31 17l-4.6 12-2.6-4.8-4.8-2.6z'));

    const why = App.blocked(next.account_id);
    const msg = h('div', {class: 'next-msg'},
      h('div', {class: 'nm-from'}, avatar(next.nickname, '', 'sm'), h('b', {text: next.nickname || '粉丝'}),
        h('span', {text: next.post ? '评论了《' + next.post + '》' : '评论了你的作品'}),
        showAcct() ? acctTag(next.account_nickname, nextAcct && nextAcct.account.avatar) : null),
      h('p', {class: 'nm-q', text: showText(next.content)}),
      h('div', {class: 'nm-a'}, h('span', {class: 'nm-tag'}, icon('spark'), '要发出的回复'), h('p', {text: next.draft})),
      h('div', {class: 'nm-act'},
        btn('立即发送', {kind: 'primary sm', icon: 'send', disabled: next.sending || !!why, title: why || null,
          onclick: e => busy(e.currentTarget, async () => {
            try {
              await api('POST', cpath(next.account_id, next.id, '/send'), {text: next.draft});
            } catch (err) {
              // 已经有回复、平台读不到是谁回的：服务器已把这条转回「待处理」，说明原因、刷新，到评论里确认后再发
              if (err.data && err.data.confirm_kind === 'replies_unread') {
                toast('这条先没发，已转到「待处理」，到那里确认后再发：' + err.message, 'err');
                await App.refresh();
                return;
              }
              throw err;
            }
            toast('已回复 ' + (next.nickname || '粉丝'));
            await App.refresh();
          })}),
        h('a', {class: 'btn btn--sm', href: commentLink(next, 'queue')}, icon('edit'), '改一下'),
        btn('撤回这条', {kind: 'ghost sm', disabled: next.sending, title: '先不发，放回待处理等你确认',
          onclick: e => busy(e.currentTarget, async () => {
            await api('POST', cpath(next.account_id, next.id, '/hold'));
            toast('已撤回，放回待处理等你确认');
            await App.refresh();
          })})));

    // 60 分钟时间轴：按真实比例摆，挤在一起的分到上下三层
    const soon = queue.filter(q => q.send_after && q.send_after - now <= 3600);
    const later = queue.length - soon.length - queue.filter(q => !q.send_after).length;
    const lanes = [-99, -99, -99];
    const marks = soon.map((q, i) => {
      const left = Math.max(0.5, Math.min(97, (Math.max(0, q.send_after - now) / 3600) * 100));
      let lane = lanes.findIndex(x => left - x >= 15);
      if (lane < 0) lane = lanes.indexOf(Math.min(...lanes));
      lanes[lane] = left;
      const t = h('span', {class: 'num', 'data-until': q.send_after, 'data-fmt': 'clock', text: countdown(q.send_after - now)});
      return h('li', {class: 'tl-mark r' + (lane + 1) + (i === 0 ? ' is-next' : ''), style: 'left:' + left.toFixed(2) + '%'},
               h('a', {class: 'tl-flag', href: commentLink(q, 'queue'), title: (showAcct() ? '「' + acctName(q.account_nickname) + '」' : '') + (q.nickname || '粉丝') + '：' + q.draft}, avatar(q.nickname, '', 'xs'), q.nickname || '粉丝', t));
    });
    const lastLeft = soon.length ? Math.max(0, soon[soon.length - 1].send_after - now) / 36 : 0;
    const plot = h('ol', {class: 'tl-plot', 'aria-label': '未来 60 分钟内排队的回复'}, marks,
      later > 0 ? h('li', {class: 'tl-later', text: '另有 ' + later + ' 条在 60 分钟之后'})
        : lastLeft < 70 ? h('li', {class: 'tl-empty', 'aria-hidden': 'true'}, h('span', {text: soon.length ? Math.ceil(lastLeft * 0.6) + ' 分钟之后暂时没有排队' : '60 分钟内没有排队'})) : null,
      h('li', {class: 'tl-axis', 'aria-hidden': 'true', style: '--past:' + (soon.length ? Math.max(0.5, Math.min(97, (Math.max(0, soon[0].send_after - now) / 3600) * 100)) : 0) + '%'}, h('span', {class: 'tl-now'})));
    const ticks = h('div', {class: 'tl-ticks num', 'aria-hidden': 'true'},
      h('span', {class: 'tk', style: 'left:0'}, h('b', {text: '现在'}), clock(now)),
      [1, 2, 3, 4, 5].map(k => h('span', {class: 'tk', style: 'left:' + (k * 100 / 6).toFixed(3) + '%', text: k * 10 + ' 分'})),
      h('span', {class: 'tk'}, h('b', {text: '60 分钟后'}), clock(now + 3600)));

    el.className = 'card hero';
    el.replaceChildren(...parts, h('div', {class: 'next'}, clockCard, msg), h('div', {class: 'tl'}, plot, ticks));
  },

  // ---- 待你处理 ----
  renderTodo(st) {
    const el = this.cards.todo;
    const items = this.data.todo.slice(0, 5);
    const head = cardHead('amber', 'inbox', '待你处理', st.summary.todo ? st.summary.todo + ' 条评论等你来回' : '都处理完了',
                          h('a', {class: 'btn btn--sm', href: '#/comments?tab=todo'}, '去处理'));
    if (!items.length) {
      el.replaceChildren(head, !App.accounts().length && App.account === 'all'
        ? empty('inbox', '这里会放要你处理的评论', '绑定视频号之后，AI 拿不准的评论、拟好等你确认的回复，都会出现在这里。')
        : empty('check', '待处理清空了', '需要你判断的评论、AI 拟好等你确认的回复，都会出现在这里。'));
      return;
    }
    const tagged = showAcct();
    el.replaceChildren(head, h('ul', {class: 'todo-list'}, items.map(c => {
      const st2 = c.status === 'sent' && c.followup ? {label: '有追问', kind: 'sky', icon: 'chat'} : STATUS[c.status];
      return h('li', {}, h('a', {class: 'todo-row', href: commentLink(c, 'todo')},
        avatar(c.nickname, c.avatar),
        h('span', {class: 'todo-b'}, h('span', {class: 'todo-n'}, h('span', {text: c.nickname || '匿名'}), tagged ? acctTag(c.account_nickname) : null),
          h('span', {class: 'todo-q', text: showText(c.content)}),
          h('span', {class: 'todo-w'}, pill(st2.kind, st2.icon, st2.label), c.lead.length ? pill('lead', 'lead', '线索') : null,
            h('span', {class: 'clip', text: reasonLine(c)})))));
    })));
  },

  // ---- 指标 ----
  renderKpis(st) {
    const sm = st.summary, days = this.data.stats.days, today = days[days.length - 1], yday = days[days.length - 2];
    const kpi = (cls, tone, iconName, chart, value, small, label, subEl, href) =>
      h(href ? 'a' : 'article', {class: 'kpi' + (cls ? ' ' + cls : ''), href},
        h('div', {class: 'kpi-top'}, tile(tone, iconName), chart),
        h('div', {class: 'kpi-n'}, value, small ? h('small', {text: small}) : null),
        h('div', {class: 'kpi-l', text: label}), subEl);
    let delta = h('div', {class: 'kpi-s', text: '昨天没有新评论'});
    if (yday && yday.new && !today.new) delta = h('div', {class: 'kpi-s'}, '昨天 ', h('span', {class: 'num', text: yday.new}), ' 条');
    else if (yday && yday.new) {
      const pct = Math.round((today.new - yday.new) / yday.new * 100);
      delta = h('div', {class: 'kpi-s' + (pct >= 0 ? ' up' : '')}, pct >= 0 ? icon('up') : null, '较昨日 ', h('span', {class: 'num', text: (pct >= 0 ? '+' : '') + pct + '%'}));
    }
    const rates = days.map(d => (d.auto + d.manual ? d.auto / (d.auto + d.manual) * 100 : 0));
    const need = sm.status.flagged + sm.status.failed, confirm = sm.status.drafted + sm.status.pending;
    const pips = (list, total, cap) => {
      const out = [];
      const scale = total > cap ? cap / total : 1;
      for (const [cls, n] of list) for (let i = 0; i < Math.round(n * scale); i++) out.push(h('i', {class: cls}));
      return h('div', {class: 'kpi-c'}, h('span', {class: 'pips', role: 'img', 'aria-label': list.map(x => x[2] + ' ' + x[1] + ' 条').join('，')}, out.slice(0, cap)));
    };
    const median = this.data.stats.median_response_sec;
    const mins = median === null ? null : Math.max(1, Math.round(median / 60));
    const ref = st.mode === 'delay' ? st.delay_minutes : 30;
    const bullet = h('div', {class: 'kpi-c'}, h('span', {class: 'bullet', role: 'img', 'aria-label': '回复用时中位数 ' + (mins || 0) + ' 分钟'},
      h('i', {style: 'width:' + Math.min(100, (mins || 0) / (ref * 1.5) * 100).toFixed(1) + '%'}), h('u', {style: 'left:' + (100 / 1.5).toFixed(1) + '%'})));
    this.cards.kpis.replaceChildren(
      kpi('', 'coral', 'chat', sparkArea(days.map(d => d.new), '近 ' + days.length + ' 天每天的新评论数', 'coral'), fmtNum(today.new), '', '今日新评论', delta),
      kpi('', 'jade', 'check', miniBars(days, '近 ' + days.length + ' 天每天的自动回复和手动回复'), fmtNum(today.auto + today.manual), '', '今日已回复',
          h('div', {class: 'kpi-s'}, h('span', {}, '自动 ', h('span', {class: 'num', text: today.auto})), h('span', {}, '手动 ', h('span', {class: 'num', text: today.manual})))),
      kpi('', 'jade', 'bot', sparkArea(rates, '每天回复里自动回复的占比', 'jade'), sm.coverage === null ? '—' : Math.round(sm.coverage * 100), sm.coverage === null ? '' : '%', '自动回复率',
          h('div', {class: 'kpi-s', text: '近 7 天，AI 直接回掉的比例'})),
      kpi('kpi--amber', 'amber', 'inbox', pips([['pa', need, '需人工'], ['pj', confirm, '待确认'], ['ps', sm.followup, '有追问']], sm.todo, 10), fmtNum(sm.todo), '', '待你处理',
          h('div', {class: 'kpi-s'}, h('span', {}, '需人工 ', h('span', {class: 'num', text: need})), h('span', {}, '待确认 ', h('span', {class: 'num', text: confirm}))), '#/comments?tab=todo'),
      kpi('kpi--violet', 'violet', 'lead', pips([['pv', sm.leads_today, '今天的线索'], ['pl', Math.max(0, Math.min(8, sm.leads_open) - sm.leads_today), '还没跟进的']], 8, 8), fmtNum(sm.leads_today), '', '今日新线索',
          h('div', {class: 'kpi-s'}, h('span', {class: 'num', text: sm.leads_open}), ' 条还没跟进'), '#/leads'),
      kpi('', 'sky', 'timer', bullet, mins === null ? '—' : mins, mins === null ? '' : '分钟', '回复用时中位数',
          h('div', {class: 'kpi-s', text: st.mode === 'delay' ? '竖线是设定的 ' + st.delay_minutes + ' 分钟等待' : '从评论出现到回复发出'})));
  },

  // ---- 趋势 ----
  renderTrend() {
    const days = this.data.stats.days, today = days[days.length - 1];
    const seg = h('div', {class: 'seg seg-days', role: 'radiogroup', 'aria-label': '时间范围'},
      [7, 14, 30].map(n => h('button', {type: 'button', role: 'radio', 'aria-checked': String(n === this.days), text: n + ' 天',
        onclick: () => { this.days = n; try { localStorage.setItem('sph-days', n); } catch (e) { /* 不记也行 */ } this.load(); }})));
    const legend = h('ul', {class: 'lg', 'aria-label': '图例，数字是今天的'},
      h('li', {class: 'lg-k', text: '今天'}),
      h('li', {}, h('i', {class: 'sw sw-line', style: 'background:var(--c-new)'}), '新评论 ', h('b', {text: today.new})),
      h('li', {}, h('i', {class: 'sw', style: 'background:var(--c-auto)'}), '自动回复 ', h('b', {text: today.auto})),
      h('li', {}, h('i', {class: 'sw', style: 'background:var(--c-manual)'}), '手动回复 ', h('b', {text: today.manual})));
    this.cards.trend.replaceChildren(cardHead('coral', 'bars', '近 ' + days.length + ' 天趋势', '每天来了多少评论、回了多少', [legend, seg]), trendChart(days));
  },

  // ---- 评论去向 ----
  renderDest() {
    const o = this.data.stats.outcome;
    const rows = [['自动回复', o.auto, 'var(--c-auto)'], ['手动回复', o.manual, 'var(--c-manual)'], ['还等着人', o.need, 'var(--c-human)'],
                  ['已忽略', o.skipped, 'var(--c-ignored)'], ['等待发送', o.waiting, 'var(--c-wait)']];
    const pct = v => (o.total ? Math.round(v / o.total * 100) : 0) + '%';
    this.cards.dest.replaceChildren(
      cardHead('violet', 'pie', '评论去向', '近 7 天来的评论，现在都怎么样了'),
      donut(rows.map(r => ({value: r[1], color: r[2]})), o.total, '条评论', '近 7 天 ' + o.total + ' 条评论的处理结果'),
      h('ul', {class: 'dest-l'}, rows.map(r => h('li', {}, h('i', {class: 'sw', style: 'background:' + r[2]}), h('span', {text: r[0]}),
        h('b', {text: fmtNum(r[1])}), h('span', {class: 'pct num', text: pct(r[1])})))));
  },

  // ---- 活跃时段 ----
  renderHeat(st) {
    const hours = this.data.stats.hours, max = Math.max(1, ...hours);
    const nowHour = new Date(App.now() * 1000).getHours();
    const level = v => (v ? Math.max(1, Math.min(5, Math.ceil(v / max * 5))) : 0);
    const cells = h('ol', {class: 'h24 heat-cells', 'aria-label': '0 点到 23 点每小时的评论数'},
      hours.map((v, i) => h('li', {class: 'hc h' + level(v) + (i === nowHour ? ' is-now' : ''), title: i + ' 点：' + v + ' 条', text: v})));
    const hrs = h('div', {class: 'h24 heat-hrs', 'aria-hidden': 'true'}, hours.map((v, i) => h('span', {text: i % 3 === 0 || i === 23 ? i : ''})));
    const ranked = hours.map((v, i) => [v, i]).sort((a, b) => b[0] - a[0]).filter(x => x[0] > 0).slice(0, 2);
    const foot = h('div', {class: 'heat-f'},
      ranked.map(([v, i], k) => h('div', {class: 'hf'}, h('span', {class: 'hf-k', text: (k ? '其次 ' : '最多 ') + i + ' 点'}), h('span', {class: 'hf-v'}, fmtNum(v), h('small', {text: '条'})))));
    this.cards.heat.replaceChildren(
      cardHead('coral', 'pulse', '评论活跃时段', '近 ' + this.data.stats.days.length + ' 天，评论都落在哪几个钟点',
        h('div', {class: 'scale', 'aria-hidden': 'true'}, h('span', {text: '少'}), [1, 2, 3, 4, 5].map(k => h('i', {style: 'background:var(--heat-' + k + ')'})), h('span', {text: '多'}))),
      h('div', {class: 'h24 heat-now', 'aria-hidden': 'true', style: '--now-col:' + (nowHour + 1)}, h('span', {}, '现在')),
      cells, hrs, foot);
  },

  // ---- 运行状态 ----
  renderRun(st) {
    const el = this.cards.run, sm = st.summary, lim = st.limits, eng = st.engine, now = App.now();
    const single = st.account;
    const loginGone = single ? single.login_required : eng.accounts > 0 && eng.login_required >= eng.accounts;
    let line = '一切正常，发送量在上限以内';
    if (!single && !eng.accounts) line = '还没有绑定账号';
    else if (loginGone) line = '登录失效，自动回复已停止';
    else if (!single && eng.login_required) line = eng.login_required + ' 个号登录失效，其余照常运行';
    else if (single && single.managed_elsewhere) line = '另一个程序在管理这个号，这里不同步、不发送';
    else if (eng.paused) line = single ? '自动发送已暂停' : '全部账号的自动发送已暂停';
    else if (eng.last_error) line = '最近一次同步有问题，看顶部提示';
    else if (eng.blocked) line = '暂时不发：' + eng.blocked;
    const syncText = loginGone ? '扫码后' : !single && !eng.accounts ? '绑定后' : eng.syncing ? '正在同步' : eng.next_sync_at > now ? inWords(eng.next_sync_at - now) : '马上';
    const quota = (label, used, cap) => h('div', {class: 'quota'},
      h('div', {class: 'quota-h'}, h('span', {text: label}), h('span', {}, h('b', {text: used}), ' / 上限 ', h('span', {class: 'num', text: cap}))),
      meter(used / Math.max(1, cap) * 100, label + ' ' + used + ' 条，上限 ' + cap + ' 条'));
    el.replaceChildren(
      cardHead('slate', 'shield', '运行状态', line),
      h('div', {class: 'run-model'}, tile('jade', 'bot'),
        h('div', {}, h('div', {class: 'run-k', text: 'AI 模型'}), h('div', {class: 'run-v clip', text: st.ai.configured ? st.ai.model : '还没配置'})),
        st.ai.configured ? h('span', {class: 'pill p-ok has-dot'}, h('i', {class: 'dotok'}), '已配置') : pill('human', 'alert', '用快捷回复')),
      h('div', {class: 'run-q'}, quota('24 小时已发', sm.sent_24h, lim.per_day), quota('本小时已发', sm.sent_hour, lim.per_hour)),
      h('div', {class: 'run-2'},
        h('div', {}, h('div', {class: 'run-k', text: '两条之间隔'}), h('div', {class: 'run-v num', text: (lim.min_delay_sec || 0) + '–' + (lim.max_delay_sec || 0) + ' 秒'})),
        h('div', {}, h('div', {class: 'run-k', text: '下次同步'}), h('div', {class: 'run-v' + (loginGone ? ' is-off' : ''), text: syncText}))));
  },

  // ---- 作品表现 ----
  renderWorks() {
    const posts = this.data.posts.slice().sort((a, b) => b.read_count - a.read_count).slice(0, 5);
    const head = cardHead('sky', 'video', '作品表现', '按播放量排，点一行只看那条作品的评论', h('a', {class: 'btn btn--ghost btn--sm', href: '#/posts'}, '全部作品'));
    if (!posts.length) {
      this.cards.works.replaceChildren(head, empty('video', '还没有同步到作品', '登录视频号之后，最近发布的作品会出现在这里。'));
      return;
    }
    this.cards.works.replaceChildren(head, h('table', {class: 'wt'},
      h('colgroup', {}, h('col'), h('col', {class: 'c-n'}), h('col', {class: 'c-s'}), h('col', {class: 'c-s'}), h('col', {class: 'c-r'})),
      h('thead', {}, h('tr', {}, ['作品', '播放', '赞', '评论', '已回复'].map(t => h('th', {scope: 'col', text: t})))),
      h('tbody', {}, posts.map((p, i) => h('tr', {tabindex: '0', title: '只看这条作品的评论',
        onclick: () => App.go('#/comments' + query({tab: 'all', post: p.export_id})),
        onkeydown: e => { if (e.key === 'Enter') App.go('#/comments' + query({tab: 'all', post: p.export_id})); }},
        h('td', {}, h('div', {class: 'wk'}, thumb(p, i), h('span', {style: 'min-width:0'}, h('span', {class: 'wk-t', style: 'display:block', text: postName(p)}),
          showAcct() ? acctTag(p.account_nickname) : null))),
        h('td', {text: fmtNum(p.read_count)}), h('td', {text: fmtNum(p.like_count)}), h('td', {text: fmtNum(p.comment_count)}),
        h('td', {}, p.seen_comments ? h('div', {class: 'wr'}, h('span', {}, h('b', {text: p.replied}), ' ', h('em', {text: '/ ' + p.seen_comments})),
          meter(p.replied / Math.max(1, p.seen_comments) * 100, p.seen_comments + ' 条评论里已回复 ' + p.replied + ' 条'))
          : h('div', {class: 'wr'}, h('span', {class: 'none', text: '还没有评论'}))))))));
  },

  // ---- 动态 ----
  renderFeed() {
    const items = this.data.events.slice(0, 6);
    const head = cardHead('jade', 'list', '动态', '助手刚刚做了什么', h('a', {class: 'btn btn--ghost btn--sm', href: '#/log'}, '全部记录'));
    if (!items.length) {
      this.cards.feed.replaceChildren(head, empty('list', '还没有记录', '同步、发送、登录这些动作都会记在这里。'));
      return;
    }
    const now = App.now();
    const tagged = showAcct();
    this.cards.feed.replaceChildren(head, h('ol', {class: 'feed-l'}, items.map(ev => {
      const [tone, ic] = eventLook(ev);
      const [title, detail] = splitEvent(ev.message);
      return h('li', {}, h('time', {class: 'num', text: fmtTime(ev.ts, now), title: fullDate(ev.ts) + ' ' + clock(ev.ts)}), tile(tone, ic, 'f-ic'),
               h('div', {}, h('p', {class: 'f-t', text: title, title: ev.message}),
                 detail || (tagged && ev.account_nickname) ? h('p', {class: 'f-d'}, tagged && ev.account_nickname ? acctTag(ev.account_nickname) : null, detail ? showText(detail) : '') : null));
    })));
  },
};

// =====================================================================
// 评论工作台
// =====================================================================

const TABS = [
  ['todo', '待处理', 'n-amber'], ['queue', '等待发送', 'n-sky'], ['sent', '已回复', 'n-jade'], ['leads', '线索', 'n-violet'],
  ['followup', '有追问', 'n-sky'], ['skipped', '已忽略', ''], ['all', '全部', ''],
];
const REWRITES = [['short', '更简短'], ['warm', '更热情'], ['alt', '换个说法']];

function tabCount(tab, sm) {
  const st = sm.status;
  return {todo: sm.todo, queue: st.approved + st.sending, sent: st.sent, leads: sm.leads, followup: sm.followup, skipped: st.skipped,
          all: Object.values(st).reduce((a, b) => a + b, 0)}[tab];
}

VIEWS.comments = {
  title: '评论',
  fit: true,
  prefetch(params) {
    return ['/comments' + App.q({tab: params.tab || 'todo', q: params.q || '', post: params.post || ''})];
  },
  mount(root, params) {
    this.p = {tab: params.tab || 'todo', q: params.q || '', post: params.post || '', id: params.id || ''};
    this.reveal = !!params.id;        // 窄屏时：从别处点进某一条评论，直接打开对话；否则先看列表
    this.items = [];
    this.total = 0;
    this.seq = 0;
    this.detail = null;
    this.picking = false;
    this.picked = new Set();
    this.lastSig = '';
    this.list = h('section', {class: 'pane list', 'aria-label': '评论列表'});
    this.conv = h('section', {class: 'pane conv', 'aria-label': '评论和回复'});
    this.ctx = h('aside', {class: 'pane ctx', 'aria-label': '背景信息'});
    this.panes = h('div', {class: 'panes'}, this.list, this.conv, this.ctx);
    root.append(this.panes);
    this.buildList();
    this.loadList(true);
    this.onKey = e => this.key(e);
    document.addEventListener('keydown', this.onKey);
  },
  unmount() {
    this.autosave();
    document.removeEventListener('keydown', this.onKey);
  },
  update(params) {
    const next = {tab: params.tab || 'todo', q: params.q || '', post: params.post || '', id: params.id || ''};
    const listChanged = next.tab !== this.p.tab || next.q !== this.p.q || next.post !== this.p.post;
    this.p = next;
    if (next.id) this.reveal = true;
    if (listChanged) { this.buildList(); this.loadList(true); }
    else if (next.id && next.id !== this.selKey()) this.select(next.id);
  },
  /** 现在选中的那一条（账号:评论）。 */
  selKey() { return this.detail ? ckey(this.detail) : ''; },

  // ---- 列表 ----
  buildList() {
    const sm = App.state ? App.state.summary : null;
    this.tabsEl = h('div', {class: 'tabs', role: 'tablist', 'aria-label': '按状态筛选'});
    this.searchEl = h('input', {type: 'search', placeholder: '搜昵称或评论内容', 'aria-label': '搜索评论', value: this.p.q,
      oninput: () => { clearTimeout(this.searchTimer); this.searchTimer = setTimeout(() => this.setList({q: this.searchEl.value.trim()}), 260); }});
    this.toolsEl = h('div', {class: 'list-tools'}, h('label', {class: 'search'}, icon('search'), this.searchEl));
    this.postEl = h('div');
    this.metaEl = h('div', {class: 'list-meta'});
    this.rowsEl = h('ul', {class: 'rows', role: 'listbox', 'aria-label': '评论'});
    this.batchEl = h('div', {class: 'batch', hidden: true});
    this.list.replaceChildren(this.tabsEl, this.toolsEl, this.postEl, this.metaEl, this.rowsEl, this.batchEl);
    this.renderTabs(sm);
    this.renderTools(sm);
    this.renderPostFilter();
  },
  renderTabs(sm) {
    if (!sm) return;
    this.tabsEl.replaceChildren(...TABS.filter(([k]) => k !== 'followup' || sm.followup || this.p.tab === 'followup').map(([key, label, tone]) => {
      const n = tabCount(key, sm);
      return h('button', {type: 'button', class: 'tab', role: 'tab', 'aria-selected': String(key === this.p.tab),
                          onclick: () => this.setList({tab: key})},
               label, n && key !== 'all' && key !== 'skipped' ? h('b', {class: tone, text: n > 999 ? '999+' : n}) : null);
    }));
  },
  renderTools(sm) {
    const drafted = sm ? sm.status.drafted : 0;
    const keep = this.toolsEl.firstChild;
    const extra = [];
    if (drafted > 0 && ['todo', 'all'].includes(this.p.tab) && !this.picking) {
      extra.push(btn('全部确认', {kind: 'tint', icon: 'send', count: drafted, title: '把待确认的回复全部排进发送队列', onclick: e => this.approveAll(e.currentTarget, drafted)}));
    }
    const pick = iconBtn(this.picking ? 'x' : 'picks', this.picking ? '退出多选' : '多选', () => this.togglePick());
    pick.setAttribute('aria-pressed', String(this.picking));
    extra.push(pick);
    this.toolsEl.replaceChildren(keep, h('div', {class: 'list-acts'}, extra));
  },
  renderPostFilter() {
    if (!this.p.post) { this.postEl.replaceChildren(); return; }
    const show = title => this.postEl.replaceChildren(h('div', {class: 'post-filter'}, icon('video'), h('span', {text: '只看《' + (title || '这条作品') + '》'}),
      h('button', {type: 'button', 'aria-label': '取消作品筛选', onclick: () => this.setList({post: ''})}, icon('x'))));
    show('');
    App.posts().then(map => {
      const p = [...map.values()].find(x => x.export_id === this.p.post);
      if (p && this.p.post === p.export_id) show(postName(p));
    }).catch(() => {});
  },
  setList(change) {
    this.autosave();
    Object.assign(this.p, change, {id: ''});
    App.setParams({tab: this.p.tab, q: this.p.q, post: this.p.post});
    if ('tab' in change || 'post' in change) { this.picked.clear(); }
    this.buildList();
    this.loadList(true);
  },

  async loadList(selectFirst) {
    const seq = ++this.seq;
    if (!this.items.length) this.rowsEl.replaceChildren(h('li', {}, skeleton(6)));
    let data;
    try {
      data = await api('GET', '/comments' + App.q({tab: this.p.tab, q: this.p.q, post: this.p.post}));
    } catch (e) {
      if (seq === this.seq) {
        this.rowsEl.replaceChildren(h('li', {}, empty('alert', '评论没有读出来', e.message,
          btn('重试', {icon: 'sync', onclick: () => this.loadList(true)}))));
      }
      return;
    }
    if (seq !== this.seq) return;            // 用户已经切到别的筛选了
    this.items = data.items;
    this.total = data.total;
    this.renderRows();
    const want = this.p.id || this.selKey();
    if (want && (this.items.some(c => ckey(c) === want) || this.p.id)) {
      if (this.selKey() !== want || selectFirst) this.select(want, true);
    } else if (this.items.length && (selectFirst || !this.detail)) {
      this.select(ckey(this.items[0]), true);
    } else if (!this.items.length) {
      this.detail = null;
      this.renderEmptyDetail();
    }
  },

  renderRows() {
    const now = App.now();
    this.metaEl.replaceChildren(h('span', {text: '共 ' + fmtNum(this.total) + ' 条' + (this.p.q ? '，搜「' + this.p.q + '」' : '')}),
      h('span', {class: 'grow'}), ...(this.total > this.items.length ? [h('span', {text: '只列出最新 ' + this.items.length + ' 条'})] : []));
    this.rowsEl.classList.toggle('is-picking', this.picking);
    if (!this.items.length) {
      const msg = {todo: ['待处理清空了', '需要你判断的评论、等你确认的回复都会出现在这里。'], queue: ['没有等待发送的回复', '「延迟自动发」或「全自动」模式下，排好时间的回复在这里。'],
                   leads: ['还没有线索', '留了手机号、微信，或者问价格、问怎么买的评论会自动标成线索。'], followup: ['没有追问', '你回过之后粉丝又说话的评论会出现在这里。']}[this.p.tab]
        || ['这里还没有评论', this.p.q ? '换个关键词试试。' : '同步之后，新评论会出现在这里。'];
      const none = !App.accounts().length && App.account === 'all' && !this.p.q;
      this.rowsEl.replaceChildren(h('li', {}, none
        ? empty('users', '还没有绑定账号', '绑定一个视频号之后，它的新评论会出现在这里。', btn('添加账号', {kind: 'primary', icon: 'plus', onclick: e => App.addAccount(e.currentTarget)}))
        : empty(this.p.tab === 'todo' ? 'check' : 'chat', msg[0], msg[1])));
      return;
    }
    this.tagged = showAcct();
    this.rowsEl.replaceChildren(...this.items.map(c => h('li', {}, this.row(c, now))));
    this.renderBatch();
  },

  row(c, now) {
    const key = ckey(c);
    const sel = this.selKey() === key;
    const picked = this.picked.has(key);
    const st = c.status === 'sent' && c.followup ? {label: '有追问', kind: 'sky', icon: 'chat'} : STATUS[c.status];
    let third;
    const reply = text => [icon('reply'), h('span', {class: 'row-r', text: showText(text)})];
    if (c.status === 'approved') {
      third = [...reply(c.draft), c.send_after ? h('span', {class: 'row-x x-wait'}, h('span', {class: 'num', 'data-until': c.send_after, 'data-fmt': 'clock', text: countdown(c.send_after - now)}), ' 后发')
        : h('span', {class: 'row-x x-wait', text: '马上发'})];
    } else if (c.status === 'sent') {
      third = [...reply(c.draft), h('span', {class: 'row-x x-src', text: c.sent_by === 'auto' ? (c.rule_id ? '规则' : '自动') : c.sent_by === 'confirmed' ? '确认' : '手动'})];
    } else if (c.status === 'drafted' || c.status === 'sending') {
      third = [...reply(c.draft), h('span', {class: 'row-x x-wait', text: c.status === 'sending' ? '发送中' : (c.edited ? '已改' : '待确认')})];
    } else if (c.status === 'flagged') {
      third = [h('span', {class: 'row-r', text: '等你来回复'}), h('span', {class: 'row-x x-human clip', text: c.reason})];
    } else {
      third = [h('span', {class: 'row-r', text: reasonLine(c)})];
    }
    const el = h('button', {type: 'button', class: 'row' + (sel ? ' is-sel' : '') + (picked ? ' is-picked' : ''), role: 'option',
                            'aria-selected': String(this.picking ? picked : sel), dataset: {id: key},
                            onclick: () => (this.picking ? this.togglePicked(key) : this.select(key))},
      this.picking ? h('input', {type: 'checkbox', class: 'check', checked: picked, tabindex: '-1', 'aria-hidden': 'true', onclick: e => e.stopPropagation(), onchange: () => this.togglePicked(key)}) : null,
      avatar(c.nickname, c.avatar),
      h('span', {class: 'row-b'},
        h('span', {class: 'row-1'}, h('b', {class: 'clip', text: c.nickname || '匿名'}),
          this.tagged ? acctTag(c.account_nickname) : null,
          h('time', {class: 'num', text: fmtTime(c.created_at, now)}),
          c.lead.length ? h('i', {class: 'lead-dot', title: '线索'}) : null, pill(st.kind, st.icon, st.label)),
        h('span', {class: 'row-2'}, richText(c.content, c.account_id)),
        h('span', {class: 'row-3'}, third)));
    return el;
  },

  // ---- 多选 ----
  togglePick() {
    this.picking = !this.picking;
    this.picked.clear();
    this.renderTools(App.state && App.state.summary);
    this.renderRows();
  },
  togglePicked(key) {
    if (this.picked.has(key)) this.picked.delete(key); else this.picked.add(key);
    const row = this.rowsEl.querySelector('[data-id="' + CSS.escape(key) + '"]');
    if (row) {
      const on = this.picked.has(key);
      row.classList.toggle('is-picked', on);
      row.setAttribute('aria-selected', String(on));
      const cb = row.querySelector('.check');
      if (cb) cb.checked = on;
    }
    this.renderBatch();
  },
  renderBatch() {
    this.rowsEl.setAttribute('aria-multiselectable', String(this.picking));
    if (!this.picking) { this.batchEl.hidden = true; return; }
    this.batchEl.hidden = false;
    const n = this.picked.size;
    const run = (action, label) => btn(label, {kind: 'sm' + (action === 'approve' ? ' primary' : ''), disabled: !n, onclick: e => busy(e.currentTarget, async () => {
      if (action === 'skip' && !(await confirmBox('忽略选中的 ' + n + ' 条评论？', '忽略之后不会再自动回复它们。以后想回，可以在「已忽略」里找到再发。', '忽略'))) return;
      const ids = [...this.picked].map(splitKey).filter(Boolean).map(k => ({account_id: k.aid, comment_id: k.cid}));
      const r = await api('POST', '/comments/batch', {ids, action});
      toast(label + '：成功 ' + r.done + ' 条' + (r.failed ? '，' + r.failed + ' 条状态不对没有处理' : ''), r.failed ? 'info' : 'ok');
      this.picked.clear();
      await App.refresh();
      this.loadList();
    })});
    this.batchEl.replaceChildren(h('span', {role: 'status'}, '已选 ', h('b', {text: n}), ' 条'), h('span', {class: 'grow'}),
      h('button', {type: 'button', class: 'link', text: '全选', onclick: () => { this.items.forEach(c => this.picked.add(ckey(c))); this.renderRows(); }}),
      run('hold', '撤回等确认'), run('skip', '忽略'), run('approve', '排进发送队列'));
  },
  async approveAll(button, n) {
    const lim = App.state.limits;
    if (!(await confirmBox('把 ' + n + ' 条回复排进发送队列？', '它们会按发送节奏依次发出：每条间隔 ' + lim.min_delay_sec + '–' + lim.max_delay_sec + ' 秒，每小时最多 ' + lim.per_hour + ' 条。发出前在「等待发送」里还能改或撤回。', '全部确认'))) return;
    await busy(button, async () => {
      // 「全部确认」按账号逐个做：只看一个号时只做这个号
      const ids = App.account === 'all'
        ? App.accounts().filter(x => x.summary.status.drafted > 0).map(x => x.account.id) : [App.account];
      let count = 0;
      for (const aid of ids) count += (await api('POST', '/accounts/' + aid + '/comments/approve-all')).count;
      toast('已排进发送队列 ' + count + ' 条');
      await App.refresh();
      this.loadList();
    });
  },

  // ---- 定时刷新 ----
  refresh(state) {
    this.renderTabs(state.summary);
    if (!this.picking) this.renderTools(state.summary);
    const sig = JSON.stringify([state.summary.status, state.summary.followup, state.queue.map(q => q.account_id + ':' + q.id + q.send_after)]);
    if (sig !== this.lastSig) {
      const first = !this.lastSig;
      this.lastSig = sig;
      if (!first) this.loadList(false).then(() => this.refreshDetail());
    }
  },
  async refreshDetail() {
    if (!this.detail || this.dirty || this.busyDetail) return;
    const key = this.selKey();
    const row = this.items.find(c => ckey(c) === key);
    if (row && row.status === this.detail.status && row.followup === this.detail.followup && row.draft === this.detail.draft) return;
    try {
      const d = await api('GET', cpath(this.detail.account_id, this.detail.id));
      if (this.detail && ckey(d) === this.selKey() && !this.dirty) { this.detail = d; this.renderDetail(); }
    } catch (e) { /* 下次再试 */ }
  },

  // ---- 选中一条 ----
  async select(key, quiet) {
    const where = splitKey(key);
    if (!where) return;
    if (this.detail && this.selKey() !== key) this.autosave();
    this.p.id = key;
    App.setParams({tab: this.p.tab, q: this.p.q, post: this.p.post, id: key});
    if (!this.picking) {
      this.rowsEl.querySelectorAll('.row').forEach(r => { const on = r.dataset.id === key; r.classList.toggle('is-sel', on); r.setAttribute('aria-selected', String(on)); });
    }
    const row = this.rowsEl.querySelector('[data-id="' + CSS.escape(key) + '"]');
    if (row && !quiet) row.scrollIntoView({block: 'nearest'});
    if (!quiet || this.reveal) this.panes.classList.add('show-conv');
    this.reveal = false;
    const seq = ++this.detailSeq || (this.detailSeq = 1);
    if (!this.detail) this.conv.replaceChildren(h('div', {class: 'thread'}, skeleton(5)));
    try {
      const [d] = await Promise.all([api('GET', cpath(where.aid, where.cid)), App.posts().catch(() => null)]);
      if (seq !== this.detailSeq) return;
      this.detail = d;
      this.dirty = false;
      this.renderDetail();
    } catch (e) {
      if (seq === this.detailSeq) this.conv.replaceChildren(empty('alert', '这条评论没有读出来', e.message));
    }
  },
  move(step) {
    if (!this.items.length) return;
    const key = this.selKey();
    const i = this.items.findIndex(c => ckey(c) === key);
    const next = this.items[Math.max(0, Math.min(this.items.length - 1, (i < 0 ? 0 : i + step)))];
    if (next) this.select(ckey(next));
  },
  /** 处理完一条之后跳到下一条（列表会刷新，这条可能已经不在当前筛选里了）。 */
  async advance(doneKey) {
    const i = this.items.findIndex(c => ckey(c) === doneKey);
    await this.loadList(false);
    const stillThere = this.items.some(c => ckey(c) === doneKey);
    if (stillThere) { this.select(doneKey, true); return; }
    const next = this.items[Math.min(Math.max(0, i), this.items.length - 1)];
    if (next) this.select(ckey(next)); else { this.detail = null; this.renderEmptyDetail(); }
  },

  renderEmptyDetail() {
    const tab = this.p.tab;
    const action = tab === 'todo' && App.accounts().length ? h('div', {class: 'nm-act'},
      btn('立即同步', {kind: 'primary', icon: 'sync', onclick: e => App.syncNow(e.currentTarget).then(() => this.loadList(true))}),
      btn('看全部评论', {onclick: () => this.setList({tab: 'all'})})) : null;
    this.conv.replaceChildren(empty(tab === 'todo' ? 'check' : 'chat', tab === 'todo' ? '这会儿没有要你处理的' : '这里还没有评论',
      tab === 'todo' ? 'AI 拿不准的评论、拟好等你确认的回复，都会出现在左边。' : '换个筛选，或者同步一下看看。', action));
    this.ctx.replaceChildren();
  },

  // ---- 对话 ----
  renderDetail() {
    const d = this.detail, now = App.now();
    const post = d.post;
    const head = h('header', {class: 'conv-h'},
      iconBtn('back', '回到列表', () => this.panes.classList.remove('show-conv'), 'icon-btn--sm conv-back'),
      thumb(post, 0),
      h('div', {}, h('h2', {class: 'conv-t', text: postName(post)}),
        h('p', {class: 'conv-m'}, showAcct() ? acctTag(d.account_nickname, (App.acct(d.account_id) || {account: {}}).account.avatar) : null,
          post.time ? h('span', {text: fullDate(post.time) + ' 发布'}) : null, post.reads ? h('span', {}, h('span', {class: 'num', text: fmtNum(post.reads)}), ' 次播放') : null)),
      h('div', {class: 'conv-nav'}, iconBtn('chev-up', '上一条（K）', () => this.move(-1), 'icon-btn--sm'), iconBtn('chev', '下一条（J）', () => this.move(1), 'icon-btn--sm')));

    const day = sameDay(d.created_at, now) ? '今天' : sameDay(d.created_at, now - 86400) ? '昨天' : fullDate(d.created_at);
    const thread = h('div', {class: 'thread'}, h('span', {class: 'day', text: day}),
      h('article', {class: 'msg'}, avatar(d.nickname, d.avatar, 'lg'),
        h('div', {}, h('div', {class: 'msg-h'}, h('b', {text: d.nickname || '匿名'}), h('time', {class: 'num', text: clock(d.created_at)}), h('span', {text: '评论了这条视频'}),
            d.ip_location ? h('span', {text: 'IP属地：' + d.ip_location}) : null,
            d.like_count ? h('span', {class: 'like'}, icon('heart'), d.like_count) : null),
          d.content || !hasImages(d) ? h('p', {class: 'bubble'}, richText(d.content, d.account_id, d.emotes)) : null, msgImages(d))),
      d.replies.map(r => h('article', {class: 'msg msg--sub' + (r.is_self ? ' msg--self' : '')}, avatar(r.nickname, r.avatar, 'sm'),
        h('div', {}, h('div', {class: 'msg-h'}, h('b', {text: r.is_self ? '你' : (r.nickname || '粉丝')}), h('time', {class: 'num', text: fmtTime(r.created_at, now)}),
            r.is_self ? h('span', {class: 'tag' + (d.status === 'sent' && d.sent_by === 'auto' && r.content === d.draft ? ' tag--auto' : ''),
              text: d.status === 'sent' && r.content === d.draft ? (d.sent_by === 'auto' ? '自动回复' : '从平台回复') : '号主'}) : h('span', {text: '粉丝的回复'}),
            r.ip_location ? h('span', {text: 'IP属地：' + r.ip_location}) : null),
          r.content || !hasImages(r) ? h('p', {class: 'bubble'}, richText(r.content, d.account_id, r.emotes)) : null, msgImages(r)))),
      // 刚发出的回复要等下次同步才会出现在微信的对话串里，先按我们记下的内容显示
      d.status === 'sent' && d.draft && !d.replies.some(r => r.is_self && r.content === d.draft)
        ? h('article', {class: 'msg msg--sub msg--self'}, avatar('你', '', 'sm'),
            h('div', {}, h('div', {class: 'msg-h'}, h('b', {text: '你'}), d.sent_at ? h('time', {class: 'num', text: fmtTime(d.sent_at, now)}) : null,
                h('span', {class: 'tag' + (d.sent_by === 'auto' ? ' tag--auto' : ''), text: d.sent_by === 'auto' ? '自动回复' : '从平台回复'})),
              h('p', {class: 'bubble', text: showText(d.draft)})))
        : null,
      this.sysNote(d));
    this.conv.replaceChildren(head, h('div', {class: 'conv-in'}, thread, d.status === 'sent' ? this.doneCard(d) : this.composer(d)));
    requestAnimationFrame(() => { thread.scrollTop = thread.scrollHeight; });
    this.renderCtx();
  },
  sysNote(d) {
    const text = {drafted: 'AI 已经拟好回复，放在下面等你过目', approved: 'AI 拟好的回复到点会自动发出，发出前都能改',
                  flagged: '这条 AI 不会自动回，需要你来判断', pending: 'AI 正在写回复，你也可以直接自己写',
                  failed: '上次发送出了问题，看下面的说明', skipped: '这条已经忽略，不会自动回复', sending: '正在发给微信…'}[d.status];
    return text ? h('p', {class: 'sys'}, icon('spark'), text) : null;
  },

  doneCard(d) {
    const box = h('div', {class: 'composer is-flat'},
      h('div', {class: 'done-card'}, tile('jade', 'check'),
        h('div', {}, h('b', {text: '已回复'}), h('p', {text: d.sent_by === 'confirmed' ? '在平台上确认已回复' + (d.sent_at ? '，' + fmtTime(d.sent_at, App.now()) + ' 确认' : '')
          : (d.sent_by === 'auto' ? '自动回复' : '手动回复') + (d.sent_at ? '，' + fmtTime(d.sent_at, App.now()) + ' 发出' : '')}))));
    if (d.followup) {
      box.append(h('div', {class: 'callout callout--sky', style: 'margin-top:14px'}, icon('chat'),
        h('div', {}, h('b', {text: '粉丝又追问了'}), h('p', {text: '这一版还不能在平台里回追问，请到微信「视频号助手」里回复；回完点「标为已处理」，就不再提醒。'}),
          btn('标为已处理', {kind: 'sm', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
            this.detail = await api('POST', cpath(d.account_id, d.id, '/ack'));
            toast('已标为处理过');
            this.renderDetail();
            await App.refresh();
          })}))));
    }
    return box;
  },

  composer(d) {
    const st = App.state, ai = st.ai.configured, now = App.now();
    const maxChars = st.max_chars || 60;
    const locked = d.status === 'sending';
    const status = this.statusBlock(d, now);
    const text = h('textarea', {class: 'cp-text', 'aria-label': '回复内容', placeholder: d.status === 'flagged' || !d.draft ? '写下你的回复…' : '', disabled: locked});
    text.value = d.draft || '';
    const count = h('span', {class: 'cp-count'});
    const updateCount = () => {
      const n = Array.from(text.value.trim()).length;
      count.textContent = n + ' 字';
      count.classList.toggle('is-over', n > 500);
    };
    updateCount();
    text.addEventListener('input', () => {
      updateCount();
      this.dirty = true;
      this.autoGrow(text);
      if ((d.status === 'approved' || d.status === 'pending') && !this.holding) this.holdOnEdit(d);
    });
    text.addEventListener('keydown', e => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); this.send(sendBtn); }
    });
    text.addEventListener('blur', () => this.autosave());
    this.textEl = text;
    requestAnimationFrame(() => this.autoGrow(text));

    const quickBtn = btn('插入快捷回复', {kind: 'ghost sm', icon: 'bolt', disabled: locked, onclick: e => this.quickMenu(e.currentTarget)});
    const box = h('div', {class: 'cp-box'}, text, h('div', {class: 'cp-box-f'}, quickBtn, count, h('span', {class: 'cp-to', text: '回复给 ' + (d.nickname || '粉丝')})));

    const tell = h('input', {type: 'text', placeholder: ai ? '告诉 AI 怎么改，比如：提一下下周会出续集' : '没配置 AI，不能改写', 'aria-label': '告诉 AI 怎么改', disabled: !ai || locked, maxlength: '200',
      onkeydown: e => { if (e.key === 'Enter' && tell.value.trim()) { e.preventDefault(); this.rewrite(tell.value.trim()); } }});
    const aiRow = h('div', {class: 'cp-ai'}, h('span', {class: 'cp-ai-l'}, icon('spark'), d.draft ? '让 AI 改' : '让 AI 写'),
      (d.draft ? REWRITES : [['', '写一版']]).map(([key, label]) => h('button', {type: 'button', class: 'chip-btn', disabled: !ai || locked, text: label, onclick: () => this.rewrite(key)})),
      h('label', {class: 'tell'}, tell, h('button', {type: 'button', 'aria-label': '按这句话重写', disabled: !ai || locked, onclick: () => tell.value.trim() && this.rewrite(tell.value.trim())}, icon('send'))));

    const why = App.blocked(d.account_id);
    const sendBtn = btn('立即发送', {kind: 'primary', icon: 'send', disabled: locked || !!why,
                                   title: why || '马上发出（Ctrl + Enter）', onclick: e => this.send(e.currentTarget)});
    const acts = h('div', {class: 'cp-act'},
      d.status !== 'skipped' ? btn('忽略', {kind: 'ghost', disabled: locked, onclick: e => this.skip(e.currentTarget)}) : null,
      btn('存为关键词规则', {icon: 'tag', disabled: locked, onclick: () => this.saveRule()}),
      h('span', {class: 'grow'}), h('span', {class: 'kbd', text: 'Ctrl + Enter'}), sendBtn);
    const form = h('form', {class: 'composer' + (d.rewriting ? ' is-busy' : ''), 'aria-label': '回复 ' + (d.nickname || '粉丝'), onsubmit: e => e.preventDefault()},
      status, box, aiRow, acts);
    this.composerEl = form;
    this.statusEl = status;
    return form;
  },

  statusBlock(d, now) {
    const ac = App.acct(d.account_id);
    const eng = ac ? ac.engine : App.state.engine;
    const why = App.blocked(d.account_id);
    // 状态块的按钮（一个也好、几个也好）放进说明文字下面的 .st-act 一行：按钮之间、和说明文字之间都隔 8px
    const icoBlock = (tone, ic, title, text, extra) => h('div', {class: 'cp-status is-' + tone}, tile(tone === 'slate' ? 'slate' : tone, ic, 'st-ic'),
      h('div', {}, h('b', {text: title}), h('p', {text}), (Array.isArray(extra) ? extra.length : extra) ? h('div', {class: 'st-act'}, extra) : null));
    const rescan = ac && needsScan(ac) && !ac.account.managed_elsewhere
      ? btn('重新扫码', {kind: 'sm', icon: 'qr', onclick: e => App.openScan({account: ac.account, returnTo: e.currentTarget, operator: ac.role === 'operator'})}) : null;
    const app = this.appName(d);
    const markBtn = btn('标成已回复', {kind: 'sm', icon: 'check', onclick: e => this.markSent(e.currentTarget)});
    if (why && d.status !== 'sent' && d.status !== 'sending') {
      // 「标成已回复」不碰平台、不用登录：登录失效、别的程序在管这个号时也照样给
      return icoBlock('rose', 'key', d.status === 'approved' ? '暂时发不出去' : '现在发不出去', why + '。回复可以先写好，会自动存下来。',
        d.can_mark_sent ? [rescan, markBtn].filter(Boolean) : rescan);
    }
    if (d.status === 'approved') {
      if (eng.paused) return icoBlock('amber', 'pause', '自动发送已暂停', '恢复自动发送后按顺序发出；你也可以现在就点「立即发送」。');
      if (eng.blocked) return icoBlock('amber', 'clock', '暂时不发：' + eng.blocked, '时间到了会按顺序发出；你也可以现在就发。');
      const secs = (d.send_after || now) - now;
      const total = (ac ? ac.mode : App.state.mode) === 'delay' ? App.state.delay_minutes * 60 : 600;
      const left = h('span', {class: 'num', 'data-until': d.send_after || now, 'data-fmt': 'words', text: inWords(secs)});
      return h('div', {class: 'cp-status'}, waitRing(1 - Math.max(0, secs) / Math.max(60, total), 'cp-ring', 19, '等待进度', 'M22 15.5V22l4 2.6'),
        h('p', {}, h('b', {}, secs > 0 ? [left, '自动发出。'] : '马上发出。'), '你一改动内容，它就会停下来等你点发送。'));
    }
    if (d.status === 'drafted') return icoBlock('jade', 'edit', d.edited ? '你改过这条回复' : 'AI 拟好了，等你确认', d.edited ? '确认没问题就点「立即发送」。' : '看一眼，没问题就点「立即发送」；也可以先改再发。');
    if (d.status === 'pending') return icoBlock('slate', 'spark', 'AI 正在拟回复', d.reason ? d.reason + '。也可以直接自己写。' : '稍等片刻；你也可以直接自己写，写了 AI 就不会盖掉。');
    if (d.status === 'flagged') return icoBlock('amber', 'alert', '需要你来回', d.reason || 'AI 判断这条需要人工处理。');
    if (d.status === 'sending') return icoBlock('sky', 'send', '正在发送…', '发出后这里会显示结果。');
    if (d.status === 'skipped' && d.replied_elsewhere) return icoBlock('slate', 'x', '已忽略：已在别处回复', '号主已经在' + app + '里回过这条评论，不用再回。');
    if (d.status === 'skipped' && d.maybe_sent) return icoBlock('slate', 'x', '已忽略' + (d.reason ? '：' + d.reason : ''), '这条以前点过发送，' + app + '里可能已经有这条回复了。先到' + app + ' App 里看：看到了就点「标成已回复」。', [markBtn]);
    if (d.status === 'skipped') return icoBlock('slate', 'x', '已忽略' + (d.reason ? '：' + d.reason : ''), '想回的话，写好直接点「立即发送」。');
    if (d.status === 'failed') {
      const check = btn('立即同步核对', {kind: 'sm', icon: 'sync', onclick: e => busy(e.currentTarget, async () => {
        await api('POST', '/accounts/' + d.account_id + '/sync'); await App.refresh(); toast('核对完了'); this.select(ckey(d), true);
      })});
      const extra = d.needs_confirm ? (d.can_check !== false ? [check, markBtn] : [markBtn]) : null;
      return icoBlock('rose', 'alert', d.needs_confirm ? '上次发送的结果还没确认' : '上次没发出去', d.reason, extra);
    }
    return h('div');
  },

  autoGrow(el) {
    el.style.height = 'auto';
    el.style.height = Math.min(200, Math.max(68, el.scrollHeight)) + 'px';
  },

  async holdOnEdit(d) {
    this.holding = true;
    try {
      const fresh = await api('POST', cpath(d.account_id, d.id, '/hold'));
      if (this.detail && ckey(this.detail) === ckey(d)) {
        this.detail.status = fresh.status;
        this.detail.send_after = null;
        const block = this.statusBlock(Object.assign({}, this.detail, {edited: true}), App.now());
        block.querySelector('b').textContent = '已停下，等你点发送';
        block.querySelector('p').textContent = '改好之后点「立即发送」，不会再自动发出。';
        this.statusEl.replaceWith(block);
        this.statusEl = block;
        App.refresh();
      }
    } catch (e) {
      toast(e.message, 'err');
    } finally {
      this.holding = false;
    }
  },

  autosave() {
    const d = this.detail, el = this.textEl;
    if (!d || !el || !this.dirty || !el.isConnected) return;
    const text = el.value.trim();
    if (text === (d.draft || '').trim() || ['sent', 'sending'].includes(d.status)) { this.dirty = false; return; }
    this.dirty = false;
    d.draft = text;
    api('POST', cpath(d.account_id, d.id, '/draft'), {text}).then(fresh => {
      if (this.detail && ckey(this.detail) === ckey(fresh)) Object.assign(this.detail, {status: fresh.status, draft: fresh.draft, edited: fresh.edited});
      const row = this.items.find(c => ckey(c) === ckey(fresh));
      if (row) Object.assign(row, {status: fresh.status, draft: fresh.draft, edited: fresh.edited});
    }).catch(e => toast('改动没存上：' + e.message, 'err'));
  },

  // 这条评论所在平台的 App 名（和扫码框用同一个 scanApp）
  appName(d) {
    return scanApp(((App.acct(d.account_id) || {}).account || {}).platform || 'channels');
  },

  async markSent(button) {
    const d = this.detail;
    const app = this.appName(d);
    if (!(await confirmBox('在' + app + '里看到这条回复了？', '标成已回复以后，这条不会再发，也改不回来。只有你在' + app + '里亲眼看到号主回了这条评论，再点确定。', '看到了，标成已回复', true))) return;
    this.dirty = false;
    await busy(button, async () => {
      await api('POST', cpath(d.account_id, d.id, '/mark-sent'));
      toast('已标成已回复，不会再发');
      await App.refresh();
      await this.advance(ckey(d));
    });
  },

  async send(button, confirmed, repliesChecked) {
    const d = this.detail;
    if (!d || !this.textEl) return;
    const text = this.textEl.value.trim();
    if (!text) { toast('先写回复内容', 'err'); this.textEl.focus(); return; }
    if (Array.from(text).length > 500) { toast('回复太长，最多 500 个字', 'err'); return; }
    if (d.confirm_kind && !confirmed) {
      const app = this.appName(d);
      const platform = ((App.acct(d.account_id) || {}).account || {}).platform || 'channels';
      const ok = d.confirm_kind === 'replied_elsewhere'
        ? await confirmBox('号主已经回过这条，还要再回一条吗？',
          // 只有视频号没有发送前复查：哪个平台以后加上或去掉复查，这里要跟着改
          platform === 'channels'
            ? '号主已经在' + app + '里回过这条评论。再发就是这个号在这条评论下的第二条回复。'
            : '号主已经在' + app + '里回过这条评论。点了以后发送前还会再查一次：号主那条还在就不发，删掉了才会发出去。', '还要再回', true)
        // 手动忽略但点过发送（maybe_sent）一律请人到 App 里看；结果未确认的按能不能同步核对分两段
        : await confirmBox('确定要再发一次吗？', d.confirm_kind !== 'maybe_sent' && d.can_check !== false
          ? '上次发送的结果没有确认，' + app + '那边可能已经有这条回复了。' + '建议先点「立即同步核对」' + '；确定没有发出去再重发。'
          : '上次发送的结果没有确认，' + app + '里可能已经有这条回复了。请先到' + app + ' App 里看这条评论下面有没有这条回复' + '：看到了就点「标成已回复」；确定没有发出去再重发。', '我确定，再发一次', true);
      if (!ok) return;
      confirmed = true;
    }
    this.busyDetail = true;
    try {
      await busy(button, async () => {
        try {
          await api('POST', cpath(d.account_id, d.id, '/send'), {text, confirm: !!confirmed, confirm_kind: confirmed ? (d.confirm_kind || '') : '', confirm_replied: !!repliesChecked});
        } catch (e) {
          if (e.data && e.data.confirm_kind === 'replies_unread' && !repliesChecked) {
            // 已经有回复、平台读不到是谁回的：请使用者先到平台里看过，号主没回过才发
            this.busyDetail = false;
            if (!(await confirmBox('读不到已有的回复，确定要发吗？', e.message, '号主没回过，发送', true))) {
              await App.refresh(); this.select(ckey(d), true);      // 服务器已把这条转回人工：显示新状态
              return;
            }
            return this.send(button, confirmed, true);
          }
          // 没确认过就按回来的种类问；确认过、但后端说种类变了（例如等锁时同步把它关成已在别处回复），按新种类再问一次
          if (e.data && e.data.needs_confirm && e.data.confirm_kind !== 'replies_unread' && (!confirmed || e.data.confirm_kind !== d.confirm_kind)) { this.busyDetail = false; d.confirm_kind = e.data.confirm_kind || 'unconfirmed'; return this.send(button, false, repliesChecked); }
          throw e;
        }
        this.dirty = false;
        toast('已回复 ' + (d.nickname || '粉丝') + (showAcct() ? '（「' + acctName(d.account_nickname) + '」）' : ''));
        await App.refresh();
        await this.advance(ckey(d));
      });
    } finally {
      this.busyDetail = false;
    }
  },

  async skip(button) {
    const d = this.detail;
    this.dirty = false;
    await busy(button, async () => {
      await api('POST', cpath(d.account_id, d.id, '/skip'));
      toast('已忽略，可以在「已忽略」里找回');
      await App.refresh();
      await this.advance(ckey(d));
    });
  },

  async rewrite(instruction) {
    const d = this.detail;
    if (!d) return;
    this.autosave();
    this.composerEl.classList.add('is-busy');
    this.busyDetail = true;
    try {
      this.detail = await api('POST', cpath(d.account_id, d.id, '/regenerate'), {instruction});
      this.dirty = false;
      toast(instruction ? 'AI 改好了，看看合不合适' : 'AI 写好了');
      this.renderDetail();
      App.refresh();
    } catch (e) {
      toast(e.message, 'err');
      if (this.composerEl) this.composerEl.classList.remove('is-busy');
    } finally {
      this.busyDetail = false;
    }
  },

  async quickMenu(anchor) {
    const close = () => { menu.remove(); document.removeEventListener('mousedown', outside, true); document.removeEventListener('keydown', esc, true); };
    const outside = e => { if (!menu.contains(e.target) && e.target !== anchor) close(); };
    const esc = e => { if (e.key === 'Escape') { e.stopPropagation(); close(); anchor.focus(); } };
    const menu = h('div', {class: 'qmenu', role: 'listbox', 'aria-label': '快捷回复'}, h('p', {class: 'muted', text: '正在读取…'}));
    const r = anchor.getBoundingClientRect();
    const host = this.conv.getBoundingClientRect();
    menu.style.left = (r.left - host.left) + 'px';
    menu.style.bottom = (host.bottom - r.top + 6) + 'px';
    this.conv.append(menu);
    document.addEventListener('mousedown', outside, true);
    document.addEventListener('keydown', esc, true);
    try {
      const data = await api('GET', '/accounts/' + this.detail.account_id + '/quick-replies');
      if (!data.items.length) { menu.replaceChildren(h('p', {class: 'muted'}, '这个号还没有快捷回复。到「话术」页添加常用的回复。')); return; }
      menu.replaceChildren(...data.items.map(q => h('button', {type: 'button', role: 'option', text: q.text, onclick: () => {
        const el = this.textEl, start = el.selectionStart, end = el.selectionEnd;
        el.value = el.value.trim() && start !== undefined ? el.value.slice(0, start) + q.text + el.value.slice(end) : q.text;
        el.dispatchEvent(new Event('input'));
        close();
        el.focus();
      }})));
      menu.querySelector('button').focus();
    } catch (e) {
      menu.replaceChildren(h('p', {class: 'muted', text: e.message}));
    }
  },

  saveRule() {
    const d = this.detail;
    openRuleEditor({keywords: [], answers: [this.textEl ? this.textEl.value.trim() : ''], mode: 'exact'}, null,
      '以后「' + acctName(d.account_nickname) + '」的评论里出现这些关键词，就按这条回复来回。', null, d.account_id);
  },

  // ---- 右栏 ----
  renderCtx() {
    const d = this.detail, now = App.now(), fan = d.fan;
    const sections = [];
    const leadChips = d.lead.map(k => pill('lead', 'lead', LEAD[k] || k));
    sections.push(h('section', {class: 'cx'}, h('h3', {class: 'cx-t'}, icon('user'), '粉丝'),
      h('div', {class: 'fan'}, avatar(d.nickname, d.avatar, 'lg'),
        h('div', {}, h('div', {class: 'fan-n', text: d.nickname || '匿名'}), h('div', {class: 'fan-k', text: fan.count > 1 ? '来评论过 ' + fan.count + ' 次' : '第一次来评论'}))),
      h('div', {class: 'fan-s'},
        h('div', {}, h('b', {}, fan.count, h('small', {text: '次'})), h('span', {text: '评论过'})),
        h('div', {}, h('b', {}, !fan.last_at ? '—' : sameDay(fan.last_at, now) ? '今天'
          : [String(Math.max(1, Math.round((now - fan.last_at) / 86400))), h('small', {text: '天前'})]), h('span', {text: '上次评论'})),
        h('div', {}, h('b', {}, fan.replied, h('small', {text: '次'})), h('span', {text: '回复过'}))),
      leadChips.length ? h('div', {class: 'fan-tag'}, h('span', {text: '线索'}), h('div', {class: 'chips'}, leadChips)) : null));

    if (d.lead.length) {
      const note = h('textarea', {class: 'textarea', rows: '2', placeholder: '跟进备注，比如：已加微信，周五回访', maxlength: '500', 'aria-label': '跟进备注'});
      note.value = d.note || '';
      const seg = h('div', {class: 'seg seg--sm', role: 'radiogroup', 'aria-label': '跟进状态'},
        Object.entries(LEAD_STATUS).map(([key, label]) => h('button', {type: 'button', role: 'radio', 'aria-checked': String(d.lead_status === key), text: label,
          onclick: e => busy(e.currentTarget, async () => {
            this.detail = Object.assign(this.detail, await api('POST', cpath(d.account_id, d.id, '/lead'), {status: key}));
            toast('已标为「' + label + '」');
            this.renderCtx();
            App.refresh();
          })})));
      sections.push(h('section', {class: 'cx'}, h('h3', {class: 'cx-t'}, icon('lead'), '线索跟进'),
        h('div', {class: 'lead-box'}, seg, note,
          btn('保存备注', {kind: 'sm', onclick: e => busy(e.currentTarget, async () => {
            await api('POST', cpath(d.account_id, d.id, '/lead'), {note: note.value});
            d.note = note.value.trim();
            toast('备注已保存');
          })}))));
    }

    if (fan.recent.length) {
      sections.push(h('section', {class: 'cx'}, h('h3', {class: 'cx-t'}, icon('chat'), 'TA 以前说过'),
        h('ul', {class: 'hist'}, fan.recent.map(r => h('li', {}, h('time', {class: 'num', text: dayLabel(r.created_at, App.now())}),
          h('span', {title: (r.post ? '《' + r.post + '》' : '') + r.content}, h('a', {href: commentLink({account_id: d.account_id, id: r.id}, 'all'), text: showText(r.content)})))))));
    }

    const p = App.postMap && App.postMap.get(d.account_id + ':' + d.export_id);
    if (p) {
      sections.push(h('section', {class: 'cx'}, h('h3', {class: 'cx-t'}, icon('video'), '这条作品'),
        h('div', {class: 'vs'}, [['播放', p.read_count], ['赞', p.like_count], ['评论', p.comment_count], ['已回复', p.replied]].map(([k, v]) =>
          h('div', {}, h('b', {text: fmtNum(v)}), h('span', {text: k})))),
        meter(p.seen_comments ? p.replied / p.seen_comments * 100 : 0, p.seen_comments + ' 条评论里已回复 ' + p.replied + ' 条'),
        this.p.post !== d.export_id ? h('p', {style: 'margin-top:10px'}, h('button', {type: 'button', class: 'link', text: '只看这条作品的评论', onclick: () => this.setList({post: d.export_id, tab: 'all'})})) : null));
    }

    const via = d.via, how = [];
    if (!d.draft) how.push(['slate', 'edit', '还没有回复', d.status === 'flagged' ? 'AI 不会自动回这条' : '写好就能发']);
    else {
      if (via.rule) how.push(['amber', 'tag', '命中规则「' + via.rule.keywords.join('、') + '」', via.rule.mode === 'exact' ? '直接用了规则里的答案' : '规则的答案交给 AI 参考']);
      if (via.ai) how.push(['jade', 'spark', 'AI 拟稿', via.model || '']);
      if (via.template) how.push(['sky', 'bolt', '用了快捷回复', '没配置 AI 时从快捷回复里挑一句']);
      if (via.ai && via.examples) how.push(['amber', 'book', '参考了你的 ' + via.examples + ' 条范例', '语气照着你平时的回复来']);
      if (via.edited) how.push(['deep', 'edit', '你改过这条回复', '发出后会存成范例，AI 以后会学']);
      if (!via.rule && via.ai) how.push(['slate', 'tag', '没有命中关键词规则', '所以交给 AI 来写']);
    }
    sections.push(h('section', {class: 'cx'}, h('h3', {class: 'cx-t'}, icon('spark'), '这条回复是怎么来的'),
      h('ul', {class: 'how'}, how.map(([tone, ic, b, sub]) => h('li', {}, tile(tone, ic, 'how-ic'), h('div', {}, h('b', {text: b}), sub ? h('span', {text: sub}) : null))))));
    this.ctx.replaceChildren(...sections);
  },

  key(e) {
    if (modalOpen || e.altKey) return;
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
    if (e.key === '/' && !typing) { e.preventDefault(); this.searchEl.focus(); return; }
    if (typing) { if (e.key === 'Escape') document.activeElement.blur(); return; }
    if (e.ctrlKey || e.metaKey) return;
    if (e.key === 'j' || e.key === 'ArrowDown') { e.preventDefault(); this.move(1); }
    else if (e.key === 'k' || e.key === 'ArrowUp') { e.preventDefault(); this.move(-1); }
    else if (e.key === 'r' && this.textEl && !this.textEl.disabled) { e.preventDefault(); this.textEl.focus(); }
  },
};

/** 新建或修改关键词规则（评论页、话术页、账号设置页共用）。规则存在某个号上（aid）；
 * 新建时可以勾「共用」，存成这个号的拥有者在同平台所有号都用的规则。 */
function openRuleEditor(rule, id, intro, after, aid) {
  const n = ++modalSeq;
  const kw = h('input', {class: 'input', id: 'rule-kw-' + n, 'data-focus': '', placeholder: '比如：多少钱、价格、怎么买', 'aria-describedby': 'rule-kw-h-' + n});
  kw.value = (rule.keywords || []).join('、');
  const ans = h('textarea', {class: 'textarea', id: 'rule-ans-' + n, rows: '4', placeholder: '一行一个答案；写多个的话会随机挑一个'});
  ans.value = (rule.answers || []).join('\n');
  const modeName = 'rule-mode-' + n;
  const pick = (value, title, text) => h('label', {}, h('input', {type: 'radio', name: modeName, value, checked: rule.mode === value}),
    h('span', {}, h('b', {text: title}), text));
  const modes = h('fieldset', {class: 'mode-pick'}, h('legend', {class: 'sr', text: '回复方式'}),
    pick('exact', '原样回复', '命中就直接用这里的答案，不经过 AI。适合固定信息。'),
    pick('ai', '交给 AI 参考', 'AI 照着这里的答案回，用词会贴合评论。'));
  const shared = id ? null : h('input', {type: 'checkbox', class: 'check'});
  const form = h('div', {class: 'stack', style: 'gap:16px'}, intro ? h('p', {class: 'modal-p', text: intro}) : null,
    h('div', {class: 'field'}, h('label', {for: kw.id, text: '关键词'}), kw, h('span', {class: 'hint', id: 'rule-kw-h-' + n, text: '评论里出现其中任何一个就算命中，用顿号或逗号分开，最多 20 个。'})),
    h('div', {class: 'field'}, h('label', {for: ans.id, text: '答案'}), ans),
    h('div', {class: 'field'}, h('span', {class: 'lbl', 'aria-hidden': 'true', text: '回复方式'}), modes),
    shared ? h('label', {class: 'check-row'}, shared, h('span', {}, h('b', {text: '我所有的视频号都用这条'}), '不勾的话，只给这一个号用。')) : null);
  const save = btn(id ? '保存修改' : '保存规则', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
    if (!kw.value.trim()) { formError(form, '至少填一个关键词。', kw); return; }
    if (!ans.value.trim()) { formError(form, '至少写一个答案。', ans); return; }
    const body = {keywords: kw.value, answers: ans.value, mode: modes.querySelector('input:checked').value};
    if (shared && shared.checked) body.shared = true;
    try {
      if (id) await api('PUT', '/accounts/' + aid + '/rules/' + id, body); else await api('POST', '/accounts/' + aid + '/rules', body);
    } catch (err) {
      formError(form, err.message, /关键词/.test(err.message) ? kw : /答案/.test(err.message) ? ans : null);
      return;
    }
    closeModal();
    toast(id ? '规则已更新' : '规则已保存，以后命中会按它来回');
    if (after) after();
  })});
  modal({title: id ? '修改关键词规则' : '新建关键词规则', icon: 'tag', tone: 'amber', wide: true, body: form,
    actions: [btn('取消', {onclick: () => closeModal()}), save]});
}
